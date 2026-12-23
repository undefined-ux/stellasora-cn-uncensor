package top.undefinedux.stella

import org.json.JSONObject
import java.io.File
import java.io.InputStream
import java.security.MessageDigest
import java.nio.file.Files
import java.nio.file.StandardCopyOption.*

val bundleName = Regex("[a-zA-Z0-9_-]+\\.unity3d")
const val CONFIG = "client_config.ini"
const val DB = "file_versions.dat"
const val MANIFEST = "Persistent_Store/ss_and.mani"
const val DIR = "Patch_Store/AssetBundles/"
const val SERVER = "https://xtlr.genermanium.top/patch"

data class Bundle(val name: String, val md5: String, val bytes: Long) {
    fun cached(root: File) = File(root, md5)
}

data class Patch(val release: String, val cn: String, val client: String, val files: List<Bundle>) {
    val bytes = files.sumOf { it.bytes }

    fun checkGame(header: List<String>) {
        check(header == listOf("\$RES_VER:$cn", "\$CLIENT_VER:$client")) {
            "版本不符，需国服 $cn、客户端 $client。请先更新游戏或检查补丁。"
        }
    }

    companion object {
        fun parse(json: String, mani: String): Patch {
            val versions = JSONObject(json)
            val release = versions.getString("release_version")
            val cn = versions.getJSONObject("platforms").getJSONObject("android").getLong("cn").toString()
            val lines = mani.lines()
            require(release.matches(Regex("\\d+")) && lines.first() == "\$RES_VER:$release" &&
                lines.getOrNull(1)?.startsWith("\$CLIENT_VER:") == true) { "发布版本不一致，请重新检查" }
            val client = lines[1].substringAfter(':')
            val seen = mutableSetOf<String>()
            val files = lines.filterNot { it.isBlank() || it.startsWith('$') }.map {
                val fields = it.split('|')
                require(fields.size >= 3 && bundleName.matches(fields[0]) && seen.add(fields[0]) &&
                    fields[1].matches(Regex("[a-f0-9]{32}")) && fields[2].toLong() in 1..1073741824L) {
                    "清单包含异常文件或重复记录"
                }
                Bundle(fields[0], fields[1], fields[2].toLong())
            }
            require(files.isNotEmpty() && client.isNotBlank()) { "清单为空" }
            return Patch(release, cn, client, files)
        }
    }
}

fun InputStream.digestHex(algorithm: String = "MD5"): String {
    val digest = MessageDigest.getInstance(algorithm)
    val buf = ByteArray(65536)
    while (true) {
        val n = read(buf)
        if (n < 0) break
        digest.update(buf, 0, n)
    }
    return digest.digest().joinToString("") { (it.toInt() and 255).toString(16).padStart(2, '0') }
}

fun File.matches(b: Bundle) = isFile && length() == b.bytes && inputStream().use { it.digestHex() } == b.md5

fun File.publish(target: File) {
    Files.move(toPath(), target.toPath(), ATOMIC_MOVE, REPLACE_EXISTING)
}

fun File.atomicText(value: String) {
    val tmp = File(parentFile, "$name.tmp")
    tmp.writeText(value)
    tmp.publish(this)
}

fun mergeIndex(original: String, files: List<Bundle>, replacing: Set<String>): String {
    val eol = if ("\r\n" in original) "\r\n" else "\n"
    val keep = original.lineSequence().filterNot {
        it.startsWith("/$DIR") && it.substringAfter("/$DIR").substringBefore('|') in replacing
    }.joinToString(eol).trimEnd('\r', '\n')
    return buildString {
        if (keep.isNotEmpty()) append(keep).append(eol)
        files.forEach { append("/$DIR${it.name}|${it.md5}").append(eol) }
    }
}
