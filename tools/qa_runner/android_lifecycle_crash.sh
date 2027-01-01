#!/usr/bin/env bash
# Android lifecycle crash scenarios, on an emulator (android-lifecycle-crash.yml).
#
#   tools/qa_runner/android_lifecycle_crash.sh <debug.apk> <out_dir>
#
# SCENARIO 1: killed in the background, never revived there.
# The app is started, sent to the background, and its process is killed the way
# the low-memory killer does it. A START_STICKY service is then restarted BY THE
# SYSTEM, in the background, where Android 12+ refuses startForeground():
# ForegroundServiceStartNotAllowedException, a crash, and a re-scheduled restart
# (every release 2.6.0..2.19.0). The scenario fails on either signal:
#   - ActivityManager scheduling a restart of the crashed service (the mechanism,
#     seen at once, whatever the restart backoff), or
#   - a FATAL EXCEPTION for the package in the crash buffer (the symptom).
# https://developer.android.com/develop/background-work/services/fgs/restrictions-bg-start
#
# A scenario passes only on a positive observation that it ran: the service was
# seen running before the kill, and the process was seen dead after it.
#
# SCENARIO 2: the node sleeps 30 s after the app is backgrounded, and a return
# is a RESUME, not a restart (NodeLifecycle.kt; CIRISAgent#1131).
# The app is started with debug.ciris.sleep_in_background (a QA build does not
# sleep without it), sent to the background, and brought back. Each of these is
# a positive observation, and each fails the scenario when it is missing:
#   - after the 30 s callback grace: the NODE's own "LIFECYCLE background" line
#     (ciris-server logs it inside enter_background; nothing in the app shell
#     can write it);
#   - WITH THE APP ON THE SCREEN, before and after: no notice, and the service
#     no foreground service (Eric, 2027-01-01);
#   - WHILE THE NODE IS ASLEEP: the foreground service STILL running, as a
#     foreground service, and the same pid still answering on :8080 a minute
#     later (Eric, 2026-12-13, "Keep service, quiet"). The service used to be
#     stopped once the node slept; on a phone the process was then a cached
#     one, which Android froze (every connect to :8080 timed out)
#     and killed two minutes after that, so reopening the app was a cold start;
#   - after the return: the node's "LIFECYCLE foreground" line, the foreground
#     service running, and :8080/v1/system/health and :4243 answering;
#   - NOT a restart: the same pid with the same kernel start time, no new agent
#     log file, and no new once-per-boot line ("File logging initialized
#     successfully", CIRISRuntime._initialize_infrastructure) in the agent logs;
#   - NOT A SECOND SCREEN: exactly one MainActivity record after the return. The
#     return is made the way a person makes it, by the launcher's intent, never
#     by repeating this script's own start. A return that repeats the start
#     always matches the task and resumes it; that is how a real phone showed a
#     restart (a second MainActivity stacked on the first, replaying the startup
#     sequence for about 10 s) while the pid, the node's lines and the boot
#     marker all said "resumed" (2026-12-13; fixed by launchMode singleTop,
#     CIRISAgent#1456). Where the manifest has that fix the app is first started
#     by a plain adb intent, the start the launcher's intent does NOT match;
#     where it does not, by the launcher's own intent (see FIRST_START below).
# The CIRISHarness cycle (CIRISHarness#47) is the same proof on Android and iOS
# after a card first run, and adds the signed-in session; until a harness
# release carries it, this is the one that runs.
set -u
APK="$1"
OUT="$2"
PKG=ai.ciris.mobile.debug
SVC=ai.ciris.mobile.PythonRuntimeService
mkdir -p "$OUT"
say() { printf '[lifecycle] %s\n' "$*"; }
fail() { say "FAIL: $*"; adb logcat -d > "$OUT/logcat.txt" 2>&1; adb logcat -b crash -d > "$OUT/crash.txt" 2>&1; exit 1; }

adb install -r "$APK" >/dev/null || fail "install failed"
adb shell pm grant "$PKG" android.permission.POST_NOTIFICATIONS 2>/dev/null || true
adb logcat -c; adb logcat -b crash -c

say "launch"
adb shell am start -W -n "$PKG/ai.ciris.mobile.MainActivity" >/dev/null || fail "launch failed"
running=0
for _ in $(seq 1 90); do
  if adb shell dumpsys activity services "$PKG" | grep -q "$SVC"; then running=1; break; fi
  sleep 2
