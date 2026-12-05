package io.github.undefinedux.stellasoracncensorremover

import io.github.undefinedux.stellasoracncensorremover.proxy.BaseChainStep
import io.github.undefinedux.stellasoracncensorremover.proxy.CdnIndex
import io.github.undefinedux.stellasoracncensorremover.proxy.CdnPlatform
import io.github.undefinedux.stellasoracncensorremover.proxy.CdnRegion
import io.github.undefinedux.stellasoracncensorremover.proxy.DeltaPatcher
import io.github.undefinedux.stellasoracncensorremover.proxy.GameClientConfigJson
import io.github.undefinedux.stellasoracncensorremover.proxy.InMemoryProxyRouteStore
import io.github.undefinedux.stellasoracncensorremover.proxy.ProxyConfig
import io.github.undefinedux.stellasoracncensorremover.proxy.ProxyEventSink
import io.github.undefinedux.stellasoracncensorremover.proxy.ProxyRouteEntry
import io.github.undefinedux.stellasoracncensorremover.proxy.ReverseProxyServer
import io.github.undefinedux.stellasoracncensorremover.proxy.RouteAction
import io.github.undefinedux.stellasoracncensorremover.proxy.parseBaseChainFromRecipeJson
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okio.Buffer
import org.apache.commons.compress.compressors.bzip2.BZip2CompressorOutputStream
import org.junit.After
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Before
import org.junit.Test
import java.io.ByteArrayOutputStream
import java.io.DataOutputStream
import java.io.File
import java.io.IOException
import java.nio.file.Files
import java.security.MessageDigest
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.TimeUnit
import java.util.zip.DeflaterOutputStream
import javax.crypto.Cipher
import javax.crypto.spec.IvParameterSpec
import javax.crypto.spec.SecretKeySpec

class ReverseProxyServerTest {

    private lateinit var upstream: MockWebServer
    private lateinit var proxy: ReverseProxyServer
    private lateinit var client: OkHttpClient
    private val loggedRequests = CopyOnWriteArrayList<String>()

    private val recordingSink = object : ProxyEventSink {
        override fun onInfo(message: String) {}
        override fun onWarn(message: String) {}
        override fun onError(message: String, method: String?, path: String?, durationMs: Long?) {
            loggedRequests.add("ERR:$method:$path:$message")
        }

        override fun onRequest(
            method: String,
            path: String,
            statusCode: Int,
            durationMs: Long,
            bytesTransferred: Long,
            message: String,
        ) {
            loggedRequests.add("$method:$path:$statusCode:$bytesTransferred")
        }

        override fun onConnectionOpened() {}
        override fun onConnectionClosed() {}
    }

    @Before
    fun setUp() {
        upstream = MockWebServer()
        upstream.start()
        val upstreamBase = upstream.url("/res").toString().trimEnd('/')

        proxy = ReverseProxyServer(
            config = ProxyConfig(
                bindHost = "127.0.0.1",
                bindPort = 0,
                mountPath = "/res",
                upstreamBaseUrl = upstreamBase,
            ),
            eventSink = recordingSink,
        )
        proxy.start()

        client = OkHttpClient.Builder()
            .followRedirects(false)
            .build()
    }

    @After
    fun tearDown() {
        proxy.stop()
        upstream.shutdown()
        client.dispatcher.executorService.shutdown()
        client.connectionPool.evictAll()
    }

    @Test
    fun pathMapping_preservesCdnPathsAtRootMount() {
        val defaultProxy = ReverseProxyServer(ProxyConfig())
        val manifestPath = "/res/and/158/d3f53452b55fd1084ab540a03ff5868e/ss_and.mani"
        assertEquals(
            "https://nova-static.stargazer-games.com/",
            defaultProxy.mapTargetToUpstream("/"),
        )
        assertEquals(
            "https://nova-static.stargazer-games.com/meta/and.html",
            defaultProxy.mapTargetToUpstream("/meta/and.html"),
        )
        assertEquals(
            "https://nova-static.stargazer-games.com/meta/win.html",
            defaultProxy.mapTargetToUpstream("/meta/win.html"),
        )
        assertEquals(
            "https://nova-static.stargazer-games.com$manifestPath?v=42&t=1",
            defaultProxy.mapTargetToUpstream("http://127.0.0.1:5123$manifestPath?v=42&t=1"),
        )
        assertEquals("http://127.0.0.1:5123", defaultProxy.config.localBaseUrl)
        assertNull(defaultProxy.mapTargetToUpstream("*"))
    }

    @Test
    fun pathMapping_handlesCustomMountRootSubpathAndQuery() {
        val upstreamBase = upstream.url("/res").toString()
        assertEquals(upstreamBase, proxy.mapTargetToUpstream("/res"))
        assertEquals("$upstreamBase/", proxy.mapTargetToUpstream("/res/"))
        assertEquals(
            "$upstreamBase/assets/ab%20c/file.bundle?v=42&t=1",
            proxy.mapTargetToUpstream("/res/assets/ab%20c/file.bundle?v=42&t=1"),
        )
        assertNull(proxy.mapTargetToUpstream("/"))
        assertNull(proxy.mapTargetToUpstream("/resource/test"))
    }

