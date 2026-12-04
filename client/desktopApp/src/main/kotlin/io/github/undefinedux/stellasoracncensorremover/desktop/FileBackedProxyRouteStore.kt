package io.github.undefinedux.stellasoracncensorremover.desktop

import io.github.undefinedux.stellasoracncensorremover.proxy.CdnPlatform
import io.github.undefinedux.stellasoracncensorremover.proxy.LocalAssetPayload
import io.github.undefinedux.stellasoracncensorremover.proxy.ProxyEventSink
import io.github.undefinedux.stellasoracncensorremover.proxy.ProxyRouteEntry
import io.github.undefinedux.stellasoracncensorremover.proxy.ProxyRouteStore
import io.github.undefinedux.stellasoracncensorremover.proxy.RouteAction
import io.github.undefinedux.stellasoracncensorremover.proxy.parseBaseChainFromRecipeJson
import java.io.File
import java.io.FileInputStream
import java.io.InputStream
import java.sql.DriverManager

enum class PatchSourceKind(val label: String) {
    EXTERNAL_CUSTOM("外置指定目录"),
    EXTERNAL_PORTABLE("程序同级目录"),
    EXTERNAL_USER_DATA("用户数据目录"),
    BUNDLED("程序内置差分"),
    DYNAMIC_ONLY("动态路由（无本地规则库）"),
}

data class PatchSourceSummary(
    val kind: PatchSourceKind,
    val location: String,
    val routeCount: Int = 0,
    val aliasCount: Int = 0,
    val deltaCount: Int = 0,
    val localCount: Int = 0,
    val gameVer: String = "",
    val resVer: String = "",
)

/**
 * Desktop/Windows [ProxyRouteStore] backed by `sqlite-jdbc`, supporting dual-source resolution:
 * 1. External custom directory (user-selected)
 * 2. Portable executable-adjacent `proxy/<platform>/` (or `proxy/`) directory
 * 3. User data directory (`%LOCALAPPDATA%/StellaSoraCNUncensor/patches/<platform>/`)
 * 4. Bundled classpath resources (`/proxy/<platform>/routes.db` + `deltas/...`)
 */
