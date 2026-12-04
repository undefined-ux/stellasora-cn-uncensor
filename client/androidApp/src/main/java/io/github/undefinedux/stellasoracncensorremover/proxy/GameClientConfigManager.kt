package io.github.undefinedux.stellasoracncensorremover.proxy

import android.content.Context
import android.content.Intent
import android.net.Uri
import android.provider.DocumentsContract
import io.github.undefinedux.stellasoracncensorremover.shizuku.ShizukuConfigBridge
import io.github.undefinedux.stellasoracncensorremover.shizuku.ShizukuStatus
import java.io.File
import java.io.IOException
import java.util.concurrent.TimeUnit

enum class GameConfigAccessMethod(val label: String) {
    ROOT("Root"),
    SHIZUKU("Shizuku"),
    SAF("系统目录授权"),
    DIRECT("直接读写"),
    NONE("未授权"),
}

data class GameClientConfigUiState(
    val configuredUrl: String? = null,
    val fileExists: Boolean = false,
    val accessMethod: GameConfigAccessMethod = GameConfigAccessMethod.NONE,
    val rootAvailable: Boolean = false,
    val shizukuStatus: ShizukuStatus = ShizukuStatus.NOT_RUNNING,
    val hasSafPermission: Boolean = false,
    val statusDetail: String = "点击「写入反代配置」将按需使用 Root / Shizuku / 目录授权",
)

data class GameConfigOpResult(
    val success: Boolean,
    val message: String,
    val needsShizukuPermission: Boolean = false,
    val needsSafGrant: Boolean = false,
)

/**
 * Android multi-channel reader/writer for
 * `/sdcard/Android/data/com.RoamingStar.StellaSora/files/client_config.ini`
 * supporting Root, Shizuku AIDL UserService, SAF DocumentTree URI, and Direct I/O.
 */
object GameClientConfigManager {
    const val GAME_PACKAGE = "com.RoamingStar.StellaSora"
    const val CONFIG_FILE_NAME = GameClientConfigJson.CONFIG_FILE_NAME
    const val DISPLAY_CONFIG_PATH = "/sdcard/Android/data/$GAME_PACKAGE/files/$CONFIG_FILE_NAME"
    const val CONFIG_DIR_PATH = "/storage/emulated/0/Android/data/$GAME_PACKAGE/files"
    const val CONFIG_FILE_PATH = "$CONFIG_DIR_PATH/$CONFIG_FILE_NAME"

    private const val PREFS_NAME = "game_client_config_prefs"
    private const val KEY_SAF_TREE_URI = "saf_tree_uri"
    private const val KEY_ROOT_AUTHORIZED = "root_authorized"
    private const val KEY_CUSTOM_URL = "custom_server_url"

    private val SU_CANDIDATE_PATHS = listOf(
        "/system/bin/su",
        "/system/xbin/su",
        "/sbin/su",
        "/su/bin/su",
        "/vendor/bin/su",
        "/data/local/su",
        "/data/local/bin/su",
        "/data/local/xbin/su",
    )

    fun hasSuBinary(): Boolean {
        if (SU_CANDIDATE_PATHS.any { File(it).exists() }) return true
        val pathEnv = System.getenv("PATH") ?: return false
        return pathEnv.split(':').any { dir ->
            dir.isNotEmpty() && File(dir, "su").exists()
        }
    }

    private fun isRootPreviouslyAuthorized(context: Context): Boolean =
        context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
            .getBoolean(KEY_ROOT_AUTHORIZED, false)

    private fun markRootAuthorized(context: Context, authorized: Boolean) {
        context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
            .edit()
            .putBoolean(KEY_ROOT_AUTHORIZED, authorized)
            .apply()
    }

    fun buildSafInitialUri(): Uri =
        DocumentsContract.buildDocumentUri(
            "com.android.externalstorage.documents",
            "primary:Android/data/$GAME_PACKAGE/files",
        )

    fun saveCustomUrl(context: Context, url: String) {
        context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
            .edit()
            .putString(KEY_CUSTOM_URL, url.trim())
            .apply()
    }

