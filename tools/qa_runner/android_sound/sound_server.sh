#!/bin/bash
# A PulseAudio with two silent devices for sound_check.py, and a screen nobody sees: the emulator's program without a
# window has no PulseAudio in it.
set -euo pipefail
pulseaudio --kill 2>/dev/null || true
pulseaudio --start --exit-idle-time=-1
pactl load-module module-null-sink sink_name=phone_out rate=48000 >/dev/null
pactl load-module module-null-sink sink_name=phone_mic rate=48000 channels=1 >/dev/null
pactl set-default-sink phone_out
pactl set-default-source phone_mic.monitor
pactl info | grep Default
Xvfb :99 -screen 0 900x1600x24 -nolisten tcp >/dev/null 2>&1 &
