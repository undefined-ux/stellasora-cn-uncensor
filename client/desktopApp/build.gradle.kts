import org.jetbrains.compose.desktop.application.dsl.TargetFormat
import org.jetbrains.kotlin.gradle.dsl.JvmTarget

plugins {
    alias(libs.plugins.kotlin.jvm)
    alias(libs.plugins.compose.multiplatform)
    alias(libs.plugins.kotlin.compose)
}

val appVersionName = providers.environmentVariable("APP_VERSION_NAME")
    .orNull
    ?.trim()
    ?.removePrefix("v")
    ?.takeIf { it.isNotBlank() }
    ?: "1.0.0"

// Compose Desktop MSI/EXE packaging requires strictly 3 numeric segments: MAJOR.MINOR.PATCH (MAJOR >= 1)
val rawVersionSegments = Regex("""^\d+(?:\.\d+){0,2}""")
    .find(appVersionName)
    ?.value
    ?.split(".")
    .orEmpty()
val packageNumericVersion = listOf(
    rawVersionSegments.getOrElse(0) { "1" }.toIntOrNull()?.coerceAtLeast(1)?.toString() ?: "1",
    rawVersionSegments.getOrElse(1) { "0" }.toIntOrNull()?.coerceIn(0, 255)?.toString() ?: "0",
    rawVersionSegments.getOrElse(2) { "0" }.toIntOrNull()?.coerceIn(0, 65535)?.toString() ?: "0",
).joinToString(".")

java {
    sourceCompatibility = JavaVersion.VERSION_17
    targetCompatibility = JavaVersion.VERSION_17
}

kotlin {
    compilerOptions {
        jvmTarget.set(JvmTarget.JVM_17)
    }
}

dependencies {
    implementation(project(":shared"))
    implementation(compose.desktop.currentOs)
    implementation(libs.compose.runtime)
    implementation(libs.compose.foundation)
    implementation(libs.compose.ui)
    implementation(libs.miuix.ui)
    implementation(libs.kotlinx.coroutines.core)
    implementation(libs.kotlinx.coroutines.swing)
    implementation(libs.okhttp)
    implementation(libs.sqlite.jdbc)
    testImplementation(libs.junit)
    testImplementation(libs.okhttp.mockwebserver)
}

tasks.withType<Test>().configureEach {
    testLogging {
        events("failed")
        showExceptions = true
        showCauses = true
        showStackTraces = true
    }
}

compose.desktop {
    application {
        mainClass = "io.github.undefinedux.stellasoracncensorremover.desktop.MainKt"

        nativeDistributions {
            targetFormats(TargetFormat.Msi, TargetFormat.Exe, TargetFormat.Deb)
            packageName = "StellaSoraCNUncensor"
            packageVersion = packageNumericVersion
            description = "Stella Sora CN Uncensor Local Reverse Proxy Client"
            vendor = "undefined-ux"

            // Required JDK modules for OkHttp TLS, SQLite JDBC, AWT Tray & FileDialog, and crypto
            modules(
                "java.desktop",
                "java.instrument",
                "java.logging",
                "java.naming",
                "java.sql",
                "jdk.crypto.ec",
                "jdk.unsupported",
            )

            windows {
                menuGroup = "Stella Sora CN Uncensor"
                shortcut = true
                perUserInstall = true
                upgradeUuid = "8f4a7c2d-9b13-4e6a-a512-7d3e9f1b4c80"
            }
        }
    }
}
