package top.undefinedux.stella

import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.launch
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.ResponseBody
import org.json.JSONObject
import java.io.File
import java.io.FilterInputStream
import java.io.IOException
import java.io.InputStream
import java.security.MessageDigest
import java.time.ZonedDateTime
import java.time.format.DateTimeFormatter
import java.util.Locale
import java.util.concurrent.ConcurrentLinkedQueue
import java.util.concurrent.TimeUnit
import java.util.zip.GZIPInputStream

private const val REPO = "https://cnb.cool/undefined-ux/stellasora-cn-uncensor"
private const val LFS = "application/vnd.git-lfs+json"
private const val ARCHIVE_NAME = "patch-android.tar.gz"
private const val ARCHIVE_PREFIX = "patch/and/"
private val client = OkHttpClient.Builder()
    .readTimeout(40, TimeUnit.SECONDS)
    .retryOnConnectionFailure(false)
    .followSslRedirects(false)
    .build()

private class Throttled(val waitMs: Long) : IOException()
private class NotFound : IOException("HTTP 404")

internal fun retryAfter(value: String?, now: Long = System.currentTimeMillis()): Long {
    val s = value?.trim() ?: return 0
    s.toLongOrNull()?.let { return it.coerceIn(0, Long.MAX_VALUE / 1000) * 1000 }
    return runCatching {
        (ZonedDateTime.parse(s, DateTimeFormatter.RFC_1123_DATE_TIME).toInstant().toEpochMilli() - now)
            .coerceAtLeast(0)
    }.getOrDefault(0)
}

internal fun shouldUseArchive(missingBytes: Long, totalBytes: Long): Boolean =
    totalBytes > 0L && missingBytes > totalBytes / 2L

private fun parseSha256(content: String, expectedName: String): String {
    val parts = content.trim().split(Regex("\\s+"))
    if (parts.size < 2) throw IOException("全量包校验文件格式异常")
    val hash = parts[0].lowercase(Locale.ROOT)
    val name = parts[1].removePrefix("*")
    if (!hash.matches(Regex("[0-9a-f]{64}")) || name != expectedName) {
        throw IOException("全量包校验文件格式异常")
    }
    return hash
}

