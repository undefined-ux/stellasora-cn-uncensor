plugins {
    alias(libs.plugins.android.application)
    alias(libs.plugins.kotlin.compose)
}

android {
    namespace = "io.github.undefinedux.stellasoracncensorremover"
    compileSdk {
        version = release(37)
    }

    defaultConfig {
        applicationId = "io.github.undefinedux.stellasoracncensorremover"
        minSdk = 32
        targetSdk = 37
        versionCode = providers.environmentVariable("APP_VERSION_CODE").orNull?.toIntOrNull() ?: 1
        versionName = providers.environmentVariable("APP_VERSION_NAME").orNull?.takeIf { it.isNotBlank() } ?: "1.0"

        testInstrumentationRunner = "androidx.test.runner.AndroidJUnitRunner"
    }

    val releaseCertPath = providers.environmentVariable("ANDROID_APK_RELEASE_CERT_PATH").orNull
    val releaseCertAlias = providers.environmentVariable("ANDROID_APK_RELEASE_CERT_ALIAS").orNull
    val releaseCertPassword = providers.environmentVariable("ANDROID_APK_RELEASE_CERT_PASSWORD").orNull
    val hasReleaseSigning = !releaseCertPath.isNullOrBlank() &&
        !releaseCertAlias.isNullOrBlank() &&
        !releaseCertPassword.isNullOrBlank()

    signingConfigs {
        if (hasReleaseSigning) {
            create("release") {
                storeFile = file(releaseCertPath!!)
                storePassword = releaseCertPassword
                keyAlias = releaseCertAlias
                keyPassword = releaseCertPassword
            }
        }
    }

    buildTypes {
        release {
            if (hasReleaseSigning) {
                signingConfig = signingConfigs.getByName("release")
            }
            optimization {
                enable = true
                packageScope = setOf("androidx.**", "kotlin.**", "kotlinx.**")
            }
        }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_11
        targetCompatibility = JavaVersion.VERSION_11
    }
    buildFeatures {
        compose = true
        aidl = true
    }
    androidResources {
        noCompress += listOf("unity3d", "db", "sspatch")
    }
}

dependencies {
    implementation(platform(libs.androidx.compose.bom))
    implementation(libs.androidx.activity.compose)
    implementation(libs.androidx.compose.ui)
    implementation(libs.androidx.compose.ui.graphics)
    implementation(libs.androidx.compose.ui.tooling.preview)
    implementation(libs.androidx.core.ktx)
    implementation(libs.androidx.lifecycle.runtime.ktx)
    implementation(libs.kotlinx.coroutines.android)
    implementation(libs.miuix.ui)
    implementation(libs.okhttp)
    implementation(libs.commons.compress)
    implementation(libs.shizuku.api)
    implementation(libs.shizuku.provider)
    testImplementation(libs.junit)
    testImplementation(libs.okhttp.mockwebserver)
    androidTestImplementation(platform(libs.androidx.compose.bom))
    androidTestImplementation(libs.androidx.compose.ui.test.junit4)
    androidTestImplementation(libs.androidx.espresso.core)
    androidTestImplementation(libs.androidx.junit)
    debugImplementation(libs.androidx.compose.ui.test.manifest)
    debugImplementation(libs.androidx.compose.ui.tooling)
}