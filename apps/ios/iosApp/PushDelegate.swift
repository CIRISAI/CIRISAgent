import UIKit
import shared

/// Passes on what Apple says about this iPhone's push address (CSD-155, step 2).
///
/// Apple answers an app only through its delegate. Everything else is in the shared code (`IosPush`): when Apple
/// is asked (only after the person turned "Also when CIRIS is closed" on), what the address looks like, and that it
/// is written to no log. Without `shellForwards` the app has no push service, and says so.
///
/// The alert itself is Apple's to show: the server names its two sentences (`push_wake_title`, `push_wake_body`),
/// and they lie in `<language>.lproj/Localizable.strings`, made by `client/tools/gen_ios_push.py`.
final class PushDelegate: NSObject, UIApplicationDelegate {
    func application(
        _ application: UIApplication,
        didFinishLaunchingWithOptions launchOptions: [UIApplication.LaunchOptionsKey: Any]? = nil
    ) -> Bool {
        IosPush.shared.shellForwards()
        return true
    }

    func application(_ application: UIApplication, didRegisterForRemoteNotificationsWithDeviceToken deviceToken: Data) {
        IosPush.shared.deviceToken(token: deviceToken)
    }

    func application(_ application: UIApplication, didFailToRegisterForRemoteNotificationsWithError error: Error) {
        let e = error as NSError
        IosPush.shared.failed(why: "\(e.domain) \(e.code)")
    }
}