    @Test
    fun regionalRouting_preservesChinaManifestAndFallsBackAfterInternational404() {
        val folder = "0123456789abcdef0123456789abcdef"
        val artwork = "char_2d_10801.unity3d"
        val patched = "char_2d_11101.unity3d"
        val textures = "char_avg_2d_avg5_98765.unity3d"
        val main = "ss_and.mani"
        val additional = "ss_and_add.mani"
        val patch = "p_1_m.ss_and.mani"
        val lua = "lua.arcx"

        val commonEntries = mapOf(main to "manifest", additional to "additional")
        val chinaIndex = commonEntries + mapOf(
            artwork to "cn-art", patched to "cn-patched", "p_1_u.$patched" to "diff", textures to "cn-textures",
            patch to "patch", lua to "cn-lua", "adventure.unity3d" to "cn-adventure",
        )
        val internationalIndex = commonEntries + mapOf(
            artwork to "intl-art", patched to "intl-patched", textures to "intl-textures", lua to "intl-lua",
            "adventure.unity3d" to "intl-adventure", "image-intl-only.unity3d" to "intl-only",
        )
        val chinaMain = "\$RES_VER:1\n\$BIN_DIFF_PATCH_VER:1\n$artwork|cn-art|20|200|CN\n" +
            "$patched|cn-patched|30|300|\n$textures|cn-textures|30|300|\nadventure.unity3d|cn-adventure|20|200|\n"
        val chinaAdditional = "\$RES_VER:1\n$lua|cn-lua|10|@SCR|\n"
        val intlMain = "\$RES_VER:2\n$artwork|intl-art|25|250|INTL\n$patched|intl-patched|37|370|\n" +
            "$textures|intl-textures|40|400|\nadventure.unity3d|intl-adventure|25|250|\nimage-intl-only.unity3d|intl-only|5|5|\n"
        val intlAdditional = "\$RES_VER:2\n$lua|intl-lua|15|@SCR|\n"
        upstream.enqueue(encryptedIndex(CdnRegion.CHINA, 151, folder, chinaIndex))
        upstream.enqueue(MockResponse().setBody(chinaMain))
        upstream.enqueue(MockResponse().setBody(chinaAdditional))
        upstream.enqueue(encryptedIndex(CdnRegion.INTERNATIONAL, 158, folder, internationalIndex))
        upstream.enqueue(MockResponse().setBody(intlMain))
        upstream.enqueue(MockResponse().setBody(intlAdditional))
        upstream.enqueue(MockResponse().setBody("\$RES_VER:2\n$artwork|cn-art|20|200|\n$patched|cn-patched|30|300|\n"))
        upstream.enqueue(MockResponse().setBody("Chinese script"))
        upstream.enqueue(MockResponse().setResponseCode(206).setBody("texture"))
        upstream.enqueue(MockResponse().setResponseCode(404))
        upstream.enqueue(MockResponse().setBody("Chinese artwork"))
        upstream.enqueue(MockResponse().setBody("Chinese artwork"))

        val localUpstreamClient = createRegionRoutingClient()
        val defaultProxy = ReverseProxyServer(ProxyConfig(bindPort = 0), recordingSink, localUpstreamClient)
        defaultProxy.start()
        try {
            val base = "http://127.0.0.1:${defaultProxy.boundPort}/res/and"
            fun get(path: String, range: String? = null): String = client.newCall(
                Request.Builder().url("$base/$path").apply { if (range != null) header("Range", range) }.build(),
            ).execute().use { response ->
                assertTrue(response.isSuccessful)
                response.body!!.string()
            }
            val expected = chinaMain.replace("cn-art|20|200", "intl-art|25|250")
                .replace("cn-textures|30|300", "intl-textures|40|400")
            assertEquals(expected, get(main))
            client.newCall(Request.Builder().url("$base/$main").head().build()).execute().use {
                assertEquals(200, it.code)
                assertEquals(expected.toByteArray().size.toString(), it.header("Content-Length"))
            }
            assertEquals(chinaAdditional, get(additional))
            assertTrue(get(patch).contains("$artwork|intl-art|25|250|\n$patched|cn-patched|30|300|"))
            assertEquals("Chinese script", get(lua))
            assertEquals("texture", get(textures, "bytes=0-6"))
            assertEquals("Chinese artwork", get("$artwork?rev=7", "bytes=0-5"))
            assertEquals(expected.replace("intl-art|25|250", "cn-art|20|200"), get(main))
            assertEquals("Chinese artwork", get(artwork, "bytes=0-5"))

            val paths = (1..12).map { upstream.takeRequest(3, TimeUnit.SECONDS)!! }
            assertEquals(
                listOf(
                    "/cn/meta/and.html", "/cn/res/and/151/$folder/$main", "/cn/res/and/151/$folder/$additional",
                    "/intl/meta/and.html", "/intl/res/and/158/$folder/$main", "/intl/res/and/158/$folder/$additional",
                    "/cn/res/and/151/$folder/$patch", "/cn/res/and/151/$folder/$lua", "/intl/res/and/158/$folder/$textures",
                    "/intl/res/and/158/$folder/$artwork?rev=7", "/cn/res/and/151/$folder/$artwork?rev=7", "/cn/res/and/151/$folder/$artwork",
                ),
                paths.map { it.path },
            )
            assertEquals(listOf("bytes=0-6", "bytes=0-5", null, null), paths.takeLast(4).map { it.getHeader("Range") })
        } finally {
            defaultProxy.stop()
            localUpstreamClient.connectionPool.evictAll()
        }
    }

    @Test
    fun windowsPlatformRouting_rewritesWinManifestAndMetaIndex() {
        val folder = "0123456789abcdef0123456789abcdef"
        val intlFolder = "fedcba9876543210fedcba9876543210"
        val iconBundle = "icon-0.unity3d"
        val aliasBundle = "disc_3003.unity3d"
        val main = "ss_win.mani"
        val additional = "ss_win_add.mani"

        val localPayload = "WIN-PATCHED-ICON-PAYLOAD".toByteArray()
        val localMd5 = DeltaPatcher.md5Hex(localPayload)

        val chinaIndex = mapOf(
            main to "win-mani",
            additional to "win-add",
            iconBundle to "cn-win-icon",
            aliasBundle to "cn-win-disc",
        )
        val chinaMain = "\$RES_VER:20\n$iconBundle|cn-win-icon|100|111|\n$aliasBundle|cn-win-disc|200|222|\n"
        val chinaAdd = "\$RES_VER:20\n"

        val winStore = InMemoryProxyRouteStore(
            routesByFilename = mapOf(
                iconBundle to ProxyRouteEntry(
                    filename = iconBundle,
                    action = RouteAction.LOCAL,
                    strategy = "patch_textures",
                    layer = "PS",
                    requestPath = "/res/win/$iconBundle",
                    cnRequestPath = "/res/win/151/$folder/$iconBundle",
                    proxyTarget = "overlays/$iconBundle",
                    officialMd5 = "cn-win-icon",
                    officialSize = 100L,
                    officialCrc = "111",
                    targetMd5 = localMd5,
                    targetSha256 = "0".repeat(64),
                    targetSize = localPayload.size.toLong(),
                    targetCrc = "555001",
                ),
                aliasBundle to ProxyRouteEntry(
                    filename = aliasBundle,
                    action = RouteAction.ALIAS,
                    strategy = "reuse_foreign",
                    layer = "IR",
                    requestPath = "/res/win/$aliasBundle",
                    cnRequestPath = "/res/win/151/$folder/$aliasBundle",
                    proxyTarget = "https://nova-static.stargazer-games.com/res/win/158/$intlFolder/$aliasBundle",
                    officialMd5 = "cn-win-disc",
                    officialSize = 200L,
                    officialCrc = "222",
                    targetMd5 = "intl-win-disc-md5",
                    targetSha256 = "1".repeat(64),
                    targetSize = 180L,
                    targetCrc = "555002",
                ),
            ),
            localBytes = mapOf("overlays/$iconBundle" to localPayload),
        )

        upstream.enqueue(encryptedIndex(CdnRegion.CHINA, 151, folder, chinaIndex))
        upstream.enqueue(MockResponse().setBody(chinaMain))
        upstream.enqueue(MockResponse().setBody(chinaAdd))
        upstream.enqueue(MockResponse().setBody("INTL-WIN-DISC"))

        val localUpstreamClient = createRegionRoutingClient()
        val winProxy = ReverseProxyServer(
            config = ProxyConfig(bindPort = 0, defaultPlatform = CdnPlatform.WINDOWS),
            eventSink = recordingSink,
            upstreamClient = localUpstreamClient,
            routeStores = mapOf(CdnPlatform.WINDOWS to winStore),
        )
        winProxy.start()
        try {
            val root = "http://127.0.0.1:${winProxy.boundPort}"

            val mani = client.newCall(Request.Builder().url("$root/res/win/$main").build()).execute().use {
                assertEquals(200, it.code)
                it.body!!.string()
            }
            assertTrue(mani.contains("$iconBundle|$localMd5|${localPayload.size}|555001|"))
            assertTrue(mani.contains("$aliasBundle|intl-win-disc-md5|180|555002|"))

            val metaBytes = client.newCall(Request.Builder().url("$root/meta/win.html").build()).execute().use {
                assertEquals(200, it.code)
                it.body!!.bytes()
            }
            val decoded = CdnIndex.decode(metaBytes, CdnRegion.CHINA.indexKey, CdnPlatform.WINDOWS.mainManifest)
            assertEquals(DeltaPatcher.md5Hex(mani.toByteArray(Charsets.UTF_8)), decoded[main]?.checksum)
            assertEquals(localMd5, decoded[iconBundle]?.checksum)
            assertEquals("intl-win-disc-md5", decoded[aliasBundle]?.checksum)

            // Both `/res/win/...` and `/win/...` work seamlessly
            client.newCall(Request.Builder().url("$root/win/151/$folder/$iconBundle").build()).execute().use {
                assertEquals(200, it.code)
                assertArrayEquals(localPayload, it.body!!.bytes())
            }
            client.newCall(Request.Builder().url("$root/res/win/151/$folder/$aliasBundle").build()).execute().use {
                assertEquals(200, it.code)
                assertEquals("INTL-WIN-DISC", it.body!!.string())
            }

            val reqPaths = (1..4).map { upstream.takeRequest(3, TimeUnit.SECONDS)!!.path }
            assertEquals(
                listOf(
                    "/cn/meta/win.html",
                    "/cn/res/win/151/$folder/$main",
                    "/cn/res/win/151/$folder/$additional",
                    "/intl/res/win/158/$intlFolder/$aliasBundle",
                ),
                reqPaths,
            )
        } finally {
            winProxy.stop()
            localUpstreamClient.connectionPool.evictAll()
        }
    }

