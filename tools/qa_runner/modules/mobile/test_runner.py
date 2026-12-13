"""
Mobile Test Runner for CIRIS App

Orchestrates mobile UI testing using ADB and UI Automator.
"""

import json
import os
import subprocess
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional

from .adb_helper import ADBHelper
from .test_cases import (  # Screen navigation tests (new in 1.9.2)
    CIRISAppConfig,
    TestReport,
    TestResult,
    test_all_screens,
    test_app_launch,
    test_catchup_add_fedid,
    test_chat_interaction,
    test_connect_node,
    test_connect_node_auth,
    test_connect_node_error,
    test_connect_node_welcome,
    test_full_flow,
    test_google_signin,
    test_local_login,
    test_screen_audit,
    test_screen_config,
    test_screen_consent,
    test_screen_logs,
    test_screen_memory,
    test_screen_runtime,
    test_screen_services,
    test_screen_system,
    test_setup_wizard,
    test_verify_trust,
)
from .ui_automator import UIAutomator


@dataclass
class MobileTestConfig:
    """Configuration for mobile test runner."""

    # Device settings
    device_serial: Optional[str] = None
    adb_path: Optional[str] = None

    # App settings
    apk_path: str = "apps/android/build/outputs/apk/debug/androidApp-debug.apk"
    package_name: str = "ai.ciris.mobile.debug"  # matches the default debug apk_path
    reinstall_app: bool = True
    clear_data: bool = True
    # Keep files/ciris/identity/ across a data clear so the node re-uses its
    # key_id. A re-minted agent is re-admitted at Advisory and strands on the
    # un-rooted path (CIRISEdge#432), so repeat QA against a primed canonical
    # needs a stable identity until the live-map upgrade lands.
    preserve_identity: bool = False

    # Test account
    test_email: str = "ciristest1@gmail.com"
    test_password: str = ""  # For Google Sign-In if manual entry needed

    # Login mode for first-run setup. "local" clicks Local Login → setup wizard
    # (fully driveable via the Compose test server); "google" launches the
    # native Google overlay, which the test server cannot drive — prefer local.
    login_mode: str = "google"
    # Local account created by the setup wizard (login_mode="local").
    setup_username: str = "admin"
    setup_password: str = "qa_test_password_12345"

    # LLM settings for setup
    llm_provider: str = "openrouter"
    llm_api_key: str = ""
    llm_model: str = "qwen/qwen3.6-35b-a3b"

    # Test settings
    test_message: str = "Hello CIRIS! This is an automated test. Please respond briefly."
    timeout: int = 300  # Total test timeout in seconds
    # Default TRUE: teardown must NOT kill the node. A full_flow run seals its
    # trace seconds before teardown, and federation delivery ships in the
    # background AFTER the suite — force-stopping here stranded every sealed
    # trace on-device (the ship-unconfirmed chronic). Opt into the old
    # behavior with --force-stop.
    keep_app_open: bool = True

    # Portal / Node settings (for connect_node tests)
    portal_url: str = "https://portal.ciris.ai"
    wait_for_portal_auth: bool = False
    portal_auth_timeout: int = 300

    # Output settings
    output_dir: str = "mobile_qa_reports"
    save_screenshots: bool = True
    save_logcat: bool = True
    verbose: bool = True


@dataclass
class MobileTestSuite:
    """Results of a mobile test suite run."""

    start_time: datetime
    end_time: Optional[datetime] = None
    config: Optional[MobileTestConfig] = None
    device_info: Dict = field(default_factory=dict)
    reports: List[TestReport] = field(default_factory=list)
    logcat_path: Optional[str] = None
    success: bool = False

    @property
    def duration(self) -> float:
        """Get total duration in seconds."""
        if self.end_time:
            return (self.end_time - self.start_time).total_seconds()
        return 0.0

    @property
    def passed_count(self) -> int:
        """Get count of passed tests."""
        return sum(1 for r in self.reports if r.result == TestResult.PASSED)

    @property
    def failed_count(self) -> int:
        """Get count of failed tests."""
        return sum(1 for r in self.reports if r.result == TestResult.FAILED)

    @property
    def error_count(self) -> int:
        """Get count of errored tests."""
        return sum(1 for r in self.reports if r.result == TestResult.ERROR)

    def to_dict(self) -> dict:
        """Convert to dictionary for JSON serialization."""
        return {
            "start_time": self.start_time.isoformat(),
            "end_time": self.end_time.isoformat() if self.end_time else None,
            "duration": self.duration,
            "device_info": self.device_info,
            "success": self.success,
            "summary": {
                "total": len(self.reports),
                "passed": self.passed_count,
                "failed": self.failed_count,
                "errored": self.error_count,
            },
            "reports": [
                {
                    "name": r.name,
                    "result": r.result.value,
                    "duration": r.duration,
                    "message": r.message,
                    "screenshots": r.screenshots,
                }
                for r in self.reports
            ],
            "logcat_path": self.logcat_path,
        }


