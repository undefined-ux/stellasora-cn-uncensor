package io.github.undefinedux.stellasoracncensorremover.desktop

import io.github.undefinedux.stellasoracncensorremover.proxy.ProxyConfig
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.util.Properties

data class DesktopSettings(
    val customServerUrl: String = ProxyConfig().localBaseUrl,
    val gameDirPath: String = "",
    val customPatchDirPath: String = "",
    val minimizeToTrayOnClose: Boolean = true,
    val autoStartProxyOnLaunch: Boolean = true,
    val autoStartOnLogin: Boolean = false,
)

object DesktopPreferences {
    private const val APP_DIR_NAME = "StellaSoraCNUncensor"
    private const val SETTINGS_FILE = "settings.properties"

    val isWindows: Boolean
        get() = System.getProperty("os.name").orEmpty().contains("win", ignoreCase = true)

    fun configDir(): File {
        val base = if (isWindows) {
            System.getenv("APPDATA")?.takeIf { it.isNotBlank() }
                ?: File(System.getProperty("user.home"), "AppData/Roaming").path
        } else {
            System.getenv("XDG_CONFIG_HOME")?.takeIf { it.isNotBlank() }
                ?: File(System.getProperty("user.home"), ".config").path
        }
        return File(base, APP_DIR_NAME).apply { mkdirs() }
    }

    fun dataDir(): File {
        val base = if (isWindows) {
            System.getenv("LOCALAPPDATA")?.takeIf { it.isNotBlank() }
                ?: File(System.getProperty("user.home"), "AppData/Local").path
        } else {
            System.getenv("XDG_DATA_HOME")?.takeIf { it.isNotBlank() }
                ?: File(System.getProperty("user.home"), ".local/share").path
        }
        return File(base, APP_DIR_NAME).apply { mkdirs() }
    }

    fun defaultUserPatchDir(platformCode: String = "win"): File =
        File(dataDir(), "patches/$platformCode")

    fun overlayCacheDir(platformCode: String = "win"): File =
        File(dataDir(), "overlay_cache/$platformCode").apply { mkdirs() }

    private fun settingsFile(): File = File(configDir(), SETTINGS_FILE)

    fun load(): DesktopSettings {
        val file = settingsFile()
        if (!file.isFile) return DesktopSettings()
        val props = Properties()
        runCatching {
            FileInputStream(file).use { props.load(it.reader(Charsets.UTF_8)) }
        }
        return DesktopSettings(
            customServerUrl = props.getProperty("customServerUrl")?.trim()?.takeIf { it.isNotEmpty() }
                ?: ProxyConfig().localBaseUrl,
            gameDirPath = props.getProperty("gameDirPath")?.trim().orEmpty(),
            customPatchDirPath = props.getProperty("customPatchDirPath")?.trim().orEmpty(),
            minimizeToTrayOnClose = props.getProperty("minimizeToTrayOnClose")?.toBooleanStrictOrNull() ?: true,
            autoStartProxyOnLaunch = props.getProperty("autoStartProxyOnLaunch")?.toBooleanStrictOrNull() ?: true,
            autoStartOnLogin = props.getProperty("autoStartOnLogin")?.toBooleanStrictOrNull() ?: false,
        )
    }

    fun save(settings: DesktopSettings) {
        val props = Properties().apply {
            setProperty("customServerUrl", settings.customServerUrl.trim())
            setProperty("gameDirPath", settings.gameDirPath.trim())
            setProperty("customPatchDirPath", settings.customPatchDirPath.trim())
            setProperty("minimizeToTrayOnClose", settings.minimizeToTrayOnClose.toString())
            setProperty("autoStartProxyOnLaunch", settings.autoStartProxyOnLaunch.toString())
            setProperty("autoStartOnLogin", settings.autoStartOnLogin.toString())
        }
        val file = settingsFile()
        file.parentFile?.mkdirs()
        runCatching {
            FileOutputStream(file).use { out ->
                props.store(out.writer(Charsets.UTF_8), "Stella Sora CN Uncensor Desktop Settings")
            }
        }
    }
}