done
[ "$running" = 1 ] || fail "the runtime service never started (no positive observation; scenario did not run)"
say "service running; letting the runtime come up"
sleep 30

say "background the app (HOME)"
adb shell input keyevent KEYCODE_HOME
sleep 5
pid=$(adb shell pidof "$PKG" | tr -d '\r')
[ -n "$pid" ] || fail "no process to kill (scenario did not run)"
say "kill pid $pid as the low-memory killer would"
adb shell run-as "$PKG" kill -9 "$pid" || adb shell kill -9 "$pid" || fail "could not kill the process"
sleep 3
[ -z "$(adb shell pidof "$PKG" | tr -d '\r')" ] || say "note: a process is back already (pid $(adb shell pidof "$PKG"))"

say "observe 120 s for a background restart or a crash"
for _ in $(seq 1 60); do
  if adb logcat -d -s ActivityManager:W ActivityManager:I 2>/dev/null | grep -q "restart of crashed service $PKG/$SVC"; then
    fail "the system scheduled a background restart of $SVC (START_STICKY): $(adb logcat -d -s ActivityManager:W ActivityManager:I | grep "restart of crashed service $PKG/$SVC" | tail -1)"
  fi
  if adb logcat -b crash -d 2>/dev/null | grep -q "Process: $PKG"; then
    fail "the app crashed in the background: $(adb logcat -b crash -d | grep -m1 -E 'Exception|Error')"
  fi
  sleep 2
done
adb logcat -d > "$OUT/logcat.txt" 2>&1
say "PASS: killed in the background, no restart scheduled, no crash in 120 s"

# ─── SCENARIO 2: sleep 30 s after the background, resume without a restart ───
GRACE_S=30
LOGS=files/ciris/logs
BOOT_MARKER='File logging initialized successfully'
say "scenario 2: sleep after the ${GRACE_S}s callback grace, then resume"

# Everything the agent and its node logged: the app's log files (the node's tracing lands in them as
# ciris_node.* records) and logcat (the substrate's stdout, the Kotlin shell).
# One string to adb: the device's shell parses it, and the glob must expand as the app's user (inside run-as).
agent_logs() { adb exec-out "run-as $PKG sh -c 'cat $LOGS/ciris_agent_*.log 2>/dev/null'"; }
all_logs() { agent_logs; adb logcat -d 2>/dev/null; }
log_files() { adb exec-out "run-as $PKG sh -c 'ls $LOGS/ciris_agent_*.log 2>/dev/null'" | tr -d '\r' | sort | tr '\n' ' '; }
count() { all_logs | grep -c -- "$1"; }
boots() { agent_logs | grep -c -- "$BOOT_MARKER"; }
# The process's identity: its pid and the kernel's start time for it (/proc/<pid>/stat field 22).
started() { adb exec-out run-as "$PKG" cat "/proc/$1/stat" 2>/dev/null | sed 's/^.*) //' | awk '{print $20}'; }
service_up() { adb shell dumpsys activity services "$PKG" | grep -q "$SVC"; }
# The system's own record of the service says it is a foreground one (that is what keeps the process).
service_foreground() { adb shell dumpsys activity services "$PKG" | grep -q "isForeground=true"; }
# The notice of the service (NOTIFICATION_ID in PythonRuntimeService.kt), as Android has it posted.
notice_up() { adb shell dumpsys notification --noredact 2>/dev/null | grep "NotificationRecord(" | grep "pkg=$PKG " | grep -q "id=1001 "; }
answers() { curl -fsS -m 5 -o /dev/null "$1" 2>/dev/null; }
# How many MainActivity records the system holds for the app (each record is one screen in the task).
main_activities() {
  adb shell dumpsys activity activities 2>/dev/null \
    | grep -oE "ActivityRecord\{[0-9a-f]+ u[0-9]+ $PKG/[A-Za-z0-9_.]*MainActivity" | sort -u | wc -l | tr -d ' '
}
# The launcher's intent, resolved by the system: what a tap on the app's icon sends.
launcher_return() { adb shell monkey -p "$PKG" -c android.intent.category.LAUNCHER 1 >/dev/null 2>&1; }
fail2() { all_logs > "$OUT/scenario2-logs.txt" 2>&1; fail "scenario 2: $*"; }

