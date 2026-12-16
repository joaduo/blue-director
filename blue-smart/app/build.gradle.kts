import java.io.ByteArrayOutputStream
import org.gradle.api.DefaultTask
import org.gradle.api.file.DirectoryProperty
import org.gradle.api.tasks.OutputDirectory
import org.gradle.api.tasks.TaskAction

plugins {
    id("com.android.application")
    kotlin("android")
    id("org.jetbrains.kotlin.plugin.compose")
}

// Build changelog: git metadata baked into the APK as the `changelog.json`
// asset so the installed app never needs .git (drawer → Changelog). Without
// git the task falls back to a pre-generated app/changelog.json, then to an
// "unavailable" payload the screen renders gracefully.
abstract class GenerateChangelogTask : DefaultTask() {
    @get:OutputDirectory
    abstract val outputDir: DirectoryProperty

    @TaskAction
    fun generate() {
        val dir = outputDir.get().asFile.apply { mkdirs() }
        val json = runCatching {
            val buf = ByteArrayOutputStream()
            project.exec {
                workingDir = project.rootDir.parentFile
                commandLine("python3", "blue-smart/scripts/gen_changelog.py")
                standardOutput = buf
            }
            buf.toString().takeIf { it.trimStart().startsWith("{") }
        }.getOrNull()
            ?: project.layout.projectDirectory.file("changelog.json").asFile
                .takeIf { it.isFile }?.readText()
            ?: """{"hash": null, "commits": null}"""
        dir.resolve("changelog.json").writeText(json)
    }
}

val generateChangelog = tasks.register<GenerateChangelogTask>("generateChangelog") {
    outputDir.set(layout.buildDirectory.dir("generated/changelog/assets"))
}

androidComponents {
    onVariants(selector().all()) { variant ->
        variant.sources.assets?.addGeneratedSourceDirectory(
            generateChangelog,
            GenerateChangelogTask::outputDir,
        )
    }
}

android {
    namespace = "com.bluesmart.recorder"
    compileSdk = 35

    defaultConfig {
        applicationId = "com.bluesmart.recorder"
        minSdk = 26
        targetSdk = 34
        versionCode = 1
        versionName = "0.1.0"
        // Instrumented e2e tests (src/androidTest) — scripts/e2e_android.sh.
        testInstrumentationRunner = "androidx.test.runner.AndroidJUnitRunner"
    }

    // beta = the stable app on the phone; dev = a separate app installed next to
    // it (own package, data and prefs) that remote deploys target.
    flavorDimensions += "env"
    productFlavors {
        create("beta") {
            dimension = "env"
            buildConfigField("String", "DEFAULT_ENV", "\"beta\"")
        }
        create("dev") {
            dimension = "env"
            applicationIdSuffix = ".dev"
            versionNameSuffix = "-dev"
            buildConfigField("String", "DEFAULT_ENV", "\"dev\"")
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
        }
    }

    buildFeatures {
        compose = true
        buildConfig = true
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
    // Shared STT/TTS engines + support kit (stt/, tts/, audio helpers, EventLog).
    implementation(project(":engines"))

    implementation("androidx.core:core-ktx:1.13.1")
    implementation("androidx.media3:media3-exoplayer:1.5.1")
    implementation("androidx.media3:media3-session:1.5.1")

    // Versions known to work with AGP 8.6 / compileSdk 35 (newer BOMs need compileSdk 36).
    val composeBom = platform("androidx.compose:compose-bom:2024.12.01")
    implementation(composeBom)
    implementation("androidx.compose.material3:material3")
    implementation("androidx.compose.material:material-icons-extended")
    implementation("androidx.compose.ui:ui-tooling-preview")
    debugImplementation("androidx.compose.ui:ui-tooling")
    implementation("androidx.activity:activity-compose:1.9.3")
    implementation("androidx.lifecycle:lifecycle-viewmodel-compose:2.8.7")
    implementation("androidx.lifecycle:lifecycle-runtime-compose:2.8.7")
    implementation("androidx.navigation:navigation-compose:2.8.5")

    // WebSocket client for the secretary's event bus (blue mode replies).
    implementation("com.squareup.okhttp3:okhttp:4.12.0")

    // On-device language ID for SMS replies (bundled model — works with no
    // data connection, ~1 MB inside the APK; not the Play-Services thin one).
    implementation("com.google.mlkit:language-id:17.0.6")

    testImplementation("junit:junit:4.13.2")
    // org.json is a stub in local unit tests; the real one parses bus events there.
    testImplementation("org.json:json:20240303")

    // Instrumented e2e tests on the emulator (scripts/e2e_android.sh).
    androidTestImplementation(composeBom)
    androidTestImplementation("androidx.test.ext:junit:1.2.1")
    androidTestImplementation("androidx.test:runner:1.6.2")
    androidTestImplementation("androidx.test:rules:1.6.1")
    androidTestImplementation("androidx.compose.ui:ui-test-junit4")
    debugImplementation("androidx.compose.ui:ui-test-manifest")
}
