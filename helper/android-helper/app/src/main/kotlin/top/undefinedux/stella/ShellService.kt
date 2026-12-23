package top.undefinedux.stella

import android.content.ComponentName
import android.content.Context
import android.content.ServiceConnection
import android.content.pm.PackageManager
import android.os.IBinder
import android.os.ParcelFileDescriptor
import android.system.Os
import rikka.shizuku.Shizuku
import java.io.File
import java.io.InputStream
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import kotlin.system.exitProcess

// Runs under Shizuku. Only the selected game's data files are accessible via this interface.
class ShellService : IGameFiles.Stub() {
    override fun destroy() = exitProcess(0)

    private fun target(path: String, write: Boolean = false): File {
        validate(path, write)
        val file = File(BASE, path)
        check(file.canonicalFile == file.absoluteFile) { "拒绝符号链接" }
        return file
    }

    override fun checkIdle() {
        check(ProcessBuilder("/system/bin/pidof", GAME).start().waitFor() == 1) { "请完全退出游戏" }
        check(File(BASE).isDirectory) { "无法访问游戏目录，请先运行国服并下载资源" }
    }

    override fun exists(path: String) = target(path).isFile

    override fun open(path: String, staged: Boolean): ParcelFileDescriptor {
        val file = target(path, staged)
        if (!staged) return ParcelFileDescriptor.open(file, ParcelFileDescriptor.MODE_READ_ONLY)
        val parent = checkNotNull(file.parentFile)
        check(parent.isDirectory || parent.mkdirs()) { "无法创建补丁目录" }
        val temp = File("$file.stella-tmp")
        temp.delete()
        check(temp.createNewFile()) { "临时文件创建失败" }
        return ParcelFileDescriptor.open(temp, ParcelFileDescriptor.MODE_WRITE_ONLY)
    }

    override fun publish(path: String) {
        val file = target(path, true)
        val tmp = "$file.stella-tmp"
        Os.chmod(tmp, "666".toInt(8)) // 0666, as required for the game UID on emulated storage.
        Os.rename(tmp, file.path)
    }

    override fun remove(path: String) {
        val file = target(path, true)
        check(!file.exists() || file.delete()) { "无法删除 $path" }
        File("$file.stella-tmp").delete()
    }
}

class ShellAccess(private val service: IGameFiles) : GameAccess {
    override fun idle() = service.checkIdle()
    override fun exists(path: String) = service.exists(path)
    override fun read(path: String, consume: (InputStream) -> Unit) =
        ParcelFileDescriptor.AutoCloseInputStream(service.open(path, false)).use(consume)

    override fun write(path: String, source: File) {
        ParcelFileDescriptor.AutoCloseOutputStream(service.open(path, true)).use { out ->
            source.inputStream().use { it.copyTo(out, 65536) }
            out.fd.sync()
        }
        service.publish(path)
    }

    override fun remove(path: String) = service.remove(path)
}

fun authorized() = Shizuku.pingBinder() && !Shizuku.isPreV11() &&
    Shizuku.checkSelfPermission() == PackageManager.PERMISSION_GRANTED

fun withAccess(context: Context, root: Boolean, action: (GameAccess) -> Unit) {
    if (root) return action(RootAccess())
    check(authorized()) { "请先启动 Shizuku 并授权" }
    val args = Shizuku.UserServiceArgs(ComponentName(context, ShellService::class.java))
        .daemon(false).processNameSuffix("stella_files").version(1)
    val latch = CountDownLatch(1)
    var service: IGameFiles? = null
    val connection = object : ServiceConnection {
        override fun onServiceConnected(name: ComponentName, binder: IBinder) {
            service = IGameFiles.Stub.asInterface(binder)
            latch.countDown()
        }
        override fun onServiceDisconnected(name: ComponentName) = Unit
    }
    try {
        Shizuku.bindUserService(args, connection)
        check(latch.await(10, TimeUnit.SECONDS)) { "Shizuku 服务连接超时" }
        action(ShellAccess(checkNotNull(service)))
    } finally {
        runCatching { Shizuku.unbindUserService(args, connection, true) }
    }
}

