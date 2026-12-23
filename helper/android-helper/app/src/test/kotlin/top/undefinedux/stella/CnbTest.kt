package top.undefinedux.stella

import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineStart
import kotlinx.coroutines.launch
import kotlinx.coroutines.withTimeout
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import kotlinx.coroutines.CancellationException
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okio.Buffer
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.ByteArrayOutputStream
import java.io.IOException
import java.util.zip.GZIPOutputStream

class CnbTest {
    @get:Rule val tmp = TemporaryFolder()
    private val data = "bundle"
    private val file = Bundle("one.unity3d", data.byteInputStream().digestHex(), data.length.toLong())
    private val oid = data.byteInputStream().digestHex("SHA-256")
    private val pointer = "version https://git-lfs.github.com/spec/v1\noid sha256:$oid\nsize 6\n"
    private fun limited() = MockResponse().setResponseCode(429)
    private fun failed() = MockResponse().setResponseCode(503)

    @Test fun rateLimitDoesNotSpendThreeRetries() {
        MockWebServer().use { server ->
            server.enqueue(failed())
            server.enqueue(limited())
            server.enqueue(limited().setHeader("Retry-After", "7"))
            server.enqueue(limited())
            server.enqueue(limited())
            server.enqueue(failed())
            server.enqueue(failed())
            server.enqueue(MockResponse().setBody(data))
            val waits = mutableListOf<Long>()
            val client = Cnb(server.url("/repo").toString(), { waits.add(it) })
            runBlocking {
                client.download(tmp.root, file)
                client.download(tmp.root, file)
            }
            assertEquals(listOf(1000L, 2000L, 7000L, 8000L, 16000L, 2000L, 4000L), waits)
            assertEquals(8, server.requestCount)
            assertTrue(file.cached(tmp.root).matches(file))
        }
    }

    @Test fun lfsBacksOffAtEachStageAndChecksHashes() {
        MockWebServer().use { server ->
            val payload = server.url("/bundle")
            val batch = """{"objects":[{"oid":"$oid","actions":{"download":{"href":"$payload"}}}]}"""
            server.enqueue(MockResponse().setBody(pointer))
            server.enqueue(limited())
            server.enqueue(MockResponse().setBody(batch))
            server.enqueue(limited())
            server.enqueue(MockResponse().setBody("broken"))
            server.enqueue(MockResponse().setBody(data))
            val client = Cnb(server.url("/repo").toString(), {})
            runBlocking { client.download(tmp.root, file) }
            assertEquals("/repo/-/git/raw/patch/android/one.unity3d", server.takeRequest().path)
            repeat(2) { assertEquals("/repo.git/info/lfs/objects/batch", server.takeRequest().path) }
            repeat(3) { assertEquals("/bundle", server.takeRequest().path) }
            assertTrue(file.cached(tmp.root).matches(file))
        }
    }

    @Test fun ordinaryFailuresAreBoundedAndDoNotPublish() {
        MockWebServer().use { server ->
            repeat(4) { server.enqueue(MockResponse().setBody("broken")) }
            val client = Cnb(server.url("/repo").toString(), {})
            assertThrows(IOException::class.java) { runBlocking { client.download(tmp.root, file) } }
            assertEquals(4, server.requestCount)
            assertTrue(tmp.root.listFiles()!!.isEmpty())
        }
    }

    @Test fun sharedBackoffBlocksOtherFiles() {
        MockWebServer().use { server ->
            server.enqueue(limited())
            val started = CompletableDeferred<Unit>()
            val release = CompletableDeferred<Unit>()
            val client = Cnb(server.url("/repo").toString(), {
                started.complete(Unit)
                release.await()
            })
            runBlocking {
                withTimeout(10000) {
                    val first = launch { client.download(tmp.root, file) }
                    started.await()
                    server.enqueue(MockResponse().setBody("other"))
                    val other = Bundle("other.unity3d", "other".byteInputStream().digestHex(), 5)
                    val second = launch(start = CoroutineStart.UNDISPATCHED) { client.download(tmp.root, other) }
                    assertEquals(1, server.requestCount)
                    // Resume only the second task after cancelling the throttled one.
                    first.cancel()
                    second.join()
                    assertTrue(other.cached(tmp.root).matches(other))
                }
            }
        }
    }

