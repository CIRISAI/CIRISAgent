# R8 rules for the release build.
#
# Google Play wants at least 25% of the app's DEX shrunk, optimized and obfuscated. A package-wide
# `-keep class x.** { *; }` takes all of x out of all three, so keep only what something reaches BY NAME,
# and say here what does. Most libraries carry their own rules; do not repeat them.
# `python3 tools/release/check_r8_mapping.py` checks a build against the names below.

# Readable stack traces once the bundle's mapping file is applied (Play does this by itself).
-keepattributes SourceFile,LineNumberTable

# --- Chaquopy ---------------------------------------------------------------------------------------------
# Python and libchaquopy_java.so look these up by name. Python code of ours reaches Java only through
# com.chaquo.python.Python and Android's own classes (jclass(...) in mobile_main.py and ciris_verify).
-keep class com.chaquo.python.** { *; }
-dontwarn com.chaquo.python.**

# --- JNI --------------------------------------------------------------------------------------------------
# libciris_verify_ffi.so and libciris_aom.so export Java_<class>_<method>.
-keep class ai.ciris.verify.CirisVerify { native <methods>; }
-keep class ai.ciris.mobile.shared.calls.media.AomNative { native <methods>; }
# libonnxruntime4j_jni.so builds the Java objects it returns.
-keep class ai.onnxruntime.** { *; }

# --- Names the client reads at run time ---------------------------------------------------------------------
# It tells "the node is not up yet" and "nothing was sent" from other failures by the exception's class name
# (looksUnreachable, isNotSent, classifySendFailure, checkFirstRunStatus). Renamed, start-up stops waiting for
# the node and a refused message reads as unknown. Also makes the names in people's logs readable.
-keepnames class * extends java.lang.Throwable
# The name of a screen is its class name (screenName, CIRISApp's resume log).
-keepnames class ai.ciris.mobile.shared.Screen
-keepnames class ai.ciris.mobile.shared.Screen$*
# It offers the QR scanner only if Class.forName finds these (scanningLibrariesPresent).
-keep class androidx.camera.lifecycle.ProcessCameraProvider
-keep class androidx.camera.view.PreviewView
-keep class com.google.zxing.qrcode.QRCodeReader
# getSimpleName() of a nested class reads these.
-keepattributes InnerClasses,EnclosingMethod

# --- Encrypted storage ----------------------------------------------------------------------------------------
# security-crypto stores its keysets with Tink's protobuf-lite, which finds message fields by name.
-keepclassmembers class * extends com.google.crypto.tink.shaded.protobuf.GeneratedMessageLite { <fields>; }

# --- Classes referenced but not in the app ----------------------------------------------------------------------
# R8 stops on these. Each is behind a check or never runs on Android. Exact names, so a dependency that is
# really forgotten (the client .aar has no POM) still fails the build here instead of on a device.
# Ktor's debugger check, inside a try; no such class on Android.
-dontwarn java.lang.management.ManagementFactory
-dontwarn java.lang.management.RuntimeMXBean
# An annotation for a static analyser.
-dontwarn edu.umd.cs.findbugs.annotations.SuppressFBWarnings