    @Test
    fun getRequest_forwardsPathQueryHeadersAndStreamsBody() {
        val payload = ByteArray(150_000) { (it % 251).toByte() }
        upstream.enqueue(
            MockResponse()
                .setResponseCode(200)
                .addHeader("Content-Type", "application/octet-stream")
                .addHeader("ETag", "\"abc-123\"")
                .setBody(Buffer().write(payload))
        )

        val request = Request.Builder()
            .url("http://127.0.0.1:${proxy.boundPort}/res/bundles/char_01.bin?rev=7")
            .header("X-Test-Client", "StellaSora")
            .build()

        client.newCall(request).execute().use { response ->
            assertEquals(200, response.code)
            assertEquals("\"abc-123\"", response.header("ETag"))
            assertEquals("application/octet-stream", response.header("Content-Type"))
            assertArrayEquals(payload, response.body!!.bytes())
        }

        val recorded = upstream.takeRequest()
        assertEquals("GET", recorded.method)
        assertEquals("/res/bundles/char_01.bin?rev=7", recorded.path)
        assertEquals("StellaSora", recorded.getHeader("X-Test-Client"))
        val expectedPrefix = "GET:/res/bundles/char_01.bin?rev=7:200:150000"
        val deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(2)
        while (!loggedRequests.any { it.startsWith(expectedPrefix) } && System.nanoTime() < deadline) {
            Thread.sleep(10)
        }
        assertTrue(loggedRequests.any { it.startsWith(expectedPrefix) })
    }

    @Test
    fun unmatchedPath_returns404() {
        val request = Request.Builder()
            .url("http://127.0.0.1:${proxy.boundPort}/other/file.txt")
            .build()

        client.newCall(request).execute().use { response ->
            assertEquals(404, response.code)
        }
        assertEquals(0, upstream.requestCount)
    }

    @Test
    fun headAndRangeRequests_preservedAccurately() {
        upstream.enqueue(
            MockResponse()
                .setResponseCode(200)
                .addHeader("Content-Length", "987654")
        )
        val headReq = Request.Builder()
            .url("http://127.0.0.1:${proxy.boundPort}/res/patch.pak")
            .head()
            .build()
        client.newCall(headReq).execute().use { response ->
            assertEquals(200, response.code)
            assertEquals("987654", response.header("Content-Length"))
            assertEquals(0, response.body!!.bytes().size)
        }

        upstream.enqueue(
            MockResponse()
                .setResponseCode(206)
                .addHeader("Content-Range", "bytes 0-4/10")
                .setBody("hello")
        )
        val rangeReq = Request.Builder()
            .url("http://127.0.0.1:${proxy.boundPort}/res/patch.pak")
            .header("Range", "bytes=0-4")
            .build()
        client.newCall(rangeReq).execute().use { response ->
            assertEquals(206, response.code)
            assertEquals("bytes 0-4/10", response.header("Content-Range"))
            assertEquals("hello", response.body!!.string())
        }
    }

    @Test
    fun chunkedResponseAndRedirectRewrite_workCorrectly() {
        upstream.enqueue(
            MockResponse()
                .setResponseCode(200)
                .setChunkedBody("chunk-one-chunk-two-chunk-three", 8)
        )
        val chunkReq = Request.Builder()
            .url("http://127.0.0.1:${proxy.boundPort}/res/stream.txt")
            .build()
        client.newCall(chunkReq).execute().use { response ->
            assertEquals(200, response.code)
            assertEquals("chunk-one-chunk-two-chunk-three", response.body!!.string())
        }

        val upstreamTarget = upstream.url("/res/v2/file.png").toString()
        upstream.enqueue(
            MockResponse()
                .setResponseCode(302)
                .addHeader("Location", upstreamTarget)
        )
        val redirectReq = Request.Builder()
            .url("http://127.0.0.1:${proxy.boundPort}/res/v1/file.png")
            .build()
        client.newCall(redirectReq).execute().use { response ->
            assertEquals(302, response.code)
            assertEquals(
                "http://127.0.0.1:${proxy.boundPort}/res/v2/file.png",
                response.header("Location"),
            )
        }
    }

    @Test
    fun postRequestBody_isForwardedToUpstream() {
        upstream.enqueue(
            MockResponse()
                .setResponseCode(201)
                .setBody("created")
        )
        val postReq = Request.Builder()
            .url("http://127.0.0.1:${proxy.boundPort}/res/upload")
            .post("""{"ok":true}""".toRequestBody("application/json".toMediaType()))
            .build()
        client.newCall(postReq).execute().use { response ->
            assertEquals(201, response.code)
            assertEquals("created", response.body!!.string())
        }
        val recorded = upstream.takeRequest()
        assertEquals("POST", recorded.method)
        assertEquals("/res/upload", recorded.path)
        assertEquals("""{"ok":true}""", recorded.body.readUtf8())
    }