    @Test fun fourParallelWorkersAndDuplicateDigest() {
        MockWebServer().use { server ->
            val barrier = CountDownLatch(4)
            server.dispatcher = object : okhttp3.mockwebserver.Dispatcher() {
                override fun dispatch(request: okhttp3.mockwebserver.RecordedRequest): MockResponse {
                    barrier.countDown()
                    if (!barrier.await(5, TimeUnit.SECONDS)) return failed()
                    return MockResponse().setBody(request.path!!.substringAfterLast('/').substringBefore('.'))
                }
            }
            val client = Cnb(server.url("/repo").toString(), {})
            val files = (1..6).map { Bundle("$it.unity3d", it.toString().byteInputStream().digestHex(), 1) }
            val completed = AtomicInteger()
            runBlocking {
                client.downloadAll(tmp.root, files + files.first().copy(name = "alias.unity3d")) {
                    completed.addAndGet(it)
                }
            }
            assertEquals(6, server.requestCount)
            assertEquals(7, completed.get())
            assertTrue(files.all { it.cached(tmp.root).matches(it) })
        }
    }

    @Test fun cancelDuringLimitWait() {
        MockWebServer().use { server ->
            server.enqueue(limited())
            val client = Cnb(server.url("/repo").toString(), { throw CancellationException() })
            assertThrows(CancellationException::class.java) { runBlocking { client.latest(tmp.root) } }
            assertEquals(1, server.requestCount)
        }
        assertEquals(60000L, retryAfter("Thu, 1 Jan 1970 00:01:00 GMT", 0))
    }

    @Test fun rejectsDuplicatesAndTraversal() {
        val json = """{"release_version":"8","platforms":{"android":{"cn":2612221755}}}"""
        val header = "\$RES_VER:8\n\$CLIENT_VER:2.0.0\n"
        val entry = "one.unity3d|${file.md5}|6|0|\n"
        assertEquals("2612221755", Patch.parse(json, header + entry).cn)
        for (bad in listOf("", entry + entry, "../$entry", entry.replace("|6|", "|0|"))) {
            assertThrows(IllegalArgumentException::class.java) { Patch.parse(json, header + bad) }
        }
        assertThrows(IllegalArgumentException::class.java) { validate(DIR + "../x.unity3d", true) }
        assertThrows(IllegalArgumentException::class.java) { validate(MANIFEST, true) }
    }

    private fun tarGz(entries: List<Pair<String, ByteArray>>): ByteArray {
        val tar = ByteArrayOutputStream()
        for ((name, body) in entries) {
            val header = ByteArray(512)
            name.toByteArray(Charsets.UTF_8).copyInto(header, 0)
            "0000644\u0000".toByteArray(Charsets.US_ASCII).copyInto(header, 100)
            "0000000\u0000".toByteArray(Charsets.US_ASCII).copyInto(header, 108)
            "0000000\u0000".toByteArray(Charsets.US_ASCII).copyInto(header, 116)
            body.size.toString(8).padStart(11, '0').plus('\u0000').toByteArray(Charsets.US_ASCII).copyInto(header, 124)
            "00000000000\u0000".toByteArray(Charsets.US_ASCII).copyInto(header, 136)
            for (i in 148 until 156) header[i] = ' '.code.toByte()
            header[156] = '0'.code.toByte()
            "ustar\u000000".toByteArray(Charsets.US_ASCII).copyInto(header, 257)
            val sum = header.sumOf { (it.toInt() and 0xff).toLong() }
            (sum.toString(8).padStart(6, '0') + "\u0000 ").toByteArray(Charsets.US_ASCII).copyInto(header, 148)
            tar.write(header)
            tar.write(body)
            val pad = (512 - (body.size % 512)) % 512
            if (pad > 0) tar.write(ByteArray(pad))
        }
        tar.write(ByteArray(1024))
        val gz = ByteArrayOutputStream()
        GZIPOutputStream(gz).use { it.write(tar.toByteArray()) }
        return gz.toByteArray()
    }