    fun getSavedCustomUrl(context: Context, defaultUrl: String): String {
        val saved = context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
            .getString(KEY_CUSTOM_URL, null)
            ?.trim()
        return if (saved.isNullOrEmpty()) defaultUrl else saved
    }

    fun saveSafTreeUri(context: Context, treeUri: Uri) {
        val appContext = context.applicationContext
        runCatching {
            appContext.contentResolver.takePersistableUriPermission(
                treeUri,
                Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_WRITE_URI_PERMISSION,
            )
        }
        appContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
            .edit()
            .putString(KEY_SAF_TREE_URI, treeUri.toString())
            .apply()
    }

    fun getValidSafTreeUri(context: Context): Uri? {
        val appContext = context.applicationContext
        val raw = appContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
            .getString(KEY_SAF_TREE_URI, null) ?: return null
        val uri = Uri.parse(raw)
        val granted = appContext.contentResolver.persistedUriPermissions.any {
            it.uri == uri && it.isReadPermission && it.isWritePermission
        }
        return if (granted) uri else null
    }

    fun normalizeServerUrl(rawUrl: String): String = GameClientConfigJson.normalizeServerUrl(rawUrl)

    fun buildConfigJson(existingContent: String?, serverUrl: String): String =
        GameClientConfigJson.buildConfigJson(existingContent, serverUrl)

    fun removeLocalResServerUrl(existingContent: String?): String? =
        GameClientConfigJson.removeLocalResServerUrl(existingContent)

    fun extractLocalResServerUrl(content: String?): String? =
        GameClientConfigJson.extractLocalResServerUrl(content)

    fun readStatus(context: Context): GameClientConfigUiState {
        val rootAvailable = hasSuBinary()
        val shizukuStatus = ShizukuConfigBridge.getStatus(context)
        val safUri = getValidSafTreeUri(context)
        val hasSaf = safUri != null

        if (rootAvailable && isRootPreviouslyAuthorized(context)) {
            val rootRead = readViaRoot()
            if (rootRead != null) {
                val (exists, content) = rootRead
                val url = extractLocalResServerUrl(content)
                return GameClientConfigUiState(
                    configuredUrl = url,
                    fileExists = exists,
                    accessMethod = GameConfigAccessMethod.ROOT,
                    rootAvailable = true,
                    shizukuStatus = shizukuStatus,
                    hasSafPermission = hasSaf,
                    statusDetail = formatStatusDetail(exists, url, GameConfigAccessMethod.ROOT),
                )
            }
        }

        if (shizukuStatus == ShizukuStatus.AUTHORIZED) {
            val shizukuRead = runCatching {
                ShizukuConfigBridge.withService(context) { svc ->
                    val exists = svc.fileExists(CONFIG_FILE_PATH)
                    val content = if (exists) svc.readText(CONFIG_FILE_PATH) else null
                    exists to content
                }
            }
            if (shizukuRead.isSuccess) {
                val (exists, content) = shizukuRead.getOrThrow()
                val url = extractLocalResServerUrl(content)
                return GameClientConfigUiState(
                    configuredUrl = url,
                    fileExists = exists,
                    accessMethod = GameConfigAccessMethod.SHIZUKU,
                    rootAvailable = rootAvailable,
                    shizukuStatus = shizukuStatus,
                    hasSafPermission = hasSaf,
                    statusDetail = formatStatusDetail(exists, url, GameConfigAccessMethod.SHIZUKU),
                )
            }
        }

        if (safUri != null) {
            val readResult = runCatching { readViaSaf(context, safUri) }
            if (readResult.isSuccess) {
                val content = readResult.getOrNull()
                val exists = content != null
                val url = extractLocalResServerUrl(content)
                return GameClientConfigUiState(
                    configuredUrl = url,
                    fileExists = exists,
                    accessMethod = GameConfigAccessMethod.SAF,
                    rootAvailable = rootAvailable,
                    shizukuStatus = shizukuStatus,
                    hasSafPermission = true,
                    statusDetail = formatStatusDetail(exists, url, GameConfigAccessMethod.SAF),
                )
            }
        }

        val directFile = File(CONFIG_FILE_PATH)
        val directDir = File(CONFIG_DIR_PATH)
        if (directDir.isDirectory && directDir.canWrite()) {
            val exists = directFile.isFile
            val content = if (exists) runCatching { directFile.readText(Charsets.UTF_8) }.getOrNull() else null
            val url = extractLocalResServerUrl(content)
            return GameClientConfigUiState(
                configuredUrl = url,
                fileExists = exists,
                accessMethod = GameConfigAccessMethod.DIRECT,
                rootAvailable = rootAvailable,
                shizukuStatus = shizukuStatus,
                hasSafPermission = hasSaf,
                statusDetail = formatStatusDetail(exists, url, GameConfigAccessMethod.DIRECT),
            )
        }

        val hint = when {
            rootAvailable -> "检测到 Root 环境，点击「写入反代配置」将优先尝试 Root（失败自动回退 Shizuku/SAF）"
            shizukuStatus == ShizukuStatus.UNAUTHORIZED -> "检测到 Shizuku 运行中，点击「写入反代配置」时将按需申请授权"
            shizukuStatus == ShizukuStatus.NOT_RUNNING -> "Shizuku 已安装但未启动；启动 Shizuku 或使用目录授权即可写入"
            shizukuStatus == ShizukuStatus.PRE_V11 -> "Shizuku 版本过低，请升级 Shizuku 或使用目录授权"
            shizukuStatus == ShizukuStatus.AUTHORIZED -> "Shizuku 服务连接异常，写入时将自动重连或回退目录授权"
            else -> "未检测到 Root，可启动 Shizuku 或点击「授权游戏目录 (SAF)」写入"
        }
        return GameClientConfigUiState(
            configuredUrl = null,
            fileExists = false,
            accessMethod = GameConfigAccessMethod.NONE,
            rootAvailable = rootAvailable,
            shizukuStatus = shizukuStatus,
            hasSafPermission = hasSaf,
            statusDetail = hint,
        )
    }