    @Test
    fun routeStore_servesLocalOverlayWithRangeAndAliasesForeignWithoutIntlIndex() {
        val folder = "0123456789abcdef0123456789abcdef"
        val intlFolder = "fedcba9876543210fedcba9876543210"
        val iconBundle = "icon-0.unity3d"
        val aliasBundle = "disc_3003.unity3d"
        val staleBundle = "icon-1.unity3d"
        val main = "ss_and.mani"
        val additional = "ss_and_add.mani"
        val patch = "p_1_m.ss_and.mani"

        val localPayload = "PATCHED-ICON-OVERLAY-BYTES-0123456789".toByteArray()
        val chinaIndex = mapOf(
            main to "mani",
            additional to "add",
            patch to "pm1",
            iconBundle to "cn-icon-base",
            aliasBundle to "cn-disc",
            staleBundle to "cn-stale-new",
            "p_1_u.$iconBundle" to "diff",
        )
        val chinaMain = "\$RES_VER:10\n\$BIN_DIFF_PATCH_VER:1\n" +
            "$iconBundle|cn-icon-base|100|111|\n" +
            "$aliasBundle|cn-disc|200|222|\n" +
            "$staleBundle|cn-stale-new|300|333|\n"
        val chinaAdd = "\$RES_VER:10\n"
        val chinaPatch = "\$RES_VER:11\n" +
            "\$BIN_DIFF_PATCH_FILE:p_1_u.$iconBundle|diff|10|@cn-icon-latest|U\n" +
            "$iconBundle|cn-icon-latest|120|112|\n" +
            "$aliasBundle|cn-disc|200|222|\n" +
            "$staleBundle|cn-stale-new|300|333|\n"

        val store = InMemoryProxyRouteStore(
            routesByFilename = mapOf(
                iconBundle to ProxyRouteEntry(
                    filename = iconBundle,
                    action = RouteAction.LOCAL,
                    strategy = "patch_textures",
                    layer = "PS",
                    requestPath = "/res/and/$iconBundle",
                    cnRequestPath = "/res/and/151/$folder/$iconBundle",
                    proxyTarget = "overlays/$iconBundle",
                    officialMd5 = "cn-icon-latest",
                    officialSize = 120L,
                    officialCrc = "112",
                    targetMd5 = "local-icon-md5",
                    targetSha256 = "0".repeat(64),
                    targetSize = localPayload.size.toLong(),
                    targetCrc = "999001",
                ),
                aliasBundle to ProxyRouteEntry(
                    filename = aliasBundle,
                    action = RouteAction.ALIAS,
                    strategy = "reuse_foreign",
                    layer = "IR",
                    requestPath = "/res/and/$aliasBundle",
                    cnRequestPath = "/res/and/151/$folder/$aliasBundle",
                    proxyTarget = "https://nova-static.stargazer-games.com/res/and/158/$intlFolder/$aliasBundle",
                    officialMd5 = "cn-disc",
                    officialSize = 200L,
                    officialCrc = "222",
                    targetMd5 = "intl-disc-md5",
                    targetSha256 = "1".repeat(64),
                    targetSize = 180L,
                    targetCrc = "888002",
                ),
                staleBundle to ProxyRouteEntry(
                    filename = staleBundle,
                    action = RouteAction.LOCAL,
                    strategy = "patch_textures",
                    layer = "PS",
                    requestPath = "/res/and/$staleBundle",
                    cnRequestPath = "/res/and/151/$folder/$staleBundle",
                    proxyTarget = "overlays/$staleBundle",
                    officialMd5 = "cn-stale-OLD",
                    officialSize = 300L,
                    officialCrc = "333",
                    targetMd5 = "stale-target-md5",
                    targetSha256 = "2".repeat(64),
                    targetSize = 10L,
                    targetCrc = "777",
                ),
            ),
            localBytes = mapOf("overlays/$iconBundle" to localPayload),
        )

        upstream.enqueue(encryptedIndex(CdnRegion.CHINA, 151, folder, chinaIndex))
        upstream.enqueue(MockResponse().setBody(chinaMain))
        upstream.enqueue(MockResponse().setBody(chinaAdd))
        upstream.enqueue(MockResponse().setBody(chinaPatch))
        upstream.enqueue(MockResponse().setBody("INTL-ALIAS-DISC-DATA"))
        upstream.enqueue(MockResponse().setBody("NEW-OFFICIAL-CN-STALE"))

        val localUpstreamClient = createRegionRoutingClient()
        val dbProxy = ReverseProxyServer(ProxyConfig(bindPort = 0), recordingSink, localUpstreamClient, store)
        dbProxy.start()
        try {
            val base = "http://127.0.0.1:${dbProxy.boundPort}/res/and"

            val patchedMani = client.newCall(Request.Builder().url("$base/$patch").build()).execute().use {
                assertEquals(200, it.code)
                it.body!!.string()
            }
            assertTrue(!patchedMani.contains("\$BIN_DIFF_PATCH_FILE:p_1_u.$iconBundle"))
            assertTrue(patchedMani.contains("\$BIN_DIFF_PATCH_FILE:p_1_n.$iconBundle|local-icon-md5|${localPayload.size}|0|N"))
            assertTrue(patchedMani.contains("\$BIN_DIFF_PATCH_FILE:p_1_n.$aliasBundle|intl-disc-md5|180|0|N"))
            assertTrue(!patchedMani.contains("p_1_n.$staleBundle"))
            assertTrue(patchedMani.contains("$iconBundle|local-icon-md5|${localPayload.size}|999001|"))
            assertTrue(patchedMani.contains("$aliasBundle|intl-disc-md5|180|888002|"))
            assertTrue(patchedMani.contains("$staleBundle|cn-stale-new|300|333|"))

            client.newCall(Request.Builder().url("$base/$iconBundle").build()).execute().use {
                assertEquals(200, it.code)
                assertEquals("\"local-icon-md5\"", it.header("ETag"))
                assertArrayEquals(localPayload, it.body!!.bytes())
            }

            client.newCall(Request.Builder().url("$base/$iconBundle").header("Range", "bytes=8-11").build()).execute().use {
                assertEquals(206, it.code)
                assertEquals("bytes 8-11/${localPayload.size}", it.header("Content-Range"))
                assertEquals("ICON", it.body!!.string())
            }
            client.newCall(Request.Builder().url("$base/$iconBundle").header("Range", "bytes=9999-10000").build()).execute().use {
                assertEquals(416, it.code)
            }

            client.newCall(Request.Builder().url("$base/$aliasBundle").build()).execute().use {
                assertEquals(200, it.code)
                assertEquals("INTL-ALIAS-DISC-DATA", it.body!!.string())
            }

            client.newCall(Request.Builder().url("$base/$staleBundle").build()).execute().use {
                assertEquals(200, it.code)
                assertEquals("NEW-OFFICIAL-CN-STALE", it.body!!.string())
            }

            val reqPaths = (1..6).map { upstream.takeRequest(3, TimeUnit.SECONDS)!!.path }
            assertEquals(
                listOf(
                    "/cn/meta/and.html",
                    "/cn/res/and/151/$folder/$main",
                    "/cn/res/and/151/$folder/$additional",
                    "/cn/res/and/151/$folder/$patch",
                    "/intl/res/and/158/$intlFolder/$aliasBundle",
                    "/cn/res/and/151/$folder/$staleBundle",
                ),
                reqPaths,
            )
        } finally {
            dbProxy.stop()
            localUpstreamClient.connectionPool.evictAll()
        }
    }

