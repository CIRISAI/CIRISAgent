import CryptoKit
import StoreKit
import Foundation

/// Manager for StoreKit 2 in-app purchases
@MainActor
class StoreKitManager: NSObject, ObservableObject {
    static let shared = StoreKitManager()

    // Product IDs matching CIRISBilling configuration
    static let productIDs: Set<String> = [
        "ai.ciris.mobile.credits_100_v1",
        "ai.ciris.mobile.credits_250_v1",
        "ai.ciris.mobile.credits_600_v1"
    ]

    // Published state
    @Published private(set) var products: [Product] = []
    @Published private(set) var purchasedProductIDs: Set<String> = []
    @Published private(set) var isLoading = false
    @Published private(set) var errorMessage: String?

    // Transaction listener task
    private var transactionListenerTask: Task<Void, Error>?

    // What a purchase came to that was redeemed later than it was made (redeemUnfinished)
    var onRedeemedLater: ((PurchaseResult) -> Void)?

    // The transactions whose redeem is out: none is redeemed twice at the same time
    private var redeeming: Set<UInt64> = []

    // The Apple ID token the app last redeemed with; nil until somebody is signed in
    private var heldAppleIDToken: String?

    // Billing endpoint configuration
    private let billingBaseURL: String

    private override init() {
        // Use environment variable or default to production billing
        self.billingBaseURL = ProcessInfo.processInfo.environment["CIRIS_BILLING_URL"]
            ?? "https://billing.ciris.ai"
        super.init()
    }

    /// Start listening for transactions and load products
    func start() {
        NSLog("[StoreKitManager] Starting...")
        transactionListenerTask = listenForTransactions()

        Task {
            await loadProducts()
        }
    }

    /// Stop listening for transactions
    func stop() {
        NSLog("[StoreKitManager] Stopping...")
        transactionListenerTask?.cancel()
        transactionListenerTask = nil
    }

    /// Load available products from App Store
    func loadProducts() async {
        NSLog("[StoreKitManager] Loading products: \(Self.productIDs)")
        isLoading = true
        errorMessage = nil

        do {
            let storeProducts = try await Product.products(for: Self.productIDs)

            // Sort by price
            products = storeProducts.sorted { $0.price < $1.price }

            NSLog("[StoreKitManager] Loaded \(products.count) products:")
            for product in products {
                NSLog("[StoreKitManager]   - \(product.id) @ \(product.displayPrice)")
            }

            isLoading = false
        } catch {
            NSLog("[StoreKitManager] Failed to load products: \(error)")
            errorMessage = "Failed to load products: \(error.localizedDescription)"
            isLoading = false
        }
    }

    /// Purchase a product
    func purchase(_ product: Product, appleIDToken: String) async -> PurchaseResult {
        NSLog("[StoreKitManager] Purchasing: \(product.id)")

        do {
            // Which account buys stays with the transaction, so that a later redeem credits that one and no other.
            let account = Self.account(of: appleIDToken)
            let result = try await product.purchase(options: account.map { [.appAccountToken($0)] } ?? [])

            switch result {
            case .success(let verification):
                NSLog("[StoreKitManager] Purchase succeeded, redeeming...")
                let transaction = try checkVerified(verification)
                return await redeem(transaction, appleIDToken: appleIDToken)

            case .userCancelled:
                NSLog("[StoreKitManager] Purchase cancelled by user")
                return .cancelled

            case .pending:
                NSLog("[StoreKitManager] Purchase pending (e.g., parental approval)")
                return .pending

            @unknown default:
                NSLog("[StoreKitManager] Unknown purchase result")
                return .storeSilent
            }
        } catch is Product.PurchaseError {
            // The App Store's own no: nothing was charged.
            NSLog("[StoreKitManager] The App Store declined the purchase")
            return .notTaken
        } catch {
            // It broke off without an answer: whether it took a payment isn't known here.
            NSLog("[StoreKitManager] Purchase error: \(error)")
            return .storeSilent
        }
    }

