package ai.ciris.mobile

import android.app.Application
import android.content.Intent
import android.content.pm.ApplicationInfo
import android.os.Handler
import android.os.Looper
import android.util.Log
import androidx.core.content.ContextCompat
import androidx.lifecycle.DefaultLifecycleObserver
import androidx.lifecycle.LifecycleOwner
import androidx.lifecycle.ProcessLifecycleOwner
import com.chaquo.python.Python
import org.json.JSONObject
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors

/**
 * The phone's node sleeps 30 seconds after the app goes to the background, and
 * wakes when the app is in use again.
 *
 * The 30 seconds are the CALLBACK GRACE: they exist so an OAuth or purchase
 * callback can finish, and for nothing else. When the grace ends with the app
 * still in the background the node is told to sleep
 * (`ciris_server.enter_background`, through `mobile_main.node_enter_background`)
 * and then the foreground service is stopped. On the return to the foreground
 * the node is told to wake (`enter_foreground`) and the foreground service is
 * started again. The Python runtime is never restarted by any of this: the same
 * process and the same runtime carry on (see [PythonRuntimeService.startServer]).
 *
 * PROCESS-SCOPED, on purpose. This observer used to live in
 * [PythonRuntimeService] and was removed in its onDestroy. A node put to sleep
 * by a service that then stops itself would have had nobody left to wake it,
 * and nothing but `enter_foreground` wakes a node.
 *
 * The node's rules for the two calls (ciris-server 0.6.11), and where each is kept:
 *  - every sleep is followed by a wake on the next return to the foreground, and
 *    a wake is only sent after a sleep: [sleepSent] here, and again in
 *    `ciris_engine.logic.utils.node_lifecycle`, which is where it is tested;
 *  - one at a time, in the order the lifecycle events happened, never dropped,
 *    never on the main thread: [nodeCalls], a single thread, fed only from the
 *    main thread (where ProcessLifecycleOwner delivers its events in order);
 *  - the sleep may wait [SLEEP_DEADLINE_S] for the passes already running.
 *
 * A live call: `enter_background` leaves it. ciris-server 0.6.11 cannot say
 * whether one is up, so the node sleeps anyway; the question is asked in one
 * place, `node_lifecycle.live_calls()`. When that can answer, a sleep held back
 * for a call comes back `skipped: call_live` and [afterSleep] already asks
 * again after another grace.
 */
object NodeLifecycle : DefaultLifecycleObserver {

    private const val TAG = "NodeLifecycle"

    /** The callback grace: how long after the app is backgrounded the node sleeps. */
    const val CALLBACK_GRACE_MS = 30_000L

    /** How long the sleep may wait for the node's running passes (the node's figure for Android). */
    const val SLEEP_DEADLINE_S = 5.0

    /**
     * QA builds (BuildConfig.TEST_MODE_ENABLED) do not put the node to sleep:
     * the emulator churns foreground/background under adb, and a QA run that
     * ships a trace in the background must not be slept under. A harness that
     * is TESTING the sleep turns it on with
     * `adb shell setprop debug.ciris.sleep_in_background true` before the app
     * starts. Read once per process, on a debuggable build only; a release
     * build never reads it and always sleeps.
     */
    const val PROP_SLEEP_IN_BACKGROUND = "debug.ciris.sleep_in_background"

    /** Shortens the callback grace, in whole seconds (1..30), on a debuggable build only. */
    const val PROP_CALLBACK_GRACE_S = "debug.ciris.callback_grace_s"

    private const val SKIPPED_CALL_LIVE = "call_live"

    private val mainHandler = Handler(Looper.getMainLooper())

    /** The ONE thread both node calls run on, in the order they were asked for. */
    private val nodeCalls: ExecutorService = Executors.newSingleThreadExecutor { r ->
        Thread(r, "ciris-node-lifecycle").apply { isDaemon = true }
    }

    private var app: Application? = null

    @Volatile
    var isAppInForeground = false
        private set

