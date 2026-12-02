package io.github.undefinedux.stellasoracncensorremover.proxy

import android.content.Context
import android.database.sqlite.SQLiteDatabase
import java.io.File
import java.io.IOException
import java.io.InputStream

enum class RouteAction {
    ALIAS,
    LOCAL,
    DELTA,
}

data class BaseChainStep(
    val op: String,
    val region: String,
    val file: String,
    val url: String,
    val md5: String,
    val targetMd5: String,
)

data class ProxyRouteEntry(
    val filename: String,
    val action: RouteAction,
    val strategy: String,
    val layer: String,
    val requestPath: String,
    val cnRequestPath: String,
    val proxyTarget: String,
    val officialMd5: String,
    val officialSize: Long,
    val officialCrc: String,
    val targetMd5: String,
    val targetSha256: String,
    val targetSize: Long,
    val targetCrc: String,
    val baseChain: List<BaseChainStep> = emptyList(),
)

data class LocalAssetPayload(
    val size: Long,
    val openStream: () -> InputStream,
)

interface ProxyRouteStore {
    val routesByFilename: Map<String, ProxyRouteEntry>
    val meta: Map<String, String>
    val cacheDir: File?
    fun openLocalAsset(entry: ProxyRouteEntry): LocalAssetPayload?
    fun openDeltaPatch(entry: ProxyRouteEntry): InputStream?
}

class InMemoryProxyRouteStore(
    override val routesByFilename: Map<String, ProxyRouteEntry>,
    private val localBytes: Map<String, ByteArray> = emptyMap(),
    private val deltaBytes: Map<String, ByteArray> = emptyMap(),
    override val cacheDir: File? = null,
    override val meta: Map<String, String> = emptyMap(),
) : ProxyRouteStore {
    override fun openLocalAsset(entry: ProxyRouteEntry): LocalAssetPayload? {
        val bytes = localBytes[entry.proxyTarget] ?: localBytes[entry.filename] ?: return null
        return LocalAssetPayload(size = bytes.size.toLong()) { bytes.inputStream() }
    }

    override fun openDeltaPatch(entry: ProxyRouteEntry): InputStream? {
        val bytes = deltaBytes[entry.proxyTarget] ?: deltaBytes[entry.filename] ?: return null
        return bytes.inputStream()
    }
}

/**
 * Pure-Kotlin lightweight parser for the `baseChain` array stored in `routes.recipe_json`,
 * avoiding `org.json` stubs in JVM unit tests.
 */
internal fun parseBaseChainFromRecipeJson(recipeJson: String): List<BaseChainStep> {
    val keyIdx = recipeJson.indexOf("\"baseChain\"")
    if (keyIdx < 0) return emptyList()
    val arrStart = recipeJson.indexOf('[', keyIdx)
    if (arrStart < 0) return emptyList()
    val arrEnd = findMatchingBracket(recipeJson, arrStart, '[', ']')
    if (arrEnd <= arrStart) return emptyList()

    val steps = mutableListOf<BaseChainStep>()
    var pos = arrStart + 1
    while (pos < arrEnd) {
        val objStart = recipeJson.indexOf('{', pos)
        if (objStart < 0 || objStart >= arrEnd) break
        val objEnd = findMatchingBracket(recipeJson, objStart, '{', '}')
        if (objEnd <= objStart || objEnd > arrEnd) break
        val objText = recipeJson.substring(objStart, objEnd + 1)
        val fields = parseFlatJsonStringMap(objText)
        val op = fields["op"]
        val url = fields["url"]
        if (!op.isNullOrEmpty() && !url.isNullOrEmpty()) {
            steps.add(
                BaseChainStep(
                    op = op,
                    region = fields["region"].orEmpty(),
                    file = fields["file"].orEmpty(),
                    url = url,
                    md5 = fields["md5"].orEmpty().lowercase(),
                    targetMd5 = fields["targetMd5"].orEmpty().lowercase(),
                ),
            )
        }
        pos = objEnd + 1
    }
    return steps
}

