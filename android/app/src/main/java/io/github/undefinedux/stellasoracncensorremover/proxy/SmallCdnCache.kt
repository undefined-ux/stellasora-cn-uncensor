package io.github.undefinedux.stellasoracncensorremover.proxy

import okhttp3.Headers
import okhttp3.HttpUrl
import okhttp3.Protocol
import okhttp3.Request
import okhttp3.Response
import okhttp3.ResponseBody
import okhttp3.ResponseBody.Companion.toResponseBody
import okio.Buffer
import okio.ByteString
import okio.ForwardingSource
import okio.buffer
import java.util.concurrent.TimeUnit

internal class SmallCdnCache {
    private val entries = LinkedHashMap<Key, Entry>(16, 0.75f, true)
    private var totalBytes = 0

    fun execute(request: Request, checksum: String?, fetch: () -> Response): Response {
        if (checksum == null || !md5.matches(checksum) || !request.canUseCache()) return fetch()
        val key = Key(request.url, checksum)
        get(key)?.let { return it.toResponse(request) }

        val response = fetch()
        val body = response.body ?: return response
        val length = body.contentLength()
        val policy = response.cacheControl
        if (response.code != 200 || length !in 1L..MAX_FILE_BYTES || policy.noCache || policy.noStore ||
            policy.isPrivate || policy.maxAgeSeconds == 0 || response.header("Vary") != null ||
            response.header("Content-Range") != null || response.header("Set-Cookie") != null ||
            !response.header("Content-Encoding", "identity").equals("identity", ignoreCase = true)
        ) return response

        val age = response.header("Age")?.toLongOrNull()?.coerceAtLeast(0) ?: 0
        val ttl = if (policy.maxAgeSeconds >= 0) {
            minOf(TimeUnit.SECONDS.toNanos((policy.maxAgeSeconds - age).coerceAtLeast(0)), MAX_AGE)
        } else {
            MAX_AGE
        }
        if (ttl == 0L) return response
        val expiresAt = System.nanoTime() + ttl

        // Copy verified bytes as the proxy streams them to the client.
        val captured = Buffer()
        val source = object : ForwardingSource(body.source()) {
            private var withinLimit = true

            override fun read(sink: Buffer, byteCount: Long): Long {
                val offset = sink.size
                val read = super.read(sink, byteCount)
                if (!withinLimit) return read
                if (read > 0) {
                    if (captured.size + read <= length) {
                        sink.copyTo(captured, offset, read)
                    } else {
                        withinLimit = false
                        captured.clear()
                    }
                }
                if (read == -1L && captured.size == length) {
                    val content = captured.readByteString()
                    if (content.md5().hex() == checksum) {
                        put(key, Entry(response.headers, response.protocol, response.message, content, expiresAt))
                    }
                }
                return read
            }
        }.buffer()
        return response.newBuilder().body(object : ResponseBody() {
            override fun contentType() = body.contentType()
            override fun contentLength() = length
            override fun source() = source
        }).build()
    }

    @Synchronized
    private fun get(key: Key): Entry? {
        val entry = entries[key] ?: return null
        if (System.nanoTime() - entry.expiresAt < 0) return entry
        entries.remove(key)
        totalBytes -= entry.content.size
        return null
    }

    @Synchronized
    private fun put(key: Key, entry: Entry) {
        totalBytes -= entries.put(key, entry)?.content?.size ?: 0
        totalBytes += entry.content.size
        val oldest = entries.values.iterator()
        while (totalBytes > MAX_TOTAL_BYTES || entries.size > MAX_ENTRIES) {
            totalBytes -= oldest.next().content.size
            oldest.remove()
        }
    }

    private fun Request.canUseCache(): Boolean = method == "GET" &&
        !cacheControl.noCache && !cacheControl.noStore && cacheControl.maxAgeSeconds != 0 &&
        header("Pragma") == null && uncachedHeaders.none { header(it) != null }

    private data class Key(val url: HttpUrl, val checksum: String)

    private data class Entry(
        val headers: Headers,
        val protocol: Protocol,
        val message: String,
        val content: ByteString,
        val expiresAt: Long,
    ) {
        fun toResponse(request: Request): Response = Response.Builder()
            .request(request)
            .protocol(protocol)
            .code(200)
            .message(message)
            .headers(headers)
            .body(content.toResponseBody())
            .build()
    }

    companion object {
        private const val MAX_FILE_BYTES = 128L * 1024
        private const val MAX_TOTAL_BYTES = 16 * 1024 * 1024
        private const val MAX_ENTRIES = 2048
        private val MAX_AGE = TimeUnit.MINUTES.toNanos(15)
        private val md5 = Regex("[0-9a-f]{32}")
        private val uncachedHeaders = listOf(
            "Range", "If-Range", "If-None-Match", "If-Match", "If-Modified-Since", "If-Unmodified-Since",
            "Authorization", "Cookie",
        )
    }
}