    // Main thread only, all four.
    private var graceRunnable: Runnable? = null
    private var backgroundedAtMs = 0L
    /** A sleep was handed to the node and no wake has been handed to it since. */
    private var sleepSent = false
    /** The foreground service was stopped when the node slept, and has not been seen running since. */
    private var serviceStoppedForSleep = false

    private data class DebugOverrides(val sleepInBackground: Boolean, val graceMs: Long?)

    @Volatile
    private var debugOverrides = DebugOverrides(sleepInBackground = false, graceMs = null)

    /** Called once, from [CIRISApplication.onCreate] (the main thread). */
    fun install(application: Application) {
        if (app != null) return
        app = application
        if ((application.applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE) != 0) {
            nodeCalls.execute { debugOverrides = readDebugOverrides() }
        }
        ProcessLifecycleOwner.get().lifecycle.addObserver(this)
        Log.i(TAG, "Installed: the node sleeps ${CALLBACK_GRACE_MS / 1000}s after the app is backgrounded (callback grace)")
    }

    // ========================================================================
    // App foreground / background (ProcessLifecycleOwner, main thread)
    // ========================================================================

    override fun onStart(owner: LifecycleOwner) {
        isAppInForeground = true
        cancelGrace()
        if (sleepSent) {
            sleepSent = false
            Log.i(TAG, "App in the foreground - waking the node (it was put to sleep in the background)")
            nodeCalls.execute { callNode("node_enter_foreground") }
        } else {
            Log.i(TAG, "App in the foreground - the node was not put to sleep, nothing to wake")
        }
        ensureServiceRunning("onStart")
        PythonRuntimeService.showStatus("CIRIS running")
    }

    override fun onResume(owner: LifecycleOwner) {
        // A start refused at onStart (the app not yet counted as foreground) is tried again here.
        ensureServiceRunning("onResume")
    }

    override fun onStop(owner: LifecycleOwner) {
        isAppInForeground = false
        backgroundedAtMs = System.currentTimeMillis()
        val graceMs = graceMs()
        if (sleepEnabled()) {
            Log.i(TAG, "App in the background - callback grace started: the node sleeps in ${graceMs / 1000}s unless the app returns")
            PythonRuntimeService.showStatus("CIRIS sleeps in ${graceMs / 1000}s (finishing sign-in or purchase)")
        } else {
            Log.i(TAG, "App in the background - TEST_MODE build: the node stays awake (set $PROP_SLEEP_IN_BACKGROUND=true to sleep after ${graceMs / 1000}s)")
        }
        startGrace(graceMs)
    }

    // ========================================================================
    // The callback grace
    // ========================================================================

    private fun startGrace(graceMs: Long) {
        cancelGrace()
        val runnable = Runnable { onGraceOver() }
        graceRunnable = runnable
        mainHandler.postDelayed(runnable, graceMs)
    }

    private fun cancelGrace() {
        graceRunnable?.let {
            mainHandler.removeCallbacks(it)
            graceRunnable = null
            Log.d(TAG, "Callback grace cancelled")
        }
    }

    private fun onGraceOver() {
        graceRunnable = null
        val inBackgroundS = (System.currentTimeMillis() - backgroundedAtMs) / 1000
        if (isAppInForeground) {
            Log.i(TAG, "Callback grace over, the app is in the foreground - nothing to do")
            return
        }
        if (!sleepEnabled()) {
            Log.i(TAG, "Callback grace over (${inBackgroundS}s in the background), TEST_MODE build - the node stays awake")
            return
        }
        if (!Python.isStarted()) {
            Log.i(TAG, "Callback grace over (${inBackgroundS}s in the background) - no Python runtime, so no node to put to sleep")
            stopServiceForSleep()
            return
        }
        sleepSent = true
        Log.i(TAG, "Callback grace over (${inBackgroundS}s in the background) - putting the node to sleep")
        nodeCalls.execute {
            val result = callNode("node_enter_background", SLEEP_DEADLINE_S)
            mainHandler.post { afterSleep(result) }
        }
    }

