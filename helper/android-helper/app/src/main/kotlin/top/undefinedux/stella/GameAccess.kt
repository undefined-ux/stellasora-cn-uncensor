package top.undefinedux.stella

import java.io.File
import java.io.InputStream
import java.io.IOException

const val GAME = "com.RoamingStar.StellaSora"
const val BASE = "/storage/emulated/0/Android/data/$GAME/files"

fun validate(path: String, write: Boolean = false) {
    require(path == DB || path == CONFIG || (!write && path == MANIFEST) ||
        (path.startsWith(DIR) && bundleName.matches(path.removePrefix(DIR)))) { "路径无效" }
}

interface GameAccess {
    fun idle()
    fun exists(path: String): Boolean
    fun read(path: String, consume: (InputStream) -> Unit)
    fun hashes(paths: List<String>): Map<String, String> = buildMap {
        paths.forEach { path ->
            if (exists(path)) read(path) { put(path, it.digestHex()) }
        }
    }
    fun write(path: String, source: File)
    fun remove(path: String)
}

class RootAccess : GameAccess {
    private fun run(command: String, input: File? = null, operation: String = "检查游戏进程", consume: (InputStream) -> Unit = {}) {
        val proc = ProcessBuilder("su", "-c", "cd '$BASE' || exit 72; $command").start()
        try {
            proc.outputStream.use { out -> input?.inputStream()?.use { it.copyTo(out, 65536) } }
            proc.inputStream.use { stdout ->
                consume(stdout)
                // A partial reader must not close su's pipe while its command is writing.
                val buf = ByteArray(8192)
                while (stdout.read(buf) >= 0) Unit
            }
            val err = proc.errorStream.bufferedReader().use { it.readText() }
            val status = proc.waitFor()
            if (status != 0) {
                val detail = if (status == 72) "无法进入游戏目录" else err.trim().ifEmpty { "请检查 Root 授权" }
                throw IOException("Root · $operation 失败 ($status) · $detail")
            }
        } finally {
            proc.destroy()
        }
    }

    override fun idle() = run("pidof $GAME >/dev/null; [ $? -eq 1 ] || { echo 请完全退出游戏 >&2; exit 1; }")

    override fun exists(path: String): Boolean {
        validate(path)
        var found = false
        run("if [ -f '$path' ]; then printf y; else [ ! -e '$path' ]; fi", operation = "检查 $path") { found = it.read() == 'y'.code }
        return found
    }

    override fun read(path: String, consume: (InputStream) -> Unit) {
        validate(path)
        val command = if (path == MANIFEST) "head -n 2 '$path'" else "cat '$path'"
        run(command, operation = "读取 $path", consume = consume)
    }

    // Avoid starting hundreds of su processes and copying every existing bundle through a pipe.
    override fun hashes(paths: List<String>): Map<String, String> = buildMap {
        paths.forEach { validate(it) }
        for (chunk in paths.chunked(64)) {
            val args = chunk.joinToString(" ") { "'$it'" }
            val command = "for f in $args; do if [ -f \"\$f\" ]; then md5sum \"\$f\" || exit 1; fi; done"
            run(command, operation = "校验游戏文件") { stream ->
                stream.bufferedReader().lineSequence().forEach { line ->
                    val path = line.drop(32).trim()
                    check(path in chunk && line.take(32).matches(Regex("[0-9a-f]{32}"))) { "MD5 输出格式异常" }
                    put(path, line.take(32))
                }
            }
        }
    }

    override fun write(path: String, source: File) {
        validate(path, true)
        val tmp = "$path.stella-tmp"
        val makeDir = if (path.startsWith(DIR)) "mkdir -p '$DIR' && " else ""
        run("${makeDir}rm -f '$tmp' && cat > '$tmp' && " +
            "[ $(wc -c < '$tmp') -eq ${source.length()} ] && chmod 666 '$tmp' && mv -f '$tmp' '$path'", source, "写入 $path")
    }

    override fun remove(path: String) {
        validate(path, true)
        run("rm -f '$path' '$path.stella-tmp'", operation = "删除 $path")
    }
}