    fun writeProxyUrl(context: Context, rawUrl: String, skipRoot: Boolean = false): GameConfigOpResult {
        val normalizedUrl = try {
            normalizeServerUrl(rawUrl)
        } catch (e: IllegalArgumentException) {
            return GameConfigOpResult(false, e.message ?: "反代地址格式无效")
        }

        if (!skipRoot && hasSuBinary()) {
            val rootExisting = readViaRoot()
            if (rootExisting != null) {
                val (existed, existingContent) = rootExisting
                val json = buildConfigJson(existingContent, normalizedUrl)
                val err = writeViaRoot(json)
                if (err == null) {
                    markRootAuthorized(context, true)
                    val action = if (existed) "已合并更新" else "已新建写入"
                    return GameConfigOpResult(true, "已通过 Root ${action} client_config.ini：$normalizedUrl")
                }
            }
            markRootAuthorized(context, false)
        }

        val shizukuStatus = ShizukuConfigBridge.getStatus(context)
        if (shizukuStatus == ShizukuStatus.AUTHORIZED) {
            val shizukuRes = runCatching {
                ShizukuConfigBridge.withService(context) { svc ->
                    val existed = svc.fileExists(CONFIG_FILE_PATH)
                    val existing = if (existed) svc.readText(CONFIG_FILE_PATH) else null
                    val json = buildConfigJson(existing, normalizedUrl)
                    val err = svc.writeText(CONFIG_FILE_PATH, json)
                    if (err != null) throw IOException(err)
                    existed
                }
            }
            if (shizukuRes.isSuccess) {
                val action = if (shizukuRes.getOrDefault(false)) "已合并更新" else "已新建写入"
                return GameConfigOpResult(true, "已通过 Shizuku ${action} client_config.ini：$normalizedUrl")
            } else if (getValidSafTreeUri(context) == null && !File(CONFIG_DIR_PATH).canWrite()) {
                return GameConfigOpResult(false, "Shizuku 写入失败：${shizukuRes.exceptionOrNull()?.message}")
            }
        }

        val safUri = getValidSafTreeUri(context)
        if (safUri != null) {
            val safRes = runCatching {
                val existing = readViaSaf(context, safUri)
                val existed = existing != null
                val json = buildConfigJson(existing, normalizedUrl)
                writeViaSaf(context, safUri, json)
                existed
            }
            if (safRes.isSuccess) {
                val action = if (safRes.getOrDefault(false)) "已合并更新" else "已新建写入"
                return GameConfigOpResult(true, "已通过目录授权${action} client_config.ini：$normalizedUrl")
            }
        }

        val directDir = File(CONFIG_DIR_PATH)
        val directFile = File(CONFIG_FILE_PATH)
        if ((directDir.isDirectory && directDir.canWrite()) || (!directDir.exists() && directDir.mkdirs())) {
            return try {
                val existed = directFile.isFile
                val existing = if (existed) directFile.readText(Charsets.UTF_8) else null
                val json = buildConfigJson(existing, normalizedUrl)
                directFile.writeText(json, Charsets.UTF_8)
                val action = if (existed) "已合并更新" else "已新建写入"
                GameConfigOpResult(true, "${action} client_config.ini：$normalizedUrl")
            } catch (e: IOException) {
                GameConfigOpResult(
                    success = false,
                    message = "无法直接写入，请先授权 Shizuku 或游戏目录：${e.message}",
                    needsShizukuPermission = shizukuStatus == ShizukuStatus.UNAUTHORIZED,
                    needsSafGrant = shizukuStatus != ShizukuStatus.UNAUTHORIZED,
                )
            }
        }

        return if (shizukuStatus == ShizukuStatus.UNAUTHORIZED) {
            GameConfigOpResult(
                success = false,
                message = "请授予 Shizuku 权限以写入配置",
                needsShizukuPermission = true,
            )
        } else {
            GameConfigOpResult(
                success = false,
                message = "需要 Root / Shizuku 或系统目录授权才能访问 Android/data/$GAME_PACKAGE/files",
                needsSafGrant = true,
            )
        }
    }

