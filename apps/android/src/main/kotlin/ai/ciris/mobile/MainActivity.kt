package ai.ciris.mobile

import ai.ciris.mobile.billing.BillingManager
import ai.ciris.mobile.integrity.PlayIntegrityManager
import ai.ciris.mobile.integrity.PlayIntegrityResult
import ai.ciris.mobile.shared.CIRISApp
import ai.ciris.mobile.shared.DeviceAttestationCallback
import ai.ciris.mobile.shared.DeviceAttestationResult
import ai.ciris.mobile.shared.GoogleSignInCallback
import ai.ciris.mobile.shared.NativeSignInResult
import ai.ciris.mobile.shared.ProductInfo
import ai.ciris.mobile.shared.PurchaseLauncher
import ai.ciris.mobile.shared.PurchaseResultCallback
import ai.ciris.mobile.shared.api.CIRISApiClient
import ai.ciris.mobile.shared.config.CIRISConfig
import ai.ciris.mobile.shared.platform.errorForLog
import ai.ciris.mobile.shared.platform.initDebugBundleExport
import ai.ciris.mobile.shared.platform.initLocalDataWipe
import ai.ciris.mobile.shared.platform.AppRestarter
import ai.ciris.mobile.shared.platform.EnvFileUpdater
import ai.ciris.mobile.shared.platform.PythonRuntime
import ai.ciris.mobile.shared.localization.LocalizationResourceLoader
import ai.ciris.mobile.shared.redeemed
import ai.ciris.mobile.shared.platform.initCellVizProbe
import ai.ciris.mobile.shared.platform.initLocalInferenceProbe
import ai.ciris.mobile.shared.platform.initUrlOpener
import ai.ciris.mobile.shared.diagnostics.NetworkDiagnosticsAndroid
import ai.ciris.mobile.shared.testing.AndroidTestAutomationServer
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.SupervisorJob
import android.content.Intent
import android.os.Build
import android.os.Bundle
import android.util.Log
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.compose.foundation.layout.*
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import com.google.android.gms.auth.api.signin.GoogleSignIn
import com.google.android.gms.auth.api.signin.GoogleSignInClient
import com.google.android.gms.auth.api.signin.GoogleSignInOptions
import com.google.android.gms.common.api.ApiException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.io.File
import java.net.HttpURLConnection
import java.net.URL

/**
 * MainActivity for CIRIS Android (KMP version)
 *
 * Flow:
 * 1. Show minimal Python init splash
 * 2. Start Python runtime & CIRIS server
 * 3. Once server responds, show CIRISApp (which has its own StartupScreen with 22 lights)
 * 4. CIRISApp handles navigation to InteractScreen or SettingsScreen
 */
class MainActivity : ComponentActivity() {

    private val TAG = "MainActivity"
    private val RC_SIGN_IN = 9001

    // Google Sign-In
    private lateinit var googleSignInClient: GoogleSignInClient
    private var pendingGoogleSignInCallback: ((NativeSignInResult) -> Unit)? = null

    // Google Play Billing
    private lateinit var billingManager: BillingManager
    private var purchaseResultCallback: PurchaseResultCallback? = null

