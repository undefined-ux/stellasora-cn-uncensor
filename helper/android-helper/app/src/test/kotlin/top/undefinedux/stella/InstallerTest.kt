package top.undefinedux.stella

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.io.InputStream
import java.io.IOException

class InstallerTest {
    @get:Rule val tmp = TemporaryFolder()
    private val bundle = Bundle("one.unity3d", "new".byteInputStream().digestHex(), 3)
    private val patch = Patch("8", "2612221755", "2.0.0", listOf(bundle))
    private val path = DIR + bundle.name
    private val initial = mapOf(
        MANIFEST to "\$RES_VER:2612221755\n\$CLIENT_VER:2.0.0\nmore",
        DB to "unrelated|record\r\n/$path|old\r\n/$path|duplicate\r\n",
        CONFIG to """{"other":42,"PatchResServerUrl":"original"}""",
        path to "old",
    )
    private val map = initial.toMutableMap()
    private var fail: String? = null
    private var interrupted = false
    private val game = object : GameAccess {
        override fun idle() = Unit
        override fun exists(path: String) = path in map
        override fun read(path: String, consume: (InputStream) -> Unit) = consume(map.getValue(path).byteInputStream())
        override fun write(path: String, source: File) {
            if (interrupted && path == DB) throw SimulatedExit()
            if (fail == path) throw IOException("full")
            map[path] = source.readText()
        }
        override fun remove(path: String) { map.remove(path) }
    }
    private fun installer(): Installer {
        bundle.cached(tmp.root).writeText("new")
        return Installer(tmp.root, game)
    }

    @Test fun installRepairRemove() {
        val installer = installer()
        File(tmp.root, "${bundle.md5}.part").writeText("stale")
        installer.apply(patch)
        assertFalse(bundle.cached(tmp.root).exists())
        assertFalse(File(tmp.root, "${bundle.md5}.part").exists())
        assertFalse(File(tmp.root, "index.next").exists())
        assertFalse(File(tmp.root, "config.next").exists())
        assertTrue(File(tmp.root, "installed.json").exists())
        installer.apply(patch)
        assertEquals("new", map[path])
        assertEquals("unrelated|record\r\n/$path|${bundle.md5}\r\n", map[DB])
        val json = JSONObject(File(tmp.root, CONFIG).readText())
        assertEquals(42, json.getInt("other"))
        assertEquals(SERVER, json.getString("PatchResServerUrl"))
        installer.apply(null)
        assertFalse(map.containsKey(path))
        assertEquals("unrelated|record\r\n", map[DB])
        assertEquals("original", JSONObject(map[CONFIG]!!).getString("PatchResServerUrl"))
    }

    private class SimulatedExit : Error()

    @Test fun recoverAfterRestart() {
        interrupted = true
        assertThrows(SimulatedExit::class.java) { installer().apply(patch) }
        assertEquals("new", map[path])
        assertTrue(File(tmp.root, "pending.json").exists())
        interrupted = false
        installer().recover()
        assertEquals(initial, map)
    }

    @Test fun rollbackOnWriteError() {
        fail = CONFIG
        assertThrows(IOException::class.java) { installer().apply(patch) }
        assertEquals(initial, map)
        assertFalse(File(tmp.root, "pending.json").exists())
        assertTrue(bundle.cached(tmp.root).exists())
    }

    @Test fun rejectMismatchBeforeMutation() {
        assertThrows(IllegalStateException::class.java) { installer().apply(patch.copy(cn = "1")) }
        assertEquals(initial, map)
    }

    @Test fun preservesChangedResourcesAndConfig() {
        map.remove(CONFIG)
        val installer = installer()
        installer.apply(patch)
        map[path] = "external"
        map[CONFIG] = """{"PatchResServerUrl":"external"}"""
        installer.apply(null)
        assertEquals("external", map[path])
        assertEquals("external", JSONObject(map[CONFIG]!!).getString("PatchResServerUrl"))
    }
}