    /// Redeem again every purchase the App Store has taken whose credits were never added: the redeem failed, the app was
    /// closed before it, or a parent approved later. StoreKit keeps such a transaction until it is finished, and it is
    /// finished only once its credits are added. A purchase of another account waits until that one signs in; one from
    /// before purchases named their account goes to whoever is signed in. Android: BillingManager.processPendingPurchases.
    func redeemUnfinished(appleIDToken: String) async {
        heldAppleIDToken = appleIDToken
        let account = Self.account(of: appleIDToken)
        for await result in Transaction.unfinished {
            guard case .verified(let transaction) = result,
                  Self.productIDs.contains(transaction.productID),
                  transaction.revocationDate == nil,
                  transaction.appAccountToken == nil || transaction.appAccountToken == account,
                  !redeeming.contains(transaction.id) else { continue }

            NSLog("[StoreKitManager] Found an unfinished purchase, redeeming: \(transaction.id)")
            let outcome = await redeem(transaction, appleIDToken: appleIDToken)
            onRedeemedLater?(outcome)

            // The token no longer counts: the rest waits for the next sign-in.
            if case .notRedeemed(let status) = outcome, status == 401 { return }
        }
    }

    /// Redeem one purchase with our billing backend. It is finished only once its credits are added.
    private func redeem(_ transaction: Transaction, appleIDToken: String) async -> PurchaseResult {
        redeeming.insert(transaction.id)
        defer { redeeming.remove(transaction.id) }

        let verifyResult = await verifyWithBackend(
            transactionID: String(transaction.id),
            appleIDToken: appleIDToken
        )
        guard verifyResult.success else {
            NSLog("[StoreKitManager] Redeem failed: \(verifyResult.error ?? "unknown")")
            return .notRedeemed(status: verifyResult.httpStatusCode)
        }
        await transaction.finish()
        NSLog("[StoreKitManager] Transaction finished: \(transaction.id)")
        return .success(creditsAdded: verifyResult.creditsAdded, newBalance: verifyResult.newBalance)
    }

    /// The signed-in account as the UUID that StoreKit keeps with a purchase, made from the token's `sub`, which is the
    /// same at every sign-in. nil when the token can't be read.
    private static func account(of appleIDToken: String) -> UUID? {
        let parts = appleIDToken.split(separator: ".")
        guard parts.count == 3 else { return nil }
        var payload = parts[1].replacingOccurrences(of: "-", with: "+").replacingOccurrences(of: "_", with: "/")
        payload += String(repeating: "=", count: (4 - payload.count % 4) % 4)
        guard let data = Data(base64Encoded: payload),
              let claims = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let subject = claims["sub"] as? String else { return nil }
        return NSUUID(uuidBytes: Array(SHA256.hash(data: Data(subject.utf8)))) as UUID
    }

    /// A transaction arrived from outside the app: redeem it if somebody is signed in, else it waits for the next sign-in.
    private func redeemIfSignedIn() async {
        guard let appleIDToken = heldAppleIDToken else { return }
        await redeemUnfinished(appleIDToken: appleIDToken)
    }

    /// Listen for transaction updates (e.g., pending transactions completing)
    private func listenForTransactions() -> Task<Void, Error> {
        return Task.detached { [weak self] in
            NSLog("[StoreKitManager] Starting transaction listener...")

            for await result in Transaction.updates {
                do {
                    // BIND SELF ONCE, STRONGLY, PER ITERATION.
                    //
                    // `[weak self]` on a detached Task makes `self` a mutable
                    // optional owned by this closure. The `MainActor.run` body
                    // below then read that same VAR from another concurrency
                    // domain — "reference to captured var 'self' in
                    // concurrently-executing code", which is a warning under
                    // Swift 5 and an ERROR under Swift 6, and a real race
                    // either way: the binding can change between the two reads,
                    // so the transaction could be recorded against a different
                    // object than the one that verified it, or against none.
                    //
                    // `guard let self` produces an immutable binding for the
                    // iteration, so there is no var to capture. Behaviour is
                    // unchanged when self is gone: previously `self?.` returned
                    // nil and the `if let` skipped the body; now the iteration
                    // is skipped, which does the same nothing.
                    guard let self else { continue }

                    let transaction = try await self.checkVerified(result)

                    NSLog("[StoreKitManager] Transaction update: \(transaction.id) - \(transaction.productID)")

                    await self.redeemIfSignedIn()
                    await MainActor.run {
                        // Set.insert returns (inserted:memberAfterInsert:), which
                        // made this closure non-Void and MainActor.run's result
                        // "unused". Discarding it explicitly is the intent.
                        _ = self.purchasedProductIDs.insert(transaction.productID)
                    }
                } catch {
                    NSLog("[StoreKitManager] Transaction verification failed: \(error)")
                }
            }
        }
    }

