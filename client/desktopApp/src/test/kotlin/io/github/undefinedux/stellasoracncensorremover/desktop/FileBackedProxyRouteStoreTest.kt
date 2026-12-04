package io.github.undefinedux.stellasoracncensorremover.desktop

import io.github.undefinedux.stellasoracncensorremover.proxy.CdnPlatform
import io.github.undefinedux.stellasoracncensorremover.proxy.RouteAction
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Test
import java.io.File
import java.net.URLClassLoader
import java.nio.file.Files
import java.sql.DriverManager

class FileBackedProxyRouteStoreTest {

    private fun createSampleRoutesDb(dbFile: File, platform: String, targetMd5: String, deltaPayload: ByteArray? = null) {
        dbFile.parentFile?.mkdirs()
        DriverManager.getConnection("jdbc:sqlite:${dbFile.absolutePath}").use { conn ->
            conn.createStatement().use { stmt ->
                stmt.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
                stmt.execute(
                    """
                    CREATE TABLE routes (
                        filename TEXT PRIMARY KEY,
                        action TEXT,
                        strategy TEXT,
                        layer TEXT,
                        request_path TEXT,
                        cn_request_path TEXT,
                        proxy_target TEXT,
                        official_md5 TEXT,
                        official_size INTEGER,
                        official_crc TEXT,
                        target_md5 TEXT,
                        target_sha256 TEXT,
                        target_size INTEGER,
                        target_crc TEXT,
                        recipe_json TEXT
                    )
                    """.trimIndent(),
                )
                stmt.execute("INSERT INTO meta VALUES ('platform', '$platform')")
                stmt.execute("INSERT INTO meta VALUES ('cn_game_ver', '1.4.0')")
                stmt.execute("INSERT INTO meta VALUES ('cn_latest_res_ver', '200')")
                stmt.execute(
                    """
                    INSERT INTO routes VALUES (
                        'icon-0.unity3d', 'delta', 'patch_textures', 'PS',
                        '/res/$platform/icon-0.unity3d', '/res/$platform/151/abc/icon-0.unity3d',
                        'deltas/icon-0.unity3d.sspatch',
                        'official-md5', 100, '111',
                        '$targetMd5', 'sha256', 120, '222',
                        '{"op":"sspatch1","baseChain":[{"op":"BASE","region":"cn","file":"icon-0.unity3d","url":"https://nova-static.yostar.cn/res/$platform/151/abc/icon-0.unity3d","md5":"official-md5","targetMd5":"official-md5"}]}'
                    )
                    """.trimIndent(),
                )
            }
        }
        if (deltaPayload != null) {
            val deltaFile = File(dbFile.parentFile, "deltas/icon-0.unity3d.sspatch")
            deltaFile.parentFile?.mkdirs()
            deltaFile.writeBytes(deltaPayload)
        }
    }

    @Test
    fun loadDualSource_prefersExternalOverBundledAndFallsBackToBundled() {
        val root = Files.createTempDirectory("desktop-route-store-test-").toFile()
        try {
            val bundledRoot = File(root, "bundled-cp")
            val bundledWinDir = File(bundledRoot, "proxy/win")
            val bundledDelta = "BUNDLED-DELTA".toByteArray()
            createSampleRoutesDb(File(bundledWinDir, "routes.db"), "win", "bundled-md5", bundledDelta)

            val customDir = File(root, "custom-external")
            val externalDelta = "EXTERNAL-DELTA".toByteArray()
            createSampleRoutesDb(File(customDir, "routes.db"), "win", "external-md5", externalDelta)

            val cacheDir = File(root, "cache")
            val workDir = File(root, "work")
            val emptyUserDir = File(root, "empty-user-dir")

            // Use parent = null so real bundled `src/main/resources/proxy/win/routes.db` injected during CI
            // builds never shadows the isolated test fixture via parent-first classloader delegation.
            URLClassLoader(arrayOf(bundledRoot.toURI().toURL()), null).use { cl ->
                // 1. Custom external directory wins over bundled classpath
                val extStore = FileBackedProxyRouteStore.loadDualSource(
                    platform = CdnPlatform.WINDOWS,
                    customExternalDir = customDir,
                    appBaseDir = File(root, "no-app-dir"),
                    userPatchDir = emptyUserDir,
                    cacheDir = cacheDir,
                    workExtractDir = workDir,
                    classLoader = cl,
                )
                assertNotNull(extStore)
                assertEquals(PatchSourceKind.EXTERNAL_CUSTOM, extStore!!.sourceKind)
                val extEntry = extStore.routesByFilename["icon-0.unity3d"]!!
                assertEquals(RouteAction.DELTA, extEntry.action)
                assertEquals("external-md5", extEntry.targetMd5)
                assertEquals(1, extEntry.baseChain.size)
                assertArrayEquals(externalDelta, extStore.openDeltaPatch(extEntry)!!.use { it.readBytes() })

                // 2. When external dirs are absent, seamlessly falls back to bundled classpath resources
                val bundledStore = FileBackedProxyRouteStore.loadDualSource(
                    platform = CdnPlatform.WINDOWS,
                    customExternalDir = null,
                    appBaseDir = File(root, "no-app-dir"),
                    userPatchDir = emptyUserDir,
                    cacheDir = cacheDir,
                    workExtractDir = workDir,
                    classLoader = cl,
                )
                assertNotNull(bundledStore)
                assertEquals(PatchSourceKind.BUNDLED, bundledStore!!.sourceKind)
                val bundledEntry = bundledStore.routesByFilename["icon-0.unity3d"]!!
                assertEquals("bundled-md5", bundledEntry.targetMd5)
                assertArrayEquals(bundledDelta, bundledStore.openDeltaPatch(bundledEntry)!!.use { it.readBytes() })

                // 3. Mismatched platform DB (e.g. Android DB in Windows slot) is safely rejected
                val wrongPlatDir = File(root, "wrong-platform")
                createSampleRoutesDb(File(wrongPlatDir, "routes.db"), "and", "and-md5")
                val rejected = FileBackedProxyRouteStore.loadFromDirectory(
                    dir = wrongPlatDir,
                    kind = PatchSourceKind.EXTERNAL_CUSTOM,
                    platform = CdnPlatform.WINDOWS,
                    cacheDir = cacheDir,
                )
                assertNull(rejected)
            }
        } finally {
            root.deleteRecursively()
        }
    }
}
