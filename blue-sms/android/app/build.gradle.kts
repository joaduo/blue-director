plugins {
    id("com.android.application")
}

android {
    namespace = "com.bluesms.android"
    compileSdk = 35

    defaultConfig {
        applicationId = "com.bluesms.android"
        // Hard floor: the server phone runs CyanogenMod 9 = Android 4.0.3.
        // Deliberately dependency-light: plain framework APIs, no AndroidX.
        minSdk = 15
        targetSdk = 28
        versionCode = 1
        versionName = "0.1.0"
    }

    // beta = the stable app on the phone; dev = a separate app installed next
    // to it (own package, data and prefs) that remote deploys target.
    flavorDimensions += "env"
    productFlavors {
        create("beta") {
            dimension = "env"
        }
        create("dev") {
            dimension = "env"
            applicationIdSuffix = ".dev"
            versionNameSuffix = "-dev"
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_1_8
        targetCompatibility = JavaVersion.VERSION_1_8
    }
}

dependencies {
    testImplementation("junit:junit:4.13.2")
    // org.json is a stub in local unit tests; the real one parses messages.
    testImplementation("org.json:json:20240303")
}
