package io.github.undefinedux.stellasoracncensorremover

import io.github.undefinedux.stellasoracncensorremover.proxy.SmallCdnCache
import okhttp3.Protocol
import okhttp3.Request
import okhttp3.Response
import okhttp3.ResponseBody.Companion.toResponseBody
import okio.ByteString.Companion.encodeUtf8
import org.junit.Assert.assertEquals
import org.junit.Test

class SmallCdnCacheTest {
    @Test
    fun onlyReusesVerifiedCompleteResponsesForTheSameUrlAndChecksum() {
        val cache = SmallCdnCache()
        val full = Request.Builder().url("https://cdn.example/res/and/5/hash/sample.wem").build()
        val checksum = "hello".encodeUtf8().md5().hex()
        var fetches = 0

        fun read(request: Request, digest: String = checksum, content: String = "hello", status: Int = 200): String =
            cache.execute(request, digest) {
                fetches++
                Response.Builder()
                    .request(request)
                    .protocol(Protocol.HTTP_1_1)
                    .code(status)
                    .message("response")
                    .header("Content-Length", content.length.toString())
                    .body(content.toResponseBody())
                    .build()
            }.use { it.body!!.string() }

        assertEquals("hello", read(full))
        assertEquals("hello", read(full, content = "uncached"))
        assertEquals(1, fetches)

        val range = full.newBuilder().header("Range", "bytes=0-1").build()
        assertEquals("he", read(range, content = "he", status = 206))
        assertEquals("he", read(range, content = "he", status = 206))
        assertEquals("hello", read(full))
        assertEquals(3, fetches)

        val other = full.newBuilder().url("https://other.example/res/and/5/hash/sample.wem").build()
        assertEquals("missing", read(other, content = "missing", status = 404))
        assertEquals("invalid", read(other, content = "invalid"))
        assertEquals("hello", read(other))
        assertEquals("hello", read(other, content = "uncached"))
        assertEquals(6, fetches)

        val newDigest = "new".encodeUtf8().md5().hex()
        assertEquals("new", read(full, newDigest, content = "new"))
        assertEquals(7, fetches)
    }
}