    @Test
    fun deltaPatcher_appliesBsdiff4AndSspatch1AndRejectsTamper() {
        val base = "HELLO-OLD-UNITYFS-BLOCK-0123456789".toByteArray()
        val afterBsdiff = "HELLO-NEW-UNITYFS-BLOCK-0123456789-EXTRA".toByteArray()
        val bsdiffPatch = buildTestBsdiff4(
            base = base,
            tuples = listOf(
                BsdiffTuple(add = ByteArray(6), extra = "NEW".toByteArray(), seek = 3L),
                BsdiffTuple(add = ByteArray(base.size - 9), extra = "-EXTRA".toByteArray(), seek = 0L),
            ),
            newSize = afterBsdiff.size.toLong(),
        )
        assertArrayEquals(afterBsdiff, DeltaPatcher.applyBsdiff4(base, bsdiffPatch))

        val finalTarget = "HELLO-NEW-UNITYFS-PATCHED-0123456789-EXTRA".toByteArray()
        val sspatch = buildTestSspatch1(
            src = afterBsdiff,
            dst = finalTarget,
            ops = listOf(
                SspatchOp.Copy(0L, 18),
                SspatchOp.Insert("PATCHED".toByteArray()),
                SspatchOp.Copy(23L, afterBsdiff.size - 23),
            ),
        )
        val tmpDir = Files.createTempDirectory("delta-test-").toFile()
        try {
            val srcFile = File(tmpDir, "src.bin").apply { writeBytes(afterBsdiff) }
            val outFile = File(tmpDir, "out.bin")
            val md5 = DeltaPatcher.applySspatch1(srcFile, sspatch.inputStream(), outFile)
            assertEquals(DeltaPatcher.md5Hex(finalTarget), md5)
            assertArrayEquals(finalTarget, outFile.readBytes())

            val badSrc = File(tmpDir, "bad.bin").apply { writeBytes(afterBsdiff.copyOf().also { it[0] = 'X'.code.toByte() }) }
            try {
                DeltaPatcher.applySspatch1(badSrc, sspatch.inputStream(), File(tmpDir, "out2.bin"))
                fail("Expected IOException on tampered source")
            } catch (_: IOException) {
                // expected
            }
        } finally {
            tmpDir.deleteRecursively()
        }
    }

    @Test
    fun parseBaseChainFromRecipeJson_parsesPackagerFormat() {
        val recipe = """{"op":"sspatch1","strategy":"patch_textures","patchSize":721500,"patchSha256":"abcd","baseChain":[{"op":"BASE","region":"cn","file":"icon-0.unity3d","url":"https://nova-static.yostar.cn/res/and/140/aaa/icon-0.unity3d","md5":"1111","targetMd5":"1111"},{"op":"U","region":"cn","file":"p_7_u.icon-0.unity3d","url":"https://nova-static.yostar.cn/res/and/154/bbb/p_7_u.icon-0.unity3d","md5":"2222","targetMd5":"3333"}]}"""
        val steps = parseBaseChainFromRecipeJson(recipe)
        assertEquals(2, steps.size)
        assertEquals("BASE", steps[0].op)
        assertEquals("https://nova-static.yostar.cn/res/and/140/aaa/icon-0.unity3d", steps[0].url)
        assertEquals("U", steps[1].op)
        assertEquals("3333", steps[1].targetMd5)
    }

    @Test
    fun routeStore_synthesizesDeltaOnDemandAndServesCachedRange() {
        val folder = "0123456789abcdef0123456789abcdef"
        val iconBundle = "icon-0.unity3d"
        val main = "ss_and.mani"
        val additional = "ss_and_add.mani"
        val patch = "p_1_m.ss_and.mani"

        val baseBytes = "UNITYFS-BASE-PAYLOAD-00000000".toByteArray()
        val latestCnBytes = "UNITYFS-LIVE-PAYLOAD-00000000".toByteArray()
        val finalPatchedBytes = "UNITYFS-UNCENSORED!-00000000".toByteArray()

        val bsdiffPatch = buildTestBsdiff4(
            base = baseBytes,
            tuples = listOf(
                BsdiffTuple(add = ByteArray(8), extra = "LIVE".toByteArray(), seek = 4L),
                BsdiffTuple(add = ByteArray(baseBytes.size - 12), extra = ByteArray(0), seek = 0L),
            ),
            newSize = latestCnBytes.size.toLong(),
        )
        val sspatch = buildTestSspatch1(
            src = latestCnBytes,
            dst = finalPatchedBytes,
            ops = listOf(
                SspatchOp.Copy(0L, 8),
                SspatchOp.Insert("UNCENSORED!".toByteArray()),
                SspatchOp.Copy(20L, latestCnBytes.size - 20),
            ),
        )

        val baseMd5 = DeltaPatcher.md5Hex(baseBytes)
        val bsdiffMd5 = DeltaPatcher.md5Hex(bsdiffPatch)
        val latestCnMd5 = DeltaPatcher.md5Hex(latestCnBytes)
        val targetMd5 = DeltaPatcher.md5Hex(finalPatchedBytes)

        val chinaIndex = mapOf(
            main to "mani",
            additional to "add",
            patch to "pm1",
            iconBundle to baseMd5,
            "p_1_u.$iconBundle" to bsdiffMd5,
        )
        val chinaMain = "\$RES_VER:10\n\$BIN_DIFF_PATCH_VER:1\n$iconBundle|$baseMd5|${baseBytes.size}|111|\n"
        val chinaAdd = "\$RES_VER:10\n"
        val chinaPatch = "\$RES_VER:11\n" +
            "\$BIN_DIFF_PATCH_FILE:p_1_u.$iconBundle|$bsdiffMd5|${bsdiffPatch.size}|@$latestCnMd5|U\n" +
            "$iconBundle|$latestCnMd5|${latestCnBytes.size}|112|\n"

        val cacheDir = Files.createTempDirectory("overlay-cache-test-").toFile()
        val store = InMemoryProxyRouteStore(
            routesByFilename = mapOf(
                iconBundle to ProxyRouteEntry(
                    filename = iconBundle,
                    action = RouteAction.DELTA,
                    strategy = "patch_textures",
                    layer = "PS",
                    requestPath = "/res/and/$iconBundle",
                    cnRequestPath = "/res/and/151/$folder/$iconBundle",
                    proxyTarget = "deltas/$iconBundle.sspatch",
                    officialMd5 = latestCnMd5,
                    officialSize = latestCnBytes.size.toLong(),
                    officialCrc = "112",
                    targetMd5 = targetMd5,
                    targetSha256 = "0".repeat(64),
                    targetSize = finalPatchedBytes.size.toLong(),
                    targetCrc = "999777",
                    baseChain = listOf(
                        BaseChainStep(
                            op = "BASE",
                            region = "cn",
                            file = iconBundle,
                            url = "https://nova-static.yostar.cn/res/and/151/$folder/$iconBundle",
                            md5 = baseMd5,
                            targetMd5 = baseMd5,
                        ),
                        BaseChainStep(
                            op = "U",
                            region = "cn",
                            file = "p_1_u.$iconBundle",
                            url = "https://nova-static.yostar.cn/res/and/151/$folder/p_1_u.$iconBundle",
                            md5 = bsdiffMd5,
                            targetMd5 = latestCnMd5,
                        ),
                    ),
                ),
            ),
            deltaBytes = mapOf("deltas/$iconBundle.sspatch" to sspatch),
            cacheDir = cacheDir,
        )

        upstream.enqueue(encryptedIndex(CdnRegion.CHINA, 151, folder, chinaIndex))
        upstream.enqueue(MockResponse().setBody(chinaMain))
        upstream.enqueue(MockResponse().setBody(chinaAdd))
        upstream.enqueue(MockResponse().setBody(chinaPatch))
        upstream.enqueue(MockResponse().setBody(Buffer().write(baseBytes)))
        upstream.enqueue(MockResponse().setBody(Buffer().write(bsdiffPatch)))

        val localUpstreamClient = createRegionRoutingClient()
        val dbProxy = ReverseProxyServer(ProxyConfig(bindPort = 0), recordingSink, localUpstreamClient, store)
        dbProxy.start()
        try {
            val baseUrl = "http://127.0.0.1:${dbProxy.boundPort}/res/and"

            val patchedMani = client.newCall(Request.Builder().url("$baseUrl/$patch").build()).execute().use {
                assertEquals(200, it.code)
                it.body!!.string()
            }
            assertTrue(!patchedMani.contains("\$BIN_DIFF_PATCH_FILE:p_1_u.$iconBundle"))
            assertTrue(patchedMani.contains("$iconBundle|$targetMd5|${finalPatchedBytes.size}|999777|"))

            client.newCall(Request.Builder().url("$baseUrl/$iconBundle").build()).execute().use {
                assertEquals(200, it.code)
                assertEquals("\"$targetMd5\"", it.header("ETag"))
                assertArrayEquals(finalPatchedBytes, it.body!!.bytes())
            }

            client.newCall(Request.Builder().url("$baseUrl/$iconBundle").header("Range", "bytes=8-18").build()).execute().use {
                assertEquals(206, it.code)
                assertEquals("bytes 8-18/${finalPatchedBytes.size}", it.header("Content-Range"))
                assertEquals("UNCENSORED!", it.body!!.string())
            }

            // Leading double slash (e.g. when LocalResServerUrl has a trailing slash) must still match ResourceRouter
            client.newCall(Request.Builder().url("http://127.0.0.1:${dbProxy.boundPort}//and/$iconBundle").build()).execute().use {
                assertEquals(200, it.code)
                assertEquals("\"$targetMd5\"", it.header("ETag"))
                assertArrayEquals(finalPatchedBytes, it.body!!.bytes())
            }

            assertEquals(6, upstream.requestCount)
        } finally {
            dbProxy.stop()
            localUpstreamClient.connectionPool.evictAll()
            cacheDir.deleteRecursively()
        }
    }

