package top.undefinedux.stella

import org.json.JSONObject
import java.io.File

private const val KEY = "PatchResServerUrl"

class Installer(
    private val root: File,
    private val game: GameAccess,
    private val report: (String) -> Unit = {},
) {
    private val journal = File(root, "pending.json")
    private val installed = File(root, "installed.json")
    private val backup = File(root, "backup").apply { mkdirs() }
    private val config = File(root, CONFIG)

    private fun hash(path: String): String? {
        if (!game.exists(path)) return null
        var result: String? = null
        game.read(path) { result = it.digestHex() }
        return checkNotNull(result)
    }

    private fun readText(path: String): String {
        var result = ""
        game.read(path) { result = it.bufferedReader().readText() }
        return result
    }

    private fun verifyVersion(patch: Patch) {
        game.idle()
        game.read(MANIFEST) { patch.checkGame(it.bufferedReader().lineSequence().take(2).toList()) }
    }

    private fun snapshot(path: String) = File(backup, path.substringAfterLast('/'))

    // Publish the rollback record before touching any game file. Replaying is idempotent.
    fun recover() {
        game.idle()
        val pending = JSONObject(journal.readText())
        val records = pending.getJSONObject("files")
        for (path in records.keys()) {
            validate(path, true)
            val item = records.getJSONObject(path)
            val before = item.getString("before")
            val current = hash(path).orEmpty()
            if (current == before) continue
            check(current == item.getString("after")) { "$path 已被外部修改，已保留备份并停止恢复" }
            report("正在恢复 $path")
            if (before.isEmpty()) game.remove(path) else {
                val file = snapshot(path)
                check(file.inputStream().use { it.digestHex() } == before) { "备份已损坏" }
                game.write(path, file)
            }
            check(hash(path).orEmpty() == before) { "恢复校验失败 · $path" }
        }
        installed.atomicText(pending.getJSONObject("previous").toString())
        check(journal.delete())
        backup.listFiles()?.forEach { it.delete() }
    }

    fun apply(patch: Patch?) {
        check(!journal.exists()) { "上次写入未完成，请先恢复" }
        if (patch != null) verifyVersion(patch) else game.idle()
        val previous = if (installed.exists()) JSONObject(installed.readText()) else JSONObject()
        val old = previous.optJSONObject("files") ?: JSONObject()
        check(patch != null || old.length() > 0) { "没有本应用安装的补丁" }
        val files = patch?.files.orEmpty()
        val next = JSONObject()
        val changes = linkedMapOf<String, File?>()
        val original = mutableMapOf<String, String>()
        val replacing = mutableSetOf<String>()

        report("正在核对游戏中的资源…")
        val currentFiles = game.hashes(files.map { DIR + it.name })
        files.forEachIndexed { i, b ->
            report("检查 ${i + 1}/${files.size} · ${b.name}")
            val path = DIR + b.name
            val current = currentFiles[path]
            if (current != b.md5) {
                val source = b.cached(root)
                check(source.matches(b)) { "缓存不完整，请重新下载 · ${b.name}" }
                changes[path] = source
                original[path] = current.orEmpty()
            }
            replacing.add(b.name)
            next.put(b.name, b.md5)
        }
        for (name in old.keys()) {
            if (name in replacing) continue
            require(bundleName.matches(name))
            val path = DIR + name
            val current = hash(path)
            if (current != null && current != old.getString(name)) continue
            replacing.add(name)
            if (current != null) {
                changes[path] = null
                original[path] = current
            }
        }

        val db = readText(DB)
        check(db.isNotBlank() && '\u0000' !in db && '\uFFFD' !in db) { "游戏版本记录异常" }
        val updated = mergeIndex(db, files, replacing)
        if (updated != db) {
            changes[DB] = File(root, "index.next").apply { atomicText(updated) }
            original[DB] = db.byteInputStream().digestHex()
        }
        val raw = if (game.exists(CONFIG)) readText(CONFIG) else null
        val json = if (raw != null) JSONObject(raw) else JSONObject()
        val state = JSONObject()
        if (patch != null) {
            state.put("files", next).put("release", patch.release)
            if (json.optString(KEY) != SERVER && json.has(KEY)) state.put("url", json.get(KEY))
            else if (previous.has("url")) state.put("url", previous.get("url"))
            json.put(KEY, SERVER)
        } else if (json.optString(KEY) == SERVER) {
            if (previous.has("url")) json.put(KEY, previous.get("url")) else json.remove(KEY)
        }
        val desired = when {
            patch == null && raw != null && JSONObject(raw).optString(KEY) != SERVER -> raw
            patch == null && json.length() == 0 -> null
            else -> json.toString(2)
        }
        if (desired != raw) {
            changes[CONFIG] = desired?.let { File(root, "config.next").apply { atomicText(it) } }
            original[CONFIG] = raw?.byteInputStream()?.digestHex().orEmpty()
        }

        val records = JSONObject()
        changes.forEach { (path, source) ->
            val before = original.getValue(path)
            if (before.isNotEmpty()) {
                report("备份 $path")
                val saved = snapshot(path)
                game.read(path) { input -> saved.outputStream().use { input.copyTo(it) } }
                check(saved.inputStream().use { it.digestHex() } == before) { "游戏文件已变化，请重试" }
            }
            records.put(path, JSONObject().put("before", before)
                .put("after", source?.inputStream()?.use { it.digestHex() }.orEmpty()))
        }
        if (patch != null) verifyVersion(patch) else game.idle()
        journal.atomicText(JSONObject().put("previous", previous).put("files", records).toString())
        try {
            changes.entries.forEachIndexed { i, (path, source) ->
                report("写入 ${i + 1}/${changes.size} · $path")
                game.idle()
                check(hash(path).orEmpty() == original[path]) { "$path 写入前发生变化" }
                if (source == null) game.remove(path) else game.write(path, source)
                check(hash(path).orEmpty() == records.getJSONObject(path).getString("after")) {
                    "写入校验失败 · $path"
                }
            }
            installed.atomicText(state.toString())
            check(journal.delete())
        } catch (e: Exception) {
            try {
                recover()
            } catch (recovery: Exception) {
                throw IllegalStateException("${e.message}。需恢复 · ${recovery.message}", e)
            }
            throw e
        }
        backup.listFiles()?.forEach { it.delete() }
        if (desired == null) config.delete() else config.atomicText(desired)
        clearCache(clearBundles = patch != null)
    }

    private fun clearCache(clearBundles: Boolean) {
        root.listFiles()?.forEach { file ->
            if (!file.isFile) return@forEach
            val isTemp = file.name.endsWith(".next") || file.name.endsWith(".tmp")
            val isBundleCache = clearBundles &&
                (file.name.matches(Regex("[0-9a-f]{32}")) || file.name.endsWith(".part"))
            if (isTemp || isBundleCache) file.delete()
        }
    }
}