    fun clearProxyConfig(context: Context, skipRoot: Boolean = false): GameConfigOpResult {
        if (!skipRoot && hasSuBinary()) {
            val rootExisting = readViaRoot()
            if (rootExisting != null) {
                val (exists, existingContent) = rootExisting
                if (!exists) {
                    markRootAuthorized(context, true)
                    return GameConfigOpResult(true, "client_config.ini 不存在，当前已是官方默认配置")
                }
                val updated = removeLocalResServerUrl(existingContent)
                val err = if (updated == null) deleteViaRoot() else writeViaRoot(updated)
                if (err == null) {
                    markRootAuthorized(context, true)
                    return GameConfigOpResult(true, "已通过 Root 移除 LocalResServerUrl，恢复游戏默认服务器")
                }
            }
            markRootAuthorized(context, false)
        }

        val shizukuStatus = ShizukuConfigBridge.getStatus(context)
        if (shizukuStatus == ShizukuStatus.AUTHORIZED) {
            val shizukuRes = runCatching {
                ShizukuConfigBridge.withService(context) { svc ->
                    if (!svc.fileExists(CONFIG_FILE_PATH)) {
                        return@withService "client_config.ini 不存在，当前已是官方默认配置"
                    }
                    val existing = svc.readText(CONFIG_FILE_PATH)
                    val updated = removeLocalResServerUrl(existing)
                    val err = if (updated == null) {
                        svc.deleteFile(CONFIG_FILE_PATH)
                    } else {
                        svc.writeText(CONFIG_FILE_PATH, updated)
                    }
                    if (err != null) throw IOException(err)
                    "已通过 Shizuku 移除 LocalResServerUrl，恢复游戏默认服务器"
                }
            }
            if (shizukuRes.isSuccess) {
                return GameConfigOpResult(true, shizukuRes.getOrThrow())
            } else if (getValidSafTreeUri(context) == null && !File(CONFIG_DIR_PATH).canWrite()) {
                return GameConfigOpResult(false, "Shizuku 移除失败：${shizukuRes.exceptionOrNull()?.message}")
            }
        }

        val safUri = getValidSafTreeUri(context)
        if (safUri != null) {
            val safRes = runCatching {
                val existing = readViaSaf(context, safUri)
                if (existing == null) return GameConfigOpResult(true, "client_config.ini 不存在，当前已是官方默认配置")
                val updated = removeLocalResServerUrl(existing)
                if (updated == null) {
                    deleteViaSaf(context, safUri)
                } else {
                    writeViaSaf(context, safUri, updated)
                }
            }
            if (safRes.isSuccess) {
                return GameConfigOpResult(true, "已通过目录授权移除 LocalResServerUrl，恢复游戏默认服务器")
            }
        }

        val directDir = File(CONFIG_DIR_PATH)
        val directFile = File(CONFIG_FILE_PATH)
        if (directDir.isDirectory && directDir.canWrite()) {
            return try {
                if (!directFile.isFile) {
                    return GameConfigOpResult(true, "client_config.ini 不存在，当前已是官方默认配置")
                }
                val updated = removeLocalResServerUrl(directFile.readText(Charsets.UTF_8))
                if (updated == null) {
                    directFile.delete()
                } else {
                    directFile.writeText(updated, Charsets.UTF_8)
                }
                GameConfigOpResult(true, "已移除 LocalResServerUrl，恢复游戏默认服务器")
            } catch (e: IOException) {
                GameConfigOpResult(false, "清除配置失败：${e.message}")
            }
        }

        return if (shizukuStatus == ShizukuStatus.UNAUTHORIZED) {
            GameConfigOpResult(
                success = false,
                message = "请授予 Shizuku 权限以移除配置",
                needsShizukuPermission = true,
            )
        } else {
            GameConfigOpResult(
                success = false,
                message = "需要 Root / Shizuku 或系统目录授权才能访问 Android/data/$GAME_PACKAGE/files",
                needsSafGrant = true,
            )
        }
    }

