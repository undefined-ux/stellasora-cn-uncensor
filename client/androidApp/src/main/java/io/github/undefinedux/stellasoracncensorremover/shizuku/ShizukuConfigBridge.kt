package io.github.undefinedux.stellasoracncensorremover.shizuku

import android.content.ComponentName
import android.content.Context
import android.content.ServiceConnection
import android.content.pm.ApplicationInfo
import android.content.pm.PackageManager
import android.os.IBinder
import rikka.shizuku.Shizuku
import java.io.IOException
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicReference

enum class ShizukuStatus(val label: String) {
    NOT_INSTALLED("Shizuku 未安装"),
    NOT_RUNNING("Shizuku 未运行"),
    PRE_V11("Shizuku 版本过低"),
    UNAUTHORIZED("Shizuku 待授权"),
    AUTHORIZED("Shizuku 已授权"),
}

/**
 * Manages Shizuku binder status, permission checks, and on-demand binding of [GameConfigUserService].
 * Works completely without Root (uses Shizuku's wireless-ADB `shell` service).
 */
object ShizukuConfigBridge {
    const val SHIZUKU_PACKAGE = "moe.shizuku.privileged.api"
    const val REQUEST_CODE_SHIZUKU_PERMISSION = 0x5348

    private val lock = Any()
    @Volatile private var cachedService: IGameConfigService? = null
    @Volatile private var activeConnection: ServiceConnection? = null
    @Volatile private var activeArgs: Shizuku.UserServiceArgs? = null

    fun getStatus(context: Context): ShizukuStatus {
        val binderAlive = runCatching { Shizuku.pingBinder() }.getOrDefault(false)
        if (!binderAlive) {
            val installed = runCatching {
                context.packageManager.getPackageInfo(SHIZUKU_PACKAGE, 0)
                true
            }.getOrDefault(false)
            return if (installed) ShizukuStatus.NOT_RUNNING else ShizukuStatus.NOT_INSTALLED
        }
        if (runCatching { Shizuku.isPreV11() }.getOrDefault(false)) {
            return ShizukuStatus.PRE_V11
        }
        val granted = runCatching {
            Shizuku.checkSelfPermission() == PackageManager.PERMISSION_GRANTED
        }.getOrDefault(false)
        return if (granted) ShizukuStatus.AUTHORIZED else ShizukuStatus.UNAUTHORIZED
    }

    fun requestPermission(): Boolean {
        return runCatching {
            if (!Shizuku.pingBinder() || Shizuku.isPreV11()) return false
            if (Shizuku.checkSelfPermission() == PackageManager.PERMISSION_GRANTED) return true
            Shizuku.requestPermission(REQUEST_CODE_SHIZUKU_PERMISSION)
            true
        }.getOrDefault(false)
    }

    fun <T> withService(context: Context, block: (IGameConfigService) -> T): T {
        val service = ensureConnected(context.applicationContext)
        return try {
            block(service)
        } catch (e: Throwable) {
            // Reset stale binder if remote process died
            if (cachedService?.asBinder()?.isBinderAlive != true) {
                unbindQuietly()
            }
            throw e
        }
    }

    fun unbindQuietly() {
        synchronized(lock) {
            val args = activeArgs
            val conn = activeConnection
            cachedService = null
            activeArgs = null
            activeConnection = null
            if (args != null && conn != null) {
                runCatching { Shizuku.unbindUserService(args, conn, true) }
            }
        }
    }

    private fun ensureConnected(appContext: Context): IGameConfigService {
        val existing = cachedService
        if (existing != null && existing.asBinder().isBinderAlive) {
            return existing
        }

        synchronized(lock) {
            val doubleCheck = cachedService
            if (doubleCheck != null && doubleCheck.asBinder().isBinderAlive) {
                return doubleCheck
            }
            unbindQuietly()

            if (getStatus(appContext) != ShizukuStatus.AUTHORIZED) {
                throw IOException("Shizuku 未就绪或未授权")
            }

            val isDebuggable = (appContext.applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE) != 0
            val args = Shizuku.UserServiceArgs(
                ComponentName(appContext.packageName, GameConfigUserService::class.java.name),
            )
                .daemon(false)
                .processNameSuffix("game_config")
                .debuggable(isDebuggable)
                .version(1)

            val latch = CountDownLatch(1)
            val boundRef = AtomicReference<IGameConfigService?>()
            val conn = object : ServiceConnection {
                override fun onServiceConnected(name: ComponentName?, service: IBinder?) {
                    if (service != null && service.pingBinder()) {
                        boundRef.set(IGameConfigService.Stub.asInterface(service))
                    }
                    latch.countDown()
                }

                override fun onServiceDisconnected(name: ComponentName?) {
                    synchronized(lock) {
                        if (activeConnection === this) {
                            cachedService = null
                        }
                    }
                }
            }

            try {
                Shizuku.bindUserService(args, conn)
            } catch (e: Throwable) {
                throw IOException("绑定 Shizuku UserService 失败：${e.message}", e)
            }

            val connected = latch.await(6, TimeUnit.SECONDS)
            val svc = boundRef.get()
            if (!connected || svc == null || !svc.asBinder().isBinderAlive) {
                runCatching { Shizuku.unbindUserService(args, conn, true) }
                throw IOException("连接 Shizuku 服务超时，请确认 Shizuku 正在运行")
            }

            cachedService = svc
            activeConnection = conn
            activeArgs = args
            return svc
        }
    }
}