class Cnb(
    private val repo: String = REPO,
    private val pause: suspend (Long) -> Unit = { delay(it) },
    private val report: (String) -> Unit = {},
) {
    // Every 429 blocks new requests, including other workers' raw, LFS batch and payload calls.
    // Overlapping backoffs expire independently, so the longest remaining wait wins.
    private val waits = mutableSetOf<CompletableDeferred<Unit>>()

    private suspend fun waitForLimit() {
        while (true) {
            val pending = synchronized(waits) { waits.firstOrNull() } ?: return
            pending.await()
        }
    }

    private suspend fun throttle(name: String, wait: Long) {
        val gate = CompletableDeferred<Unit>()
        synchronized(waits) { waits.add(gate) }
        try {
            report("CNB 限流 429，${wait / 1000} 秒后重试 · $name")
            pause(wait)
        } finally {
            synchronized(waits) { waits.remove(gate) }
            gate.complete(Unit)
        }
    }

    private fun raw(path: String) = Request.Builder().url("$repo/-/git/raw/patch/$path").build()

    private fun releaseAsset(release: String, asset: String) =
        Request.Builder().url("$repo/-/releases/download/patch-$release/$asset").build()

    // A file shares one ordinary retry budget across raw, batch, payload and verification.
    private suspend fun <T> retry(name: String, action: suspend () -> T): T {
        var failures = 0
        var backoff = 2000L
        while (true) {
            currentCoroutineContext().ensureActive()
            try {
                return action()
            } catch (e: Throttled) {
                val wait = maxOf(e.waitMs, backoff)
                throttle(name, wait)
                backoff = (backoff * 2).coerceAtMost(120000L)
            } catch (e: NotFound) {
                throw e
            } catch (e: IOException) {
                if (++failures > 3) throw IOException("$name 重试 3 次后仍失败 · ${e.message}", e)
                report("$name · 重试 $failures/3")
                pause(1000L shl (failures - 1))
            }
        }
    }

    private suspend fun <T> fetch(request: Request, consume: (ResponseBody) -> T): T {
        waitForLimit()
        currentCoroutineContext().ensureActive()
        return client.newCall(request).execute().use { response ->
            if (response.code == 429) throw Throttled(retryAfter(response.header("Retry-After")))
            if (response.code == 404) throw NotFound()
            if (response.code != 200) throw IOException("HTTP ${response.code}")
            consume(response.body ?: throw IOException("响应为空"))
        }
    }

    private suspend fun text(request: Request) = fetch(request) {
        if (it.source().request(2_097_153)) throw IOException("响应过大")
        it.string()
    }

    suspend fun latest(root: File): Patch {
        val json = retry("版本信息") { text(raw("versions.json")) }
        val mani = retry("Android 清单") { text(raw("android/ss_and.mani")) }
        val patch = Patch.parse(json, mani)
        File(root, "manifest.json").atomicText(JSONObject().put("versions", json).put("mani", mani).toString())
        return patch
    }

    private suspend fun resolve(oid: String, size: Long): Request {
        val body = """{"operation":"download","transfers":["basic"],"objects":[{"oid":"$oid","size":$size}]}"""
        val batch = Request.Builder().url("$repo.git/info/lfs/objects/batch")
            .header("Accept", LFS).post(body.toRequestBody(LFS.toMediaType())).build()
        try {
            val obj = JSONObject(text(batch)).getJSONArray("objects").getJSONObject(0)
            val code = obj.optJSONObject("error")?.optInt("code")
            if (code == 429) throw Throttled(0)
            if (code != null || obj.getString("oid") != oid) throw IOException("LFS 对象异常 $code")
            val href = obj.getJSONObject("actions").getJSONObject("download").getString("href")
            val req = Request.Builder().url(href).build()
            if (repo == REPO && !req.isHttps) throw IOException("LFS 地址无效")
            return req
        } catch (e: org.json.JSONException) {
            throw IOException("LFS 响应格式异常", e)
        }
    }

    suspend fun downloadAll(
        root: File,
        files: List<Bundle>,
        release: String? = null,
        onComplete: (Int) -> Unit,
    ) = coroutineScope {
        // Cache paths are keyed by digest. Identical files must never share an active .part writer.
        val groups = files.groupBy { it.md5 }.values.toList()
        groups.forEach { group ->
            val b = group.first()
            check(group.all { it.bytes == b.bytes }) { "清单中相同摘要的文件大小不一致" }
        }
        val totalBytes = groups.sumOf { it.first().bytes }
        val missingMap = linkedMapOf<String, List<Bundle>>()
        for (group in groups) {
            currentCoroutineContext().ensureActive()
            val b = group.first()
            if (b.cached(root).matches(b)) {
                onComplete(group.size)
            } else {
                missingMap[b.md5] = group
            }
        }
        if (missingMap.isEmpty()) return@coroutineScope

        val missingBytes = missingMap.values.sumOf { it.first().bytes }
        if (!release.isNullOrBlank() && shouldUseArchive(missingBytes, totalBytes)) {
            try {
                downloadArchive(root, release, missingMap, totalBytes, onComplete)
            } catch (e: CancellationException) {
                throw e
            } catch (e: IOException) {
                report("全量包不可用（${e.message}），改用逐文件下载…")
            }
        }

        if (missingMap.isEmpty()) return@coroutineScope
        val queue = ConcurrentLinkedQueue(missingMap.values)
        repeat(minOf(4, queue.size)) {
            launch(Dispatchers.IO) {
                while (true) {
                    currentCoroutineContext().ensureActive()
                    val group = queue.poll() ?: break
                    val b = group.first()
                    if (synchronized(waits) { waits.isEmpty() }) report("下载与校验 · ${b.name}")
                    download(root, b)
                    onComplete(group.size)
                }
            }
        }
    }

    private suspend fun downloadArchive(
        root: File,
        release: String,
        missingMap: MutableMap<String, List<Bundle>>,
        totalBytes: Long,
        onComplete: (Int) -> Unit,
    ) {
        val shaText = retry("全量包校验信息") {
            text(releaseAsset(release, "$ARCHIVE_NAME.sha256"))
        }
        val expectedSha = parseSha256(shaText, ARCHIVE_NAME)
        val archiveReq = releaseAsset(release, ARCHIVE_NAME)
        val ctx = currentCoroutineContext()

        retry("Android 全量包") {
            val remainingBytes = missingMap.values.sumOf { it.first().bytes }
            if (!shouldUseArchive(remainingBytes, totalBytes)) return@retry
            report("缺失超过 50%，正在下载全量补丁包…")
            fetch(archiveReq) { body ->
                val contentLength = body.contentLength()
                var received = 0L
                var windowBytes = 0L
                var lastTick = System.nanoTime()
                val shaStream = CountingShaInputStream(body.byteStream(), { ctx.ensureActive() }) { n ->
                    received += n
                    windowBytes += n
                    val now = System.nanoTime()
                    val elapsedSec = (now - lastTick) / 1_000_000_000.0
                    if (elapsedSec >= 0.5) {
                        val speed = windowBytes / elapsedSec / 1048576.0
                        lastTick = now
                        windowBytes = 0L
                        val msg = if (contentLength > 0) {
                            String.format(
                                Locale.US,
                                "正在下载全量包 · %.1f/%.1f MiB · %.2f MiB/s",
                                received / 1048576.0,
                                contentLength / 1048576.0,
                                speed,
                            )
                        } else {
                            String.format(
                                Locale.US,
                                "正在下载全量包 · %.1f MiB · %.2f MiB/s",
                                received / 1048576.0,
                                speed,
                            )
                        }
                        report(msg)
                    }
                }
                GZIPInputStream(shaStream, 65536).use { gzip ->
                    extractTarBundles(gzip, root, missingMap, { ctx.ensureActive() }, onComplete)
                    drainChecked(gzip) { ctx.ensureActive() }
                }
                drainChecked(shaStream) { ctx.ensureActive() }
                if (shaStream.digestHex() != expectedSha) {
                    throw IOException("全量包 SHA-256 校验失败")
                }
            }
        }
    }

    suspend fun download(root: File, b: Bundle) {
        val target = b.cached(root)
        if (target.matches(b)) return
        if (target.exists() && !target.delete()) throw IOException("无法替换损坏的缓存")
        val tmp = File(root, "${b.md5}.part")
        val ctx = currentCoroutineContext()
        fun save(body: ResponseBody) {
            body.byteStream().use { input ->
                tmp.outputStream().buffered().use { out ->
                    val buf = ByteArray(65536)
                    var count = 0L
                    while (true) {
                        ctx.ensureActive()
                        val n = input.read(buf)
                        if (n < 0) break
                        count += n
                        if (count > b.bytes) throw IOException("超过清单大小")
                        out.write(buf, 0, n)
                    }
                }
            }
        }
        var oid: String? = null
        var payload: Request? = null
        try {
            retry(b.name) {
                if (oid == null) {
                    fetch(raw("android/${b.name}")) { body ->
                        val prefix = "version https://git-lfs.github.com/spec/v1"
                        if (body.source().peek().request(prefix.length.toLong()) &&
                            body.source().peek().readUtf8(prefix.length.toLong()) == prefix) {
                            if (body.source().request(1025)) throw IOException("LFS 指针过长")
                            val pointer = body.string().lines()
                            val hash = pointer.singleOrNull { it.startsWith("oid sha256:") }?.substringAfter(':')
                            if (hash == null || !hash.matches(Regex("[a-f0-9]{64}")) ||
                                "size ${b.bytes}" !in pointer) throw IOException("LFS 指针异常")
                            oid = hash
                        } else save(body)
                    }
                }
                oid?.let { hash ->
                    if (payload == null) payload = resolve(hash, b.bytes)
                    try {
                        fetch(checkNotNull(payload), ::save)
                    } catch (e: IOException) {
                        if (e !is Throttled) payload = null
                        throw e
                    }
                    if (tmp.inputStream().use { it.digestHex("SHA-256") } != hash)
                        throw IOException("LFS SHA-256 校验失败")
                }
                if (!tmp.matches(b)) throw IOException("文件大小或 MD5 校验失败")
                tmp.publish(target)
            }
        } finally {
            tmp.delete()
        }
    }
}

