plugins {
    id("com.android.library")
    kotlin("android")
    id("org.jetbrains.kotlin.plugin.compose")
}

// Recognition/synthesis engines and the small support kit shared by BlueSmart
// (:app) and the STT/TTS bench (:lab). Code keeps the com.bluesmart.recorder
// packages so consumers share imports; this namespace only sets R/BuildConfig.
android {
    namespace = "com.bluesmart.engines"
    compileSdk = 35

    defaultConfig {
        minSdk = 26
    }

    buildFeatures {
        compose = true
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}

kotlin {
    compilerOptions {
        jvmTarget.set(org.jetbrains.kotlin.gradle.dsl.JvmTarget.JVM_17)
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.13.1")

    // Bench-style UI shared by the app and the lab (theme, dropdowns, log view).
    val composeBom = platform("androidx.compose:compose-bom:2024.12.01")
    implementation(composeBom)
    implementation("androidx.compose.material3:material3")
    implementation("androidx.compose.material:material-icons-extended")

    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.10.2")

    // On-device speech recognition (alpha). Needs minSdk 26; basic mode needs API 31+.
    implementation("com.google.mlkit:genai-speech-recognition:1.0.0-alpha2")
}
