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

/** Copies one file onto the unit-test classpath under [fileName]. */
abstract class CopyTestResource : DefaultTask() {
    @get:InputFile
    @get:PathSensitive(PathSensitivity.NONE)
    abstract val source: RegularFileProperty

    @get:Input
    abstract val fileName: Property<String>

    @get:OutputDirectory
    abstract val outputDir: DirectoryProperty

    @TaskAction
    fun copy() {
        val out = outputDir.get().asFile
        out.mkdirs()
        source.get().asFile.copyTo(File(out, fileName.get()), overwrite = true)
    }
}

/** The one bridge contract (`android/bridge-contract.json`). */
val copyBridgeContract = tasks.register<CopyTestResource>("copyBridgeContract") {
    source.set(rootProject.layout.projectDirectory.file("bridge-contract.json"))
    fileName.set("bridge-contract.json")
}

androidComponents {
    onVariants { variant ->
        variant.unitTest?.sources?.resources?.addGeneratedSourceDirectory(
            copyBridgeContract,
            CopyTestResource::outputDir,
        )
        // The variant's merged manifest (libraries included), for the exported-component audit.
        val copyManifest = tasks.register<CopyTestResource>("copy${variant.name.replaceFirstChar(Char::titlecase)}MergedManifest") {
            source.set(variant.artifacts.get(com.android.build.api.artifact.SingleArtifact.MERGED_MANIFEST))
            fileName.set("merged-AndroidManifest.xml")
        }
        variant.unitTest?.sources?.resources?.addGeneratedSourceDirectory(copyManifest, CopyTestResource::outputDir)
    }
}

// Robolectric would otherwise download android-all-instrumented from Maven Central at test time through
// its own retry-less fetcher (#3656). Resolve it through Gradle (retried, cached) and run Robolectric offline.
val robolectricAndroidAll by configurations.creating {
    isCanBeConsumed = false
    isTransitive = false
}

val syncRobolectricJars = tasks.register<Sync>("syncRobolectricJars") {
    from(robolectricAndroidAll)
    into(layout.buildDirectory.dir("robolectric-deps"))
}

tasks.withType<Test>().configureEach {
    dependsOn(syncRobolectricJars)
    systemProperty("robolectric.offline", "true")
    systemProperty("robolectric.dependency.dir", syncRobolectricJars.get().destinationDir.absolutePath)
}

dependencies {
    robolectricAndroidAll(libs.robolectric.android.all)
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
    implementation(libs.glance.appwidget)
    implementation(libs.work.runtime.ktx)

    testImplementation(libs.junit)
    testImplementation(libs.robolectric)
    testImplementation(libs.androidx.test.core)
    testImplementation(libs.okhttp.mockwebserver)
    testImplementation(libs.coroutines.test)
    testImplementation(libs.work.testing)
    testImplementation(libs.glance.appwidget.testing)
    // android.jar stubs org.json in plain JVM tests (ServerProbeTest); use the real one.
    testImplementation(libs.org.json)
}