private class CountingShaInputStream(
    input: InputStream,
    private val checkActive: () -> Unit,
    private val onBytes: (Int) -> Unit,
) : FilterInputStream(input) {
    private val sha = MessageDigest.getInstance("SHA-256")

    override fun read(): Int {
        checkActive()
        val b = super.read()
        if (b >= 0) {
            sha.update(b.toByte())
            onBytes(1)
        }
        return b
    }

    override fun read(b: ByteArray, off: Int, len: Int): Int {
        checkActive()
        val n = super.read(b, off, len)
        if (n > 0) {
            sha.update(b, off, n)
            onBytes(n)
        }
        return n
    }

    fun digestHex(): String =
        sha.digest().joinToString("") { (it.toInt() and 255).toString(16).padStart(2, '0') }
}

private fun drainChecked(input: InputStream, checkActive: () -> Unit) {
    val buf = ByteArray(65536)
    while (true) {
        checkActive()
        if (input.read(buf) < 0) return
    }
}

private fun readFullyOrEof(input: InputStream, buf: ByteArray, checkActive: () -> Unit): Boolean {
    var filled = 0
    while (filled < buf.size) {
        checkActive()
        val n = input.read(buf, filled, buf.size - filled)
        if (n < 0) {
            if (filled == 0) return false
            throw IOException("全量包 TAR 头不完整")
        }
        filled += n
    }
    return true
}

