package io.github.undefinedux.stellasoracncensorremover.service

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import io.github.undefinedux.stellasoracncensorremover.proxy.ProxyLogStore

class BootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent?) {
        val action = intent?.action ?: return
        val shouldStart = when (action) {
            Intent.ACTION_BOOT_COMPLETED -> KeepAlivePreferences.isAutoStartOnBootEnabled(context)
            Intent.ACTION_MY_PACKAGE_REPLACED -> KeepAlivePreferences.isDesiredRunning(context)
            else -> false
        }
        if (shouldStart) {
            ProxyLogStore.logInfo("收到系统广播 ($action)，自动启动反代服务")
            runCatching {
                ProxyForegroundService.start(context)
            }.onFailure {
                ProxyLogStore.logError("自动启动反代服务失败: ${it.message}")
            }
        }
    }
}