class MobileTestRunner:
    """Runner for mobile UI tests."""

    def __init__(self, config: Optional[MobileTestConfig] = None):
        """
        Initialize mobile test runner.

        Args:
            config: Test configuration. Uses defaults if not provided.
        """
        self.config = config or MobileTestConfig()
        self.adb: Optional[ADBHelper] = None
        self.ui: Optional[UIAutomator] = None
        self.logcat_process: Optional[subprocess.Popen] = None

    def _start_emulator(self) -> bool:
        """
        Start Android emulator if none running.

        Returns:
            True if emulator started or already running.
        """
        import shutil

        # Find emulator binary
        emulator_path = shutil.which("emulator")
        if not emulator_path:
            android_home = os.environ.get("ANDROID_HOME") or os.path.expanduser("~/Android/Sdk")
            emulator_path = os.path.join(android_home, "emulator", "emulator")
            if not os.path.exists(emulator_path):
                print("      ERROR: emulator binary not found")
                return False

        # List available AVDs
        try:
            result = subprocess.run(
                [emulator_path, "-list-avds"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            avds = [a.strip() for a in result.stdout.strip().split("\n") if a.strip()]

            if not avds:
                print("      ERROR: No Android Virtual Devices found")
                print("      Create one with: avdmanager create avd -n test -k 'system-images;...'")
                return False

            avd_name = avds[0]
            print(f"      Starting emulator: {avd_name}")

            # Start emulator in background with QuickBoot autosave disabled.
            # The default file-backed RAM mapping (`snapshots/default_boot/
            # ram.img` mmap'd into the qemu process) causes the host kernel to
            # writeback every dirty guest RAM page — under a churny guest
            # (mock-LLM cycles, retry loops, GC churn) that turns into
            # 400+ MB/s sustained host disk writes and freezes laptops.
            #
            # Flags:
            #   -no-snapshot-save     Don't persist quickboot state on exit.
            #                         Cold boot or load existing snapshot, then
            #                         throw away any RAM changes on shutdown.
            #   -no-snapstorage       Don't open the snapstorage backing file
            #                         at all, which stops the file-backed RAM
            #                         mmap that's the actual source of the
            #                         host writeback storm.
            #   -no-snapshot-load     Force a cold boot so we never resume into
            #                         a stale/poisoned guest state from a
            #                         prior test run. Combined with -no-
            #                         snapshot-save this is the canonical
            #                         "ephemeral CI emulator" recipe.
            # See discussion in commit notes + Android emulator-snapshots docs.
            subprocess.Popen(
                [
                    emulator_path,
                    "-avd",
                    avd_name,
                    "-no-snapshot-load",
                    "-no-snapshot-save",
                    "-no-snapstorage",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

            # Wait for device to be ready
            print("      Waiting for emulator to boot (up to 60s)...")
            return True

        except Exception as e:
            print(f"      ERROR: Failed to start emulator: {e}")
            return False

    def setup(self) -> bool:
        """
        Set up test environment.

        Returns:
            True if setup successful.
        """
        print("\n" + "=" * 60)
        print("CIRIS Mobile QA Runner - Setup")
        print("=" * 60 + "\n")

        try:
            # Initialize ADB
            print("[1/4] Initializing ADB...")
            self.adb = ADBHelper(adb_path=self.config.adb_path, device_serial=self.config.device_serial)
            print(f"      ADB path: {self.adb.adb_path}")

            # Check device connection
            print("[2/4] Checking device connection...")

            # Quick check if any device connected
            devices = self.adb.get_devices()
            connected = [d for d in devices if d.state == "device"]

            if not connected:
                print("      No device connected, attempting to start emulator...")
                if self._start_emulator():
                    # Wait longer for emulator boot
                    if not self.adb.wait_for_device(timeout=90):
                        print("      ERROR: Emulator failed to boot in time")
                        return False
                else:
                    return False
            elif not self.adb.wait_for_device(timeout=30):
                print("      ERROR: No device connected")
                return False

            devices = self.adb.get_devices()
            ready = [d for d in devices if d.state == "device"]
            if not ready:
                print("      ERROR: No devices found")
                return False
            if self.config.device_serial:
                # Honor the requested target — do NOT silently fall back to the
                # first device (that would run setup/wipe against the wrong one).
                device = next((d for d in ready if d.serial == self.config.device_serial), None)
                if device is None:
                    print(
                        f"      ERROR: requested device '{self.config.device_serial}' not connected "
                        f"(connected: {[d.serial for d in ready]})"
                    )
                    return False
            elif len(ready) > 1:
                # Ambiguous: bare `adb` commands fail ('more than one device').
                # Refuse to guess rather than wipe/install the wrong device.
                print(
                    f"      ERROR: {len(ready)} devices connected and no -d/--device given; "
                    f"refusing to guess. Re-run with -d <serial>, one of: {[d.serial for d in ready]}"
                )
                return False
            else:
                device = ready[0]
            print(f"      Device: {device.serial} ({device.model or 'unknown'})")

            # Initialize UI Automator
            print("[3/4] Initializing UI Automator...")
            self.ui = UIAutomator(self.adb)

            # Install APK if requested
            if self.config.reinstall_app:
                print(f"[4/4] Installing APK: {self.config.apk_path}")
                apk_path = Path(self.config.apk_path)
                if not apk_path.exists():
                    # Try relative to CIRISAgent root
                    apk_path = Path(__file__).parent.parent.parent.parent.parent / self.config.apk_path
                    if not apk_path.exists():
                        print(f"      ERROR: APK not found: {self.config.apk_path}")
                        return False

                # Force-stop first — `adb install -r` fails/hangs if the app is
                # running (documented Samsung + emulator gotcha).
                self.adb.force_stop_app(self.config.package_name)
                if not self.adb.install_apk(str(apk_path)):
                    print("      ERROR: APK installation failed")
                    return False
                print("      APK installed successfully")
            else:
                print("[4/4] Skipping APK installation (reinstall_app=False)")

            print("\nSetup complete!\n")
            return True

        except Exception as e:
            print(f"Setup error: {e}")
            return False

    def teardown(self):
        """Clean up test environment."""
        print("\nTeardown...")

        # Stop logcat capture
        if self.logcat_process:
            self.logcat_process.terminate()
            self.logcat_process = None

        # Leave the app (and its node) RUNNING by default: sealed traces ship
        # via federation delivery AFTER the suite; killing the process here
        # strands them. --force-stop opts into the old kill.
        if self.adb and not self.config.keep_app_open:
            print("      Force-stopping app (--force-stop)")
            self.adb.force_stop_app(self.config.package_name)
        else:
            # Not force-stopping is NOT enough: 30 s after the app falls to the
            # BACKGROUND (the callback grace) NodeLifecycle puts the node to
            # sleep and stops the foreground service, which would pause the
            # delivery loops even though the process survives. A QA build
            # (TEST_MODE_ENABLED) skips that sleep unless
            # debug.ciris.sleep_in_background is set, and re-foregrounding the
            # activity at teardown keeps it RESUMED either way (the grace never
            # starts), so the federation-delivery loop runs long enough to
            # dispatch the sealed trace. On the (user-less) emulator nothing
            # backgrounds it afterward, so a single launch holds it.
            print("      Keeping app FOREGROUNDED (re-launching activity so the runtime survives the delivery window)")
            try:
                self.adb.launch_app(self.config.package_name, "ai.ciris.mobile.MainActivity")
            except Exception as e:
                print(f"      [WARN] could not re-foreground app ({e}) — the node may be put to sleep after the 30 s callback grace")

    def run_tests(self, tests: Optional[List[str]] = None) -> MobileTestSuite:
        """
        Run mobile tests.

        Args:
            tests: List of test names to run. Runs all if None.

        Returns:
            MobileTestSuite with results.
        """
        suite = MobileTestSuite(start_time=datetime.now(), config=self.config)

        # Available tests
        available_tests: Dict[str, Callable] = {
            "app_launch": test_app_launch,
            "google_signin": test_google_signin,
            "local_login": test_local_login,
            "setup_wizard": test_setup_wizard,
            "catchup_add_fedid": test_catchup_add_fedid,
            "chat_interaction": test_chat_interaction,
            "full_flow": test_full_flow,
            # Screen navigation tests (new in 1.9.2)
            "all_screens": test_all_screens,
            "screen_audit": test_screen_audit,
            "screen_logs": test_screen_logs,
            "screen_memory": test_screen_memory,
            "screen_config": test_screen_config,
            "screen_consent": test_screen_consent,
            "screen_system": test_screen_system,
            "screen_services": test_screen_services,
            "screen_runtime": test_screen_runtime,
            # Connect Node / Register Agent tests (new in 2.0)
            "connect_node": test_connect_node,
            "connect_node_welcome": test_connect_node_welcome,
            "connect_node_auth": test_connect_node_auth,
            "connect_node_error": test_connect_node_error,
            # Trust and Security verification (new in 2.0)
            "verify_trust": test_verify_trust,
        }

        # Determine which tests to run
        if tests is None:
            tests = ["full_flow"]  # Default to full flow

        tests_to_run = []
        for test_name in tests:
            if test_name in available_tests:
                tests_to_run.append((test_name, available_tests[test_name]))
            else:
                print(f"Warning: Unknown test '{test_name}'")

        if not tests_to_run:
            print("No tests to run!")
            return suite

        # Create output directory
        output_dir = Path(self.config.output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)

        # Start logcat capture
        if self.config.save_logcat:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            logcat_path = output_dir / f"logcat_{timestamp}.txt"
            suite.logcat_path = str(logcat_path)
            self.adb.clear_logcat()
            self.logcat_process = self.adb.start_logcat_capture(
                str(logcat_path), filter_tags=["CIRISApp:V", "MainActivity:V", "python.stdout:I"]
            )

        # Get device info
        devices = self.adb.get_devices()
        if devices:
            suite.device_info = {
                "serial": devices[0].serial,
                "model": devices[0].model,
            }

        # Run tests
        print("\n" + "=" * 60)
        print("Running Mobile Tests")
        print("=" * 60)

        test_config = {
            "test_email": self.config.test_email,
            "test_password": self.config.test_password,
            "login_mode": self.config.login_mode,
            "setup_username": self.config.setup_username,
            "setup_password": self.config.setup_password,
            "clear_data": self.config.clear_data,
            "preserve_identity": self.config.preserve_identity,
            "llm_provider": self.config.llm_provider,
            "llm_api_key": self.config.llm_api_key,
            "llm_model": self.config.llm_model,
            "test_message": self.config.test_message,
            # Portal / Node settings
            "portal_url": self.config.portal_url,
            "node_url": self.config.portal_url,  # Alias for compat
            "wait_for_portal_auth": self.config.wait_for_portal_auth,
            "portal_auth_timeout": self.config.portal_auth_timeout,
        }

        for test_name, test_func in tests_to_run:
            print(f"\n--- Test: {test_name} ---")
            try:
                report = test_func(self.adb, self.ui, test_config)
                suite.reports.append(report)

                # Print result
                status_icon = {
                    TestResult.PASSED: "PASS",
                    TestResult.FAILED: "FAIL",
                    TestResult.SKIPPED: "SKIP",
                    TestResult.ERROR: "ERR!",
                }
                print(f"\n  [{status_icon.get(report.result, '????')}] {report.name} " f"({report.duration:.1f}s)")
                if report.message:
                    print(f"        {report.message}")

            except Exception as e:
                error_report = TestReport(
                    name=test_name,
                    result=TestResult.ERROR,
                    duration=0.0,
                    message=f"Exception: {str(e)}",
                )
                suite.reports.append(error_report)
                print(f"\n  [ERR!] {test_name}: {e}")

        # Finalize
        suite.end_time = datetime.now()
        suite.success = suite.failed_count == 0 and suite.error_count == 0

        # Save results
        results_path = output_dir / f"results_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
        with open(results_path, "w") as f:
            json.dump(suite.to_dict(), f, indent=2)

        # Provisioning-saga trace conformance (FSD/FIRST_RUN_STATECHART.md):
        # validate the observed [ORDER] event trace against the precedence DAG
        # on EVERY run — a green suite with a red conformance report is an
        # ordering bug that happened not to bite this run. Best-effort.
        try:
            from .order_conformance import format_conformance, run_order_conformance

            conf = run_order_conformance(self.adb)
            print("\n" + format_conformance(conf))
        except Exception as e:
            print(f"  [WARN] order conformance failed ({e}) — suite result above stands")

        # Fold-failure RCA: on any FAILED/ERROR, classify which layer broke
        # (fold-panic / compose-hang / bind-window / PIN / session / delivery)
        # instead of leaving a bare FAIL. Fully best-effort — an RCA crash
        # must never mask the original suite failure.
        rca_path = None
        if not suite.success:
            try:
                from .fold_rca import format_rca, format_rca_markdown, run_fold_rca

                print("\nSuite had failures — running fold-failure RCA...")
                rca_result = run_fold_rca(self.adb, package=self.config.package_name)
                print(format_rca(rca_result))
                rca_path = output_dir / f"rca_{datetime.now().strftime('%Y%m%d_%H%M%S')}.md"
                with open(rca_path, "w") as f:
                    f.write(format_rca_markdown(rca_result))
            except Exception as e:
                print(f"  [WARN] fold RCA failed ({e}) — original failure report above stands")
                rca_path = None

        # Print summary
        print("\n" + "=" * 60)
        print("Test Summary")
        print("=" * 60)
        print(f"  Total:   {len(suite.reports)}")
        print(f"  Passed:  {suite.passed_count}")
        print(f"  Failed:  {suite.failed_count}")
        print(f"  Errors:  {suite.error_count}")
        print(f"  Duration: {suite.duration:.1f}s")
        print(f"  Results: {results_path}")
        if suite.logcat_path:
            print(f"  Logcat:  {suite.logcat_path}")
        if rca_path:
            print(f"  RCA:     {rca_path}")
        print("=" * 60 + "\n")

        return suite


def main():
    """CLI entry point for mobile QA runner."""
    import argparse

    # Every app this harness launches is a harness run (CIRISAgent#1245).
    from tools.qa_runner.run_kind import declare_process_run_kind

    _run_kind_warning = declare_process_run_kind()
    if _run_kind_warning:
        print(f"[WARN] {_run_kind_warning}")

    parser = argparse.ArgumentParser(description="CIRIS Mobile QA Runner - Automated UI Testing")

    # Test selection
    parser.add_argument(
        "tests",
        nargs="*",
        default=["full_flow"],
        help="Tests to run (default: full_flow). Options: app_launch, google_signin, local_login, setup_wizard, chat_interaction, full_flow, all_screens, screen_audit, screen_logs, screen_memory, screen_config, screen_consent, screen_system, screen_services, screen_runtime",
    )

    # Device settings
    parser.add_argument("--device", "-d", help="Device serial number (uses default if not specified)")
    parser.add_argument("--adb-path", help="Path to adb binary")

    # App settings
    parser.add_argument(
        "--apk",
        default="apps/android/build/outputs/apk/debug/androidApp-debug.apk",
        help="Path to APK file",
    )
    parser.add_argument("--no-reinstall", action="store_true", help="Don't reinstall the app")
    parser.add_argument("--no-clear", action="store_true", help="Don't clear app data before tests")
    parser.add_argument("--keep-open", action="store_true", help="(default) Keep app running after tests")
    parser.add_argument(
        "--force-stop", action="store_true", help="Force-stop the app at teardown (strands unshipped sealed traces)"
    )

    # Test account
    parser.add_argument(
        "--email",
        default="ciristest1@gmail.com",
        help="Test Google account email",
    )

    # LLM settings
    parser.add_argument("--llm-key", help="LLM API key for setup wizard")
    parser.add_argument("--llm-provider", default="groq", help="LLM provider for setup")
    parser.add_argument("--llm-model", default=None, help="LLM model id for setup (exact, case-sensitive)")

    # Output settings
    parser.add_argument(
        "--output-dir",
        default="mobile_qa_reports",
        help="Directory for test reports",
    )
    parser.add_argument("--no-screenshots", action="store_true", help="Don't save screenshots")
    parser.add_argument("--no-logcat", action="store_true", help="Don't capture logcat")

    # Other
    parser.add_argument("-v", "--verbose", action="store_true", help="Verbose output")

    args = parser.parse_args()

    # Create config
    config = MobileTestConfig(
        device_serial=args.device,
        adb_path=args.adb_path,
        apk_path=args.apk,
        reinstall_app=not args.no_reinstall,
        clear_data=not args.no_clear,
        test_email=args.email,
        llm_api_key=args.llm_key or "",
        llm_provider=args.llm_provider,
        llm_model=args.llm_model or MobileTestConfig.llm_model,
        output_dir=args.output_dir,
        save_screenshots=not args.no_screenshots,
        save_logcat=not args.no_logcat,
        verbose=args.verbose,
        keep_app_open=not args.force_stop,
    )

    # Run tests
    runner = MobileTestRunner(config)

    if not runner.setup():
        print("Setup failed!")
        return 1

    try:
        suite = runner.run_tests(args.tests)
        return 0 if suite.success else 1
    finally:
        runner.teardown()


if __name__ == "__main__":
    exit(main())
