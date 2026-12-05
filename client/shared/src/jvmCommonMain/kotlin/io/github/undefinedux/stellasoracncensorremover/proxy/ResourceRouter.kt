package io.github.undefinedux.stellasoracncensorremover.proxy

import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.runBlocking
import okhttp3.HttpUrl
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Protocol
import okhttp3.Request
import okhttp3.Response
import okhttp3.ResponseBody
import okhttp3.ResponseBody.Companion.toResponseBody
import okio.BufferedSource
import okio.buffer
import okio.source
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.io.IOException
import java.io.InputStream
import java.security.MessageDigest
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.TimeUnit

/**
 * Multi-platform resource router supporting both Android (`and`) and Windows (`win`) CDN paths
 * on the same local reverse proxy instance.
 */
class ResourceRouter(
    private val client: OkHttpClient,
    private val eventSink: ProxyEventSink,
    private val routeStores: Map<CdnPlatform, ProxyRouteStore> = emptyMap(),
    private val defaultPlatform: CdnPlatform = CdnPlatform.ANDROID,
) {
    constructor(
        client: OkHttpClient,
        eventSink: ProxyEventSink,
        routeStore: ProxyRouteStore?,
        defaultPlatform: CdnPlatform = CdnPlatform.ANDROID,
    ) : this(
        client = client,
        eventSink = eventSink,
        routeStores = if (routeStore != null) mapOf(defaultPlatform to routeStore) else emptyMap(),
        defaultPlatform = defaultPlatform,
    )

    // The international CDN can stall while sending a large index over HTTP/2.
    private val manifestClient = client.newBuilder()
        .protocols(listOf(Protocol.HTTP_1_1))
        .callTimeout(25, TimeUnit.SECONDS)
        .build()
    private val deltaClient = client.newBuilder()
        .callTimeout(120, TimeUnit.SECONDS)
        .readTimeout(60, TimeUnit.SECONDS)
        .build()
    private val index = CdnIndex(manifestClient)
    private val smallFiles = SmallCdnCache()
    private val platformRouters = ConcurrentHashMap<CdnPlatform, PlatformRouter>()

    fun execute(request: Request): Response? {
        if (request.method != "GET" && request.method != "HEAD") return null
        val segments = request.url.pathSegments.filter { it.isNotEmpty() }

        // Serve a consistent re-encoded CN `/meta/{and,win}.html` whose checksums match rewritten manifests & assets
        if (segments.size == 2 && segments[0] == "meta" && segments[1].endsWith(".html")) {
            val code = segments[1].removeSuffix(".html")
            val platform = CdnPlatform.fromCode(code) ?: return null
            return routerFor(platform).executeMetaIndex(request)
        }

        val resolved = extractPlatformAndFilename(segments)
        if (resolved != null) {
            return routerFor(resolved.platform).executeAssetOrManifest(request, resolved.filename)
        }

        // If a client using LocalResServerUrl omits `/res` (requesting `/and/...` or `/win/...`), restore `/res` on CN CDN
        val omittedResPlatform = segments.firstOrNull()?.let(CdnPlatform::fromCode)
        if (omittedResPlatform != null) {
            val fixedUrl = CdnRegion.CHINA.baseUrl.toHttpUrl().newBuilder()
                .addPathSegment("res")
                .apply { segments.forEach(::addPathSegment) }
                .encodedQuery(request.url.encodedQuery)
                .build()
            return forward(request, fixedUrl)
        }
        return null
    }

    private fun routerFor(platform: CdnPlatform): PlatformRouter =
        platformRouters.computeIfAbsent(platform) {
            PlatformRouter(
                platform = it,
                routeStore = routeStores[it],
            )
        }

    private data class ResolvedPath(val platform: CdnPlatform, val filename: String)

    private fun extractPlatformAndFilename(segments: List<String>): ResolvedPath? {
        // Support `/res/{and,win}/...`, `/{and,win}/...`, and bare `/<ver>/<hash>/<file>`
        val platform: CdnPlatform
        val offset: Int
        when {
            segments.size >= 3 && segments[0] == "res" && CdnPlatform.fromCode(segments[1]) != null -> {
                platform = CdnPlatform.fromCode(segments[1])!!
                offset = 2
            }
            segments.size >= 2 && CdnPlatform.fromCode(segments[0]) != null -> {
                platform = CdnPlatform.fromCode(segments[0])!!
                offset = 1
            }
            segments.size == 3 && segments[0].all(Char::isDigit) && folderHashPattern.matches(segments[1]) -> {
                platform = defaultPlatform
                offset = 0
            }
            else -> return null
        }

        val rest = segments.size - offset
        val filename = when (rest) {
            1 -> segments[offset]
            3 -> if (segments[offset].all(Char::isDigit) && folderHashPattern.matches(segments[offset + 1])) {
                segments[offset + 2]
            } else {
                return null
            }
            else -> return null
        }
        return filename.takeIf { it.isNotEmpty() && '/' !in it }?.let { ResolvedPath(platform, it) }
    }

    private fun forward(request: Request, url: HttpUrl, resource: IndexedResource? = null): Response {
        val upstream = request.newBuilder().url(url).build()
        return smallFiles.execute(upstream, resource?.checksum) { client.newCall(upstream).execute() }
    }

    private inner class PlatformRouter(
        private val platform: CdnPlatform,
        private val routeStore: ProxyRouteStore?,
    ) {
        private val mainManifest = platform.mainManifest
        private val addManifest = platform.addManifest
        private val metaIndexKey = "meta/${platform.code}.html"
        private val patchManifest = Regex("p_([0-9]+)_m\\.${Regex.escape(mainManifest)}")

        private val missingArtwork = ConcurrentHashMap<String, String>()
        private val deltaLocks = ConcurrentHashMap<String, Any>()
        private val refreshLock = Any()
        @Volatile private var snapshot: Snapshot? = null

        fun executeMetaIndex(request: Request): Response {
            val files = snapshotFor(metaIndexKey)
            return metaIndexResponse(request, files)
        }

        fun executeAssetOrManifest(request: Request, filename: String): Response {
            val files = snapshotFor(filename)
            if (filename == mainManifest || filename == addManifest || patchManifest.matches(filename)) {
                return manifestResponse(request, files, filename)
            }

            val domestic = files.china[filename]
            val chinaUrl = CdnRegion.CHINA.resourceUrl(filename, domestic, request.url.encodedQuery)

            // 1. Prefer pre-built routes.db (LOCAL overlay, on-device DELTA patch, or verified ALIAS URL)
            val routeKey = patchNewAsset.matchEntire(filename)?.groupValues?.getOrNull(2) ?: filename
            val dbRoute = routeStore?.routesByFilename?.get(routeKey)
            if (dbRoute != null && isDbRouteCompatible(dbRoute, files) && !isMissing(routeKey, dbRoute.targetMd5)) {
                return when (dbRoute.action) {
                    RouteAction.LOCAL -> serveLocalOverlay(request, dbRoute) ?: run {
                        eventSink.onWarn("内置本地补丁缺失，回退国服：$filename")
                        forward(request.forChinaFallback(dbRoute.officialMd5, dbRoute.targetMd5), chinaUrl, domestic)
                    }

                    RouteAction.DELTA -> serveDeltaOverlay(request, dbRoute) ?: run {
                        eventSink.onWarn("按需差分补丁合成失败，回退国服：$filename")
                        forward(request.forChinaFallback(dbRoute.officialMd5, dbRoute.targetMd5), chinaUrl, domestic)
                    }

                    RouteAction.ALIAS -> {
                        val targetUrl = buildAliasUrl(dbRoute.proxyTarget, request.url.encodedQuery)
                        val response = forward(request, targetUrl, IndexedResource("", dbRoute.targetMd5))
                        if (response.code != 404) return response
                        response.close()

                        missingArtwork[routeKey] = dbRoute.targetMd5
                        eventSink.onWarn("国际服 alias 资源返回 404，改用国服：$filename")
                        forward(request.forChinaFallback(dbRoute.officialMd5, dbRoute.targetMd5), chinaUrl, domestic)
                    }
                }
            }

            // 2. Fallback to dynamic artwork selection when no routeStore is loaded for this platform
            if (routeStore == null) {
                val artwork = files.artwork[filename] ?: return forward(request, chinaUrl, domestic)
                if (isMissing(filename, artwork.international.checksum)) {
                    return forward(request.forChinaFallback(artwork.chineseChecksum, artwork.international.checksum), chinaUrl, domestic)
                }

                val intlUrl = CdnRegion.INTERNATIONAL.resourceUrl(filename, artwork.international, request.url.encodedQuery)
                val response = forward(request, intlUrl, artwork.international)
                if (response.code != 404) return response
                response.close()

                missingArtwork[filename] = artwork.international.checksum
                eventSink.onWarn("国际服美术资源返回 404，改用国服：$filename")
                return forward(request.forChinaFallback(artwork.chineseChecksum, artwork.international.checksum), chinaUrl, domestic)
            }

            return forward(request, chinaUrl, domestic)
        }

        private fun isDbRouteCompatible(route: ProxyRouteEntry, files: Snapshot): Boolean {
            val liveMd5 = files.latestChinaMd5[route.filename] ?: return true
            return liveMd5 == route.officialMd5
        }

        private fun buildAliasUrl(proxyTarget: String, encodedQuery: String?): HttpUrl {
            val base = proxyTarget.toHttpUrl()
            return if (encodedQuery.isNullOrEmpty()) base else base.newBuilder().encodedQuery(encodedQuery).build()
        }

        private fun serveLocalOverlay(request: Request, route: ProxyRouteEntry): Response? {
            val payload = routeStore?.openLocalAsset(route) ?: return null
            return servePayload(request, route, payload)
        }

        private fun serveDeltaOverlay(request: Request, route: ProxyRouteEntry): Response? {
            val file = ensureDeltaSynthesized(route) ?: return null
            val payload = LocalAssetPayload(size = file.length()) { FileInputStream(file) }
            return servePayload(request, route, payload)
        }

        private fun ensureDeltaSynthesized(route: ProxyRouteEntry): File? {
            val store = routeStore ?: return null
            val cacheDir = store.cacheDir ?: return null
            val targetFile = File(cacheDir, "${route.filename}.${route.targetMd5}")
            if (targetFile.isFile && targetFile.length() == route.targetSize) {
                return targetFile
            }

            val lock = deltaLocks.computeIfAbsent(route.filename) { Any() }
            synchronized(lock) {
                if (targetFile.isFile && targetFile.length() == route.targetSize) {
                    return targetFile
                }
                if (route.baseChain.isEmpty()) {
                    eventSink.onWarn("差分规则缺少基线下载链：${route.filename}")
                    return null
                }

                cacheDir.mkdirs()
                val workDir = File(cacheDir, ".work-${route.filename}-${System.nanoTime()}").apply { mkdirs() }
                try {
                    var currentFile: File? = null
                    for ((idx, step) in route.baseChain.withIndex()) {
                        when (step.op.uppercase()) {
                            "BASE", "N" -> {
                                val downloaded = File(workDir, "step_$idx.base")
                                val actualMd5 = downloadToFile(step.url, downloaded)
                                if (step.md5.isNotEmpty() && !actualMd5.equals(step.md5, ignoreCase = true)) {
                                    throw IOException("基线文件 MD5 不匹配 (${step.file}): got=$actualMd5 expected=${step.md5}")
                                }
                                currentFile?.delete()
                                currentFile = downloaded
                            }

                            "U" -> {
                                val base = currentFile ?: throw IOException("BSDIFF40 步骤缺少基线文件 (${step.file})")
                                val patchFile = File(workDir, "step_$idx.bsdiff")
                                val actualPatchMd5 = downloadToFile(step.url, patchFile)
                                if (step.md5.isNotEmpty() && !actualPatchMd5.equals(step.md5, ignoreCase = true)) {
                                    throw IOException("BSDIFF40 补丁 MD5 不匹配 (${step.file}): got=$actualPatchMd5 expected=${step.md5}")
                                }
                                val nextFile = File(workDir, "step_$idx.out")
                                val outMd5 = DeltaPatcher.applyBsdiff4File(base, patchFile, nextFile)
                                if (step.targetMd5.isNotEmpty() && !outMd5.equals(step.targetMd5, ignoreCase = true)) {
                                    throw IOException("BSDIFF40 还原 MD5 不匹配 (${step.file}): got=$outMd5 expected=${step.targetMd5}")
                                }
                                base.delete()
                                patchFile.delete()
                                currentFile = nextFile
                            }

                            else -> throw IOException("未知基线操作：${step.op}")
                        }
                    }

                    val finalBase = currentFile ?: throw IOException("基线下载链为空：${route.filename}")
                    val patchStream = store.openDeltaPatch(route)
                        ?: throw IOException("缺少内置 SSPATCH1 差分文件：${route.proxyTarget}")
                    val tmpOut = File(workDir, "synthesized.unity3d")
                    val finalMd5 = patchStream.use { DeltaPatcher.applySspatch1(finalBase, it, tmpOut) }
                    if (tmpOut.length() != route.targetSize || !finalMd5.equals(route.targetMd5, ignoreCase = true)) {
                        throw IOException(
                            "SSPATCH1 产物校验失败 (${route.filename}): size=${tmpOut.length()}/${route.targetSize}, md5=$finalMd5/${route.targetMd5}",
                        )
                    }

                    cacheDir.listFiles()?.forEach { existing ->
                        if (existing.isFile && existing.name.startsWith("${route.filename}.") && existing.name != targetFile.name) {
                            existing.delete()
                        }
                    }

                    if (targetFile.exists()) targetFile.delete()
                    if (!tmpOut.renameTo(targetFile)) {
                        tmpOut.copyTo(targetFile, overwrite = true)
                        tmpOut.delete()
                    }
                    eventSink.onInfo("按需合成差分资源成功 [${platform.code}]：${route.filename} (${route.targetSize} B, ${route.baseChain.size} 步基线)")
                    return targetFile
                } catch (e: Throwable) {
                    eventSink.onWarn("按需合成差分资源异常 [${platform.code}] (${route.filename})：${e.message}")
                    return null
                } finally {
                    workDir.deleteRecursively()
                }
            }
        }

        private fun downloadToFile(url: String, dest: File): String {
            val req = Request.Builder().url(url).get().build()
            deltaClient.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) {
                    throw IOException("HTTP ${resp.code} 下载失败：$url")
                }
                val body = resp.body ?: throw IOException("空响应体：$url")
                val md = MessageDigest.getInstance("MD5")
                val buf = ByteArray(64 * 1024)
                body.byteStream().use { input ->
                    FileOutputStream(dest).use { out ->
                        while (true) {
                            val n = input.read(buf)
                            if (n <= 0) break
                            md.update(buf, 0, n)
                            out.write(buf, 0, n)
                        }
                        out.flush()
                    }
                }
                return md.digest().joinToString("") { "%02x".format(it.toInt() and 0xFF) }
            }
        }

        private fun servePayload(request: Request, route: ProxyRouteEntry, payload: LocalAssetPayload): Response {
            val totalSize = payload.size
            val rangeHeader = request.header("Range")

            if (rangeHeader != null) {
                val byteRange = parseByteRange(rangeHeader, totalSize)
                    ?: return Response.Builder()
                        .request(request)
                        .protocol(Protocol.HTTP_1_1)
                        .code(416)
                        .message("Range Not Satisfiable")
                        .header("Content-Range", "bytes */$totalSize")
                        .header("Content-Length", "0")
                        .body(ByteArray(0).toResponseBody(OCTET_STREAM))
                        .build()

                val length = byteRange.last - byteRange.first + 1L
                val body = if (request.method == "HEAD") {
                    ByteArray(0).toResponseBody(OCTET_STREAM)
                } else {
                    streamingAssetBody(length) {
                        val stream = payload.openStream()
                        try {
                            skipFully(stream, byteRange.first)
                            LimitedInputStream(stream, length)
                        } catch (e: Throwable) {
                            runCatching { stream.close() }
                            throw e
                        }
                    }
                }
                return Response.Builder()
                    .request(request)
                    .protocol(Protocol.HTTP_1_1)
                    .code(206)
                    .message("Partial Content")
                    .header("Content-Type", "application/octet-stream")
                    .header("Accept-Ranges", "bytes")
                    .header("Content-Range", "bytes ${byteRange.first}-${byteRange.last}/$totalSize")
                    .header("Content-Length", length.toString())
                    .header("ETag", "\"${route.targetMd5}\"")
                    .body(body)
                    .build()
            }

            val body = if (request.method == "HEAD") {
                ByteArray(0).toResponseBody(OCTET_STREAM)
            } else {
                streamingAssetBody(totalSize) { payload.openStream() }
            }
            return Response.Builder()
                .request(request)
                .protocol(Protocol.HTTP_1_1)
                .code(200)
                .message("OK")
                .header("Content-Type", "application/octet-stream")
                .header("Accept-Ranges", "bytes")
                .header("Content-Length", totalSize.toString())
                .header("ETag", "\"${route.targetMd5}\"")
                .body(body)
                .build()
        }

        private fun streamingAssetBody(contentLength: Long, open: () -> InputStream): ResponseBody {
            val stream = open()
            val buffered = stream.source().buffer()
            return object : ResponseBody() {
                override fun contentType() = OCTET_STREAM
                override fun contentLength() = contentLength
                override fun source(): BufferedSource = buffered
            }
        }

        private fun parseByteRange(header: String, totalSize: Long): LongRange? {
            if (totalSize <= 0L) return null
            val trimmed = header.trim()
            if (!trimmed.startsWith("bytes=", ignoreCase = true)) return null
            val spec = trimmed.substring(6).substringBefore(',').trim()
            val dash = spec.indexOf('-')
            if (dash < 0) return null
            val startPart = spec.substring(0, dash).trim()
            val endPart = spec.substring(dash + 1).trim()
            return if (startPart.isEmpty()) {
                val suffix = endPart.toLongOrNull() ?: return null
                if (suffix <= 0L) return null
                val start = maxOf(0L, totalSize - suffix)
                start until totalSize
            } else {
                val start = startPart.toLongOrNull() ?: return null
                if (start < 0L || start >= totalSize) return null
                val end = if (endPart.isEmpty()) {
                    totalSize - 1L
                } else {
                    val parsedEnd = endPart.toLongOrNull() ?: return null
                    minOf(parsedEnd, totalSize - 1L)
                }
                if (end < start) return null
                start..end
            }
        }

        private fun skipFully(stream: InputStream, bytesToSkip: Long) {
            var remaining = bytesToSkip
            val skipBuf = ByteArray(8192)
            while (remaining > 0L) {
                val skipped = stream.skip(remaining)
                if (skipped > 0L) {
                    remaining -= skipped
                } else {
                    val read = stream.read(skipBuf, 0, minOf(skipBuf.size.toLong(), remaining).toInt())
                    if (read == -1) throw IOException("Unexpected EOF while seeking local overlay")
                    remaining -= read
                }
            }
        }

        private fun Request.forChinaFallback(chineseChecksum: String, foreignChecksum: String): Request {
            return if (chineseChecksum != foreignChecksum) {
                newBuilder()
                    .removeHeader("Range")
                    .removeHeader("If-Range")
                    .removeHeader("If-None-Match")
                    .removeHeader("If-Modified-Since")
                    .removeHeader("If-Match")
                    .removeHeader("If-Unmodified-Since")
                    .build()
            } else {
                this
            }
        }

        private fun snapshotFor(filename: String): Snapshot {
            currentSnapshot(filename)?.let { return it }
            return synchronized(refreshLock) {
                currentSnapshot(filename) ?: try {
                    loadSnapshot().also { snapshot = it }
                } catch (e: IOException) {
                    snapshot ?: throw e
                }
            }
        }

        private fun currentSnapshot(filename: String): Snapshot? = snapshot?.takeIf {
            (filename != mainManifest && filename != metaIndexKey) ||
                System.nanoTime() - it.createdAt < REFRESH_INTERVAL
        }

        private fun loadSnapshot(): Snapshot {
            val china = index.fetch(CdnRegion.CHINA, platform)
            val main = readManifest(CdnRegion.CHINA, china, mainManifest)
            val additional = readManifest(CdnRegion.CHINA, china, addManifest)
            val manifests = ConcurrentHashMap(mapOf(mainManifest to main, addManifest to additional))
            val patchVer = main.lineSequence().firstOrNull { it.startsWith("\$BIN_DIFF_PATCH_VER:") }
                ?.substringAfter(':')?.trim()?.toIntOrNull() ?: 0

            if (routeStore != null) {
                val latestChinaMd5 = parseManifestMd5s(main).toMutableMap()
                latestChinaMd5.putAll(parseManifestMd5s(additional))
                if (patchVer == 1) {
                    val patchName = "p_1_m.$mainManifest"
                    if (patchName in china) {
                        runCatching {
                            val text = readManifest(CdnRegion.CHINA, china, patchName)
                            manifests[patchName] = text
                            latestChinaMd5.putAll(parseManifestMd5s(text))
                        }.onFailure {
                            eventSink.onWarn("读取国服补丁清单 $patchName 失败: ${it.message}")
                        }
                    }
                } else if (patchVer > 1) {
                    val patchNames = (1..patchVer).map { "p_${it}_m.$mainManifest" }.filter { it in china }
                    runBlocking {
                        patchNames.map { patchName ->
                            async(manifestFetchPool) {
                                runCatching { patchName to readManifest(CdnRegion.CHINA, china, patchName) }
                                    .onFailure { eventSink.onWarn("读取国服补丁清单 $patchName 失败: ${it.message}") }
                                    .getOrNull()
                            }
                        }.awaitAll().filterNotNull().forEach { (name, text) ->
                            manifests[name] = text
                        }
                    }
                    val latestPatchName = "p_${patchVer}_m.$mainManifest"
                    manifests[latestPatchName]?.let { latestChinaMd5.putAll(parseManifestMd5s(it)) }
                }
                return Snapshot(china, manifests, emptyMap(), latestChinaMd5, patchVer)
            }

            val artwork = try {
                val international = index.fetch(CdnRegion.INTERNATIONAL, platform)
                val internationalMain = readManifest(CdnRegion.INTERNATIONAL, international, mainManifest)
                val internationalAdd = readManifest(CdnRegion.INTERNATIONAL, international, addManifest)
                selectArtwork(main, additional, china, internationalMain, internationalAdd, international)
            } catch (e: IOException) {
                eventSink.onWarn("无法读取国际服美术清单 [${platform.code}]，本次使用国服资源：${e.message}")
                emptyMap()
            }
            return Snapshot(china, manifests, artwork, emptyMap(), patchVer)
        }

        private fun parseManifestMd5s(manifestText: String): Map<String, String> = buildMap {
            for (line in manifestText.lineSequence()) {
                if (line.isEmpty() || line.startsWith('$')) continue
                val firstSep = line.indexOf('|')
                if (firstSep <= 0) continue
                val secondSep = line.indexOf('|', firstSep + 1)
                if (secondSep <= firstSep + 1) continue
                put(line.substring(0, firstSep), line.substring(firstSep + 1, secondSep).lowercase())
            }
        }

        private fun metaIndexResponse(request: Request, files: Snapshot): Response {
            val updatedEntries = LinkedHashMap<String, IndexedResource>(files.china.size + 8)
            updatedEntries.putAll(files.china)

            val manifestNames = buildList {
                add(mainManifest)
                add(addManifest)
                for (k in 1..files.patchVer) {
                    val pName = "p_${k}_m.$mainManifest"
                    if (files.manifests.containsKey(pName)) add(pName)
                }
            }
            for (mName in manifestNames) {
                val origEntry = updatedEntries[mName] ?: continue
                val rewrittenBytes = renderManifestText(mName, files).toByteArray(Charsets.UTF_8)
                val newMd5 = DeltaPatcher.md5Hex(rewrittenBytes)
                updatedEntries[mName] = origEntry.copy(checksum = newMd5)
            }

            val store = routeStore
            if (store != null) {
                val activeRoutes = store.routesByFilename.values.filter { route ->
                    !isMissing(route.filename, route.targetMd5) && isDbRouteCompatible(route, files)
                }
                val activeByName = activeRoutes.associateBy { it.filename }

                for (route in activeRoutes) {
                    updatedEntries[route.filename]?.let { entry ->
                        updatedEntries[route.filename] = entry.copy(checksum = route.targetMd5)
                    }
                }

                val extraEntries = linkedMapOf<String, IndexedResource>()
                for ((idxName, entry) in updatedEntries) {
                    val match = patchNewAsset.matchEntire(idxName) ?: continue
                    val targetName = match.groupValues[2]
                    val route = activeByName[targetName] ?: continue
                    extraEntries[idxName] = entry.copy(checksum = route.targetMd5)
                    if (targetName !in updatedEntries) {
                        extraEntries[targetName] = entry.copy(checksum = route.targetMd5)
                    }
                }

                // Ensure every converted/injected `p_k_n.<name>` in rewritten patch manifests exists in `/meta/{plat}.html`
                for (k in 1..files.patchVer) {
                    val pName = "p_${k}_m.$mainManifest"
                    val rawPatch = files.manifests[pName] ?: continue
                    val rewritten = rewritePatchManifestWithDb(
                        original = rawPatch,
                        files = files,
                        patchNum = k,
                        isLatestPatch = (k == files.patchVer),
                    )
                    val fallbackEntry = updatedEntries[pName] ?: updatedEntries[mainManifest]
                    for (targetName in rewritten.emittedNewTargets) {
                        val route = activeByName[targetName] ?: continue
                        val pNewName = "p_${k}_n.$targetName"
                        val baseEntry = updatedEntries[pNewName]
                            ?: updatedEntries[targetName]
                            ?: extraEntries[targetName]
                            ?: fallbackEntry
                            ?: continue
                        extraEntries[pNewName] = baseEntry.copy(checksum = route.targetMd5)
                    }
                }
                updatedEntries.putAll(extraEntries)
            } else {
                for ((name, artwork) in files.artwork) {
                    if (isMissing(name, artwork.international.checksum)) continue
                    updatedEntries[name]?.let { entry ->
                        updatedEntries[name] = entry.copy(checksum = artwork.international.checksum)
                    }
                }
            }

            val encoded = CdnIndex.encode(updatedEntries, CdnRegion.CHINA.indexKey)
            val body = if (request.method == "HEAD") {
                ByteArray(0).toResponseBody(OCTET_STREAM)
            } else {
                encoded.toResponseBody(OCTET_STREAM)
            }
            val metaUrl = "${CdnRegion.CHINA.baseUrl}${platform.metaPath}".toHttpUrl()
            return Response.Builder()
                .request(request.newBuilder().url(metaUrl).build())
                .protocol(Protocol.HTTP_1_1)
                .code(200)
                .message("OK")
                .header("Content-Type", "application/octet-stream")
                .header("Cache-Control", "no-store")
                .header("Content-Length", encoded.size.toString())
                .body(body)
                .build()
        }

        private fun manifestResponse(request: Request, files: Snapshot, filename: String): Response {
            val indexed = files.china[filename]
                ?: return forward(request, CdnRegion.CHINA.resourceUrl(filename, null, request.url.encodedQuery))

            val manifest = renderManifestText(filename, files)
            val content = manifest.toByteArray(Charsets.UTF_8)
            val body = if (request.method == "HEAD") {
                ByteArray(0).toResponseBody("text/plain; charset=utf-8".toMediaType())
            } else {
                content.toResponseBody("text/plain; charset=utf-8".toMediaType())
            }
            return Response.Builder()
                .request(request.newBuilder().url(CdnRegion.CHINA.resourceUrl(filename, indexed)).build())
                .protocol(Protocol.HTTP_1_1)
                .code(200)
                .message("OK")
                .header("Content-Type", "text/plain; charset=utf-8")
                .header("Cache-Control", "no-store")
                .header("Content-Length", content.size.toString())
                .body(body)
                .build()
        }

        private fun renderManifestText(filename: String, files: Snapshot): String {
            val original = files.manifests.computeIfAbsent(filename) { readManifest(CdnRegion.CHINA, files.china, it) }
            if (routeStore == null) {
                return rewriteManifestDynamic(original, files)
            }
            val patchMatch = patchManifest.matchEntire(filename)
            return when {
                filename == mainManifest -> rewriteMainManifestWithDb(original, files)
                patchMatch != null -> {
                    val k = patchMatch.groupValues[1].toIntOrNull() ?: 0
                    rewritePatchManifestWithDb(
                        original = original,
                        files = files,
                        patchNum = k,
                        isLatestPatch = (k > 0 && k == files.patchVer),
                    ).text
                }
                else -> rewriteAssetLinesOnlyWithDb(original, files)
            }
        }

        private fun rewriteMainManifestWithDb(original: String, files: Snapshot): String {
            val store = routeStore ?: return original
            val patchStats = hashMapOf<Int, Pair<Int, Long>>()
            for (k in 1..files.patchVer) {
                val pName = "p_${k}_m.$mainManifest"
                val rawPatch = files.manifests[pName] ?: continue
                val rewritten = rewritePatchManifestWithDb(
                    original = rawPatch,
                    files = files,
                    patchNum = k,
                    isLatestPatch = (k == files.patchVer),
                )
                patchStats[k] = rewritten.patchCount to rewritten.totalPatchBytes
            }

            val out = ArrayList<String>()
            for (line in original.splitToSequence('\n')) {
                val stripped = line.removeSuffix("\r")
                val cr = if (line.endsWith("\r")) "\r" else ""
                if (stripped.startsWith("\$BIN_DIFF_PATCH_INFO:")) {
                    val spec = stripped.removePrefix("\$BIN_DIFF_PATCH_INFO:")
                    val parts = spec.split('|').toMutableList()
                    val k = parts.getOrNull(0)?.toIntOrNull()
                    val stats = k?.let { patchStats[it] }
                    if (parts.size >= 4 && stats != null) {
                        parts[2] = stats.first.toString()
                        parts[3] = stats.second.toString()
                        out.add("\$BIN_DIFF_PATCH_INFO:${parts.joinToString("|")}$cr")
                        continue
                    }
                    out.add(line)
                    continue
                }
                out.add(rewriteAssetLineWithDb(line, store, files))
            }
            return out.joinToString("\n")
        }

        private fun rewritePatchManifestWithDb(
            original: String,
            files: Snapshot,
            patchNum: Int = 0,
            isLatestPatch: Boolean = false,
        ): RewrittenPatchManifest {
            val store = routeStore ?: return RewrittenPatchManifest(original, 0, 0L, emptyList())
            val lines = original.split('\n')
            val eolCr = if (lines.any { it.endsWith("\r") }) "\r" else ""

            val presentAssets = HashSet<String>()
            val deletedAssets = HashSet<String>()
            for (line in lines) {
                val stripped = line.removeSuffix("\r")
                if (stripped.isEmpty()) continue
                if (stripped.startsWith("\$BIN_DIFF_PATCH_FILE:")) {
                    val spec = stripped.removePrefix("\$BIN_DIFF_PATCH_FILE:")
                    val patchName = spec.substringBefore('|')
                    val m = patchAsset.matchEntire(patchName)
                    if (m != null && m.groupValues[2].equals("d", ignoreCase = true)) {
                        deletedAssets.add(m.groupValues[3])
                    }
                    continue
                }
                if (stripped.startsWith('$')) continue
                val sep = stripped.indexOf('|')
                if (sep > 0) presentAssets.add(stripped.substring(0, sep))
            }

            val out = ArrayList<String>(lines.size + store.routesByFilename.size)
            var patchCount = 0
            var totalPatchBytes = 0L
            val emittedNewTargets = LinkedHashSet<String>()
            var lastHeaderIdx = -1

            for (line in lines) {
                val stripped = line.removeSuffix("\r")
                val cr = if (line.endsWith("\r")) "\r" else ""
                if (stripped.startsWith("\$BIN_DIFF_PATCH_FILE:")) {
                    val spec = stripped.removePrefix("\$BIN_DIFF_PATCH_FILE:")
                    val parts = spec.split('|').toMutableList()
                    val patchName = parts.getOrNull(0).orEmpty()
                    val match = patchAsset.matchEntire(patchName)
                    val pNum = match?.groupValues?.getOrNull(1)?.toIntOrNull() ?: patchNum
                    val opChar = match?.groupValues?.getOrNull(2)?.lowercase()
                    val targetName = match?.groupValues?.getOrNull(3)
                    val route = targetName?.let { store.routesByFilename[it] }
                    val routeActive = route != null &&
                        !isMissing(targetName, route.targetMd5) &&
                        isDbRouteCompatible(route, files)

                    if (routeActive) {
                        when (opChar) {
                            "u" -> {
                                if (isLatestPatch && pNum > 0 && targetName !in emittedNewTargets) {
                                    out.add("\$BIN_DIFF_PATCH_FILE:p_${pNum}_n.$targetName|${route.targetMd5}|${route.targetSize}|0|N$cr")
                                    lastHeaderIdx = out.size - 1
                                    emittedNewTargets.add(targetName)
                                    patchCount++
                                    totalPatchBytes += route.targetSize
                                }
                                continue
                            }
                            "n" -> {
                                if (targetName in emittedNewTargets) continue
                                if (parts.size >= 3) {
                                    parts[1] = route.targetMd5
                                    parts[2] = route.targetSize.toString()
                                }
                                out.add("\$BIN_DIFF_PATCH_FILE:${parts.joinToString("|")}$cr")
                                lastHeaderIdx = out.size - 1
                                emittedNewTargets.add(targetName)
                                patchCount++
                                totalPatchBytes += route.targetSize
                                continue
                            }
                        }
                    }
                    out.add(line)
                    lastHeaderIdx = out.size - 1
                    patchCount++
                    totalPatchBytes += parts.getOrNull(2)?.toLongOrNull() ?: 0L
                    continue
                }
                if (stripped.startsWith('$')) {
                    out.add(line)
                    lastHeaderIdx = out.size - 1
                    continue
                }
                out.add(rewriteAssetLineWithDb(line, store, files))
            }

            if (isLatestPatch && patchNum > 0) {
                val injected = ArrayList<String>()
                for (name in store.routesByFilename.keys.sorted()) {
                    if (name in emittedNewTargets || name in deletedAssets || name !in presentAssets) continue
                    val route = store.routesByFilename[name] ?: continue
                    if (isMissing(name, route.targetMd5) || !isDbRouteCompatible(route, files)) continue
                    injected.add("\$BIN_DIFF_PATCH_FILE:p_${patchNum}_n.$name|${route.targetMd5}|${route.targetSize}|0|N$eolCr")
                    emittedNewTargets.add(name)
                    patchCount++
                    totalPatchBytes += route.targetSize
                }
                if (injected.isNotEmpty()) {
                    out.addAll(lastHeaderIdx + 1, injected)
                }
            }

            return RewrittenPatchManifest(out.joinToString("\n"), patchCount, totalPatchBytes, emittedNewTargets.sorted())
        }

        private fun rewriteAssetLinesOnlyWithDb(original: String, files: Snapshot): String {
            val store = routeStore ?: return original
            return original.splitToSequence('\n').joinToString("\n") { line ->
                rewriteAssetLineWithDb(line, store, files)
            }
        }

        private fun rewriteAssetLineWithDb(line: String, store: ProxyRouteStore, files: Snapshot): String {
            if (line.isEmpty() || line.startsWith('$')) return line
            val name = line.substringBefore('|')
            val route = store.routesByFilename[name] ?: return line
            if (isMissing(name, route.targetMd5) || !isDbRouteCompatible(route, files)) return line
            val fields = line.split('|').toMutableList()
            if (fields.size < 5) return line
            fields[1] = route.targetMd5
            fields[2] = route.targetSize.toString()
            fields[3] = route.targetCrc
            return fields.joinToString("|")
        }

        private fun rewriteManifestDynamic(original: String, files: Snapshot): String =
            original.splitToSequence('\n').joinToString("\n") { line ->
                val name = line.substringBefore('|')
                val artwork = files.artwork[name] ?: return@joinToString line
                if (isMissing(name, artwork.international.checksum)) return@joinToString line
                val fields = line.split('|').toMutableList()
                if (fields.size < 5 || fields[1] != artwork.chineseChecksum) return@joinToString line
                fields[1] = artwork.international.checksum
                fields[2] = artwork.size
                fields[3] = artwork.crc
                fields.joinToString("|")
            }

        private fun isMissing(filename: String, checksum: String): Boolean = missingArtwork[filename] == checksum

        private fun readManifest(region: CdnRegion, index: Map<String, IndexedResource>, filename: String): String {
            val entry = index[filename] ?: throw IOException("${region.baseUrl} 索引缺少 $filename")
            val request = Request.Builder().url(region.resourceUrl(filename, entry)).build()
            val manifest = manifestClient.readCdnFile(request).toString(Charsets.UTF_8)
            if (!manifest.startsWith("\$RES_VER:")) throw IOException("${region.baseUrl} 的清单格式无效：$filename")
            return manifest
        }

        private fun selectArtwork(
            chinaMain: String,
            chinaAdd: String,
            china: Map<String, IndexedResource>,
            intlMain: String,
            intlAdd: String,
            international: Map<String, IndexedResource>,
        ): Map<String, Artwork> {
            val patchCount = chinaMain.lineSequence().firstOrNull { it.startsWith("\$BIN_DIFF_PATCH_VER:") }
                ?.substringAfter(':')?.trim()?.toIntOrNull() ?: 0
            val patchedNames = china.keys.mapNotNullTo(hashSetOf()) { filename ->
                val match = patchAsset.matchEntire(filename) ?: return@mapNotNullTo null
                val version = match.groupValues[1].toIntOrNull() ?: return@mapNotNullTo null
                match.groupValues[3].takeIf { version in 1..patchCount }
            }
            val intlRows = artworkRows(intlMain, intlAdd)
            return buildMap {
                for ((filename, fields) in artworkRows(chinaMain, chinaAdd)) {
                    if (filename in patchedNames) continue
                    val domestic = china[filename] ?: continue
                    val foreign = international[filename] ?: continue
                    val intlFields = intlRows[filename] ?: continue
                    if (domestic.checksum != fields[1] || foreign.checksum != intlFields[1]) continue
                    put(filename, Artwork(domestic.checksum, foreign, intlFields[2], intlFields[3]))
                }
            }
        }

        private fun artworkRows(main: String, additional: String): Map<String, List<String>> =
            (main.lineSequence() + additional.lineSequence()).mapNotNull { line ->
                val filename = line.substringBefore('|')
                if (!artworkName.matches(filename)) return@mapNotNull null
                val fields = line.split('|')
                if (fields.size < 5 || fields[2].toLongOrNull() == null || fields[3].toLongOrNull() == null) return@mapNotNull null
                filename to fields
            }.toMap()

        private fun CdnRegion.resourceUrl(filename: String, entry: IndexedResource?, query: String? = null): HttpUrl =
            resourceRoot(platform).newBuilder().apply {
                if (entry != null) addPathSegments(entry.folder)
                addPathSegment(filename)
                encodedQuery(query)
            }.build()
    }

    private data class RewrittenPatchManifest(
        val text: String,
        val patchCount: Int,
        val totalPatchBytes: Long,
        val emittedNewTargets: List<String> = emptyList(),
    )

    private class LimitedInputStream(
        private val delegate: InputStream,
        private var remaining: Long,
    ) : InputStream() {
        override fun read(): Int {
            if (remaining <= 0L) return -1
            val b = delegate.read()
            if (b >= 0) remaining--
            return b
        }

        override fun read(b: ByteArray, off: Int, len: Int): Int {
            if (remaining <= 0L) return -1
            val toRead = minOf(len.toLong(), remaining).toInt()
            val n = delegate.read(b, off, toRead)
            if (n > 0) remaining -= n
            return n
        }

        override fun close() {
            delegate.close()
        }
    }

    private data class Snapshot(
        val china: Map<String, IndexedResource>,
        val manifests: ConcurrentHashMap<String, String>,
        val artwork: Map<String, Artwork>,
        val latestChinaMd5: Map<String, String>,
        val patchVer: Int = 0,
        val createdAt: Long = System.nanoTime(),
    )

    private data class Artwork(
        val chineseChecksum: String,
        val international: IndexedResource,
        val size: String,
        val crc: String,
    )

    companion object {
        private val OCTET_STREAM = "application/octet-stream".toMediaType()
        private val REFRESH_INTERVAL = TimeUnit.MINUTES.toNanos(5)
        private val manifestFetchPool = Dispatchers.IO.limitedParallelism(6)
        private val folderHashPattern = Regex("[0-9a-f]{32}")
        private val patchAsset = Regex("p_([0-9]+)_([nudNUD])\\.(.+)")
        private val patchNewAsset = Regex("p_([0-9]+)_[nN]\\.(.+)")

        private val artworkName = Regex(
            """^(?:(?:char|npc)_(?:2d|l2d)_\d+|char_avg_2d_avg\d+_\d+|disc_(?:l2d_)?\d+|icon-[0-9a-f]+|ui_gachacover_cover_\d+)\.unity3d$""",
        )
    }
}
