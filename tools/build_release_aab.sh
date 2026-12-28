#!/bin/bash
# The signed Android app for Google Play, from a clean checkout, in one command. Everything it needs is looked for first.
# tools/build_release_aab.sh [--check] [--apk]     see tools/release/android_release.py
cd "$(dirname "${BASH_SOURCE[0]}")/.." && exec python3 tools/release/android_release.py "$@"
