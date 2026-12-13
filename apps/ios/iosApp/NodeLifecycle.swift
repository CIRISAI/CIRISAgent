import Foundation
import UIKit

/// The phone's node sleeps 30 seconds after the app goes to the background, and
/// wakes when the app is in use again.
///
/// The 30 seconds are the CALLBACK GRACE: they exist so an OAuth or purchase
/// callback can finish, and for nothing else. When the grace ends with the app
/// still in the background the node is told to sleep
/// (`ciris_server.enter_background`, deadline 10 s, inside the background task)
/// and the background task is ended when that call returns. On the return to
/// the foreground the node is told to wake (`enter_foreground`) BEFORE the
/// server's health is read, so a sleeping node is never mistaken for a dead
/// server and restarted.
///
/// Swift has no direct call into Python here (PythonInit.runModule only), so the
/// two requests go the way the memory-pressure signal does: files, in
/// `Documents/ciris/.node_lifecycle/`, that one Python thread handles in order
/// and answers (`ciris_engine.logic.utils.node_lifecycle.watch_host_requests`,
/// started by `kmp_main`). `<seq>.background.req` / `<seq>.foreground.req` go
/// in, `<seq>.ack` comes back.
///
/// The node's rules for the two calls (ciris-server 0.6.11), and where each is kept:
///  - every sleep is followed by a wake on the next return to the foreground,
///    and a wake is only sent after a sleep: `sleepSent` here, and again in the
///    Python module, which is where it is tested;
///  - one at a time, in the order the scene events happened, never dropped,
///    never on the main thread: `queue`, a serial queue fed only from the main
///    thread, and on the Python side one thread reading in `seq` order.
///
/// iOS gives a backgrounded app about 30 seconds in all. The sleep needs up to
/// 10 of them, so when the allowance is shorter than grace + sleep the grace
/// ends early enough for the sleep to fit (`graceFitting`), never later than
/// 30 s after the app was backgrounded.
///
/// CALLS KEEP THE SESSION ALIVE (Eric, 2026-12-13), AND ON iOS THIS APP CANNOT
/// YET DO THAT. `enter_background` leaves a live call, so the node is not put to
/// sleep under one: the question is asked in one place,
/// `node_lifecycle.live_call_counts()` (ciris-server 0.6.12), and a sleep held
/// off for a call comes back `skipped: call_live`. What happens next is iOS's
/// to decide, not this class's. The app declares NO background mode
/// (`UIBackgroundModes` is absent from Info.plist), so iOS suspends it about
/// 30 s after it was backgrounded whatever a timer here does, and a call does
/// not survive a suspended app. So:
///  - while iOS's allowance still has room for one more look, the grace starts
///    again and the call is asked about once more (a call that ended in the
///    meantime is followed by a short sleep, sized to what is left);
///  - when it has not, nothing more can be done: the background task is held to
///    its end so the call lasts as long as iOS allows, the log says that iOS
///    will suspend the app and the call will not survive it, and the node is
///    NOT put to sleep (it was not asked to; it is frozen with the process).
/// Meeting the ruling on iOS needs a background mode that keeps the app running
/// during a call (`audio` for a joined call; `voip` with PushKit/CallKit for a
/// ring while the app is suspended). Adding either is the owner's decision, and
/// this class is NOT ready for it as written: the background task's expiration
/// handler cancels the grace, so the re-asking would stop when the task expires.
final class NodeLifecycle {
    static let shared = NodeLifecycle()

    /// The callback grace: how long after the app is backgrounded the node sleeps.
    static let callbackGraceSeconds: TimeInterval = 30

    /// How long the sleep may wait for the node's running passes (the node's figure for iOS).
    static let sleepDeadlineSeconds: TimeInterval = 10

    /// The shortest sleep worth asking for when iOS's allowance is nearly spent (a second look after a call).
    private static let shortestSleepSeconds: TimeInterval = 3

    /// Past the deadline, how long the answer may take to be written and read.
    private static let answerMarginSeconds: TimeInterval = 3
    /// How long the wake's answer is waited for (the mesh resumes in up to 5 s).
    private static let wakeAnswerSeconds: TimeInterval = 8

    /// The ONE queue both requests are written on, and their answers waited for, in order.
    private let queue = DispatchQueue(label: "ai.ciris.node-lifecycle")

    // Main thread only.
    private var graceTimer: Timer?
    private var keepAliveTask: UIBackgroundTaskIdentifier = .invalid
    private var backgroundedAt = Date()
    /// A sleep was handed to the node and no wake has been handed to it since.
    private var sleepSent = false
    /// The last sleep asked for in this background was held off for a live call.
    private var callLive = false
    private var seq: UInt64 = UInt64(Date().timeIntervalSince1970 * 1000)

