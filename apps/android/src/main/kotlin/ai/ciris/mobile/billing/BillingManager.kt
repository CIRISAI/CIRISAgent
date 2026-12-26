package ai.ciris.mobile.billing

import android.app.Activity
import android.content.Context
import android.util.Log
import ai.ciris.mobile.shared.PurchaseResultType
import com.android.billingclient.api.*
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

/**
 * Manages Google Play Billing interactions for CIRIS credit purchases.
 *
 * Product ids must match Play Console and CIRISBilling. What a package holds and costs is Play's to say
 * ([queryProducts]); no price is written here.
 *
 * Flow:
 * 1. User selects product in BillingScreen
 * 2. BillingManager launches Google Play purchase flow
 * 3. On success, purchase token is sent to backend for verification
 * 4. Server verifies with Google, grants credits, acknowledges purchase
 */
class BillingManager(
    private val context: Context,
    /** Redeem a payment Play has taken, and say what that came to: [PurchaseResultType]'s redeem half. */
    private val onVerifyPurchase: suspend (purchaseToken: String, productId: String, packageName: String) -> PurchaseResultType
) : PurchasesUpdatedListener {

    companion object {
        private const val TAG = "CIRISBilling"

        // Product IDs - must match CIRISBilling server catalog
        val PRODUCT_IDS = listOf(
            "credits_100",
            "credits_250",
            "credits_600"
        )
    }

    // Billing client for Google Play
    private var billingClient: BillingClient? = null

    // Available products loaded from Google Play
    private val _products = MutableStateFlow<List<ProductDetails>>(emptyList())
    val products: StateFlow<List<ProductDetails>> = _products.asStateFlow()

    // Connection state
    private val _isConnected = MutableStateFlow(false)
    val isConnected: StateFlow<Boolean> = _isConnected.asStateFlow()

    // Purchase result callback
    var onPurchaseResult: ((PurchaseResultType) -> Unit)? = null

    /** Play turned the last launch away, so no sheet opened and nothing was paid. It tells the listener the same once more. */
    private var launchFailed = false

    /** The purchases whose redeem is out: Play names one twice when its sheet closes (its answer, and the app's resume). */
    private val redeeming = java.util.Collections.synchronizedSet(mutableSetOf<String>())

    /**
     * Initialize billing client and connect to Google Play.
     */
    fun initialize() {
        Log.d(TAG, "Initializing billing client...")

        billingClient = BillingClient.newBuilder(context)
            .setListener(this)
            .enablePendingPurchases(
                PendingPurchasesParams.newBuilder()
                    .enableOneTimeProducts()
                    .build()
            )
            .build()

        startConnection()
    }

    private fun startConnection() {
        billingClient?.startConnection(object : BillingClientStateListener {
            override fun onBillingSetupFinished(result: BillingResult) {
                if (result.responseCode == BillingClient.BillingResponseCode.OK) {
                    Log.i(TAG, "Billing client connected")
                    _isConnected.value = true
                    queryProducts()
                } else {
                    Log.e(TAG, "Billing setup failed: ${result.debugMessage}")
                    _isConnected.value = false
                }
            }

            override fun onBillingServiceDisconnected() {
                Log.w(TAG, "Billing service disconnected")
                _isConnected.value = false
                // Retry connection
                startConnection()
            }
        })
    }

    /**
     * Query available products from Google Play. [onResult] gets Play's list, or null when Play did not answer.
     */
    fun queryProducts(onResult: (List<ProductDetails>?) -> Unit = {}) {
        val productList = PRODUCT_IDS.map { productId ->
            QueryProductDetailsParams.Product.newBuilder()
                .setProductId(productId)
                .setProductType(BillingClient.ProductType.INAPP)
                .build()
        }

        val params = QueryProductDetailsParams.newBuilder()
            .setProductList(productList)
            .build()

        // Billing 8.0 changed this callback's second argument from List<ProductDetails>
        // to QueryProductDetailsResult, which carries the list plus per-product
        // unfetched-id diagnostics.
        val client = billingClient
        if (client == null) {
            onResult(null)
            return
        }
        client.queryProductDetailsAsync(params) { billingResult, queryResult ->
            if (billingResult.responseCode == BillingClient.BillingResponseCode.OK) {
                val productDetailsList = queryResult.productDetailsList
                Log.i(TAG, "Loaded ${productDetailsList.size} products")
                productDetailsList.forEach { product ->
                    Log.d(TAG, "Product: ${product.productId} - ${product.oneTimePurchaseOfferDetails?.formattedPrice}")
                }
                _products.value = productDetailsList
                onResult(productDetailsList)
            } else {
                Log.e(TAG, "Failed to load products: ${billingResult.debugMessage}")
                onResult(null)
            }
        }
    }

    /**
     * Launch the Google Play purchase flow for a product by ID.
     */
    fun launchPurchaseFlowById(activity: Activity, productId: String) {
        val productDetails = _products.value.find { it.productId == productId }
        if (productDetails != null) {
            launchPurchaseFlow(activity, productDetails)
        } else {
            Log.e(TAG, "Product not found: $productId")
            onPurchaseResult?.invoke(PurchaseResultType.NotTaken)
        }
    }

    /**
     * Launch the Google Play purchase flow for a product.
     */
    fun launchPurchaseFlow(activity: Activity, productDetails: ProductDetails) {
        Log.i(TAG, "Launching purchase flow for: ${productDetails.productId}")

        val productDetailsParams = BillingFlowParams.ProductDetailsParams.newBuilder()
            .setProductDetails(productDetails)
            .build()

        val billingFlowParams = BillingFlowParams.newBuilder()
            .setProductDetailsParamsList(listOf(productDetailsParams))
            .build()

        launchFailed = false
        val result = billingClient?.launchBillingFlow(activity, billingFlowParams)
        Log.d(TAG, "Launch billing flow result: ${result?.responseCode}")

        if (result?.responseCode != BillingClient.BillingResponseCode.OK) {
            Log.e(TAG, "Failed to launch billing flow: ${result?.debugMessage}")
            launchFailed = true
            onPurchaseResult?.invoke(PurchaseResultType.NotTaken)
        }
    }

    /**
     * Called by Google Play when purchase is updated.
     */
    override fun onPurchasesUpdated(billingResult: BillingResult, purchases: List<Purchase>?) {
        Log.i(TAG, "onPurchasesUpdated: responseCode=${billingResult.responseCode}, purchases=${purchases?.size}")

        when (billingResult.responseCode) {
            BillingClient.BillingResponseCode.OK -> {
                // An OK that names no purchase: the page must not wait for one for ever.
                if (purchases.isNullOrEmpty()) onPurchaseResult?.invoke(PurchaseResultType.StoreSilent)
                purchases?.forEach { purchase ->
                    handlePurchase(purchase)
                }
            }
            BillingClient.BillingResponseCode.USER_CANCELED -> {
                Log.i(TAG, "User cancelled purchase")
                onPurchaseResult?.invoke(PurchaseResultType.Cancelled)
            }
            // Play did not get as far as an answer. Where its sheet was open, nothing here knows whether it took a payment.
            BillingClient.BillingResponseCode.SERVICE_DISCONNECTED,
            BillingClient.BillingResponseCode.SERVICE_UNAVAILABLE,
            BillingClient.BillingResponseCode.NETWORK_ERROR,
            BillingClient.BillingResponseCode.ERROR -> {
                Log.e(TAG, "Play gave no answer: ${billingResult.debugMessage}")
                onPurchaseResult?.invoke(if (launchFailed) PurchaseResultType.NotTaken else PurchaseResultType.StoreSilent)
            }
            // Play's own no: the item can't be sold, or billing isn't available here.
            else -> {
                Log.e(TAG, "Play declined the purchase: ${billingResult.debugMessage}")
                onPurchaseResult?.invoke(PurchaseResultType.NotTaken)
            }
        }
    }

    /**
     * Handle a completed purchase - verify with server and grant credits.
     */
    private fun handlePurchase(purchase: Purchase) {
        if (purchase.purchaseState != Purchase.PurchaseState.PURCHASED) {
            Log.w(TAG, "Purchase not in PURCHASED state: ${purchase.purchaseState}")
            onPurchaseResult?.invoke(
                if (purchase.purchaseState == Purchase.PurchaseState.PENDING) PurchaseResultType.Pending
                else PurchaseResultType.StoreSilent
            )
            return
        }
        if (!redeeming.add(purchase.purchaseToken)) {
            Log.i(TAG, "This purchase is being redeemed already")
            return
        }

        Log.i(TAG, "Processing purchase: ${purchase.products.firstOrNull()}")

        CoroutineScope(Dispatchers.IO).launch {
            try {
                // Send purchase token to backend for verification
                val result = onVerifyPurchase(
                    purchase.purchaseToken,
                    purchase.products.firstOrNull() ?: "",
                    context.packageName
                )
                Log.i(TAG, "Purchase redeemed: ${result::class.simpleName}")
                withContext(Dispatchers.Main) { onPurchaseResult?.invoke(result) }
            } finally {
                redeeming.remove(purchase.purchaseToken)
            }
        }
    }

    /**
     * Check for any pending purchases that need processing.
     * Call this on app startup to handle purchases made while app was closed.
     */
    fun processPendingPurchases() {
        billingClient?.queryPurchasesAsync(
            QueryPurchasesParams.newBuilder()
                .setProductType(BillingClient.ProductType.INAPP)
                .build()
        ) { billingResult, purchasesList ->
            if (billingResult.responseCode == BillingClient.BillingResponseCode.OK) {
                purchasesList.forEach { purchase ->
                    if (purchase.purchaseState == Purchase.PurchaseState.PURCHASED &&
                        !purchase.isAcknowledged) {
                        Log.i(TAG, "Found unacknowledged purchase, processing...")
                        handlePurchase(purchase)
                    }
                }
            }
        }
    }

    /**
     * End connection to billing service.
     */
    fun endConnection() {
        billingClient?.endConnection()
        billingClient = null
        _isConnected.value = false
    }
}