    private fun formatStatusDetail(exists: Boolean, url: String?, method: GameConfigAccessMethod): String = when {
        !exists -> "文件不存在（写入时自动新建）· ${method.label}"
        url.isNullOrEmpty() -> "文件已存在但未配置 LocalResServerUrl · ${method.label}"
        else -> "当前已配置：$url · ${method.label}"
    }

    // --- SAF implementation ---

    private fun resolveTargetDirDocId(context: Context, treeUri: Uri, createFilesDirIfMissing: Boolean): String? {
        val treeDocId = DocumentsContract.getTreeDocumentId(treeUri)
        if (treeDocId.endsWith("/$GAME_PACKAGE", ignoreCase = true)) {
            val existingFilesId = findChildDocId(context, treeUri, treeDocId, "files")
            if (existingFilesId != null) return existingFilesId
            if (!createFilesDirIfMissing) return null
            val parentDocUri = DocumentsContract.buildDocumentUriUsingTree(treeUri, treeDocId)
            val created = DocumentsContract.createDocument(
                context.contentResolver,
                parentDocUri,
                DocumentsContract.Document.MIME_TYPE_DIR,
                "files",
            ) ?: return null
            return DocumentsContract.getDocumentId(created)
        }
        return treeDocId
    }

    private fun findChildDocId(context: Context, treeUri: Uri, parentDocId: String, fileName: String): String? {
        val resolver = context.contentResolver
        val childrenUri = DocumentsContract.buildChildDocumentsUriUsingTree(treeUri, parentDocId)
        val projection = arrayOf(
            DocumentsContract.Document.COLUMN_DOCUMENT_ID,
            DocumentsContract.Document.COLUMN_DISPLAY_NAME,
        )
        resolver.query(childrenUri, projection, null, null, null)?.use { cursor ->
            while (cursor.moveToNext()) {
                val docId = cursor.getString(0)
                val name = cursor.getString(1)
                if (name == fileName) {
                    return docId
                }
            }
        }
        return null
    }

    private fun findSafChildDocUri(context: Context, treeUri: Uri, fileName: String): Uri? {
        val dirDocId = resolveTargetDirDocId(context, treeUri, createFilesDirIfMissing = false) ?: return null
        val childDocId = findChildDocId(context, treeUri, dirDocId, fileName) ?: return null
        return DocumentsContract.buildDocumentUriUsingTree(treeUri, childDocId)
    }