    @Test
    fun gameClientConfigJson_createsNewOrMergesExistingJsonAndRemovesCleanly() {
        val created = GameClientConfigJson.buildConfigJson(null, "127.0.0.1:5123/")
        assertEquals("""{"LocalResServerUrl":"http://127.0.0.1:5123"}""", created)
        assertEquals("http://127.0.0.1:5123", GameClientConfigJson.extractLocalResServerUrl(created))

        val existing = """{"EnableLog":true,"MaxRetry":3,"Tags":["a","b"],"Nested":{"k":1},"LocalResServerUrl":"http://old:1234"}"""
        val merged = GameClientConfigJson.buildConfigJson(existing, "http://192.168.1.5:5123/")
        assertEquals(
            """{"EnableLog":true,"MaxRetry":3,"Tags":["a","b"],"Nested":{"k":1},"LocalResServerUrl":"http://192.168.1.5:5123"}""",
            merged,
        )
        assertEquals("http://192.168.1.5:5123", GameClientConfigJson.extractLocalResServerUrl(merged))

        assertEquals(
            """{"EnableLog":true,"MaxRetry":3,"Tags":["a","b"],"Nested":{"k":1}}""",
            GameClientConfigJson.removeLocalResServerUrl(merged),
        )
        assertNull(GameClientConfigJson.removeLocalResServerUrl(created))
    }

    @Test
    fun resourceRouter_restoresMissingResPrefixForAndRequests() {
        val folder = "0123456789abcdef0123456789abcdef"
        val intlFolder = "fedcba9876543210fedcba9876543210"
        val aliasBundle = "disc_3003.unity3d"
        val lua = "lua.arcx"
        val main = "ss_and.mani"
        val additional = "ss_and_add.mani"

        val chinaIndex = mapOf(
            main to "mani",
            additional to "add",
            aliasBundle to "cn-disc",
            lua to "cn-lua",
        )
        val chinaMain = "\$RES_VER:10\n$aliasBundle|cn-disc|200|222|\n"
        val chinaAdd = "\$RES_VER:10\n$lua|cn-lua|10|@SCR|\n"

        val store = InMemoryProxyRouteStore(
            routesByFilename = mapOf(
                aliasBundle to ProxyRouteEntry(
                    filename = aliasBundle,
                    action = RouteAction.ALIAS,
                    strategy = "reuse_foreign",
                    layer = "IR",
                    requestPath = "/res/and/$aliasBundle",
                    cnRequestPath = "/res/and/151/$folder/$aliasBundle",
                    proxyTarget = "https://nova-static.stargazer-games.com/res/and/158/$intlFolder/$aliasBundle",
                    officialMd5 = "cn-disc",
                    officialSize = 200L,
                    officialCrc = "222",
                    targetMd5 = "intl-disc-md5",
                    targetSha256 = "1".repeat(64),
                    targetSize = 180L,
                    targetCrc = "888002",
                ),
            ),
        )

        upstream.enqueue(encryptedIndex(CdnRegion.CHINA, 151, folder, chinaIndex))
        upstream.enqueue(MockResponse().setBody(chinaMain))
        upstream.enqueue(MockResponse().setBody(chinaAdd))
        upstream.enqueue(MockResponse().setBody("INTL-DISC"))
        upstream.enqueue(MockResponse().setBody("CN-LUA"))

        val localUpstreamClient = createRegionRoutingClient()
        val dbProxy = ReverseProxyServer(ProxyConfig(bindPort = 0), recordingSink, localUpstreamClient, store)
        dbProxy.start()
        try {
            val root = "http://127.0.0.1:${dbProxy.boundPort}"

            val mani = client.newCall(Request.Builder().url("$root/and/$main").build()).execute().use {
                assertEquals(200, it.code)
                it.body!!.string()
            }
            assertTrue(mani.contains("$aliasBundle|intl-disc-md5|180|888002|"))

            val disc = client.newCall(Request.Builder().url("$root/and/151/$folder/$aliasBundle").build()).execute().use {
                assertEquals(200, it.code)
                it.body!!.string()
            }
            assertEquals("INTL-DISC", disc)

            val luaResp = client.newCall(Request.Builder().url("$root/and/151/$folder/$lua").build()).execute().use {
                assertEquals(200, it.code)
                it.body!!.string()
            }
            assertEquals("CN-LUA", luaResp)

            val metaBytes = client.newCall(Request.Builder().url("$root/meta/and.html").build()).execute().use {
                assertEquals(200, it.code)
                it.body!!.bytes()
            }
            val decodedMeta = CdnIndex.decode(metaBytes, CdnRegion.CHINA.indexKey)
            assertEquals(DeltaPatcher.md5Hex(mani.toByteArray(Charsets.UTF_8)), decodedMeta[main]?.checksum)
            assertEquals("intl-disc-md5", decodedMeta[aliasBundle]?.checksum)
            assertEquals("cn-lua", decodedMeta[lua]?.checksum)

            val reqPaths = (1..5).map { upstream.takeRequest(3, TimeUnit.SECONDS)!!.path }
            assertEquals(
                listOf(
                    "/cn/meta/and.html",
                    "/cn/res/and/151/$folder/$main",
                    "/cn/res/and/151/$folder/$additional",
                    "/intl/res/and/158/$intlFolder/$aliasBundle",
                    "/cn/res/and/151/$folder/$lua",
                ),
                reqPaths,
            )
        } finally {
            dbProxy.stop()
            localUpstreamClient.connectionPool.evictAll()
        }
    }