private fun skipExact(input: InputStream, length: Long, checkActive: () -> Unit) {
    var remaining = length
    val buf = ByteArray(65536)
    while (remaining > 0) {
        checkActive()
        val want = minOf(remaining, buf.size.toLong()).toInt()
        val n = input.read(buf, 0, want)
        if (n < 0) throw IOException("全量包提前结束")
        remaining -= n
    }
}

private fun readTarSize(header: ByteArray, offset: Int, len: Int): Long {
    val first = header[offset].toInt() and 0xff
    if (first and 0x80 != 0) {
        var value = (first and 0x7f).toLong()
        for (i in 1 until len) {
            value = (value shl 8) or (header[offset + i].toInt() and 0xff).toLong()
        }
        return value
    }
    val text = String(header, offset, len, Charsets.US_ASCII).trim('\u0000', ' ', '\t', '\r', '\n')
    if (text.isEmpty()) return 0L
    return text.toLongOrNull(8) ?: throw IOException("TAR 大小格式异常")
}

private fun verifyTarChecksum(header: ByteArray) {
    val expected = readTarSize(header, 148, 8)
    var sum = 0L
    for (i in header.indices) {
        sum += if (i in 148 until 156) 32L else (header[i].toInt() and 0xff).toLong()
    }
    if (sum != expected) throw IOException("TAR 头校验失败")
}

private fun readCString(buf: ByteArray, offset: Int, len: Int): String {
    var end = offset
    val limit = offset + len
    while (end < limit && buf[end] != 0.toByte()) end++
    return String(buf, offset, end - offset, Charsets.UTF_8)
}

private fun parsePaxHeaders(data: ByteArray): Pair<String?, Long?> {
    var path: String? = null
    var size: Long? = null
    var offset = 0
    while (offset < data.size) {
        var sp = offset
        while (sp < data.size && data[sp] != ' '.code.toByte()) sp++
        if (sp >= data.size) break
        val recLen = String(data, offset, sp - offset, Charsets.US_ASCII).toIntOrNull() ?: break
        if (recLen <= 0 || offset + recLen > data.size) break
        val rec = String(data, sp + 1, offset + recLen - (sp + 1), Charsets.UTF_8).trimEnd('\n')
        when {
            rec.startsWith("path=") -> path = rec.substringAfter("path=")
            rec.startsWith("size=") -> size = rec.substringAfter("size=").toLongOrNull()
        }
        offset += recLen
    }
    return path to size
}