    private fun readViaSaf(context: Context, treeUri: Uri): String? {
        val docUri = findSafChildDocUri(context, treeUri, CONFIG_FILE_NAME) ?: return null
        return context.contentResolver.openInputStream(docUri)?.use { it.bufferedReader(Charsets.UTF_8).readText() }
    }

    private fun writeViaSaf(context: Context, treeUri: Uri, content: String) {
        val resolver = context.contentResolver
        val dirDocId = resolveTargetDirDocId(context, treeUri, createFilesDirIfMissing = true)
            ?: throw IOException("无法定位或创建 files 目录")
        val existingChildId = findChildDocId(context, treeUri, dirDocId, CONFIG_FILE_NAME)
        val targetUri = if (existingChildId != null) {
            DocumentsContract.buildDocumentUriUsingTree(treeUri, existingChildId)
        } else {
            val parentDocUri = DocumentsContract.buildDocumentUriUsingTree(treeUri, dirDocId)
            DocumentsContract.createDocument(resolver, parentDocUri, "application/x-ini", CONFIG_FILE_NAME)
                ?: throw IOException("无法通过 SAF 创建 $CONFIG_FILE_NAME")
        }
        resolver.openOutputStream(targetUri, "wt")?.use { out ->
            out.write(content.toByteArray(Charsets.UTF_8))
            out.flush()
        } ?: throw IOException("无法打开 SAF 输出流")
    }

    private fun deleteViaSaf(context: Context, treeUri: Uri) {
        val docUri = findSafChildDocUri(context, treeUri, CONFIG_FILE_NAME) ?: return
        DocumentsContract.deleteDocument(context.contentResolver, docUri)
    }

    // --- Root (`su`) implementation ---

    private fun readViaRoot(): Pair<Boolean, String?>? {
        val script = """
            if [ -f "$CONFIG_FILE_PATH" ]; then
                echo "__EXISTS__"
                cat "$CONFIG_FILE_PATH"
            else
                echo "__ABSENT__"
            fi
        """.trimIndent()
        val res = runSu(script, stdinBytes = null) ?: return null
        if (res.exitCode != 0) return null
        val out = res.stdout
        return when {
            out.startsWith("__EXISTS__\n") -> true to out.removePrefix("__EXISTS__\n")
            out.startsWith("__EXISTS__") -> true to out.removePrefix("__EXISTS__")
            out.startsWith("__ABSENT__") -> false to null
            else -> null
        }
    }

    private fun writeViaRoot(content: String): String? {
        val script = """
            mkdir -p "$CONFIG_DIR_PATH" && cat > "$CONFIG_FILE_PATH" && chmod 0660 "$CONFIG_FILE_PATH" 2>/dev/null || true
            test -f "$CONFIG_FILE_PATH"
        """.trimIndent()
        val res = runSu(script, stdinBytes = content.toByteArray(Charsets.UTF_8))
            ?: return "su 不可用或权限被拒绝"
        return if (res.exitCode == 0) null else res.stderr.ifBlank { "exit=${res.exitCode}" }
    }

    private fun deleteViaRoot(): String? {
        val script = """rm -f "$CONFIG_FILE_PATH""""
        val res = runSu(script, stdinBytes = null)
            ?: return "su 不可用或权限被拒绝"
        return if (res.exitCode == 0) null else res.stderr.ifBlank { "exit=${res.exitCode}" }
    }

    private data class SuResult(val exitCode: Int, val stdout: String, val stderr: String)

    private fun runSu(script: String, stdinBytes: ByteArray?): SuResult? {
        return try {
            val process = ProcessBuilder("su", "-c", script).start()
            if (stdinBytes != null) {
                process.outputStream.use {
                    it.write(stdinBytes)
                    it.flush()
                }
            } else {
                process.outputStream.close()
            }
            val finished = process.waitFor(8, TimeUnit.SECONDS)
            if (!finished) {
                process.destroyForcibly()
                return null
            }
            val stdout = process.inputStream.bufferedReader(Charsets.UTF_8).readText()
            val stderr = process.errorStream.bufferedReader(Charsets.UTF_8).readText()
            SuResult(process.exitValue(), stdout, stderr)
        } catch (_: Throwable) {
            null
        }
    }
}