adb shell am force-stop "$PKG"
adb shell setprop debug.ciris.sleep_in_background true || fail2 "could not set debug.ciris.sleep_in_background"
adb forward tcp:8080 tcp:8080 >/dev/null || fail2 "adb forward 8080"
adb forward tcp:4243 tcp:4243 >/dev/null || fail2 "adb forward 4243"
adb logcat -c
# FIRST_START. With launchMode singleTop in the manifest (CIRISAgent#1456) the app is started by a plain
# intent, as adb, an installer or the store's Open button start it: the launcher's intent does not match
# that task, and only singleTop keeps the return from stacking a second screen. Without the fix that
# start would fail the one-screen check below for a reason this branch does not change, so the app is
# started by the launcher's own intent, which the return does match. The check is made either way.
MANIFEST="$(dirname "$0")/../../apps/android/src/main/AndroidManifest.xml"
if grep -q 'android:launchMode="singleTop"' "$MANIFEST" 2>/dev/null; then
  FIRST_START=plain
  adb shell am start -W -n "$PKG/ai.ciris.mobile.MainActivity" >/dev/null || fail2 "launch failed"
else
  FIRST_START=launcher
  adb shell am start -W -a android.intent.action.MAIN -c android.intent.category.LAUNCHER -n "$PKG/ai.ciris.mobile.MainActivity" >/dev/null \
    || fail2 "launch failed"
fi
say "first start: $FIRST_START intent"
up=0
for _ in $(seq 1 200); do
  if answers http://127.0.0.1:8080/v1/system/health && answers http://127.0.0.1:4243/v1/setup/status; then up=1; break; fi
  sleep 3
done
[ "$up" = 1 ] || fail2 "the agent (:8080) and the node (:4243) never answered (no positive observation; scenario did not run)"
service_up || fail2 "the runtime service is not running before the background"
service_foreground && fail2 "the runtime service is a foreground service with the app on the screen, so its notice stands there while the app is in use"
notice_up && fail2 "the service's notice is there with the app on the screen"
pid_before=$(adb shell pidof "$PKG" | tr -d '\r')
start_before=$(started "$pid_before")
[ -n "$pid_before" ] && [ -n "$start_before" ] || fail2 "could not read the app's pid and start time (pid '$pid_before', start '$start_before')"
boots_before=$(boots)
files_before=$(log_files)
[ "$boots_before" -ge 1 ] || fail2 "the once-per-boot line '$BOOT_MARKER' is not in the agent logs, so 'no second start' could not be told"
[ "$(count 'LIFECYCLE background')" = 0 ] || fail2 "a LIFECYCLE background line before the app was backgrounded"
screens_before=$(main_activities)
[ "$screens_before" = 1 ] || fail2 "$screens_before MainActivity record(s) before the background, expected 1 (the one-screen check could not be made)"
say "up: pid $pid_before (start $start_before), $boots_before boot line(s), logs: $files_before"

say "background the app (HOME); the node must sleep after ${GRACE_S}s"
adb shell input keyevent KEYCODE_HOME
t0=$(date +%s)
slept=0
for _ in $(seq 1 45); do   # grace 30 s + the 5 s sleep deadline + slack: 90 s
  if [ "$(count 'LIFECYCLE background')" -ge 1 ]; then slept=1; break; fi
  sleep 2
done
waited=$(( $(date +%s) - t0 ))
[ "$slept" = 1 ] || fail2 "no 'LIFECYCLE background' line from the node ${waited}s after the app was backgrounded: enter_background was not called"
[ "$waited" -ge $(( GRACE_S - 5 )) ] || fail2 "the node slept ${waited}s after the background, before the ${GRACE_S}s callback grace was over"
say "the node slept ${waited}s after the background: $(all_logs | grep -m1 'LIFECYCLE background' | cut -c1-200)"
# Asleep, the service STAYS: it is what keeps the process, and so the resume. Watched for ASLEEP_HOLD_S, which
# is a choice: how long Android took to freeze the phone's process after its service was stopped is not known here.
ASLEEP_HOLD_S=60
t_asleep=$(date +%s)
while :; do
  held=$(( $(date +%s) - t_asleep ))
  service_up || fail2 "the foreground service was stopped ${held}s after the node slept: the process is now a cached one, which Android freezes and kills, and the return would be a cold start"
  service_foreground || fail2 "${held}s after the node slept the service is no longer a foreground service (no 'isForeground=true' in its record)"
  [ "$(adb shell pidof "$PKG" | tr -d '\r')" = "$pid_before" ] || fail2 "the process did not survive ${held}s of sleep (pid $pid_before is gone)"
  [ "$held" -ge "$ASLEEP_HOLD_S" ] && break
  sleep 5