    private init() {}

    // MARK: - QA overrides (DEBUG builds only)

    /// QA runs (CIRIS_TEST_MODE) do not put the node to sleep, as on Android. A
    /// harness that is TESTING the sleep launches with
    /// SIMCTL_CHILD_CIRIS_SLEEP_IN_BACKGROUND=true. A Release build reads
    /// neither variable and always sleeps.
    private static var sleepEnabled: Bool {
        #if DEBUG
        let env = ProcessInfo.processInfo.environment
        return env["CIRIS_TEST_MODE"]?.lowercased() != "true" || env["CIRIS_SLEEP_IN_BACKGROUND"]?.lowercased() == "true"
        #else
        return true
        #endif
    }

    /// CIRIS_CALLBACK_GRACE_S shortens the grace (1...30 s), on a DEBUG build only.
    private static var grace: TimeInterval {
        #if DEBUG
        if let text = ProcessInfo.processInfo.environment["CIRIS_CALLBACK_GRACE_S"], let seconds = TimeInterval(text),
           seconds >= 1, seconds <= callbackGraceSeconds {
            return seconds
        }
        #endif
        return callbackGraceSeconds
    }

    // MARK: - Scene events (main thread)

    /// The app went to the background: keep it running for the callback grace, then put the node to sleep.
    func appEnteredBackground() {
        backgroundedAt = Date()
        callLive = false
        guard keepAliveTask == .invalid else { return }
        keepAliveTask = UIApplication.shared.beginBackgroundTask(withName: "CIRISCallbackGrace") { [weak self] in
            // iOS is about to suspend the app before the node could be told. The whole process stops with it.
            if self?.callLive == true {
                NSLog("[NodeLifecycle] iOS background time ran out with a call live - iOS suspends the app now and the call does NOT survive it. The node was not put to sleep.")
            } else {
                NSLog("[NodeLifecycle] iOS background time ran out - ending the background task")
            }
            self?.cancelGrace()
            self?.endKeepAlive()
        }
        startGrace()
    }

    /// The app is in use again. Wakes the node if it was put to sleep, then calls `then` on the main
    /// thread (at once when there is nothing to wake). Read the server's health only from `then`.
    func appBecameActive(then: @escaping () -> Void) {
        callLive = false
        cancelGrace()
        endKeepAlive()
        guard sleepSent else {
            NSLog("[NodeLifecycle] App active - the node was not put to sleep, nothing to wake")
            then()
            return
        }
        sleepSent = false
        let n = nextSeq()
        NSLog("[NodeLifecycle] App active - waking the node (it was put to sleep in the background)")
        queue.async {
            let answer = Self.ask(seq: n, verb: "foreground", text: "", waitSeconds: Self.wakeAnswerSeconds)
            NSLog("[NodeLifecycle] wake -> %@", answer ?? "no answer in \(Int(Self.wakeAnswerSeconds))s")
            DispatchQueue.main.async(execute: then)
        }
    }

    // MARK: - The callback grace

    /// `afterCall`: a sleep was just held off for a live call, and this is the wait before asking again.
    private func startGrace(afterCall: Bool = false) {
        cancelGrace()
        let sleep = afterCall ? Self.shortestSleepSeconds : Self.sleepDeadlineSeconds
        guard let seconds = graceFitting(sleep: sleep) else {
            if afterCall {
                // No room for another look. The background task is NOT ended: the call lasts as long as iOS
                // allows, and the task's own expiration ends it. Nothing here is "keeping CIRIS awake".
                NSLog("[NodeLifecycle] A call is live and iOS will suspend the app \(Self.allowance()): the call will NOT survive it (the app has no background mode that keeps it running during a call). The node was not put to sleep.")
                return
            }
            NSLog("[NodeLifecycle] No background time left for the node to sleep in - ending the background task")
            endKeepAlive()
            return
        }
        if afterCall {
            NSLog("[NodeLifecycle] Asking about the call again in \(Int(seconds))s. iOS suspends the app \(Self.allowance()), whether or not the call is still up.")
        } else if Self.sleepEnabled {
            NSLog("[NodeLifecycle] App in the background - callback grace started: the node sleeps in \(Int(seconds))s unless the app returns")
        } else {
            NSLog("[NodeLifecycle] App in the background - test mode: the node stays awake (CIRIS_SLEEP_IN_BACKGROUND=true to sleep after \(Int(seconds))s)")
        }
        graceTimer = Timer.scheduledTimer(withTimeInterval: seconds, repeats: false) { [weak self] _ in
            self?.graceOver()
        }
    }