    @Test
    fun manifestAndMetaIndex_stayConsistentAcrossPatchInfoAndNewDirectives() {
        val folder = "0123456789abcdef0123456789abcdef"
        val iconBundle = "icon-0.unity3d"
        val coverBundle = "ui_gachacover_cover_20161.unity3d"
        val untouched = "hotfix.arch"
        val main = "ss_and.mani"
        val additional = "ss_and_add.mani"
        val p1 = "p_1_m.ss_and.mani"
        val p2 = "p_2_m.ss_and.mani"

        val iconPayload = "PATCHED-ICON-BYTES".toByteArray()
        val coverPayload = "PATCHED-COVER-BYTES-20161".toByteArray()
        val iconTargetMd5 = DeltaPatcher.md5Hex(iconPayload)
        val coverTargetMd5 = DeltaPatcher.md5Hex(coverPayload)

        val chinaIndex = mapOf(
            main to "orig-main-md5",
            additional to "orig-add-md5",
            p1 to "orig-p1-md5",
            p2 to "orig-p2-md5",
            iconBundle to "cn-icon-base",
            untouched to "cn-untouched-base",
            "p_1_u.$iconBundle" to "diff-icon",
            "p_1_n.$coverBundle" to "cn-cover-official",
            "p_1_u.$untouched" to "diff-untouched-1",
            "p_2_u.$untouched" to "diff-untouched-2",
        )
        val chinaMain = "\$RES_VER:100\n\$BIN_DIFF_PATCH_VER:2\n" +
            "\$BIN_DIFF_PATCH_INFO:1|101|3|8000\n" +
            "\$BIN_DIFF_PATCH_INFO:2|102|1|300\n" +
            "$iconBundle|cn-icon-base|900|111|\n" +
            "$untouched|cn-untouched-base|4000|222|\n"
        val chinaAdd = "\$RES_VER:100\n"
        val chinaP1 = "\$RES_VER:101\n" +
            "\$BIN_DIFF_PATCH_FILE:p_1_u.$iconBundle|diff-icon|1000|@cn-icon-base|U\n" +
            "\$BIN_DIFF_PATCH_FILE:p_1_n.$coverBundle|cn-cover-official|5000|0|N\n" +
            "\$BIN_DIFF_PATCH_FILE:p_1_u.$untouched|diff-untouched-1|2000|@cn-untouched-base|U\n" +
            "$iconBundle|cn-icon-latest|950|112|\n" +
            "$coverBundle|cn-cover-official|5000|333|\n" +
            "$untouched|cn-untouched-p1|4100|223|\n"
        val chinaP2 = "\$RES_VER:102\n" +
            "\$BIN_DIFF_PATCH_FILE:p_2_u.$untouched|diff-untouched-2|300|@cn-untouched-p1|U\n" +
            "$iconBundle|cn-icon-latest|950|112|\n" +
            "$coverBundle|cn-cover-official|5000|333|\n" +
            "$untouched|cn-untouched-p2|4200|224|\n"

        val store = InMemoryProxyRouteStore(
            routesByFilename = mapOf(
                iconBundle to ProxyRouteEntry(
                    filename = iconBundle,
                    action = RouteAction.LOCAL,
                    strategy = "patch_textures",
                    layer = "PS",
                    requestPath = "/res/and/$iconBundle",
                    cnRequestPath = "/res/and/151/$folder/$iconBundle",
                    proxyTarget = "overlays/$iconBundle",
                    officialMd5 = "cn-icon-latest",
                    officialSize = 950L,
                    officialCrc = "112",
                    targetMd5 = iconTargetMd5,
                    targetSha256 = "0".repeat(64),
                    targetSize = iconPayload.size.toLong(),
                    targetCrc = "900001",
                ),
                coverBundle to ProxyRouteEntry(
                    filename = coverBundle,
                    action = RouteAction.LOCAL,
                    strategy = "patch_textures",
                    layer = "PS",
                    requestPath = "/res/and/$coverBundle",
                    cnRequestPath = "/res/and/151/$folder/p_1_n.$coverBundle",
                    proxyTarget = "overlays/$coverBundle",
                    officialMd5 = "cn-cover-official",
                    officialSize = 5000L,
                    officialCrc = "333",
                    targetMd5 = coverTargetMd5,
                    targetSha256 = "1".repeat(64),
                    targetSize = coverPayload.size.toLong(),
                    targetCrc = "900002",
                ),
            ),
            localBytes = mapOf(
                "overlays/$iconBundle" to iconPayload,
                "overlays/$coverBundle" to coverPayload,
            ),
        )

        val responsesByPath = mapOf(
            "/cn/meta/and.html" to encryptedIndex(CdnRegion.CHINA, 151, folder, chinaIndex),
            "/cn/res/and/151/$folder/$main" to MockResponse().setBody(chinaMain),
            "/cn/res/and/151/$folder/$additional" to MockResponse().setBody(chinaAdd),
            "/cn/res/and/151/$folder/$p1" to MockResponse().setBody(chinaP1),
            "/cn/res/and/151/$folder/$p2" to MockResponse().setBody(chinaP2),
        )
        upstream.dispatcher = object : okhttp3.mockwebserver.Dispatcher() {
            override fun dispatch(request: okhttp3.mockwebserver.RecordedRequest): MockResponse =
                responsesByPath[request.path] ?: MockResponse().setResponseCode(404)
        }

        val localUpstreamClient = OkHttpClient.Builder().addInterceptor { chain ->
            val request = chain.request()
            val target = upstream.url("/cn${request.url.encodedPath}").newBuilder()
                .encodedQuery(request.url.encodedQuery)
                .build()
            chain.proceed(request.newBuilder().url(target).build())
        }.build()

        val dbProxy = ReverseProxyServer(ProxyConfig(bindPort = 0), recordingSink, localUpstreamClient, store)
        dbProxy.start()
        try {
            val root = "http://127.0.0.1:${dbProxy.boundPort}"
            val mainBody = client.newCall(Request.Builder().url("$root/and/$main").build()).execute().use { it.body!!.string() }
            val p1Body = client.newCall(Request.Builder().url("$root/and/$p1").build()).execute().use { it.body!!.string() }
            val p2Body = client.newCall(Request.Builder().url("$root/and/$p2").build()).execute().use { it.body!!.string() }
            val metaBytes = client.newCall(Request.Builder().url("$root/meta/and.html").build()).execute().use { it.body!!.bytes() }

            val expectedP1Sum = coverPayload.size + 2000
            val expectedP2Sum = 300 + iconPayload.size + coverPayload.size
            assertTrue(mainBody.contains("\$BIN_DIFF_PATCH_INFO:1|101|2|$expectedP1Sum"))
            assertTrue(mainBody.contains("\$BIN_DIFF_PATCH_INFO:2|102|3|$expectedP2Sum"))
            assertTrue(mainBody.contains("$iconBundle|$iconTargetMd5|${iconPayload.size}|900001|"))

            assertTrue(!p1Body.contains("p_1_u.$iconBundle"))
            assertTrue(p1Body.contains("\$BIN_DIFF_PATCH_FILE:p_1_n.$coverBundle|$coverTargetMd5|${coverPayload.size}|0|N"))
            assertTrue(p1Body.contains("\$BIN_DIFF_PATCH_FILE:p_1_u.$untouched|diff-untouched-1|2000|@cn-untouched-base|U"))
            assertTrue(p1Body.contains("$iconBundle|$iconTargetMd5|${iconPayload.size}|900001|"))
            assertTrue(p1Body.contains("$coverBundle|$coverTargetMd5|${coverPayload.size}|900002|"))

            // Latest patch p_2_m must emit p_2_n directives for every active routed asset so OTA updates
            // from any older version (including CN-stripped p_1_u and INTL-only changes) stay synced.
            assertTrue(p2Body.contains("\$BIN_DIFF_PATCH_FILE:p_2_u.$untouched|diff-untouched-2|300|@cn-untouched-p1|U"))
            assertTrue(p2Body.contains("\$BIN_DIFF_PATCH_FILE:p_2_n.$iconBundle|$iconTargetMd5|${iconPayload.size}|0|N"))
            assertTrue(p2Body.contains("\$BIN_DIFF_PATCH_FILE:p_2_n.$coverBundle|$coverTargetMd5|${coverPayload.size}|0|N"))

            val decoded = CdnIndex.decode(metaBytes, CdnRegion.CHINA.indexKey)
            assertEquals(DeltaPatcher.md5Hex(mainBody.toByteArray(Charsets.UTF_8)), decoded[main]?.checksum)
            assertEquals(DeltaPatcher.md5Hex(p1Body.toByteArray(Charsets.UTF_8)), decoded[p1]?.checksum)
            assertEquals(DeltaPatcher.md5Hex(p2Body.toByteArray(Charsets.UTF_8)), decoded[p2]?.checksum)
            assertEquals(iconTargetMd5, decoded[iconBundle]?.checksum)
            assertEquals(coverTargetMd5, decoded["p_1_n.$coverBundle"]?.checksum)
            assertEquals(iconTargetMd5, decoded["p_2_n.$iconBundle"]?.checksum)
            assertEquals(coverTargetMd5, decoded["p_2_n.$coverBundle"]?.checksum)
            assertEquals(coverTargetMd5, decoded[coverBundle]?.checksum)

            client.newCall(Request.Builder().url("$root/and/151/$folder/p_1_n.$coverBundle").build()).execute().use { resp ->
                assertEquals(200, resp.code)
                assertArrayEquals(coverPayload, resp.body!!.bytes())
            }
            client.newCall(Request.Builder().url("$root/and/151/$folder/p_2_n.$iconBundle").build()).execute().use { resp ->
                assertEquals(200, resp.code)
                assertArrayEquals(iconPayload, resp.body!!.bytes())
            }
        } finally {
            dbProxy.stop()
            localUpstreamClient.connectionPool.evictAll()
        }
    }

