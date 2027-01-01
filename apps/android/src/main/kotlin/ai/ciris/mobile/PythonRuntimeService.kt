package ai.ciris.mobile

import ai.ciris.mobile.shared.platform.PythonRuntime
import ai.ciris.mobile.shared.platform.errorForLog
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.ComponentCallbacks2
import android.content.Context
import android.content.Intent
import android.net.wifi.WifiManager
import android.os.Build
import android.os.IBinder
import android.os.SystemClock
import android.util.Log
import androidx.annotation.RequiresApi
import androidx.core.app.NotificationCompat
import androidx.core.app.ServiceCompat
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import java.io.File
import java.util.Locale
import java.util.concurrent.atomic.AtomicBoolean

/**
 * The service that starts the CIRIS Python runtime.
 *
 * A NOTICE ONLY DURING A CALL (Eric, 2027-01-01: "These notifications are
 * annoying", and "why would it need a message to notify it is sleeping?").
 * Android demands a notice from a foreground service and from nothing else, so
 * this is one only where the process must keep running with the app away:
 * during a call. At any other time it is an ordinary started service.
 *
 * When the app is left it becomes a foreground service at once, because Android
 * refuses that a few seconds later, and [NodeLifecycle] asks whether a call is
 * live. Without one it stops being a foreground service right away
 * ([letGoOfNotice]), long before Android shows the notice it was asked to hold
 * back. From then on Android may stop this service, freeze the process while
 * the node sleeps, and reclaim it when memory is short; a message wakes it by
 * push. The Python runtime outlives this service (its thread stays in the
 * process), so the one started on the return ATTACHES to it and never starts
 * another ([startServer]).
 *
 * Until 2027-01 the service was kept for as long as the app was away (Eric,
 * 2026-12-13, "Keep service, quiet"): a process without it was killed on a phone
 * for its CPU use. That was before the node, the agent's loops and the client's
 * polling went quiet when the node sleeps.
 *
 * ANDROID'S OWN LIMIT. This is a `dataSync` foreground service, and from
 * Android 15 the system allows that kind 6 hours in 24 (the count starts again
 * when the person brings the app to the foreground). When it is spent the
 * system calls [onTimeout] and the service must stop itself within seconds or
 * the app is crashed.
 *   https://developer.android.com/develop/background-work/services/fgs/timeout
 */
class PythonRuntimeService : Service() {

