package io.github.undefinedux.stellasoracncensorremover.desktop

import java.io.File
import java.util.concurrent.TimeUnit

/**
 * Manages Windows login autostart via `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`.
 * Safely no-ops with a clear message on non-Windows OS or unpackaged dev runs.
 */
object WindowsAutoStartManager {
    private const val REG_KEY = """HKCU\Software\Microsoft\Windows\CurrentVersion\Run"""
    private const val VALUE_NAME = "StellaSoraCNUncensor"

    fun resolveExecutablePath(): String? {
        val appPath = System.getProperty("jpackage.app-path")?.takeIf { it.isNotBlank() }
        if (appPath != null && File(appPath).isFile) return appPath
        return null
    }

    fun setEnabled(enabled: Boolean): Pair<Boolean, String> {
        if (!DesktopPreferences.isWindows) {
            return false to "开机自启仅在 Windows 打包版本下生效"
        }
        val exePath = resolveExecutablePath()
        if (enabled && exePath == null) {
            return false to "当前为开发运行模式，打包为 Windows 安装包后可启用开机自启"
        }

        val cmd = if (enabled) {
            listOf("reg", "add", REG_KEY, "/v", VALUE_NAME, "/t", "REG_SZ", "/d", "\"$exePath\"", "/f")
        } else {
            listOf("reg", "delete", REG_KEY, "/v", VALUE_NAME, "/f")
        }
        return try {
            val process = ProcessBuilder(cmd).redirectErrorStream(true).start()
            val finished = process.waitFor(5, TimeUnit.SECONDS)
            if (!finished) {
                process.destroyForcibly()
                return false to "修改 Windows 注册表超时"
            }
            val code = process.exitValue()
            if (code == 0 || !enabled) {
                true to if (enabled) "已开启 Windows 开机自启" else "已关闭 Windows 开机自启"
            } else {
                val out = process.inputStream.bufferedReader().readText().trim()
                false to "设置开机自启失败：$out"
            }
        } catch (e: Throwable) {
            false to "无法调用 Windows 注册表工具：${e.message}"
        }
    }
}