    // Google Play Integrity
    private lateinit var playIntegrityManager: PlayIntegrityManager
    private val integrityScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)

    // API client for purchase verification (will be set when server is ready)
    private var apiClient: CIRISApiClient? = null

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        // Enable edge-to-edge display (fixes Samsung nav bar cutoff)
        enableEdgeToEdge()

        // Initialize AppRestarter for app restart functionality (used by Settings reset)
        AppRestarter.init(this, MainActivity::class.java)
        // Debug-bundle export needs an application Context to reach external
        // files + the clipboard. Initialised here, beside the other platform
        // singletons, because the screens that use it (login, startup) run
        // BEFORE anything else is wired — without this the save button would
        // return null and read as "it didn't work" rather than "it wasn't set up".
        initDebugBundleExport(this)
        initLocalDataWipe(this)

        // Initialize URL opener for browser links
        initUrlOpener(this)

        // Initialize local-inference capability probe (needs app context to
        // query ActivityManager for RAM size).
        initLocalInferenceProbe(this)

        // Initialize cell-viz capability probe (same pattern — needs app
        // context to read RAM / ABI before the Interact screen decides
        // which visualization to render).
        initCellVizProbe(this)

        // Initialize Python runtime (Chaquopy)
        if (!Python.isStarted()) {
            Log.i(TAG, "Initializing Python runtime...")
            Python.start(AndroidPlatform(this))
            Log.i(TAG, "Python runtime started")
        }

        // Initialize localization resource loader with app context
        LocalizationResourceLoader.init(applicationContext)
        Log.i(TAG, "Localization resource loader initialized")

        // Enable test mode for debug builds (TEST_MODE_ENABLED is set in build.gradle)
        AndroidTestAutomationServer.forceTestMode = BuildConfig.TEST_MODE_ENABLED
        // Start test automation server if test mode is enabled
        AndroidTestAutomationServer.startIfEnabled()

        // Initialize Google Sign-In
        initGoogleSignIn()

        // Initialize Google Play Billing
        initBilling()

        setContent {
            var pythonReady by remember { mutableStateOf(false) }
            var statusMessage by remember { mutableStateOf("Starting Python...") }
            var pythonError by remember { mutableStateOf<String?>(null) }

            LaunchedEffect(Unit) {
                // Start logcat reader for service status updates
                launch {
                    startLogcatReader()
                }

                // The one-time ownership CLAIM PIN is a FILE on disk,
                // `<CIRIS_HOME>/claim_pin`, never a log line. The shared client
                // reads that file at claim time (PythonRuntime.readLocalClaimPin,
                // CIRISClient#49). This only records whether the node minted one,
                // so a first run that cannot claim is diagnosable from the log.
                launch {
                    watchClaimPinFile()
                }

                // Run network diagnostics to debug CIRISVerify connectivity
                launch(Dispatchers.IO) {
                    try {
                        Log.i(TAG, "Running CIRIS network diagnostics...")
                        NetworkDiagnosticsAndroid.runAllDiagnostics()
                        Log.i(TAG, "Network diagnostics completed")
                    } catch (e: Exception) {
                        Log.e(TAG, "Network diagnostics failed: ${errorForLog(e)}")
                    }
                }

                // Start Python server
                launch {
                    statusMessage = "Loading CIRIS..."

                    // Show CIRISApp immediately - StartupScreen will handle animation
                    // The logcat reader is already running and tracking service count
                    Log.i(TAG, "Showing CIRISApp immediately for startup animation")
                    pythonReady = true

                    // Start Python via foreground service (survives activity backgrounding for OAuth)
                    if (!PythonRuntimeService.isRunning) {
                        Log.i(TAG, "Starting PythonRuntimeService...")
                        val serviceIntent = Intent(this@MainActivity, PythonRuntimeService::class.java)
                        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                            startForegroundService(serviceIntent)
                        } else {
                            startService(serviceIntent)
                        }
                    } else {
                        Log.i(TAG, "PythonRuntimeService already running")
                    }
                }
            }

            if (pythonReady) {
                // Show the full KMP app with native StartupScreen (22 lights)
                CIRISApp(
                    accessToken = "pending", // Will be set after auth
                    // The Python brain. The ciris-server node read API is
                    // separate (:4243) and takes the CIRISApp default —
                    // 8080 never fronts 4243 (FSD FIRST_RUN_WIZARD_2.9.14 §2).
                    apiBaseUrl = "http://localhost:8080",
                    googleSignInCallback = googleSignInCallback,
                    purchaseLauncher = purchaseLauncher,
                    deviceAttestationCallback = deviceAttestationCallback,
                    onTokenUpdated = { token ->
                        // Update the billing API client with the new token
                        Log.i(TAG, "Token updated, setting on billing apiClient")
                        // The app tells it of this device's sessions alone, and this client asks this device: said here,
                        // because a client sends no session it doesn't know the device of (CSD-084).
                        apiClient?.let { it.setAccessToken(token, from = it.baseUrl) }
                    }
                )
            } else {
                // Minimal splash while Python starts
                PythonInitSplash(statusMessage)
            }
        }
    }

    /**
     * Initialize Google Sign-In client
     */
    private fun initGoogleSignIn() {
        val gso = GoogleSignInOptions.Builder(GoogleSignInOptions.DEFAULT_SIGN_IN)
            .requestIdToken(CIRISConfig.GOOGLE_WEB_CLIENT_ID)
            .requestEmail()
            .requestProfile()
            .build()

        googleSignInClient = GoogleSignIn.getClient(this, gso)
        Log.i(TAG, "Google Sign-In initialized with client ID: ${CIRISConfig.GOOGLE_WEB_CLIENT_ID.take(20)}...")
    }

    /**
     * Initialize Google Play Billing
     */
    private fun initBilling() {
        Log.i(TAG, "Initializing Google Play Billing...")

        // Create API client for purchase verification
        apiClient = CIRISApiClient("http://localhost:8080")

        billingManager = BillingManager(
            context = this,
            onVerifyPurchase = { purchaseToken, productId, packageName ->
                // The redeem, through the AI assistant. What it came to is the page's to say (CSD-056).
                redeemed {
                    checkNotNull(apiClient) { "API client not initialized" }
                        .verifyGooglePlayPurchase(purchaseToken, productId, packageName)
                }
            }
        )

        // Set up purchase result callback
        billingManager.onPurchaseResult = { result ->
            Log.i(TAG, "Purchase result received: ${result::class.simpleName}")
            purchaseResultCallback?.onResult(result)
        }

        billingManager.initialize()
        Log.i(TAG, "Google Play Billing initialized")

        // Initialize Play Integrity (uses Python API, not Kotlin JNI)
        playIntegrityManager = PlayIntegrityManager(this, apiClient!!)
        Log.i(TAG, "Google Play Integrity initialized (via Python API)")
    }

    /**
     * DeviceAttestationCallback implementation for CIRISApp
     */
    private val deviceAttestationCallback = object : DeviceAttestationCallback {
        override fun onDeviceAttestationRequested(onResult: (DeviceAttestationResult) -> Unit) {
            Log.i(TAG, "Device attestation requested")
            integrityScope.launch {
                val result = playIntegrityManager.attestDevice()
                withContext(Dispatchers.Main) {
                    val attestationResult = when {
                        result.verified -> DeviceAttestationResult.Success(
                            verified = true,
                            verdict = result.verdict ?: "VERIFIED",
                            meetsStrongIntegrity = result.meetsStrongIntegrity,
                            meetsDeviceIntegrity = result.meetsDeviceIntegrity,
                            meetsBasicIntegrity = result.meetsBasicIntegrity
                        )
                        result.error != null -> DeviceAttestationResult.Error(result.error)
                        else -> DeviceAttestationResult.Error("Unknown error")
                    }
                    Log.i(TAG, "Device attestation result: verified=${result.verified}, verdict=${result.verdict}")
                    onResult(attestationResult)
                }
            }
        }
    }

    /**
     * PurchaseLauncher implementation for CIRISApp
     */
    private val purchaseLauncher = object : PurchaseLauncher {
        override fun launchPurchase(productId: String) {
            Log.i(TAG, "Launching purchase for product: $productId")
            billingManager.launchPurchaseFlowById(this@MainActivity, productId)
        }

        /** Play's last query failed: a word for the log, never for the page. */
        private var storeError: String? = null

        override fun loadProducts(onResult: (List<ProductInfo>) -> Unit) {
            billingManager.queryProducts { rows ->
                storeError = if (rows == null) "Google Play did not answer" else null
                onResult(
                    // A product without a one-time offer has no price to name, so it can't be offered.
                    rows.orEmpty().mapNotNull { row ->
                        row.oneTimePurchaseOfferDetails?.let { offer ->
                            ProductInfo(
                                id = row.productId,
                                displayName = row.name,
                                description = row.description,
                                displayPrice = offer.formattedPrice,
                                price = offer.priceAmountMicros / 1_000_000.0,
                            )
                        }
                    }.sortedBy { it.price }
                )
            }
        }

        override fun getErrorMessage(): String? = storeError

        override fun setOnPurchaseResult(callback: PurchaseResultCallback) {
            Log.i(TAG, "Setting purchase result callback")
            purchaseResultCallback = callback
        }
    }

    /**
     * GoogleSignInCallback implementation for CIRISApp
     */
    private val googleSignInCallback = object : GoogleSignInCallback {
        override fun onGoogleSignInRequested(
            forceAccountChooser: Boolean,
            onResult: (NativeSignInResult) -> Unit,
        ) {
            Log.i(TAG, "Google Sign-In requested from CIRISApp (interactive, forceAccountChooser=$forceAccountChooser)")
            pendingGoogleSignInCallback = onResult
            if (forceAccountChooser) {
                // 2.9.2 personal-install observer-blocked recovery:
                // sign out of the cached account so Google's chooser
                // re-prompts for which account to use, instead of
                // auto-resuming the same wrong account the user just
                // tried. silentSignIn / signInIntent both honour the
                // post-signOut state.
                googleSignInClient.signOut().addOnCompleteListener {
                    Log.i(TAG, "Google Sign-In cache cleared — launching picker")
                    val signInIntent = googleSignInClient.signInIntent
                    startActivityForResult(signInIntent, RC_SIGN_IN)
                }
            } else {
                val signInIntent = googleSignInClient.signInIntent
                startActivityForResult(signInIntent, RC_SIGN_IN)
            }
        }

        override fun onSilentSignInRequested(onResult: (NativeSignInResult) -> Unit) {
            Log.i(TAG, "Silent Sign-In requested from CIRISApp")

            // Check if we have a cached account first
            val cachedAccount = GoogleSignIn.getLastSignedInAccount(this@MainActivity)
            if (cachedAccount != null) {
                Log.i(TAG, "Found a cached account")
            }

            // Attempt silent sign-in to get fresh token
            googleSignInClient.silentSignIn()
                .addOnSuccessListener { account ->
                    Log.i(TAG, "Silent Sign-In successful")
                    val token = account.idToken
                    if (token != null) {
                        onResult(NativeSignInResult.Success(
                            idToken = token,
                            userId = account.id ?: "",
                            email = account.email,
                            displayName = account.displayName,
                            provider = "google"
                        ))
                    } else {
                        Log.w(TAG, "Silent Sign-In returned null token")
                        onResult(NativeSignInResult.Error("4: SIGN_IN_REQUIRED - No token returned"))
                    }
                }
                .addOnFailureListener { e ->
                    val errorCode = if (e is ApiException) e.statusCode else -1
                    Log.w(TAG, "Silent Sign-In failed: code=$errorCode: ${errorForLog(e)}")

                    // Error code 4 = SIGN_IN_REQUIRED - user needs to interactively sign in
                    if (errorCode == 4) {
                        onResult(NativeSignInResult.Error("4: SIGN_IN_REQUIRED"))
                    } else {
                        onResult(NativeSignInResult.Error("$errorCode: ${e.message}"))
                    }
                }
        }
    }

    @Deprecated("Deprecated in Java")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)

        if (requestCode == RC_SIGN_IN) {
            val callback = pendingGoogleSignInCallback
            pendingGoogleSignInCallback = null

            try {
                val task = GoogleSignIn.getSignedInAccountFromIntent(data)
                val account = task.getResult(ApiException::class.java)

                Log.i(TAG, "Google Sign-In successful")

                val result = NativeSignInResult.Success(
                    idToken = account.idToken ?: "",
                    userId = account.id ?: "",
                    email = account.email,
                    displayName = account.displayName,
                    provider = "google"
                )

                callback?.invoke(result)

            } catch (e: ApiException) {
                Log.e(TAG, "Google Sign-In failed: ${e.statusCode} - ${errorForLog(e)}")

                val result = when (e.statusCode) {
                    12501 -> NativeSignInResult.Cancelled // SIGN_IN_CANCELLED
                    else -> NativeSignInResult.Error("Sign-in failed: ${e.statusCode}")
                }

                callback?.invoke(result)
            }
        }
    }

    private suspend fun checkServerOnce(): Boolean = withContext(Dispatchers.IO) {
        try {
            val url = URL("http://localhost:8080/v1/system/health")
            val connection = url.openConnection() as HttpURLConnection
            connection.connectTimeout = 2000
            connection.readTimeout = 2000

            val ready = connection.responseCode == 200
            connection.disconnect()
            return@withContext ready
        } catch (e: Exception) {
            return@withContext false
        }
    }

    private suspend fun startLogcatReader() = withContext(Dispatchers.IO) {
        try {
            // Kill any existing logcat reader and get a new generation ID
            // This ensures stale readers from activity recreation don't corrupt state
            val generation = PythonRuntime.prepareNewLogcatReader()
            PythonRuntime.resetPrepCount()
            Log.i(TAG, "Starting logcat reader (generation $generation)")

            // Use -T 100 to catch recent messages (last 100 lines) plus new ones
            // This handles the race condition where Python starts outputting prep steps
            // before the logcat reader is fully initialized
            // And only what this process wrote: the log keeps the lines of the launch before, and a new one drew them as
            // its own lights, before its runtime had printed anything.
            val own = "--pid=${android.os.Process.myPid()}"
            val process = Runtime.getRuntime().exec(arrayOf("logcat", own, "-v", "raw", "-T", "100", "python.stdout:I", "python.stderr:W", "CIRISVerify:I", "*:S"))

            // Register process and check if still valid
            if (!PythonRuntime.registerLogcatProcess(process, generation)) {
                Log.w(TAG, "Logcat reader cancelled before starting (generation changed)")
                return@withContext
            }

            val reader = process.inputStream.bufferedReader()

            // Pattern for service startup: [SERVICE 1/22] ... STARTED
            val servicePattern = Regex("""\[SERVICE (\d+)/(\d+)\].*STARTED""")
            // Pattern for PREP steps: [1/8], [2/8], etc. (pydantic setup + code integrity)
            val prepPattern = Regex("""\[(\d+)/(\d+)\]""")
            // Pattern for VERIFY messages from CIRISVerify
            val verifyPattern = Regex("""VERIFY""")

            while (true) {
                // Check if this reader is still valid (newer one may have started)
                if (!PythonRuntime.isLogcatGenerationValid(generation)) {
                    Log.i(TAG, "Logcat reader stopping (generation $generation is stale)")
                    process.destroy()
                    break
                }

                val line = reader.readLine() ?: break
                if (line.isNotBlank() && !isOwnershipBannerLine(line)) {
                    // Forward raw line through callback for ViewModel processing
                    // This enables slot-based UI tracking in StartupViewModel
                    PythonRuntime.forwardLogLine(line)

                    // Check for service startup
                    servicePattern.find(line)?.let { match ->
                        val serviceNum = match.groupValues[1].toIntOrNull() ?: 0
                        val total = match.groupValues[2].toIntOrNull() ?: 22
                        PythonRuntime.updateServiceCount(serviceNum, total)
                        Log.d(TAG, "Service $serviceNum started (${PythonRuntime.servicesOnline}/$total)")
                        return@let
                    }

                    // Check for PREP steps (pydantic setup + code integrity)
                    // Only match if it's NOT a SERVICE line (to avoid double-counting)
                    if (!line.contains("SERVICE")) {
                        prepPattern.find(line)?.let { match ->
                            val stepNum = match.groupValues[1].toIntOrNull() ?: 0
                            val total = match.groupValues[2].toIntOrNull() ?: 8
                            PythonRuntime.updatePrepCount(stepNum, total)
                            Log.d(TAG, "Prep step $stepNum/$total")
                            return@let
                        }
                    }

                    // Forward VERIFY messages for attestation tracking
                    if (verifyPattern.containsMatchIn(line)) {
                        PythonRuntime.onVerifyMessage(line)
                        Log.d(TAG, "Verify: ${line.length} characters")
                    }
                }
            }
        } catch (e: Exception) {
            Log.e(TAG, "Logcat reader error: ${errorForLog(e)}")
        }
    }

    /**
     * Record whether the node minted a one-time CLAIM PIN. Reads PRESENCE only.
     *
     * DIRECT USER RULING: the claim PIN is a file on disk, never the log. The
     * node writes it to `<CIRIS_HOME>/claim_pin` (0600) a few seconds after its
     * health endpoint answers, and the shared client reads that file at claim
     * time ([PythonRuntime.readLocalClaimPin]), resolving CIRIS_HOME through
     * [EnvFileUpdater.getCirisHome]: the variable CirisVerify.setup() exports
     * for the embedded runtime (`filesDir/ciris`). This watcher resolves it the
     * same way so the two can never disagree about which file is meant.
     *
     * This shell never reads the PIN's value and never parses one out of a log.
     * It used to tail latest.log, ciris-server.log and ciris_agent_* for the
     * boot banner; that stopped working with CIRISAgent#1277 (agent echo
     * removed) and CIRISServer#770 (banner value removed).
     *
     * An absent file at the deadline is a legitimate state, not something to
     * wait out: a node that already has a ROOT (an upgraded install, or one
     * already claimed) mints no PIN. Ownership then goes through owner login,
     * and the client's claim step returns after its own bounded wait.
     */
    private suspend fun watchClaimPinFile() = withContext(Dispatchers.IO) {
        try {
            val deadline = System.currentTimeMillis() + CLAIM_PIN_WATCH_MS
            while (System.currentTimeMillis() < deadline) {
                val home = EnvFileUpdater.getCirisHome()
                if (home != null && File(home, CLAIM_PIN_FILE).isFile) {
                    Log.i(TAG, "claim_pin file present under CIRIS_HOME: node is unclaimed and minted a one-time PIN")
                    return@withContext
                }
                delay(1000)
            }
            Log.i(
                TAG,
                "No claim_pin file under CIRIS_HOME after ${CLAIM_PIN_WATCH_MS / 1000}s: no PIN was minted " +
                    "(the node already has a ROOT, e.g. upgraded or already claimed); ownership goes " +
                    "through owner login, not a first-run PIN claim"
            )
        } catch (e: Exception) {
            Log.e(TAG, "claim_pin watch error: ${e.message}")
        }
    }

    /**
     * True for a line of the node's ownership banner: exactly the lines the
     * shared client's banner parser (PythonRuntime.forwardLogLine ->
     * parseOwnershipBanner) would scan for a CLAIM PIN. They are not forwarded,
     * so Android never takes a PIN from a log, even from an older node that
     * still prints one. The startup UI consumes SERVICE / prep / VERIFY lines,
     * none of which carry these markers.
     */
    private fun isOwnershipBannerLine(line: String): Boolean =
        OWNERSHIP_BANNER_MARKERS.any { line.contains(it, ignoreCase = true) }

    private companion object {
        /** The node's one-time claim PIN, relative to CIRIS_HOME. */
        const val CLAIM_PIN_FILE = "claim_pin"

        /** How long the presence watcher waits for the node to mint the PIN. */
        const val CLAIM_PIN_WATCH_MS = 120_000L

        /** The marker words parseOwnershipBanner treats as ownership context. */
        val OWNERSHIP_BANNER_MARKERS = listOf("CLAIM PIN", "OWNERSHIP", "UNCLAIMED")
    }

    override fun onResume() {
        super.onResume()
        // Process any pending purchases when activity resumes
        if (::billingManager.isInitialized) {
            billingManager.processPendingPurchases()
        }
    }

    override fun onDestroy() {
        super.onDestroy()
        // Clean up billing connection
        if (::billingManager.isInitialized) {
            billingManager.endConnection()
        }
        // Stop test automation server
        AndroidTestAutomationServer.stop()
    }
}

@Composable
private fun PythonInitSplash(status: String) {
    Surface(
        modifier = Modifier.fillMaxSize(),
        color = Color(0xFF1a1a2e)
    ) {
        Column(
            modifier = Modifier.fillMaxSize(),
            horizontalAlignment = Alignment.CenterHorizontally,
            verticalArrangement = Arrangement.Center
        ) {
            Text(
                text = "CIRIS",
                fontSize = 48.sp,
                color = Color(0xFF00d4ff)
            )

            Spacer(Modifier.height(24.dp))

            CircularProgressIndicator(color = Color(0xFF00d4ff))

            Spacer(Modifier.height(16.dp))

            Text(
                text = status,
                fontSize = 14.sp,
                color = Color(0xFFaaaaaa)
            )
        }
    }
}
