package io.github.undefinedux.stellasoracncensorremover.proxy

import android.content.Context
import android.database.sqlite.SQLiteDatabase
import java.io.File
import java.io.IOException
import java.io.InputStream

/**
 * Loads the pre-built SQLite `assets/proxy/routes.db` from the Android APK and serves:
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