    companion object {
        private const val TAG = "PythonRuntimeService"
        private const val CHANNEL_ID = "ciris_runtime_channel"
        private const val NOTIFICATION_ID = 1001

        var isRunning = false
            private set

        @Volatile
        private var instance: PythonRuntimeService? = null

        /**
         * True from the moment `mobile_main.main()` is entered in this process
         * until it returns. Process-scoped: a service instance started after a
         * sleep finds it set and attaches instead of starting a second runtime
         * (a resume must never be a restart).
         */
        private val runtimeEntered = AtomicBoolean(false)

        /**
         * This service was started in this process before. MainActivity makes the first start; when Android has
         * stopped the service since, [NodeLifecycle] starts it again on the return.
         */
        @Volatile
        var startedBefore = false
            private set

        /**
         * Hold the Wi-Fi multicast lock (the app is in use) or let it go (the node is asleep: its transport is
         * suspended and nothing here listens for discovery, and a held lock keeps the Wi-Fi radio answering
         * multicast for nothing). Main thread; a no-op when the service is not running.
         */
        fun holdMulticast(hold: Boolean) {
            val service = instance ?: return
            if (!isRunning) return
            if (hold) service.acquireMulticastLock() else service.releaseMulticastLock()
        }

        /**
         * What a first start unpacks (43 MB of archive for a moment, 110 MB of libraries), with room for the data that
         * follows. Without it the start failed halfway and the screen went on waiting at "3/8", for ten minutes and
         * after every new try (a phone in the field, 2026-12-30).
         */
        private const val FIRST_START_NEEDS_MB = 250

        /** There once a first start has unpacked everything big. */
        private const val UNPACKED = "chaquopy/AssetFinder/requirements/ciris_server/_native.abi3.so"

        /** Longer than the start screen's pause between two questions, shorter than anybody takes to press Retry. */
        private const val ASKED_ANEW_MS = 4_000L

        /** Why the last start ended, or null while one is under way or none was asked for. */
        @Volatile
        private var endedBecause: String? = null

        @Volatile
        private var lastAskedMs = 0L

        /**
         * The start screen asks this about once a second while it waits, and says that CIRIS has ended after five
         * reasons in a row. Until 3.1.5 nobody answered it, and a start that had failed was waited for.
         *
         * While it shows an error it asks nothing. So a question after a silence is its Retry, and only that starts
         * CIRIS again: the app has no other way to tell this service of it.
         */
        fun endedWhy(): String? {
            val now = SystemClock.elapsedRealtime()
            val anew = now - lastAskedMs > ASKED_ANEW_MS
            lastAskedMs = now
            val why = endedBecause ?: return null
            if (!anew) return why
            val service = instance ?: return why
            Log.i(TAG, "Asked anew after a start that ended: starting CIRIS again")
            service.startRuntime()
            return null
        }

        /**
         * The app is on the screen, and this service needs no notice; or it was left, and this becomes a foreground
         * service while it is found out whether a call goes on. Main thread; a no-op when the service is not running.
         */
        fun appInUse(inUse: Boolean) {
            val service = instance ?: return
            if (!isRunning) return
            if (inUse) service.takeAwayNotice() else service.showNotice()
        }

        /** A call goes on with the app away: this stays a foreground service, and its notice says why. Main thread. */
        fun keepForCall(text: String) {
            val service = instance ?: return
            if (isRunning && !NodeLifecycle.isAppInForeground) service.showNotice(text)
        }

        /** No call goes on: no foreground service, no notice. Main thread. */
        fun letGoOfNotice() {
            val service = instance ?: return
            if (isRunning) service.takeAwayNotice()
        }
    }

    private val serviceScope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
    private var serverStarted = false

    /**
     * Wi-Fi multicast lock held for the lifetime of the embedded backend.
     *
     * Chaquopy runs the Python runtime IN THIS PROCESS, so the backend's
     * mDNS/zeroconf sockets (LAN LLM + node discovery) and Reticulum
     * AutoInterface share this process's multicast filter. Android drops
     * inbound multicast (mDNS responses on 224.0.0.251:5353, RNS link-local
     * announces) unless a MulticastLock is held — which is why LAN discovery
     * returned nothing on physical devices. Held while the service runs and the
     * node is awake, so any discovery/announce during that window can receive
     * replies; let go while the node is asleep ([holdMulticast]).
     */
    private var multicastLock: WifiManager.MulticastLock? = null

    override fun onCreate() {
        super.onCreate()
        Log.i(TAG, "Service created")
        instance = this
        PythonRuntime.runtimeEnded = ::endedWhy
        createNotificationChannel()
    }

