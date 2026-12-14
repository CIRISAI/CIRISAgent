#!/usr/bin/env bash
# Build the iOS SIMULATOR third-party natives (pydantic_core, cryptography, aiohttp, cffi) into
# apps/ios/app_packages_native_sim/, at the versions Resources.zip bundles (CIRISAgent#1135).
#
# One copy, two callers: refresh-ios-substrate.yml (build_sim_natives) and the CIRISHarness iOS leg's setup hook
# (.github/actions/harness-platform), which cannot call a reusable workflow. Run it from the repository root on a
# macOS runner with Xcode, rustup and gh (GH_TOKEN). PY is a CPython 3.10, the cp310 embed's build-side interpreter
# (default: python3.10 on PATH). Per-module failures are reported, not fatal: the workflow step's comment says why.
PY="${PY:-$(command -v python3.10 || true)}"
[ -n "$PY" ] || { echo "::error::no CPython 3.10 (set PY)"; exit 1; }
# pydantic-core's build.rs runs generate_self_schema.py with the `python3` on PATH (or $PYTHON), not PYO3_PYTHON:
# PY first on PATH, so the typing_extensions installed below is the one it imports. The workflow had 3.10 first on
# PATH by setup-python; the harness hook keeps 3.12 there (harness run 49082600589: No module named 'typing_extensions').
export PATH="$(dirname "$PY"):$PATH"
export PYTHON="$PY"
PY_TAG="${PY_TAG:-3.10-b14}"
PY_ASSET="${PY_ASSET:-Python-3.10-iOS-support.b14.tar.gz}"
BEEWARE_INDEX="${BEEWARE_INDEX:-https://pypi.anaconda.org/beeware/simple}"
IOS_SIM_TAG="${IOS_SIM_TAG:-ios_13_0_arm64_iphonesimulator}"
set -uo pipefail
WORK="$RUNNER_TEMP/simnat"; mkdir -p "$WORK/wheels" "$WORK/src"
OUT="apps/ios/app_packages_native_sim"; mkdir -p "$OUT"
status=()

# --- versions: what Resources.zip already bundles ---
ver_of() { unzip -l apps/ios/Resources.zip | awk '{print $4}' | grep -oE "app_packages/$1-[0-9][0-9.]*\.dist-info" | head -1 | sed -E "s/.*$1-([0-9.]+)\.dist-info/\1/"; }
V_PYDC=$(ver_of pydantic_core); V_CRYPTO=$(ver_of cryptography); V_AIO=$(ver_of aiohttp); V_CFFI=$(ver_of cffi)
echo "versions:  pydantic_core=$V_PYDC cryptography=$V_CRYPTO aiohttp=$V_AIO cffi=$V_CFFI"
for v in "$V_PYDC" "$V_CRYPTO" "$V_AIO" "$V_CFFI"; do [ -n "$v" ] || { echo "::error::could not read a bundled version from Resources.zip"; exit 1; }; done

# --- 1. the three C extensions: BeeWare's prebuilt simulator wheels ---
fetch_wheel() { # name version
  echo "::group::fetch $1 $2 ($IOS_SIM_TAG)"
  if "$PY" -m pip download -q --no-deps --only-binary :all: --index-url "$BEEWARE_INDEX" \
       --platform "$IOS_SIM_TAG" --python-version 3.10 --implementation cp --abi cp310 \
       "$1==$2" -d "$WORK/wheels" 2>&1 | tail -5; then
    status+=("$1=fetched")
  else
    status+=("$1=MISSING-ON-INDEX"); echo "::warning::no cp310 $IOS_SIM_TAG wheel for $1==$2 on $BEEWARE_INDEX -- it will have to be built"
  fi
  echo "::endgroup::"
}
fetch_wheel cffi "$V_CFFI"
fetch_wheel aiohttp "$V_AIO"
fetch_wheel cryptography "$V_CRYPTO"

