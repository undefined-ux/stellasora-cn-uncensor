package top.undefinedux.stella

import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.launch
import kotlinx.coroutines.currentCoroutineContext
import java.util.concurrent.ConcurrentLinkedQueue
import kotlinx.coroutines.delay
import kotlinx.coroutines.ensureActive
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.ResponseBody
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject
import java.io.File
import java.io.IOException
import java.time.ZonedDateTime
import java.time.format.DateTimeFormatter
import java.util.concurrent.TimeUnit

private const val REPO = "https://cnb.cool/undefined-ux/stellasora-cn-uncensor"
private const val LFS = "application/vnd.git-lfs+json"
private val client = OkHttpClient.Builder()
    .readTimeout(40, TimeUnit.SECONDS)
    .retryOnConnectionFailure(false)
    .followSslRedirects(false)
    .build()

private class Throttled(val waitMs: Long) : IOException()

internal fun retryAfter(value: String?, now: Long = System.currentTimeMillis()): Long {
    val s = value?.trim() ?: return 0
    s.toLongOrNull()?.let { return it.coerceIn(0, Long.MAX_VALUE / 1000) * 1000 }
    return runCatching {
        (ZonedDateTime.parse(s, DateTimeFormatter.RFC_1123_DATE_TIME).toInstant().toEpochMilli() - now)
            .coerceAtLeast(0)
    }.getOrDefault(0)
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

    suspend fun downloadAll(root: File, files: List<Bundle>, onComplete: (Int) -> Unit) = coroutineScope {
        // Cache paths are keyed by digest. Identical files must never share an active .part writer.
        val groups = files.groupBy { it.md5 }.values
        val queue = ConcurrentLinkedQueue(groups)
        repeat(minOf(4, groups.size)) {
            launch(Dispatchers.IO) {
                while (true) {
                    currentCoroutineContext().ensureActive()
                    val group = queue.poll() ?: break
                    val b = group.first()
                    check(group.all { it.bytes == b.bytes }) { "清单中相同摘要的文件大小不一致" }
                    if (synchronized(waits) { waits.isEmpty() }) report("下载与校验 · ${b.name}")
                    download(root, b)
                    onComplete(group.size)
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