    /**
     * Started in the foreground, and only then: by MainActivity, and by
     * NodeLifecycle when the app returns after Android had stopped it.
     *
     * NOT STICKY. This service is started from the foreground. Android may stop
     * it while the app is away, and then it is started again from the foreground
     * when the app returns. START_STICKY made the system restart it
     * after the process was killed for memory, and that restart arrives with a
     * null intent while the app is in the background, where Android 12+ refuses
     * startForeground(): ForegroundServiceStartNotAllowedException, a crash, and
     * another scheduled restart with a longer backoff, on a loop (every release
     * from 2.6.0 through 2.19.0).
     *   https://developer.android.com/develop/background-work/services/fgs/restrictions-bg-start
     *   https://developer.android.com/reference/android/app/Service#START_NOT_STICKY
     * Background delivery is not this service's job: a woken app catches up on
     * its own (pull on wake), not a service the OS revives in the background.
     */
    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent == null) {
            // A system re-delivery of an old sticky start (an install upgraded
            // from a sticky build). Nothing asked for CIRIS; do not start it.
            Log.w(TAG, "Not starting: system restart with no intent (the app is not in use)")
            stopSelf(startId)
            return START_NOT_STICKY
        }
        Log.i(TAG, "Service starting")

        try {
            // Whoever started it with startForegroundService has to see this call, also with the app on the screen.
            startForeground(NOTIFICATION_ID, createNotification(null))
        } catch (e: IllegalStateException) {
            // ForegroundServiceStartNotAllowedException (API 31+) extends
            // IllegalStateException: the app is no longer in the foreground by the
            // time the start is delivered. Stop cleanly instead of crashing.
            Log.w(TAG, "Not starting: foreground start refused (${e.javaClass.simpleName}: ${e.message})")
            stopSelf(startId)
            return START_NOT_STICKY
        }
        isRunning = true
        startedBefore = true
        if (NodeLifecycle.isAppInForeground) takeAwayNotice()
        acquireMulticastLock()

        startRuntime()

        return START_NOT_STICKY
    }

    /** Start the runtime, or attach to the one that runs in this process ([startServer]). */
    private fun startRuntime() {
        endedBecause = null
        lastAskedMs = SystemClock.elapsedRealtime()  // the first question of a new wait is no Retry
        serviceScope.launch {
            try {
                awaitRoom()
                initializePython()
                startServer()
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                Log.e(TAG, "Failed to start Python runtime: ${errorForLog(e)}")
                endedBecause = errorForLog(e)
            }
        }
    }

    /**
     * Before the first start of an installation unpacks anything: is there room for it? If not, the start screen says so
     * (it reads these two lines as it reads the engine's own, `directory_setup.py`), again after each Retry, and the
     * start goes on by itself as soon as there is.
     */
    private suspend fun awaitRoom() {
        if (File(filesDir, UNPACKED).exists()) return
        while (true) {
            val freeMb = filesDir.usableSpace / (1024.0 * 1024.0)
            if (freeMb >= FIRST_START_NEEDS_MB) return
            val free = String.format(Locale.US, "%.1f", freeMb)
            Log.w(TAG, "No room to unpack CIRIS: $free MB free, $FIRST_START_NEEDS_MB MB needed")
            PythonRuntime.forwardLogLine("[FATAL_CODE] disk_space free_mb=$free required_mb=$FIRST_START_NEEDS_MB")
            PythonRuntime.forwardLogLine("[FATAL_EXIT] CIRIS cannot start: $free MB of storage left")
            delay(2_000)
        }
    }

    override fun onBind(intent: Intent?): IBinder? = null

    /**
     * Android's time limit for a `dataSync` foreground service is spent (Android 15+: 6 hours in 24, counted
     * again from the person's next return to the app). The service has a few seconds to stop itself; one that
     * does not is crashed by the system. So it stops, and only the service: the Python runtime and the node stay
     * in this process, which Android may now freeze or reclaim as it does any app in the background.
     * NodeLifecycle starts the service again when the app returns.
     */
    @RequiresApi(Build.VERSION_CODES.VANILLA_ICE_CREAM)
    override fun onTimeout(startId: Int, fgsType: Int) {
        Log.w(TAG, "Android's time limit for this foreground service is spent (type $fgsType): stopping the service; the Python runtime stays in this process, and the service starts again when the app returns")
        // Now, not at onDestroy: a return to the foreground before the destroy is delivered must see
        // "not running" and start the service again (NodeLifecycle.ensureServiceRunning).
        isRunning = false
        stopSelf()
    }

    /**
     * The OS is asking for memory back. Until this override existed the answer
     * was silence, and on a 2 GB phone silence is how a foreground service gets
     * killed. The Python runtime releases what its allocators are holding
     * (gc.collect + mallopt(M_PURGE)) and reports the result to its resource
     * monitor; see mobile_main.on_trim_memory.
     *
     * Runs off the main thread: the release holds the GIL for ~100 ms on a
     * loaded runtime, and onTrimMemory is delivered on the main thread.
     */
    override fun onTrimMemory(level: Int) {
        super.onTrimMemory(level)
        val name = when (level) {
            ComponentCallbacks2.TRIM_MEMORY_COMPLETE -> "COMPLETE"
            ComponentCallbacks2.TRIM_MEMORY_MODERATE -> "MODERATE"
            ComponentCallbacks2.TRIM_MEMORY_BACKGROUND -> "BACKGROUND"
            ComponentCallbacks2.TRIM_MEMORY_UI_HIDDEN -> "UI_HIDDEN"
            ComponentCallbacks2.TRIM_MEMORY_RUNNING_CRITICAL -> "RUNNING_CRITICAL"
            ComponentCallbacks2.TRIM_MEMORY_RUNNING_LOW -> "RUNNING_LOW"
            ComponentCallbacks2.TRIM_MEMORY_RUNNING_MODERATE -> "RUNNING_MODERATE"
            else -> "LEVEL_$level"
        }
        if (!Python.isStarted()) {
            Log.i(TAG, "onTrimMemory($name): Python not started, nothing to release")
            return
        }
        serviceScope.launch {
            try {
                val summary = Python.getInstance().getModule("mobile_main")
                    .callAttr("on_trim_memory", name).toString()
                Log.w(TAG, "onTrimMemory($name): $summary")
            } catch (e: Exception) {
                Log.e(TAG, "onTrimMemory($name): release failed", e)
            }
        }
    }

    override fun onDestroy() {
        super.onDestroy()
        Log.i(TAG, "Service destroyed (the Python runtime, if started, stays in this process)")
        isRunning = false
        serverStarted = false
        if (instance === this) instance = null

        releaseMulticastLock()

        serviceScope.cancel()
    }

    // ========================================================================
    // Python Runtime Management
    // ========================================================================

    private fun initializePython() {
        // One at a time: two starts can come in the same moment, and Python starts once in a process.
        synchronized(runtimeEntered) {
            if (!Python.isStarted()) {
                Log.i(TAG, "Initializing Python runtime...")
                Python.start(AndroidPlatform(this))
                Log.i(TAG, "Python runtime started")
            }
        }
    }

    private fun startServer() {
        if (serverStarted) {
            Log.i(TAG, "Server already started")
            return
        }

        // A RESUME IS NOT A RESTART. `mobile_main.main()` blocks for the life of
        // the runtime, on a thread that outlives this service, so a service
        // started again after the node slept finds the runtime already entered
        // in this process and attaches to it. Asking :8080 (below) is not enough
        // on its own: a runtime still booting, or a slow answer on return, would
        // have looked like "no server" and started a second runtime beside the first.
        if (!runtimeEntered.compareAndSet(false, true)) {
            Log.i(TAG, "[SmartStartup] The Python runtime is already running in this process - attaching, not starting a second one")
            serverStarted = true
            return
        }

        try {
            // SmartStartup: a server this process did not start (a previous instance)
            if (isOrphanServerRunning()) {
                Log.i(TAG, "[SmartStartup] Detected existing server on :8080 - attaching to it")
                serverStarted = true
                return
            }

            val py = Python.getInstance()
            val mobileMain = py.getModule("mobile_main")
            // Call main() which starts the full CIRIS runtime; it returns when the runtime ends
            mobileMain.callAttr("main")
            serverStarted = true
            Log.i(TAG, "CIRIS server started on localhost:8080")
        } catch (e: Exception) {
            Log.e(TAG, "Failed to start CIRIS server: ${errorForLog(e)}")
            throw e
        } finally {
            runtimeEntered.set(false)
        }
    }

    /**
     * Check if an orphan server from a previous instance is running.
     */
    private fun isOrphanServerRunning(): Boolean {
        return try {
            val url = java.net.URL("http://localhost:8080/v1/system/health")
            val connection = url.openConnection() as java.net.HttpURLConnection
            connection.connectTimeout = 1000
            connection.readTimeout = 1000
            connection.requestMethod = "GET"
            val responseCode = connection.responseCode
            connection.disconnect()
            responseCode == 200
        } catch (e: Exception) {
            false
        }
    }

    /**
     * Send shutdown signal to orphan server via local-shutdown endpoint.
     */
    private fun shutdownOrphanServer() {
        try {
            val url = java.net.URL("http://localhost:8080/v1/system/local-shutdown")
            val connection = url.openConnection() as java.net.HttpURLConnection
            connection.connectTimeout = 3000
            connection.readTimeout = 5000
            connection.requestMethod = "POST"
            connection.doOutput = true
            connection.setRequestProperty("Content-Type", "application/json")
            connection.outputStream.bufferedWriter().use { it.write("{}") }
            val responseCode = connection.responseCode
            connection.disconnect()
            Log.i(TAG, "[SmartStartup] local-shutdown response: $responseCode")
        } catch (e: Exception) {
            Log.w(TAG, "[SmartStartup] Failed to send shutdown: ${errorForLog(e)}")
        }
    }

    // ========================================================================
    // Wi-Fi Multicast Lock (LAN discovery: mDNS + Reticulum AutoInterface)
    // ========================================================================

    /**
     * Acquire the multicast lock so the in-process Python backend can RECEIVE
     * multicast on Wi-Fi. Idempotent: a no-op if already held. Failures are
     * logged and swallowed — discovery degrades gracefully rather than crashing
     * the runtime service.
     */
    private fun acquireMulticastLock() {
        if (multicastLock?.isHeld == true) return
        try {
            val wifi = applicationContext.getSystemService(Context.WIFI_SERVICE) as? WifiManager
            if (wifi == null) {
                Log.w(TAG, "WifiManager unavailable - LAN discovery multicast will be filtered")
                return
            }
            val lock = wifi.createMulticastLock("ciris-lan-discovery").apply {
                setReferenceCounted(false)
                acquire()
            }
            multicastLock = lock
            Log.i(TAG, "Multicast lock acquired (held=${lock.isHeld}) - mDNS/RNS LAN discovery enabled")
        } catch (e: Exception) {
            Log.w(TAG, "Failed to acquire multicast lock: ${errorForLog(e)}")
        }
    }

    /** Release the multicast lock if held. Safe to call multiple times. */
    private fun releaseMulticastLock() {
        try {
            multicastLock?.let {
                if (it.isHeld) {
                    it.release()
                    Log.i(TAG, "Multicast lock released")
                }
            }
        } catch (e: Exception) {
            Log.w(TAG, "Failed to release multicast lock: ${errorForLog(e)}")
        } finally {
            multicastLock = null
        }
    }

    // ========================================================================
    // Notification Management
    // ========================================================================

    private fun createNotificationChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val channel = NotificationChannel(
                CHANNEL_ID,
                "CIRIS Runtime",
                NotificationManager.IMPORTANCE_LOW
            ).apply {
                description = "CIRIS Python runtime service"
                setShowBadge(false)
            }

            val notificationManager = getSystemService(NotificationManager::class.java)
            notificationManager.createNotificationChannel(channel)
        }
    }

    /** A foreground service from now on. Android shows its notice some seconds later, if it still is one then. */
    private fun showNotice(text: String? = null) {
        try {
            startForeground(NOTIFICATION_ID, createNotification(text))
        } catch (e: IllegalStateException) {
            // ForegroundServiceStartNotAllowedException (API 31+). The runtime goes on in this process, which Android
            // may now freeze or reclaim as it does any app in the background: the next return may be a cold start.
            Log.w(TAG, "Android did not let this be a foreground service now (${e.javaClass.simpleName}: ${e.message})")
        }
    }

    /** The service goes on without being a foreground service, and the notice goes. */
    private fun takeAwayNotice() {
        ServiceCompat.stopForeground(this, ServiceCompat.STOP_FOREGROUND_REMOVE)
    }

    /** One silent line, which Android is asked to hold back for the first seconds after the app was left. */
    private fun createNotification(text: String?): Notification {
        val pendingIntent = PendingIntent.getActivity(
            this,
            0,
            Intent(this, MainActivity::class.java),
            PendingIntent.FLAG_IMMUTABLE
        )

        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setContentTitle("CIRIS")
            .setContentText(text)
            .setSmallIcon(android.R.drawable.ic_menu_manage)
            .setContentIntent(pendingIntent)
            .setOngoing(true)
            .setShowWhen(false)
            .setSilent(true)
            .setForegroundServiceBehavior(NotificationCompat.FOREGROUND_SERVICE_DEFERRED)
            .build()
    }
}
