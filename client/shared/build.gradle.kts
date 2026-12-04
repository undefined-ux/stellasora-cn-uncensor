import org.jetbrains.kotlin.gradle.dsl.JvmTarget

plugins {
    alias(libs.plugins.kotlin.multiplatform)
    alias(libs.plugins.android.kotlin.multiplatform.library)
    alias(libs.plugins.compose.multiplatform)
    alias(libs.plugins.kotlin.compose)
}

kotlin {
    android {
        namespace = "io.github.undefinedux.stellasoracncensorremover.shared"
        compileSdk = 37
        minSdk = 32

        compilerOptions {
            jvmTarget.set(JvmTarget.JVM_11)
        }
    }

    jvm("desktop") {
        compilerOptions {
            jvmTarget.set(JvmTarget.JVM_17)
        }
    }

    sourceSets {
        val commonMain = getByName("commonMain") {
            dependencies {
                implementation(libs.compose.runtime)
                implementation(libs.compose.foundation)
                implementation(libs.compose.ui)
                implementation(libs.miuix.ui)
                implementation(libs.kotlinx.coroutines.core)
            }
        }

        val jvmCommonMain = create("jvmCommonMain") {
            dependsOn(commonMain)
            dependencies {
                api(libs.okhttp)
                implementation(libs.commons.compress)
                implementation(libs.kotlinx.coroutines.core)
            }
        }

        getByName("androidMain") {
            dependsOn(jvmCommonMain)
        }

        getByName("desktopMain") {
            dependsOn(jvmCommonMain)
        }

        getByName("desktopTest") {
            dependencies {
                implementation(libs.junit)
                implementation(libs.okhttp.mockwebserver)
            }
        }
    }
}