    /** Main thread, once the sleep call has returned (or failed: the service is stopped either way). */
    private fun afterSleep(result: String?) {
        if (isAppInForeground) {
            // The app came back while the node was going to sleep: onStart has queued the wake behind it.
            Log.i(TAG, "The app returned while the node was going to sleep - the service stays, the wake is queued")
            return
        }
        if (skippedFor(result) == SKIPPED_CALL_LIVE) {
            sleepSent = false // nothing was sent to the node
            Log.i(TAG, "A call is live on this device - not sleeping; asking again in ${graceMs() / 1000}s")
            startGrace(graceMs())
            return
        }
        stopServiceForSleep()
    }

    /** The result's `skipped` member (ciris_engine NodeLifecycleResult, as JSON); null when absent or null. */
    private fun skippedFor(result: String?): String? = try {
        result?.let { JSONObject(it) }?.takeIf { !it.isNull("skipped") }?.getString("skipped")
    } catch (e: Exception) {
        null
    }

    // ========================================================================
    // The node calls (the nodeCalls thread only)
    // ========================================================================

    private fun callNode(function: String, vararg args: Any): String? = try {
        val out = Python.getInstance().getModule("mobile_main").callAttr(function, *args).toString()
        Log.i(TAG, "$function -> $out")
        out
    } catch (e: Exception) {
        // A failed sleep or wake must never take the app down. The wake is still sent after a failed sleep.
        Log.w(TAG, "$function failed (${e.javaClass.simpleName}): ${e.message}")
        null
    }

    // ========================================================================
    // The foreground service
    // ========================================================================

    private fun stopServiceForSleep() {
        if (PythonRuntimeService.stopForSleep()) {
            serviceStoppedForSleep = true
            Log.i(TAG, "Foreground service stopped: the node is asleep and the Python runtime stays in this process")
        }
    }

    /**
     * Back in the foreground after a sleep: the foreground service is started
     * again (allowed, the app is in the foreground). It finds the Python
     * runtime already running in this process and attaches to it; it does not
     * start a second one (PythonRuntimeService.startServer).
     */
    private fun ensureServiceRunning(from: String) {
        if (!serviceStoppedForSleep) return
        if (PythonRuntimeService.isRunning) {
            serviceStoppedForSleep = false
            return
        }
        val application = app ?: return
        try {
            ContextCompat.startForegroundService(application, Intent(application, PythonRuntimeService::class.java))
            Log.i(TAG, "Foreground service started again after the sleep ($from)")
        } catch (e: IllegalStateException) {
            // ForegroundServiceStartNotAllowedException (API 31+): not yet counted as foreground.
            Log.w(TAG, "Foreground service not started at $from (${e.javaClass.simpleName}: ${e.message})")
        }
    }

    // ========================================================================
    // QA overrides (debuggable builds only)
    // ========================================================================

    private fun sleepEnabled(): Boolean = !BuildConfig.TEST_MODE_ENABLED || debugOverrides.sleepInBackground

    private fun graceMs(): Long = debugOverrides.graceMs ?: CALLBACK_GRACE_MS

    private fun readDebugOverrides(): DebugOverrides {
        val sleep = getprop(PROP_SLEEP_IN_BACKGROUND).lowercase() in setOf("1", "true", "yes", "on")
        val graceS = getprop(PROP_CALLBACK_GRACE_S).toLongOrNull()
        val graceMs = graceS?.takeIf { it in 1..(CALLBACK_GRACE_MS / 1000) }?.times(1000)
        if (sleep || graceMs != null) {
            Log.w(TAG, "Debug build overrides: $PROP_SLEEP_IN_BACKGROUND=$sleep, callback grace ${(graceMs ?: CALLBACK_GRACE_MS) / 1000}s")
        }
        return DebugOverrides(sleepInBackground = sleep, graceMs = graceMs)
    }

    /** `debug.*` properties are writable by the adb shell user only; empty when unset or unreadable. */
    private fun getprop(name: String): String = try {
        val process = ProcessBuilder("getprop", name).redirectErrorStream(true).start()
        val out = process.inputStream.bufferedReader().use { it.readText() }.trim()
        process.waitFor()
        out
    } catch (e: Exception) {
        ""
    }
}