class FileBackedProxyRouteStore private constructor(
    val sourceKind: PatchSourceKind,
    val sourceLocation: String,
    private val externalRootDir: File?,
    private val bundledResourcePrefix: String?,
    private val classLoader: ClassLoader,
    override val meta: Map<String, String>,
    override val routesByFilename: Map<String, ProxyRouteEntry>,
    override val cacheDir: File,
) : ProxyRouteStore {

    fun toSummary(): PatchSourceSummary = PatchSourceSummary(
        kind = sourceKind,
        location = sourceLocation,
        routeCount = routesByFilename.size,
        aliasCount = routesByFilename.values.count { it.action == RouteAction.ALIAS },
        deltaCount = routesByFilename.values.count { it.action == RouteAction.DELTA },
        localCount = routesByFilename.values.count { it.action == RouteAction.LOCAL },
        gameVer = meta["cn_game_ver"].orEmpty(),
        resVer = meta["cn_latest_res_ver"].orEmpty(),
    )

    override fun openLocalAsset(entry: ProxyRouteEntry): LocalAssetPayload? {
        if (entry.action != RouteAction.LOCAL) return null
        val rel = entry.proxyTarget.trimStart('/')
        if (externalRootDir != null) {
            val file = File(externalRootDir, rel)
            if (!file.isFile) return null
            return LocalAssetPayload(size = file.length()) { FileInputStream(file) }
        }
        val prefix = bundledResourcePrefix ?: return null
        val resourcePath = "$prefix/$rel"
        if (classLoader.getResource(resourcePath) == null) return null
        return LocalAssetPayload(size = entry.targetSize) {
            classLoader.getResourceAsStream(resourcePath)
                ?: throw IllegalStateException("Missing bundled resource: $resourcePath")
        }
    }

    override fun openDeltaPatch(entry: ProxyRouteEntry): InputStream? {
        if (entry.action != RouteAction.DELTA) return null
        val rel = entry.proxyTarget.trimStart('/')
        if (externalRootDir != null) {
            val file = File(externalRootDir, rel)
            return if (file.isFile) FileInputStream(file) else null
        }
        val prefix = bundledResourcePrefix ?: return null
        return classLoader.getResourceAsStream("$prefix/$rel")
    }

    companion object {
        private const val ROUTES_DB_FILENAME = "routes.db"

        fun loadDualSource(
            platform: CdnPlatform = CdnPlatform.WINDOWS,
            customExternalDir: File? = null,
            appBaseDir: File? = detectAppBaseDir(),
            userPatchDir: File = DesktopPreferences.defaultUserPatchDir(platform.code),
            cacheDir: File = DesktopPreferences.overlayCacheDir(platform.code),
            workExtractDir: File = DesktopPreferences.dataDir(),
            classLoader: ClassLoader = FileBackedProxyRouteStore::class.java.classLoader,
            eventSink: ProxyEventSink? = null,
        ): FileBackedProxyRouteStore? {
            // 1. User-specified external patch directory (highest priority)
            if (customExternalDir != null) {
                val resolvedDir = resolvePatchDir(customExternalDir, platform)
                if (resolvedDir != null) {
                    loadFromDirectory(
                        dir = resolvedDir,
                        kind = PatchSourceKind.EXTERNAL_CUSTOM,
                        platform = platform,
                        cacheDir = cacheDir,
                        eventSink = eventSink,
                    )?.let { return it }
                }
            }

            // 2. Portable directory next to executable (`<appDir>/proxy/<plat>/` or `<appDir>/proxy/`)
            if (appBaseDir != null) {
                val portableCandidates = listOf(
                    File(appBaseDir, "proxy/${platform.code}"),
                    File(appBaseDir, "proxy"),
                )
                for (candidate in portableCandidates) {
                    if (File(candidate, ROUTES_DB_FILENAME).isFile) {
                        loadFromDirectory(
                            dir = candidate,
                            kind = PatchSourceKind.EXTERNAL_PORTABLE,
                            platform = platform,
                            cacheDir = cacheDir,
                            eventSink = eventSink,
                        )?.let { return it }
                    }
                }
            }

            // 3. User data directory (`%LOCALAPPDATA%/StellaSoraCNUncensor/patches/<plat>/`)
            if (File(userPatchDir, ROUTES_DB_FILENAME).isFile) {
                loadFromDirectory(
                    dir = userPatchDir,
                    kind = PatchSourceKind.EXTERNAL_USER_DATA,
                    platform = platform,
                    cacheDir = cacheDir,
                    eventSink = eventSink,
                )?.let { return it }
            }

            // 4. Bundled classpath resources (`proxy/<plat>/routes.db`)
            val resourcePrefix = "proxy/${platform.code}"
            val bundledDbPath = "$resourcePrefix/$ROUTES_DB_FILENAME"
            if (classLoader.getResource(bundledDbPath) != null) {
                loadFromBundledResources(
                    resourcePrefix = resourcePrefix,
                    platform = platform,
                    cacheDir = cacheDir,
                    workExtractDir = workExtractDir,
                    classLoader = classLoader,
                    eventSink = eventSink,
                )?.let { return it }
            }

            return null
        }

        internal fun loadFromDirectory(
            dir: File,
            kind: PatchSourceKind,
            platform: CdnPlatform,
            cacheDir: File,
            eventSink: ProxyEventSink? = null,
        ): FileBackedProxyRouteStore? {
            val dbFile = File(dir, ROUTES_DB_FILENAME)
            if (!dbFile.isFile) return null
            return try {
                val (meta, routes) = readSqliteRoutes(dbFile)
                val dbPlatform = meta["platform"]?.trim()?.lowercase()
                if (!dbPlatform.isNullOrEmpty() && dbPlatform != platform.code) {
                    eventSink?.onWarn(
                        "忽略平台不匹配的规则库 (${dbFile.absolutePath}: platform=$dbPlatform, 需要=${platform.code})"
                    )
                    return null
                }
                cacheDir.mkdirs()
                val store = FileBackedProxyRouteStore(
                    sourceKind = kind,
                    sourceLocation = dir.absolutePath,
                    externalRootDir = dir,
                    bundledResourcePrefix = null,
                    classLoader = FileBackedProxyRouteStore::class.java.classLoader,
                    meta = meta,
                    routesByFilename = routes,
                    cacheDir = cacheDir,
                )
                logLoaded(store, platform, eventSink)
                store
            } catch (e: Exception) {
                eventSink?.onWarn("加载外部规则库失败 (${dbFile.absolutePath}): ${e.message}")
                null
            }
        }

        internal fun loadFromBundledResources(
            resourcePrefix: String,
            platform: CdnPlatform,
            cacheDir: File,
            workExtractDir: File,
            classLoader: ClassLoader,
            eventSink: ProxyEventSink? = null,
        ): FileBackedProxyRouteStore? {
            val dbResource = "$resourcePrefix/$ROUTES_DB_FILENAME"
            val dbBytes = classLoader.getResourceAsStream(dbResource)?.use { it.readBytes() } ?: return null
            return try {
                workExtractDir.mkdirs()
                val extractedDb = File(workExtractDir, "bundled_routes_${platform.code}_v1.db")
                if (!extractedDb.isFile || extractedDb.length() != dbBytes.size.toLong() ||
                    !extractedDb.readBytes().contentEquals(dbBytes)
                ) {
                    val tmp = File(workExtractDir, "bundled_routes_${platform.code}_v1.db.tmp")
                    tmp.writeBytes(dbBytes)
                    if (extractedDb.exists()) extractedDb.delete()
                    if (!tmp.renameTo(extractedDb)) {
                        extractedDb.writeBytes(dbBytes)
                        tmp.delete()
                    }
                }
                val (meta, routes) = readSqliteRoutes(extractedDb)
                cacheDir.mkdirs()
                val store = FileBackedProxyRouteStore(
                    sourceKind = PatchSourceKind.BUNDLED,
                    sourceLocation = "classpath:/$resourcePrefix",
                    externalRootDir = null,
                    bundledResourcePrefix = resourcePrefix,
                    classLoader = classLoader,
                    meta = meta,
                    routesByFilename = routes,
                    cacheDir = cacheDir,
                )
                logLoaded(store, platform, eventSink)
                store
            } catch (e: Exception) {
                eventSink?.onWarn("加载内置规则库失败 [$platform]: ${e.message}")
                null
            }
        }

        private fun resolvePatchDir(dir: File, platform: CdnPlatform): File? {
            if (File(dir, ROUTES_DB_FILENAME).isFile) return dir
            val platSub = File(dir, platform.code)
            if (File(platSub, ROUTES_DB_FILENAME).isFile) return platSub
            val proxySub = File(dir, "proxy/${platform.code}")
            if (File(proxySub, ROUTES_DB_FILENAME).isFile) return proxySub
            return null
        }

        private fun detectAppBaseDir(): File? {
            val appPath = System.getProperty("jpackage.app-path")?.takeIf { it.isNotBlank() }
            if (appPath != null) {
                return File(appPath).parentFile
            }
            return runCatching { File(System.getProperty("user.dir")) }.getOrNull()
        }

        private fun readSqliteRoutes(dbFile: File): Pair<Map<String, String>, Map<String, ProxyRouteEntry>> {
            val meta = linkedMapOf<String, String>()
            val routes = linkedMapOf<String, ProxyRouteEntry>()
            val jdbcUrl = "jdbc:sqlite:${dbFile.absolutePath}"
            val props = java.util.Properties().apply {
                setProperty("open_mode", "1") // SQLITE_OPEN_READONLY
            }
            DriverManager.getConnection(jdbcUrl, props).use { conn ->
                conn.createStatement().use { stmt ->
                    stmt.executeQuery("SELECT key, value FROM meta").use { rs ->
                        while (rs.next()) {
                            meta[rs.getString(1)] = rs.getString(2).orEmpty()
                        }
                    }
                    stmt.executeQuery(
                        """
                        SELECT filename, action, strategy, layer, request_path, cn_request_path,
                               proxy_target, official_md5, official_size, official_crc,
                               target_md5, target_sha256, target_size, target_crc, recipe_json
                        FROM routes
                        """.trimIndent(),
                    ).use { rs ->
                        while (rs.next()) {
                            val action = when (rs.getString(2).orEmpty().lowercase()) {
                                "alias" -> RouteAction.ALIAS
                                "local" -> RouteAction.LOCAL
                                "delta" -> RouteAction.DELTA
                                else -> continue
                            }
                            val recipeJson = rs.getString(15).orEmpty()
                            val baseChain = if (action == RouteAction.DELTA) {
                                parseBaseChainFromRecipeJson(recipeJson)
                            } else {
                                emptyList()
                            }
                            val entry = ProxyRouteEntry(
                                filename = rs.getString(1),
                                action = action,
                                strategy = rs.getString(3).orEmpty(),
                                layer = rs.getString(4).orEmpty(),
                                requestPath = rs.getString(5).orEmpty(),
                                cnRequestPath = rs.getString(6).orEmpty(),
                                proxyTarget = rs.getString(7).orEmpty(),
                                officialMd5 = rs.getString(8).orEmpty(),
                                officialSize = rs.getLong(9),
                                officialCrc = rs.getString(10).orEmpty(),
                                targetMd5 = rs.getString(11).orEmpty(),
                                targetSha256 = rs.getString(12).orEmpty(),
                                targetSize = rs.getLong(13),
                                targetCrc = rs.getString(14).orEmpty(),
                                baseChain = baseChain,
                            )
                            routes[entry.filename] = entry
                        }
                    }
                }
            }
            return meta to routes
        }

        private fun logLoaded(store: FileBackedProxyRouteStore, platform: CdnPlatform, eventSink: ProxyEventSink?) {
            val s = store.toSummary()
            eventSink?.onInfo(
                "已加载 ${platform.displayName} 规则库 [${s.kind.label}] (${s.routeCount} 条: " +
                    "alias=${s.aliasCount}, delta=${s.deltaCount}, local=${s.localCount}, " +
                    "GAME_VER=${s.gameVer}, RES_VER=${s.resVer})",
            )
        }
    }
}