    /// Verify transaction with StoreKit
    private func checkVerified<T>(_ result: VerificationResult<T>) throws -> T {
        switch result {
        case .unverified(_, let error):
            NSLog("[StoreKitManager] Unverified transaction: \(error)")
            throw StoreError.verificationFailed(error)
        case .verified(let safe):
            return safe
        }
    }

    /// Verify purchase with CIRISBilling backend
    private func verifyWithBackend(transactionID: String, appleIDToken: String) async -> VerifyResult {
        let url = URL(string: "\(billingBaseURL)/v1/user/apple-storekit/verify")!

        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.setValue("Bearer \(appleIDToken)", forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")

        let body: [String: Any] = ["transaction_id": transactionID]

        do {
            request.httpBody = try JSONSerialization.data(withJSONObject: body)

            NSLog("[StoreKitManager] Verifying transaction \(transactionID) with backend...")

            let (data, response) = try await URLSession.shared.data(for: request)

            guard let httpResponse = response as? HTTPURLResponse else {
                return VerifyResult(success: false, error: "Invalid response")
            }

            NSLog("[StoreKitManager] Backend response: \(httpResponse.statusCode)")

            if httpResponse.statusCode == 200 {
                if let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
                    let success = json["success"] as? Bool ?? false
                    let creditsAdded = json["credits_added"] as? Int ?? 0
                    let newBalance = json["new_balance"] as? Int ?? 0
                    let alreadyProcessed = json["already_processed"] as? Bool ?? false

                    NSLog("[StoreKitManager] Verification success: credits=\(creditsAdded), balance=\(newBalance), already=\(alreadyProcessed)")

                    return VerifyResult(
                        success: success,
                        creditsAdded: creditsAdded,
                        newBalance: newBalance,
                        alreadyProcessed: alreadyProcessed,
                        httpStatusCode: 200
                    )
                }
            } else if httpResponse.statusCode == 401 {
                NSLog("[StoreKitManager] 401 from billing backend - token expired or invalid")
                return VerifyResult(
                    success: false,
                    error: "auth_expired",
                    httpStatusCode: 401
                )
            } else {
                NSLog("[StoreKitManager] Verification failed: \(httpResponse.statusCode), answer \(data.count) bytes")
                return VerifyResult(
                    success: false,
                    error: "Server error: \(httpResponse.statusCode)",
                    httpStatusCode: httpResponse.statusCode
                )
            }
        } catch {
            NSLog("[StoreKitManager] Verification error: \(error)")
            return VerifyResult(success: false, error: error.localizedDescription)
        }

        return VerifyResult(success: false, error: "Unknown error")
    }

    /// Get product info for bridge
    func getProductsInfo() -> [[String: Any]] {
        return products.map { product in
            [
                "id": product.id,
                "displayName": product.displayName,
                "description": product.description,
                "displayPrice": product.displayPrice,
                "price": NSDecimalNumber(decimal: product.price).doubleValue
            ]
        }
    }
}

// MARK: - Types

enum PurchaseResult {
    case success(creditsAdded: Int, newBalance: Int)
    case cancelled
    case pending
    /// The App Store said no: nothing was charged.
    case notTaken
    /// The App Store gave no answer.
    case storeSilent
    /// Paid, and the credits were not added. `status` is the redeem's HTTP status, 0 for no answer.
    case notRedeemed(status: Int)
}

enum StoreError: Error {
    case verificationFailed(Error)
    case purchaseFailed(String)
}

struct VerifyResult {
    let success: Bool
    var creditsAdded: Int = 0
    var newBalance: Int = 0
    var alreadyProcessed: Bool = false
    var error: String? = nil
    var httpStatusCode: Int = 0
}