    private fun createRegionRoutingClient(): OkHttpClient = OkHttpClient.Builder().addInterceptor { chain ->
        val request = chain.request()
        val region = when (request.url.host) {
            "nova-static.yostar.cn" -> "cn"
            "nova-static.stargazer-games.com" -> "intl"
            else -> error("Unexpected CDN host: ${request.url.host}")
        }
        val target = upstream.url("/$region${request.url.encodedPath}").newBuilder()
            .encodedQuery(request.url.encodedQuery)
            .build()
        chain.proceed(request.newBuilder().url(target).build())
    }.build()

    private fun encryptedIndex(region: CdnRegion, version: Int, folder: String, entries: Map<String, String>): MockResponse {
        val index = Buffer()
        for ((filename, checksum) in entries) {
            val entry = Buffer()
                .writeByte(10).writeByte(filename.length).writeUtf8(filename)
                .writeByte(18).writeByte(checksum.length).writeUtf8(checksum)
                .writeByte(24).writeByte(version and 0x7f or 0x80).writeByte(version shr 7)
                .writeByte(34).writeByte(folder.length).writeUtf8(folder)
            index.writeByte(10).writeByte(entry.size.toInt()).writeAll(entry)
        }

        val iv = ByteArray(16)
        val cipher = Cipher.getInstance("AES/CBC/PKCS5Padding")
        cipher.init(
            Cipher.ENCRYPT_MODE,
            SecretKeySpec(region.indexKey.toByteArray(Charsets.UTF_8), "AES"),
            IvParameterSpec(iv),
        )
        return MockResponse().setBody(Buffer().write(iv).write(cipher.doFinal(index.readByteArray())))
    }

    private data class BsdiffTuple(val add: ByteArray, val extra: ByteArray, val seek: Long)

    private sealed interface SspatchOp {
        data class Copy(val srcOff: Long, val length: Int) : SspatchOp
        data class Insert(val bytes: ByteArray) : SspatchOp
    }

    private fun encodeOfftin(value: Long): ByteArray {
        val out = ByteArray(8)
        var v = if (value < 0L) -value else value
        for (i in 0 until 8) {
            out[i] = (v and 0xFFL).toByte()
            v = v ushr 8
        }
        if (value < 0L) out[7] = (out[7].toInt() or 0x80).toByte()
        return out
    }

    private fun bzip2Compress(data: ByteArray): ByteArray {
        val baos = ByteArrayOutputStream()
        BZip2CompressorOutputStream(baos).use { it.write(data) }
        return baos.toByteArray()
    }

    private fun buildTestBsdiff4(base: ByteArray, tuples: List<BsdiffTuple>, newSize: Long): ByteArray {
        val ctrlRaw = ByteArrayOutputStream()
        val diffRaw = ByteArrayOutputStream()
        val extraRaw = ByteArrayOutputStream()
        for (t in tuples) {
            ctrlRaw.write(encodeOfftin(t.add.size.toLong()))
            ctrlRaw.write(encodeOfftin(t.extra.size.toLong()))
            ctrlRaw.write(encodeOfftin(t.seek))
            diffRaw.write(t.add)
            extraRaw.write(t.extra)
        }
        val ctrlBz = bzip2Compress(ctrlRaw.toByteArray())
        val diffBz = bzip2Compress(diffRaw.toByteArray())
        val extraBz = bzip2Compress(extraRaw.toByteArray())

        val out = ByteArrayOutputStream()
        out.write("BSDIFF40".toByteArray(Charsets.US_ASCII))
        out.write(encodeOfftin(ctrlBz.size.toLong()))
        out.write(encodeOfftin(diffBz.size.toLong()))
        out.write(encodeOfftin(newSize))
        out.write(ctrlBz)
        out.write(diffBz)
        out.write(extraBz)
        return out.toByteArray()
    }

    private fun buildTestSspatch1(src: ByteArray, dst: ByteArray, ops: List<SspatchOp>): ByteArray {
        val opsRaw = ByteArrayOutputStream()
        DataOutputStream(opsRaw).use { dos ->
            for (op in ops) {
                when (op) {
                    is SspatchOp.Copy -> {
                        dos.writeByte(0x01)
                        dos.writeLong(op.srcOff)
                        dos.writeInt(op.length)
                    }
                    is SspatchOp.Insert -> {
                        dos.writeByte(0x02)
                        dos.writeInt(op.bytes.size)
                        dos.write(op.bytes)
                    }
                }
            }
            dos.writeByte(0x00)
        }
        val compressed = ByteArrayOutputStream()
        DeflaterOutputStream(compressed).use { it.write(opsRaw.toByteArray()) }

        val out = ByteArrayOutputStream()
        DataOutputStream(out).use { dos ->
            dos.write("SSPATCH1".toByteArray(Charsets.US_ASCII))
            dos.writeLong(dst.size.toLong())
            dos.write(MessageDigest.getInstance("MD5").digest(src))
            dos.write(MessageDigest.getInstance("MD5").digest(dst))
            dos.write(compressed.toByteArray())
        }
        return out.toByteArray()
    }
}
