plugins {
    kotlin("multiplatform")
    id("com.android.kotlin.multiplatform.library")
    id("org.jetbrains.compose")
    id("org.jetbrains.kotlin.plugin.compose")
}

kotlin {
    android {
        namespace = "top.undefinedux.stella.ui"
        compileSdk = 37
        buildToolsVersion = "37.0.0"
        minSdk = 26
    }
    sourceSets.commonMain.dependencies {
        implementation("org.jetbrains.compose.runtime:runtime:1.12.2")
        implementation("org.jetbrains.compose.foundation:foundation:1.12.2")
        implementation("top.yukonga.miuix.kmp:miuix-ui:0.9.4")
    }
}