    @Test fun downloadsFullArchiveWhenMissingExceedsHalf() {
        val aBytes = "aaaa".toByteArray() // 4 bytes cached (40%)
        val bBytes = "bbbbbb".toByteArray() // 6 bytes missing (60% > 50%)
        val a = Bundle("a.unity3d", aBytes.inputStream().digestHex(), aBytes.size.toLong())
        val b = Bundle("b.unity3d", bBytes.inputStream().digestHex(), bBytes.size.toLong())
        a.cached(tmp.root).writeBytes(aBytes)

        val archive = tarGz(listOf(
            "patch/and/ss_and.mani" to "\$RES_VER:202612231200\n".toByteArray(),
            "patch/and/a.unity3d" to aBytes,
            "patch/and/b.unity3d" to bBytes,
        ))
        val sha = archive.inputStream().digestHex("SHA-256")
        MockWebServer().use { server ->
            server.enqueue(MockResponse().setBody("$sha  patch-android.tar.gz\n"))
            server.enqueue(MockResponse().setBody(Buffer().write(archive)))
            val client = Cnb(server.url("/repo").toString(), {})
            val completed = AtomicInteger()
            runBlocking {
                client.downloadAll(tmp.root, listOf(a, b), release = "202612231200") {
                    completed.addAndGet(it)
                }
            }
            assertEquals(2, completed.get())
            assertEquals(2, server.requestCount)
            assertEquals("/repo/-/releases/download/patch-202612231200/patch-android.tar.gz.sha256", server.takeRequest().path)
            assertEquals("/repo/-/releases/download/patch-202612231200/patch-android.tar.gz", server.takeRequest().path)
            assertTrue(b.cached(tmp.root).matches(b))
        }
    }

    @Test fun usesPerFileAtOrBelowHalfAndFallsBackOnArchive404() {
        val aBytes = "aaaaa".toByteArray() // 5 bytes cached (50% missing -> per-file)
        val bBytes = "bbbbb".toByteArray() // 5 bytes missing
        val a = Bundle("a.unity3d", aBytes.inputStream().digestHex(), aBytes.size.toLong())
        val b = Bundle("b.unity3d", bBytes.inputStream().digestHex(), bBytes.size.toLong())
        a.cached(tmp.root).writeBytes(aBytes)

        MockWebServer().use { server ->
            server.enqueue(MockResponse().setBody("bbbbb"))
            val client = Cnb(server.url("/repo").toString(), {})
            val completed = AtomicInteger()
            runBlocking {
                client.downloadAll(tmp.root, listOf(a, b), release = "202612231200") {
                    completed.addAndGet(it)
                }
            }
            assertEquals(2, completed.get())
            assertEquals(1, server.requestCount)
            assertEquals("/repo/-/git/raw/patch/android/b.unity3d", server.takeRequest().path)

            // 100% missing with archive 404 -> falls back cleanly to per-file raw/LFS.
            a.cached(tmp.root).delete()
            b.cached(tmp.root).delete()
            server.dispatcher = object : okhttp3.mockwebserver.Dispatcher() {
                override fun dispatch(request: okhttp3.mockwebserver.RecordedRequest): MockResponse = when (request.path) {
                    "/repo/-/git/raw/patch/android/a.unity3d" -> MockResponse().setBody("aaaaa")
                    "/repo/-/git/raw/patch/android/b.unity3d" -> MockResponse().setBody("bbbbb")
                    else -> MockResponse().setResponseCode(404)
                }
            }
            completed.set(0)
            runBlocking {
                client.downloadAll(tmp.root, listOf(a, b), release = "202612231200") {
                    completed.addAndGet(it)
                }
            }
            assertEquals(2, completed.get())
            assertTrue(a.cached(tmp.root).matches(a))
            assertTrue(b.cached(tmp.root).matches(b))
        }
    }
}