done
answers http://127.0.0.1:8080/v1/system/health \
  || fail2 "${held}s after the node slept the agent (:8080) does not answer, though the service is up and the pid is the same: the process is frozen"
[ "$(count 'LIFECYCLE foreground')" = 0 ] || fail2 "a LIFECYCLE foreground line while the app was still in the background"
say "asleep for ${held}s: the foreground service is still running, pid $pid_before still answers on :8080"
say "the node's read API (:4243) while it is asleep (information only): $(answers http://127.0.0.1:4243/v1/setup/status && echo answers || echo 'does not answer')"
notice_up || fail2 "${held}s after the node slept the service has no notice: either Android took it, or the check for it reads nothing, and then 'no notice while the app is in use' says nothing"
say "its one silent line: $(adb shell dumpsys notification --noredact 2>/dev/null | grep -A60 "pkg=$PKG " | grep -m2 -o -E 'android\.(title|text)=[^)]*\)?' | tr '\n' ' ')"

say "bring the app back as a person does (the launcher's intent); the node must wake and nothing may restart"
launcher_return || fail2 "could not bring the app back with the launcher's intent"
t1=$(date +%s)
woke=0
for _ in $(seq 1 15); do   # 30 s
  if [ "$(count 'LIFECYCLE foreground')" -ge 1 ]; then woke=1; break; fi
  sleep 2
done
[ "$woke" = 1 ] || fail2 "no 'LIFECYCLE foreground' line from the node $(( $(date +%s) - t1 ))s after the app returned: enter_foreground was not called, the node is still asleep"
whole=0
for _ in $(seq 1 15); do
  if answers http://127.0.0.1:8080/v1/system/health && answers http://127.0.0.1:4243/v1/setup/status && service_up; then whole=1; break; fi
  sleep 2
done
service_foreground && fail2 "after the return the service is still a foreground service"
notice_up && fail2 "after the return the service's notice is still there"
[ "$whole" = 1 ] || fail2 "30 s after the return: :8080 health $(answers http://127.0.0.1:8080/v1/system/health && echo ok || echo NO), :4243 $(answers http://127.0.0.1:4243/v1/setup/status && echo ok || echo NO), service $(service_up && echo up || echo DOWN)"
pid_after=$(adb shell pidof "$PKG" | tr -d '\r')
start_after=$(started "$pid_after")
[ "$pid_after" = "$pid_before" ] && [ "$start_after" = "$start_before" ] \
  || fail2 "restarted: pid $pid_before (start $start_before) -> $pid_after (start $start_after)"
screens_after=$(main_activities)
[ "$screens_after" = 1 ] \
  || fail2 "$screens_after MainActivity records after the return (first start: $FIRST_START intent): a second screen was stacked on the first and runs the startup sequence again; the person sees a restart"
sleep 10   # a second runtime start, if one was begun on the return, has opened its log by now
boots_after=$(boots)
files_after=$(log_files)
[ "$boots_after" = "$boots_before" ] || fail2 "a second runtime start: '$BOOT_MARKER' $boots_before -> $boots_after time(s) across the sleep"
[ "$files_after" = "$files_before" ] || fail2 "a second runtime start: the agent's log files changed across the sleep ($files_before -> $files_after)"
if adb logcat -b crash -d 2>/dev/null | grep -q "Process: $PKG"; then
  fail2 "the app crashed: $(adb logcat -b crash -d | grep -m1 -E 'Exception|Error')"
fi
all_logs > "$OUT/scenario2-logs.txt" 2>&1
adb shell setprop debug.ciris.sleep_in_background '""' >/dev/null 2>&1 || true
say "PASS: slept ${waited}s after the background, the foreground service stayed up for the ${held}s it was asleep, woke on the launcher's return, same process (pid $pid_after), one MainActivity (first start: $FIRST_START), no second start"
