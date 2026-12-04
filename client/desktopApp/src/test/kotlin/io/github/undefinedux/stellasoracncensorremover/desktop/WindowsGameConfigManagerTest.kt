package io.github.undefinedux.stellasoracncensorremover.desktop

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.nio.file.Files

class WindowsGameConfigManagerTest {

    @Test
    fun writeMergeAndClear_preservesExistingJsonAndDeletesEmptyFile() {
        val gameDir = Files.createTempDirectory("stella-win-game-").toFile()
        try {
            val configFile = File(gameDir, WindowsGameConfigManager.CONFIG_FILE_NAME)

            // 1. Fresh directory without client_config.ini
            val initial = WindowsGameConfigManager.readStatus(gameDir.absolutePath)
            assertFalse(initial.fileExists)
            assertNull(initial.configuredUrl)

            // 2. Create new client_config.ini
            val writeRes = WindowsGameConfigManager.writeProxyUrl(gameDir.absolutePath, "127.0.0.1:5123/")
            assertTrue(writeRes.success)
            assertTrue(configFile.isFile)
            assertEquals("""{"LocalResServerUrl":"http://127.0.0.1:5123"}""", configFile.readText())

            // 3. Merge into existing JSON with other keys intact
            configFile.writeText("""{"Quality":3,"Debug":false,"LocalResServerUrl":"http://old:1"}""")
            val mergeRes = WindowsGameConfigManager.writeProxyUrl(gameDir.absolutePath, "https://example.workers.dev/")
            assertTrue(mergeRes.success)
            assertEquals(
                """{"Quality":3,"Debug":false,"LocalResServerUrl":"https://example.workers.dev"}""",
                configFile.readText(),
            )

            val afterMerge = WindowsGameConfigManager.readStatus(gameDir.absolutePath)
            assertEquals("https://example.workers.dev", afterMerge.configuredUrl)

            // 4. Clear removes only LocalResServerUrl, preserving other keys
            val clearKeepRes = WindowsGameConfigManager.clearProxyConfig(gameDir.absolutePath)
            assertTrue(clearKeepRes.success)
            assertEquals("""{"Quality":3,"Debug":false}""", configFile.readText())

            // 5. Clear on file containing only LocalResServerUrl removes the file cleanly
            configFile.writeText("""{"LocalResServerUrl":"http://127.0.0.1:5123"}""")
            val clearDeleteRes = WindowsGameConfigManager.clearProxyConfig(gameDir.absolutePath)
            assertTrue(clearDeleteRes.success)
            assertFalse(configFile.exists())
        } finally {
            gameDir.deleteRecursively()
        }
    }
}
