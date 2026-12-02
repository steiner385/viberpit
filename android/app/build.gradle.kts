plugins {
    alias(libs.plugins.android.application)
    alias(libs.plugins.kotlin.android)
    alias(libs.plugins.kotlin.compose)
}

android {
    namespace = "com.viberpit.android"
    compileSdk = 36

    defaultConfig {
        applicationId = "com.viberpit.android"
        minSdk = 28
        targetSdk = 36
        versionCode = 1
        versionName = "0.1.0"
    }

    buildTypes {
        release {
            isMinifyEnabled = false
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    buildFeatures {
        compose = true
        buildConfig = true
    }

    testOptions {
        unitTests.isIncludeAndroidResources = true
    }
}

kotlin {
    jvmToolchain(17)
}

/** Copies the one bridge contract (`android/bridge-contract.json`) onto the unit-test classpath. */
abstract class CopyBridgeContract : DefaultTask() {
    @get:InputFile
    @get:PathSensitive(PathSensitivity.NONE)
    abstract val contract: RegularFileProperty

    @get:OutputDirectory
    abstract val outputDir: DirectoryProperty

    @TaskAction
    fun copy() {
        val out = outputDir.get().asFile
        out.mkdirs()
        contract.get().asFile.copyTo(File(out, "bridge-contract.json"), overwrite = true)
    }
}

val copyBridgeContract = tasks.register<CopyBridgeContract>("copyBridgeContract") {
    contract.set(rootProject.layout.projectDirectory.file("bridge-contract.json"))
}

androidComponents {
    onVariants { variant ->
        variant.unitTest?.sources?.resources?.addGeneratedSourceDirectory(
            copyBridgeContract,
            CopyBridgeContract::outputDir,
        )
    }
}

dependencies {
    implementation(platform(libs.compose.bom))
    implementation(libs.compose.ui)
    implementation(libs.compose.material3)
    implementation(libs.activity.compose)
    implementation(libs.core.ktx)
    implementation(libs.datastore.preferences)
    implementation(libs.okhttp)
    implementation(libs.webkit)
    implementation(libs.browser)
    implementation(libs.unifiedpush.connector)
    implementation(libs.coroutines.android)

    testImplementation(libs.junit)
    testImplementation(libs.robolectric)
    testImplementation(libs.androidx.test.core)
    testImplementation(libs.okhttp.mockwebserver)
    testImplementation(libs.coroutines.test)
    // android.jar stubs org.json in plain JVM tests (ServerProbeTest); use the real one.
    testImplementation(libs.org.json)
}