private fun extractTarBundles(
    input: InputStream,
    root: File,
    missingMap: MutableMap<String, List<Bundle>>,
    checkActive: () -> Unit,
    onComplete: (Int) -> Unit,
) {
    val nameToMd5 = HashMap<String, String>()
    for ((md5, group) in missingMap) {
        for (bundle in group) {
            nameToMd5[bundle.name] = md5
        }
    }
    val extracted = HashSet<String>()
    var nextLongName: String? = null
    var nextPaxSize: Long? = null
    val header = ByteArray(512)

    while (readFullyOrEof(input, header, checkActive)) {
        if (header.all { it == 0.toByte() }) return
        verifyTarChecksum(header)

        val typeflag = header[156].toInt().toChar()
        val rawSize = readTarSize(header, 124, 12)
        val size = nextPaxSize ?: rawSize
        nextPaxSize = null
        val pad = (512L - (size % 512L)) % 512L

        if (typeflag == 'L') {
            if (size > 65536L) throw IOException("TAR 长文件名过长")
            val buf = ByteArray(size.toInt())
            if (!readFullyOrEof(input, buf, checkActive)) throw IOException("全量包提前结束")
            skipExact(input, pad, checkActive)
            nextLongName = readCString(buf, 0, buf.size)
            continue
        }
        if (typeflag == 'x') {
            if (size > 65536L) throw IOException("TAR PAX 头过大")
            val buf = ByteArray(size.toInt())
            if (!readFullyOrEof(input, buf, checkActive)) throw IOException("全量包提前结束")
            skipExact(input, pad, checkActive)
            val (paxPath, paxSize) = parsePaxHeaders(buf)
            if (paxPath != null) nextLongName = paxPath
            nextPaxSize = paxSize
            continue
        }

        val entryPath = nextLongName?.also { nextLongName = null } ?: run {
            val name = readCString(header, 0, 100)
            val magic = String(header, 257, 5, Charsets.US_ASCII)
            val prefix = if (magic == "ustar") readCString(header, 345, 155) else ""
            if (prefix.isEmpty()) name else "$prefix/$name"
        }

        val rel = entryPath.removePrefix("./")
        val targetMd5 = if (typeflag == '\u0000' || typeflag == '0') {
            rel.takeIf { it.startsWith(ARCHIVE_PREFIX) }
                ?.removePrefix(ARCHIVE_PREFIX)
                ?.let { nameToMd5[it] }
                ?.takeIf { it !in extracted }
        } else null

        val group = targetMd5?.let { missingMap[it] }
        if (targetMd5 != null && group != null) {
            val bundle = group.first()
            if (size != bundle.bytes) throw IOException("全量包内 ${bundle.name} 大小不符")
            val target = bundle.cached(root)
            if (target.exists() && !target.delete()) throw IOException("无法替换损坏的缓存")
            val tmp = File(root, "${bundle.md5}.part")
            try {
                val md5 = MessageDigest.getInstance("MD5")
                tmp.outputStream().buffered().use { out ->
                    val buf = ByteArray(65536)
                    var remaining = size
                    while (remaining > 0) {
                        checkActive()
                        val want = minOf(remaining, buf.size.toLong()).toInt()
                        val n = input.read(buf, 0, want)
                        if (n < 0) throw IOException("全量包提前结束")
                        md5.update(buf, 0, n)
                        out.write(buf, 0, n)
                        remaining -= n
                    }
                }
                val actualMd5 = md5.digest().joinToString("") { (it.toInt() and 255).toString(16).padStart(2, '0') }
                if (actualMd5 != bundle.md5) throw IOException("全量包内 ${bundle.name} MD5 校验失败")
                tmp.publish(target)
            } finally {
                tmp.delete()
            }
            skipExact(input, pad, checkActive)
            extracted.add(targetMd5)
            missingMap.remove(targetMd5)?.let { onComplete(it.size) }
        } else {
            skipExact(input, size + pad, checkActive)
        }
    }
}