    /// The grace, shortened when iOS's allowance cannot hold grace + a sleep of `sleep` seconds; nil when
    /// not even that sleep fits.
    private func graceFitting(sleep: TimeInterval) -> TimeInterval? {
        let needed = sleep + Self.answerMarginSeconds
        let remaining = UIApplication.shared.backgroundTimeRemaining  // huge while the app is not in the background
        if remaining >= Self.grace + needed { return Self.grace }
        let fitting = remaining - needed
        return fitting >= 1 ? min(Self.grace, fitting) : nil
    }

    /// What is left of iOS's background allowance, for a log line. (The figure is not finite while the app
    /// is not in the background, and a Double that large must not be turned into an Int.)
    private static func allowance() -> String {
        let remaining = UIApplication.shared.backgroundTimeRemaining
        return remaining < 3600 ? "in about \(Int(max(0, remaining)))s" : "at a time it has not said"
    }

    private func cancelGrace() {
        graceTimer?.invalidate()
        graceTimer = nil
    }

    private func graceOver() {
        graceTimer = nil
        let inBackground = Int(Date().timeIntervalSince(backgroundedAt))
        guard UIApplication.shared.applicationState != .active else { return }
        guard Self.sleepEnabled else {
            NSLog("[NodeLifecycle] Callback grace over (\(inBackground)s in the background), test mode - the node stays awake")
            endKeepAlive()
            return
        }
        sleepSent = true
        let n = nextSeq()
        // The node's figure for iOS (10 s) when there is room for it; what is left of iOS's allowance when not.
        let room = UIApplication.shared.backgroundTimeRemaining - Self.answerMarginSeconds
        let deadline = max(1, min(Self.sleepDeadlineSeconds, room))
        NSLog("[NodeLifecycle] Callback grace over (\(inBackground)s in the background) - putting the node to sleep (up to \(Int(deadline))s)")
        queue.async {
            let answer = Self.ask(seq: n, verb: "background", text: String(deadline),
                                  waitSeconds: deadline + Self.answerMarginSeconds)
            NSLog("[NodeLifecycle] sleep -> %@", answer ?? "no answer in time")
            DispatchQueue.main.async { self.afterSleep(answer) }
        }
    }

    /// Main thread, once the sleep call has returned or its answer is overdue.
    private func afterSleep(_ answer: String?) {
        guard UIApplication.shared.applicationState != .active else { return }  // the wake is queued behind it
        if Self.skipped(answer) == "call_live" {
            // Calls keep the session alive: nothing was sent to the node. Whether the app keeps running is iOS's
            // to say (see the type's comment); `startGrace(afterCall:)` says in the log which it is.
            sleepSent = false
            callLive = true
            NSLog("[NodeLifecycle] A call is live on this device - the node was not put to sleep")
            startGrace(afterCall: true)
            return
        }
        callLive = false
        endKeepAlive()
    }

    private func endKeepAlive() {
        guard keepAliveTask != .invalid else { return }
        UIApplication.shared.endBackgroundTask(keepAliveTask)
        keepAliveTask = .invalid
    }

    // MARK: - The requests

    /// Main thread: the order of the numbers is the order of the scene events.
    private func nextSeq() -> UInt64 {
        seq += 1
        return seq
    }

    private static func requestDirectory() -> URL {
        FileManager.default.urls(for: .documentDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("ciris/.node_lifecycle")
    }

    /// Leave one request and wait for its answer (the queue only). A request is never dropped: one whose
    /// answer is overdue stays on disk and is handled, in order, when the Python thread next runs.
    private static func ask(seq: UInt64, verb: String, text: String, waitSeconds: TimeInterval) -> String? {
        let fm = FileManager.default
        let dir = requestDirectory()
        try? fm.createDirectory(at: dir, withIntermediateDirectories: true)
        // Written under another name, then renamed: the reader never sees half a request.
        let staged = dir.appendingPathComponent("\(seq).\(verb).req.tmp")
        let request = dir.appendingPathComponent("\(seq).\(verb).req")
        do {
            try text.write(to: staged, atomically: false, encoding: .utf8)
            try fm.moveItem(at: staged, to: request)
        } catch {
            NSLog("[NodeLifecycle] could not leave the %@ request: %@", verb, String(describing: error))
            return nil
        }
        let ack = dir.appendingPathComponent("\(seq).ack")
        let deadline = Date().addingTimeInterval(waitSeconds)
        while Date() < deadline {
            if let data = try? Data(contentsOf: ack), let answer = String(data: data, encoding: .utf8) {
                try? fm.removeItem(at: ack)
                return answer
            }
            Thread.sleep(forTimeInterval: 0.05)
        }
        return nil
    }

    private static func skipped(_ answer: String?) -> String? {
        guard let data = answer?.data(using: .utf8),
              let doc = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return nil }
        return doc["skipped"] as? String
    }
}
