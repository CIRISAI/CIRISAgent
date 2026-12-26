// The smallest app that can play and hear: the client's own sound code and nothing else of it.
// Built with the wrapper of apps/: apps/gradlew -p tools/qa_runner/android_sound/app assembleDebug
plugins {
    id("com.android.application") version "8.13.2"
    kotlin("android") version "2.0.21"
}

android {
    namespace = "ai.ciris.soundcheck"
    compileSdk = 36
    defaultConfig {
        applicationId = "ai.ciris.soundcheck"
        minSdk = 24
        targetSdk = 36
        versionCode = 1
        versionName = "1"
        ndk { abiFilters += "x86_64" }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}

kotlin { jvmToolchain(17) }

dependencies {
    // The released client, fetched by tools/fetch_client_artifacts.py --platform android.
    implementation(fileTree("../../../../apps/android/libs") { include("ciris-client-*.aar") })
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.9.0") // the client's, whose .aar cannot name it
    implementation("androidx.core:core-ktx:1.12.0")
}