private fun findMatchingBracket(text: String, openPos: Int, openChar: Char, closeChar: Char): Int {
    var depth = 0
    var inString = false
    var escaped = false
    for (i in openPos until text.length) {
        val c = text[i]
        if (inString) {
            if (escaped) {
                escaped = false
            } else if (c == '\\') {
                escaped = true
            } else if (c == '"') {
                inString = false
            }
            continue
        }
        when (c) {
            '"' -> inString = true
            openChar -> depth++
            closeChar -> {
                depth--
                if (depth == 0) return i
            }
        }
    }
    return -1
}

private fun parseFlatJsonStringMap(objText: String): Map<String, String> {
    val result = linkedMapOf<String, String>()
    var i = 0
    val n = objText.length
    fun readQuoted(): String? {
        while (i < n && objText[i] != '"') i++
        if (i >= n) return null
        i++ // skip opening quote
        val sb = StringBuilder()
        while (i < n) {
            val c = objText[i++]
            if (c == '\\' && i < n) {
                val esc = objText[i++]
                when (esc) {
                    '"', '\\', '/' -> sb.append(esc)
                    'n' -> sb.append('\n')
                    'r' -> sb.append('\r')
                    't' -> sb.append('\t')
                    else -> sb.append(esc)
                }
            } else if (c == '"') {
                return sb.toString()
            } else {
                sb.append(c)
            }
        }
        return null
    }
    while (i < n) {
        val key = readQuoted() ?: break
        while (i < n && objText[i] != ':') i++
        if (i >= n) break
        i++ // skip ':'
        while (i < n && objText[i].isWhitespace()) i++
        if (i < n && objText[i] == '"') {
            val value = readQuoted() ?: break
            result[key] = value
        }
    }
    return result
}

/**
 * Loads the pre-built SQLite `assets/proxy/routes.db` and serves:
 * - `ALIAS` routes directly from verified International CDN URLs
 * - `LOCAL` full UnityFS overlays from `assets/proxy/overlays/...`
 * - `DELTA` compact `SSPATCH1` patches from `assets/proxy/deltas/...` (synthesized on-device & cached)
 */
