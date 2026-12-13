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
/// A live call: `enter_background` leaves it. ciris-server 0.6.11 cannot say
/// whether one is up, so the node sleeps anyway; the question is asked in one
/// place, `node_lifecycle.live_calls()`. A sleep held back for a call comes
/// back `skipped: call_live` and the grace starts again here.
final class NodeLifecycle {
    static let shared = NodeLifecycle()

    /// The callback grace: how long after the app is backgrounded the node sleeps.
    static let callbackGraceSeconds: TimeInterval = 30

    /// How long the sleep may wait for the node's running passes (the node's figure for iOS).
    static let sleepDeadlineSeconds: TimeInterval = 10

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
        guard keepAliveTask == .invalid else { return }
        keepAliveTask = UIApplication.shared.beginBackgroundTask(withName: "CIRISCallbackGrace") { [weak self] in
            // iOS is about to suspend the app before the node could be told. The whole process stops with it.
            NSLog("[NodeLifecycle] iOS background time ran out - ending the background task")
            self?.cancelGrace()
            self?.endKeepAlive()
        }
        startGrace()
    }

    /// The app is in use again. Wakes the node if it was put to sleep, then calls `then` on the main
    /// thread (at once when there is nothing to wake). Read the server's health only from `then`.
    func appBecameActive(then: @escaping () -> Void) {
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

    private func startGrace() {
        cancelGrace()
        guard let seconds = graceFitting() else {
            NSLog("[NodeLifecycle] No background time left for the node to sleep in - ending the background task")
            endKeepAlive()
            return
        }
        if Self.sleepEnabled {
            NSLog("[NodeLifecycle] App in the background - callback grace started: the node sleeps in \(Int(seconds))s unless the app returns")
        } else {
            NSLog("[NodeLifecycle] App in the background - test mode: the node stays awake (CIRIS_SLEEP_IN_BACKGROUND=true to sleep after \(Int(seconds))s)")
        }
        graceTimer = Timer.scheduledTimer(withTimeInterval: seconds, repeats: false) { [weak self] _ in
            self?.graceOver()
        }
    }

    /// The grace, shortened when iOS's allowance cannot hold grace + sleep; nil when no sleep fits at all.
    private func graceFitting() -> TimeInterval? {
        let needed = Self.sleepDeadlineSeconds + Self.answerMarginSeconds
        let remaining = UIApplication.shared.backgroundTimeRemaining  // huge while the app is not in the background
        if remaining >= Self.grace + needed { return Self.grace }
        let fitting = remaining - needed
        return fitting >= 1 ? min(Self.grace, fitting) : nil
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
        NSLog("[NodeLifecycle] Callback grace over (\(inBackground)s in the background) - putting the node to sleep")
        queue.async {
            let answer = Self.ask(seq: n, verb: "background", text: String(Self.sleepDeadlineSeconds),
                                  waitSeconds: Self.sleepDeadlineSeconds + Self.answerMarginSeconds)
            NSLog("[NodeLifecycle] sleep -> %@", answer ?? "no answer in time")
            DispatchQueue.main.async { self.afterSleep(answer) }
        }
    }

    /// Main thread, once the sleep call has returned or its answer is overdue.
    private func afterSleep(_ answer: String?) {
        guard UIApplication.shared.applicationState != .active else { return }  // the wake is queued behind it
        if Self.skipped(answer) == "call_live" {
            sleepSent = false  // nothing was sent to the node
            NSLog("[NodeLifecycle] A call is live on this device - not sleeping; asking again after another grace")
            startGrace()
            return
        }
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
