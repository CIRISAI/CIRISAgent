#!/usr/bin/env bash
#
# Clean build for all CIRIS mobile platforms.
#
# Syncs Python code + localization, rebuilds Resources.zip, and
# compiles KMP frameworks + desktop JAR.
#
# Usage:
#   tools/build_mobile.sh              # Full build (debug + release)
#   tools/build_mobile.sh debug        # Debug only
#   tools/build_mobile.sh release      # Release only
#   tools/build_mobile.sh ios-deploy   # Debug build + deploy to iPhone
#
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$PROJECT_ROOT"

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
NC='\033[0m'

step() { echo -e "${CYAN}▸ $1${NC}"; }
ok()   { echo -e "${GREEN}  ✓ $1${NC}"; }
warn() { echo -e "${YELLOW}  ⚠ $1${NC}"; }
fail() { echo -e "${RED}  ✗ $1${NC}"; exit 1; }

MODE="${1:-all}"  # all, debug, release, ios-deploy

# ============================================================================
# 1. Pre-flight checks
# ============================================================================
step "Pre-flight checks"

[[ -f "ciris_engine/constants.py" ]] || fail "Not in CIRISAgent project root"
[[ -d "apps/android" ]] || fail "apps/android not found"

# Version info
VERSION=$(grep 'CIRIS_VERSION = ' ciris_engine/constants.py | head -1 | sed 's/.*"\(.*\)".*/\1/')
ok "Project version: $VERSION"

# Check gradle
[[ -f "client/gradlew" ]] || fail "client/gradlew not found"

# ============================================================================
# 2. Sync Python code to iOS Resources
# ============================================================================
step "Syncing Python code to iOS Resources"

# tests/ and examples/ stay out: the build manifest is made from the canonical staging
# (tools/dev/stage_runtime.py), which leaves them out, and Verify refuses an install that holds
# Python files its manifest doesn't list (CIRISAgent#1573).
rsync -a --delete --exclude='__pycache__' --exclude='*.pyc' --exclude='tests/' --exclude='examples/' \
    ciris_engine/ apps/ios/Resources/app/ciris_engine/
ok "ciris_engine synced"

# Never bundle a stale local _build_secrets.py (same rule as
# apps/ios/scripts/rebuild_resources_zip.sh).
rsync -a --delete --exclude='__pycache__' --exclude='*.pyc' --exclude='*_build_secrets*' \
    --exclude='tests/' --exclude='examples/' \
    ciris_adapters/ apps/ios/Resources/app/ciris_adapters/
find apps/ios/Resources/app -name '*_build_secrets*' -delete
# What an earlier run copied stays where rsync is told to leave it alone: take it out.
find apps/ios/Resources/app/ciris_engine apps/ios/Resources/app/ciris_adapters \
    -type d \( -name tests -o -name examples \) -prune -exec rm -rf {} +
ok "ciris_adapters synced"

# ============================================================================
# 3. Sync localization to all targets
# ============================================================================
step "Syncing localization files"