class AssetBackedProxyRouteStore private constructor(
    private val context: Context,
    override val meta: Map<String, String>,
    override val routesByFilename: Map<String, ProxyRouteEntry>,
    override val cacheDir: File,
) : ProxyRouteStore {

    override fun openLocalAsset(entry: ProxyRouteEntry): LocalAssetPayload? {
        if (entry.action != RouteAction.LOCAL) return null
        val assetPath = "$ASSET_ROOT/${entry.proxyTarget.trimStart('/')}"
        return try {
            val afd = context.assets.openFd(assetPath)
            val length = afd.length
            afd.close()
            LocalAssetPayload(size = length) {
                context.assets.openFd(assetPath).createInputStream()
            }
        } catch (_: IOException) {
            runCatching {
                context.assets.open(assetPath).use { it.available() }
                LocalAssetPayload(size = entry.targetSize) {
                    context.assets.open(assetPath)
                }
            }.getOrNull()
        }
    }

    override fun openDeltaPatch(entry: ProxyRouteEntry): InputStream? {
        if (entry.action != RouteAction.DELTA) return null
        val assetPath = "$ASSET_ROOT/${entry.proxyTarget.trimStart('/')}"
        return runCatching { context.assets.open(assetPath) }.getOrNull()
    }

    companion object {
        private const val ASSET_ROOT = "proxy"
        private const val ASSET_DB_PATH = "$ASSET_ROOT/routes.db"
        private const val LOCAL_DB_NAME = "proxy_routes_v1.db"
        private const val OVERLAY_CACHE_DIR = "overlay_cache"

        fun loadOrNull(context: Context, eventSink: ProxyEventSink? = null): AssetBackedProxyRouteStore? {
            val appContext = context.applicationContext
            val hasDb = runCatching {
                appContext.assets.open(ASSET_DB_PATH).use { true }
            }.getOrDefault(false)
            if (!hasDb) return null

            return try {
                val dbFile = extractDbToNoBackupDir(appContext)
                val cacheDir = File(appContext.noBackupFilesDir ?: appContext.filesDir, OVERLAY_CACHE_DIR).apply {
                    mkdirs()
                }
                val meta = mutableMapOf<String, String>()
                val routes = linkedMapOf<String, ProxyRouteEntry>()

                SQLiteDatabase.openDatabase(dbFile.absolutePath, null, SQLiteDatabase.OPEN_READONLY).use { db ->
                    db.rawQuery("SELECT key, value FROM meta", null).use { cursor ->
                        while (cursor.moveToNext()) {
                            meta[cursor.getString(0)] = cursor.getString(1)
                        }
                    }
                    db.rawQuery(
                        """
                        SELECT filename, action, strategy, layer, request_path, cn_request_path,
                               proxy_target, official_md5, official_size, official_crc,
                               target_md5, target_sha256, target_size, target_crc, recipe_json
                        FROM routes
                        """.trimIndent(),
                        null,
                    ).use { cursor ->
                        while (cursor.moveToNext()) {
                            val action = when (cursor.getString(1).lowercase()) {
                                "alias" -> RouteAction.ALIAS
                                "local" -> RouteAction.LOCAL
                                "delta" -> RouteAction.DELTA
                                else -> continue
                            }
                            val recipeJson = cursor.getString(14).orEmpty()
                            val baseChain = if (action == RouteAction.DELTA) {
                                parseBaseChainFromRecipeJson(recipeJson)
                            } else {
                                emptyList()
                            }
                            val entry = ProxyRouteEntry(
                                filename = cursor.getString(0),
                                action = action,
                                strategy = cursor.getString(2),
                                layer = cursor.getString(3),
                                requestPath = cursor.getString(4),
                                cnRequestPath = cursor.getString(5),
                                proxyTarget = cursor.getString(6),
                                officialMd5 = cursor.getString(7),
                                officialSize = cursor.getLong(8),
                                officialCrc = cursor.getString(9),
                                targetMd5 = cursor.getString(10),
                                targetSha256 = cursor.getString(11),
                                targetSize = cursor.getLong(12),
                                targetCrc = cursor.getString(13),
                                baseChain = baseChain,
                            )
                            routes[entry.filename] = entry
                        }
                    }
                }

                val aliasCount = routes.values.count { it.action == RouteAction.ALIAS }
                val deltaCount = routes.values.count { it.action == RouteAction.DELTA }
                val localCount = routes.values.count { it.action == RouteAction.LOCAL }
                eventSink?.onInfo(
                    "已加载内置反代规则库 (${routes.size} 条: alias=$aliasCount, delta=$deltaCount, local=$localCount, " +
                        "GAME_VER=${meta["cn_game_ver"].orEmpty()}, RES_VER=${meta["cn_latest_res_ver"].orEmpty()})"
                )
                AssetBackedProxyRouteStore(appContext, meta, routes, cacheDir)
            } catch (e: Exception) {
                eventSink?.onWarn("加载内置 routes.db 失败，回退动态路由: ${e.message}")
                null
            }
        }

        private fun extractDbToNoBackupDir(context: Context): File {
            val targetDir = context.noBackupFilesDir ?: context.filesDir
            val dbFile = File(targetDir, LOCAL_DB_NAME)
            val tmpFile = File(targetDir, "$LOCAL_DB_NAME.tmp")
            val assetBytes = context.assets.open(ASSET_DB_PATH).use { it.readBytes() }
            if (dbFile.isFile && dbFile.length() == assetBytes.size.toLong() && dbFile.readBytes().contentEquals(assetBytes)) {
                return dbFile
            }
            tmpFile.writeBytes(assetBytes)
            if (dbFile.exists()) dbFile.delete()
            if (!tmpFile.renameTo(dbFile)) {
                dbFile.writeBytes(assetBytes)
                tmpFile.delete()
            }
            return dbFile
        }
    }
}
