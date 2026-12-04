package io.github.undefinedux.stellasoracncensorremover.desktop

import io.github.undefinedux.stellasoracncensorremover.proxy.GameClientConfigJson
import java.io.File
import java.io.IOException

data class WindowsGameConfigState(
    val gameDir: File? = null,
    val configFile: File? = null,
    val fileExists: Boolean = false,
    val configuredUrl: String? = null,
    val statusDetail: String = "请先选择《星塔旅人》PC 客户端安装目录（包含 StellaSora.exe 或 client_config.ini）",
)

data class WindowsGameConfigOpResult(
    val success: Boolean,
    val message: String,
    val needsDirectorySelection: Boolean = false,
)

/**
 * Direct filesystem manager for Stella Sora Windows PC `client_config.ini`.
 * Losslessly merges/removes `"LocalResServerUrl"` via [GameClientConfigJson].
 */
object WindowsGameConfigManager {
    const val CONFIG_FILE_NAME = GameClientConfigJson.CONFIG_FILE_NAME

    private val COMMON_GAME_PATHS = listOf(
        """C:\Program Files\StellaSora""",
        """C:\Program Files\Stella Sora""",
        """C:\Program Files (x86)\StellaSora""",
        """C:\Program Files (x86)\Stella Sora""",
        """D:\StellaSora""",
        """D:\Games\StellaSora""",
        """E:\StellaSora""",
        """E:\Games\StellaSora""",
    )

    fun autoDetectGameDir(): File? {
        if (!DesktopPreferences.isWindows) return null
        for (path in COMMON_GAME_PATHS) {
            val dir = File(path)
            if (isLikelyGameDir(dir)) return resolveConfigTargetDir(dir)
        }
        return null
    }

    fun resolveConfigTargetDir(selectedDir: File): File {
        // Support selecting the launcher root, game root, or PersistentData/files subdirectory
        if (File(selectedDir, CONFIG_FILE_NAME).isFile) return selectedDir
        val nestedCandidates = listOf(
            File(selectedDir, "StellaSora_Data/Persistent"),
            File(selectedDir, "StellaSora_Data"),
            File(selectedDir, "Game"),
            File(selectedDir, "files"),
        )
        for (candidate in nestedCandidates) {
            if (File(candidate, CONFIG_FILE_NAME).isFile) return candidate
        }
        return selectedDir
    }

    private fun isLikelyGameDir(dir: File): Boolean {
        if (!dir.isDirectory) return false
        return File(dir, CONFIG_FILE_NAME).isFile ||
            File(dir, "StellaSora.exe").isFile ||
            File(dir, "StellaSora_Data").isDirectory
    }

    fun readStatus(gameDirPath: String?): WindowsGameConfigState {
        val dir = gameDirPath?.trim()?.takeIf { it.isNotEmpty() }?.let(::File)
            ?: autoDetectGameDir()
        if (dir == null || !dir.isDirectory) {
            return WindowsGameConfigState()
        }
        val targetDir = resolveConfigTargetDir(dir)
        val configFile = File(targetDir, CONFIG_FILE_NAME)
        val exists = configFile.isFile
        val content = if (exists) runCatching { configFile.readText(Charsets.UTF_8) }.getOrNull() else null
        val url = GameClientConfigJson.extractLocalResServerUrl(content)
        val detail = when {
            !exists -> "目录已就绪（写入时自动新建 $CONFIG_FILE_NAME）"
            url.isNullOrEmpty() -> "文件已存在但未配置 LocalResServerUrl"
            else -> "当前已配置：$url"
        }
        return WindowsGameConfigState(
            gameDir = targetDir,
            configFile = configFile,
            fileExists = exists,
            configuredUrl = url,
            statusDetail = detail,
        )
    }

    fun writeProxyUrl(gameDirPath: String?, rawUrl: String): WindowsGameConfigOpResult {
        val normalizedUrl = try {
            GameClientConfigJson.normalizeServerUrl(rawUrl)
        } catch (e: IllegalArgumentException) {
            return WindowsGameConfigOpResult(false, e.message ?: "反代地址格式无效")
        }

        val dir = gameDirPath?.trim()?.takeIf { it.isNotEmpty() }?.let(::File)
        if (dir == null || !dir.isDirectory) {
            return WindowsGameConfigOpResult(
                success = false,
                message = "请先选择游戏目录后再写入 $CONFIG_FILE_NAME",
                needsDirectorySelection = true,
            )
        }

        val targetDir = resolveConfigTargetDir(dir)
        val configFile = File(targetDir, CONFIG_FILE_NAME)
        return try {
            val existed = configFile.isFile
            val existing = if (existed) configFile.readText(Charsets.UTF_8) else null
            val json = GameClientConfigJson.buildConfigJson(existing, normalizedUrl)
            configFile.writeText(json, Charsets.UTF_8)
            val action = if (existed) "已合并更新" else "已新建写入"
            WindowsGameConfigOpResult(true, "${action} ${configFile.absolutePath}：$normalizedUrl")
        } catch (e: IOException) {
            WindowsGameConfigOpResult(false, "写入 $CONFIG_FILE_NAME 失败（请检查目录写入权限）：${e.message}")
        }
    }

    fun clearProxyConfig(gameDirPath: String?): WindowsGameConfigOpResult {
        val dir = gameDirPath?.trim()?.takeIf { it.isNotEmpty() }?.let(::File)
        if (dir == null || !dir.isDirectory) {
            return WindowsGameConfigOpResult(
                success = false,
                message = "请先选择游戏目录后再移除配置",
                needsDirectorySelection = true,
            )
        }
        val targetDir = resolveConfigTargetDir(dir)
        val configFile = File(targetDir, CONFIG_FILE_NAME)
        if (!configFile.isFile) {
            return WindowsGameConfigOpResult(true, "$CONFIG_FILE_NAME 不存在，当前已是官方默认配置")
        }
        return try {
            val updated = GameClientConfigJson.removeLocalResServerUrl(configFile.readText(Charsets.UTF_8))
            if (updated == null) {
                configFile.delete()
            } else {
                configFile.writeText(updated, Charsets.UTF_8)
            }
            WindowsGameConfigOpResult(true, "已移除 LocalResServerUrl，恢复游戏默认服务器")
        } catch (e: IOException) {
            WindowsGameConfigOpResult(false, "清除配置失败：${e.message}")
        }
    }
}