# Canonical source moved from <root>/localization/ to ciris_engine/data/localized/
# at some point; the old root path no longer exists.
LOCALIZED_SRC="ciris_engine/data/localized"
LANG_COUNT=$(ls "$LOCALIZED_SRC"/*.json 2>/dev/null | wc -l | tr -d ' ')
[[ "$LANG_COUNT" -gt 0 ]] || fail "No localization JSON files found in $LOCALIZED_SRC/"

cp "$LOCALIZED_SRC"/*.json apps/ios/iosApp/localization/
cp "$LOCALIZED_SRC"/*.json apps/ios/Resources/app/localization/
cp "$LOCALIZED_SRC"/*.json apps/android/src/main/assets/localization/

ok "$LANG_COUNT language files synced from $LOCALIZED_SRC to 5 targets"

# ============================================================================
# 4. Rebuild Resources.zip
# ============================================================================
step "Pruning iOS Resources (removing desktop/test/Linux artifacts)"

cd apps/ios/Resources

# Desktop JAR — macOS only, not for iOS (~98MB)
rm -rf app/ciris_engine/desktop_app/
# Linux .so — iOS uses .dylib from pip package (~10MB)
rm -f app/ciris_adapters/ciris_verify/ffi_bindings/libciris_verify_ffi.so
# Python stdlib tests — not needed at runtime (~23MB)
rm -rf python/lib/python3.10/test/
# Ensurepip wheels — not needed at runtime (~3MB)
rm -rf python/lib/python3.10/ensurepip/

PRUNED_SIZE=$(du -sh . | awk '{print $1}')
ok "Pruned to $PRUNED_SIZE"

cd ..

step "Rebuilding Resources.zip"

rm -f Resources.zip
cd Resources
zip -q -r ../Resources.zip .
cd ..

ZIP_SIZE=$(wc -c < Resources.zip | tr -d ' ')
[[ "$ZIP_SIZE" -gt 1000000 ]] || fail "Resources.zip suspiciously small: $ZIP_SIZE bytes"
ok "Resources.zip: $(echo "$ZIP_SIZE" | awk '{printf "%.1f MB", $1/1048576}')"

cd "$PROJECT_ROOT"

# ============================================================================
# 5. Build KMP frameworks
# ============================================================================
# Repo layout moved mobile/ → client/ — gradlew lives at client/gradlew
cd client

if [[ "$MODE" == "all" || "$MODE" == "debug" || "$MODE" == "ios-deploy" ]]; then
    step "Building debug iOS framework"
    ./gradlew :shared:linkDebugFrameworkIosArm64 --quiet 2>&1 | tail -1
    [[ -d "shared/build/bin/iosArm64/debugFramework/shared.framework" ]] || fail "Debug framework not built"
    ok "Debug iOS framework"
fi

if [[ "$MODE" == "all" || "$MODE" == "release" ]]; then
    step "Building release iOS framework"
    ./gradlew :shared:linkReleaseFrameworkIosArm64 --quiet 2>&1 | tail -1
    [[ -d "shared/build/bin/iosArm64/releaseFramework/shared.framework" ]] || fail "Release framework not built"
    ok "Release iOS framework"
fi

# ============================================================================
# 6. Build desktop JAR
# ============================================================================
if [[ "$MODE" == "all" || "$MODE" == "release" ]]; then
    step "Building desktop JAR"
    ./gradlew :desktopApp:packageUberJarForCurrentOS --quiet 2>&1 | tail -1
    JAR=$(find desktopApp/build/compose/jars -name "CIRIS-*.jar" 2>/dev/null | head -1)
    [[ -n "$JAR" ]] || fail "Desktop JAR not found"
    ok "Desktop JAR: $(basename "$JAR")"
fi

cd "$PROJECT_ROOT"

# ============================================================================
# 7. Optional: iOS deploy
# ============================================================================
if [[ "$MODE" == "ios-deploy" ]]; then
    step "Building iOS app (xcodebuild)"
    cd apps/ios
    xcodebuild -project iosApp.xcodeproj -scheme iosApp \
        -sdk iphoneos -configuration Debug \
        -destination 'generic/platform=iOS' \
        -allowProvisioningUpdates -quiet build 2>&1 | tail -1

    APP_PATH=$(find ~/Library/Developer/Xcode/DerivedData/iosApp-* \
        -name "iosApp.app" -path "*Debug-iphoneos*" \
        -not -path "*/Index.noindex/*" 2>/dev/null | head -1)
    [[ -n "$APP_PATH" ]] || fail "iosApp.app not found in DerivedData"
    ok "Built: $(basename "$APP_PATH")"

    # Find device
    DEVICE_ID=$(xcrun devicectl list devices 2>/dev/null | grep "connected" | awk '{for(i=1;i<=NF;i++) if($i ~ /^[A-F0-9]{8}-/) print $i}' | head -1)
    if [[ -z "$DEVICE_ID" ]]; then
        warn "No connected iOS device found — skipping deploy"
    else
        step "Installing to device $DEVICE_ID"
        xcrun devicectl device install app -d "$DEVICE_ID" "$APP_PATH" 2>&1 | tail -1
        ok "Installed"

        step "Launching"
        xcrun devicectl device process launch -d "$DEVICE_ID" --terminate-existing ai.ciris.mobile 2>&1 | tail -1
        ok "Launched"
    fi
    cd "$PROJECT_ROOT"
fi

# ============================================================================
# Done
# ============================================================================
echo ""
echo -e "${GREEN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo -e "${GREEN}  Build complete: CIRIS $VERSION ($MODE)${NC}"
echo -e "${GREEN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