# --- 2. pydantic_core: cargo, cross-compiled with PyO3 against the slice ---
echo "::group::build pydantic_core ($V_PYDC) with cargo"
gh release download "$PY_TAG" --repo beeware/Python-Apple-support -p "$PY_ASSET" -O "$WORK/pysupport.tar.gz"
mkdir -p "$WORK/pysupport" && tar -xzf "$WORK/pysupport.tar.gz" -C "$WORK/pysupport"
SLICE=$(find "$WORK/pysupport" -maxdepth 3 -type d -name "ios-arm64_x86_64-simulator" | head -1)
[ -d "$SLICE/lib-arm64/python3.10" ] || { echo "::error::no lib-arm64/python3.10 in the simulator slice"; exit 1; }
echo "slice: $SLICE"
rustup target add aarch64-apple-ios-sim >/dev/null 2>&1 || true
"$PY" -m pip install -q typing_extensions   # build.rs runs generate_self_schema.py on the host
SDIST_URL=$(curl -s "https://pypi.org/pypi/pydantic-core/$V_PYDC/json" | "$PY" -c 'import json,sys; print(next(u["url"] for u in json.load(sys.stdin)["urls"] if u["packagetype"]=="sdist"))')
if [ -n "$SDIST_URL" ] && curl -sSL "$SDIST_URL" -o "$WORK/src/pydantic_core.tar.gz" \
   && tar -xzf "$WORK/src/pydantic_core.tar.gz" -C "$WORK/src" \
   && ( cd "$WORK/src"/pydantic_core-*/ \
        && SDKROOT="$(xcrun --sdk iphonesimulator --show-sdk-path)" IPHONEOS_DEPLOYMENT_TARGET=13.0 \
           PYO3_PYTHON="$PY" \
           PYO3_CROSS_LIB_DIR="$SLICE/lib-arm64" PYO3_CROSS_PYTHON_VERSION=3.10 PYO3_CROSS_PYTHON_IMPLEMENTATION=CPython \
           CARGO_TARGET_AARCH64_APPLE_IOS_SIM_RUSTFLAGS="-C link-arg=-undefined -C link-arg=dynamic_lookup" \
           cargo build --release --target aarch64-apple-ios-sim --features "pyo3/extension-module" 2>&1 | grep -vE "^\s+(Compiling|Downloading|Downloaded|Updating|Locking|Fresh) " | tail -30 \
        && DYLIB=$(ls target/aarch64-apple-ios-sim/release/lib_pydantic_core.dylib) \
        && mkdir -p "$OLDPWD/$OUT/pydantic_core" \
        && cp "$DYLIB" "$OLDPWD/$OUT/pydantic_core/_pydantic_core.cpython-310-iphonesimulator.so" ); then
  status+=("pydantic_core=built")
else
  status+=("pydantic_core=FAILED"); echo "::warning::simulator native build FAILED: pydantic_core"
fi
echo "::endgroup::"

# --- extract the wheels' .so files into app_packages_native_sim/ with
#     their package-relative paths (embed_native_frameworks.sh names the
#     framework from that path: aiohttp/_http_parser.*.so ->
#     aiohttp._http_parser, matching the .fwork redirects) ---
for whl in "$WORK/wheels"/*.whl; do
  [ -f "$whl" ] || continue
  X="$WORK/x/$(basename "$whl" .whl)"; mkdir -p "$X"; unzip -qo "$whl" -d "$X"
  while IFS= read -r so; do
    rel="${so#$X/}"; mkdir -p "$OUT/$(dirname "$rel")"; cp "$so" "$OUT/$rel"
  done < <(find "$X" -name "*.so" -type f)
done

echo "## simulator natives" | tee "$OUT/MANIFEST.txt"
printf '  %s\n' "${status[@]}" | tee -a "$OUT/MANIFEST.txt"
ok=true
for want in "pydantic_core/_pydantic_core" "cryptography/hazmat/bindings/_openssl" "aiohttp/_http_parser" "_cffi_backend"; do
  f=$(find "$OUT" -path "*$want*" -name "*.so" | head -1)
  if [ -n "$f" ]; then
    arch=$(lipo -info "$f" 2>/dev/null | sed 's/.*: //')
    # Read the platform TEXTUALLY with vtool (IOSSIMULATOR / MACOS / IOS).
    # Only a clear IOSSIMULATOR is ok; the simulator's own dlopen error is
    # the final arbiter, so a doubtful binary is kept, not deleted.
    vt=$(xcrun vtool -show-build "$f" 2>/dev/null | awk '/platform/{print $2; exit}')
    minos=$(xcrun vtool -show-build "$f" 2>/dev/null | awk '/minos/{print $2; exit}')
    case "$vt" in
      IOSSIMULATOR) echo "  ok      $want  [$arch, $vt minos=$minos]" | tee -a "$OUT/MANIFEST.txt" ;;
      "")           echo "  present $want  [$arch, platform unreadable -- kept; the simulator will say]" | tee -a "$OUT/MANIFEST.txt" ;;
      *)            echo "  WRONG-PLATFORM $want  [$arch, $vt -- kept so the simulator's dlopen error is the evidence]" | tee -a "$OUT/MANIFEST.txt"; ok=false ;;
    esac
  else
    echo "  MISSING $want" | tee -a "$OUT/MANIFEST.txt"; ok=false
  fi
done
if [ -n "${GITHUB_OUTPUT:-}" ]; then echo "ok=$ok" >> "$GITHUB_OUTPUT"; fi
$ok || echo "::warning::not every simulator native is present and simulator-built -- see MANIFEST.txt; the gate's iOS leg will show which imports fail"
