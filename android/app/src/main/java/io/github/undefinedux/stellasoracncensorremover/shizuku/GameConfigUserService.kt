package io.github.undefinedux.stellasoracncensorremover.shizuku

import io.github.undefinedux.stellasoracncensorremover.proxy.GameClientConfigManager
import java.io.File
import kotlin.system.exitProcess

/**
 * Shizuku UserService executed in Shizuku's privileged `shell` (UID 2000) process.
 * Strictly restricted to reading, creating/merging, and deleting only Stella Sora's `client_config.ini`.
 */
class GameConfigUserService : IGameConfigService.Stub() {

    override fun destroy() {
        exitProcess(0)
    }

    override fun fileExists(path: String?): Boolean {
        val file = validateAllowedConfigPath(path) ?: return false
        return file.isFile
    }

    override fun readText(path: String?): String? {
        val file = validateAllowedConfigPath(path) ?: return null
        if (!file.isFile) return null
        return runCatching { file.readText(Charsets.UTF_8) }.getOrNull()
    }

    override fun writeText(path: String?, content: String?): String? {
        val file = validateAllowedConfigPath(path) ?: return "路径不在允许范围内"
        if (content == null) return "写入内容为空"
        return try {
            val parent = file.parentFile
            if (parent != null && !parent.exists()) {
                parent.mkdirs()
            }
            file.writeText(content, Charsets.UTF_8)
            null
        } catch (e: Throwable) {
            e.message ?: e.javaClass.simpleName
        }
    }

    override fun deleteFile(path: String?): String? {
        val file = validateAllowedConfigPath(path) ?: return "路径不在允许范围内"
        return try {
            if (file.exists() && !file.delete()) {
                "无法删除 ${file.name}"
            } else {
                null
            }
        } catch (e: Throwable) {
            e.message ?: e.javaClass.simpleName
        }
    }

    companion object {
        internal fun validateAllowedConfigPath(path: String?): File? {
            if (path.isNullOrBlank()) return null
            val normalized = runCatching { File(path).canonicalPath }.getOrDefault(path)
            return if (
                path == GameClientConfigManager.CONFIG_FILE_PATH ||
                path == GameClientConfigManager.DISPLAY_CONFIG_PATH ||
                normalized == GameClientConfigManager.CONFIG_FILE_PATH
            ) {
                File(GameClientConfigManager.CONFIG_FILE_PATH)
            } else {
                null
            }
        }
    }
}
