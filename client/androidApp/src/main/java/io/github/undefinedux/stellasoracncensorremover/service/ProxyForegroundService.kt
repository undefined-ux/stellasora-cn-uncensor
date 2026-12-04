package io.github.undefinedux.stellasoracncensorremover.service

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.net.wifi.WifiManager
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import androidx.core.app.NotificationCompat
import androidx.core.app.ServiceCompat
import androidx.core.content.ContextCompat
import io.github.undefinedux.stellasoracncensorremover.MainActivity
import io.github.undefinedux.stellasoracncensorremover.R
import io.github.undefinedux.stellasoracncensorremover.proxy.AssetBackedProxyRouteStore
import io.github.undefinedux.stellasoracncensorremover.proxy.ProxyConfig
import io.github.undefinedux.stellasoracncensorremover.proxy.ProxyLogStore
import io.github.undefinedux.stellasoracncensorremover.proxy.ProxyRuntimeState
import io.github.undefinedux.stellasoracncensorremover.proxy.ProxyServiceStatus
import io.github.undefinedux.stellasoracncensorremover.proxy.ReverseProxyServer
import io.github.undefinedux.stellasoracncensorremover.proxy.StoreProxyEventSink
import io.github.undefinedux.stellasoracncensorremover.proxy.formatByteCount
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.collectLatest
import kotlinx.coroutines.launch

class ProxyForegroundService : Service() {

    private val serviceScope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
    private var proxyServer: ReverseProxyServer? = null
    private var notificationUpdateJob: Job? = null
    private var wakeLock: PowerManager.WakeLock? = null
    private var wifiLock: WifiManager.WifiLock? = null

    override fun onCreate() {
        super.onCreate()
        createNotificationChannel()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_STOP -> {
                KeepAlivePreferences.setDesiredRunning(this, false)
                stopProxyAndService()
                return START_NOT_STICKY
            }

            ACTION_REFRESH_WAKELOCK -> {
                syncKeepAliveLocks()
                return if (proxyServer?.isRunning == true) START_STICKY else START_NOT_STICKY
            }

            ACTION_START -> {
                KeepAlivePreferences.setDesiredRunning(this, true)
                startProxyForeground()
                return START_STICKY
            }

            null -> {
                // System restarted START_STICKY service after process eviction
                if (KeepAlivePreferences.isDesiredRunning(this)) {
                    ProxyLogStore.logInfo("系统重建后台服务，正在自动恢复反代...")
                    startProxyForeground()
                    return START_STICKY
                } else {
                    stopSelf()
                    return START_NOT_STICKY
                }
            }

            else -> {
                startProxyForeground()
                return START_STICKY
            }
        }
    }

    override fun onTaskRemoved(rootIntent: Intent?) {
        super.onTaskRemoved(rootIntent)
        if (KeepAlivePreferences.isDesiredRunning(this) && proxyServer?.isRunning == true) {
            ProxyLogStore.logInfo("任务卡片已划掉，前台服务继续在后台保活运行")
        }
    }

    override fun onDestroy() {
        stopProxyInternal()
        serviceScope.cancel()
        super.onDestroy()
    }

    private fun startProxyForeground() {
        val config = ProxyConfig()
        startForegroundCompat(buildNotification(ProxyLogStore.state.value.copy(config = config)))

        if (proxyServer?.isRunning == true) {
            syncKeepAliveLocks()
            return
        }

        ProxyLogStore.setStatus(ProxyServiceStatus.STARTING, config)
        syncKeepAliveLocks()

        try {
            val routeStore = AssetBackedProxyRouteStore.loadOrNull(applicationContext, StoreProxyEventSink)
            val server = ReverseProxyServer(config = config, routeStore = routeStore)
            server.start()
            proxyServer = server
            ProxyLogStore.setStatus(ProxyServiceStatus.RUNNING, config)
            startNotificationUpdater()
        } catch (e: Exception) {
            val errorMsg = "无法启动反代服务 (${config.bindHost}:${config.bindPort}): ${e.message ?: e.javaClass.simpleName}"
            ProxyLogStore.logError(errorMsg)
            ProxyLogStore.setStatus(ProxyServiceStatus.ERROR, config, error = errorMsg)
            KeepAlivePreferences.setDesiredRunning(this, false)
            releaseKeepAliveLocks()
            ServiceCompat.stopForeground(this, ServiceCompat.STOP_FOREGROUND_REMOVE)
            stopSelf()
        }
    }

    private fun stopProxyAndService() {
        stopProxyInternal()
        ServiceCompat.stopForeground(this, ServiceCompat.STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    private fun stopProxyInternal() {
        notificationUpdateJob?.cancel()
        notificationUpdateJob = null
        proxyServer?.stop()
        proxyServer = null
        releaseKeepAliveLocks()
        if (ProxyLogStore.state.value.status != ProxyServiceStatus.ERROR) {
            ProxyLogStore.setStatus(ProxyServiceStatus.STOPPED)
        }
    }

    private fun startNotificationUpdater() {
        notificationUpdateJob?.cancel()
        notificationUpdateJob = serviceScope.launch {
            val manager = getSystemService(NotificationManager::class.java)
            ProxyLogStore.state.collectLatest { runtimeState ->
                if (runtimeState.status == ProxyServiceStatus.RUNNING) {
                    manager.notify(NOTIFICATION_ID, buildNotification(runtimeState))
                    delay(1_200L)
                }
            }
        }
    }

    private fun syncKeepAliveLocks() {
        val shouldHold = KeepAlivePreferences.isWakeLockEnabled(this)
        if (shouldHold) {
            acquireKeepAliveLocks()
        } else {
            releaseKeepAliveLocks()
        }
    }

    private fun acquireKeepAliveLocks() {
        if (wakeLock?.isHeld != true) {
            runCatching {
                val pm = getSystemService(PowerManager::class.java)
                val wl = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, WAKE_LOCK_TAG).apply {
                    setReferenceCounted(false)
                    acquire()
                }
                wakeLock = wl
                ProxyLogStore.logInfo("已获取 CPU 唤醒锁 (WakeLock) 以保持后台稳定")
            }.onFailure {
                ProxyLogStore.logWarn("获取 WakeLock 失败: ${it.message}")
            }
        }

        if (wifiLock?.isHeld != true) {
            runCatching {
                val wm = applicationContext.getSystemService(WifiManager::class.java)
                val lockMode = WifiManager.WIFI_MODE_FULL_LOW_LATENCY
                val wl = wm.createWifiLock(lockMode, WIFI_LOCK_TAG).apply {
                    setReferenceCounted(false)
                    acquire()
                }
                wifiLock = wl
            }
        }
    }

    private fun releaseKeepAliveLocks() {
        runCatching {
            if (wakeLock?.isHeld == true) {
                wakeLock?.release()
                ProxyLogStore.logInfo("已释放 CPU 唤醒锁 (WakeLock)")
            }
        }
        wakeLock = null

        runCatching {
            if (wifiLock?.isHeld == true) {
                wifiLock?.release()
            }
        }
        wifiLock = null
    }

    private fun startForegroundCompat(notification: Notification) {
        val serviceType = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
            ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE
        } else {
            0
        }
        ServiceCompat.startForeground(this, NOTIFICATION_ID, notification, serviceType)
    }

    private fun createNotificationChannel() {
        val manager = getSystemService(NotificationManager::class.java)
        val channel = NotificationChannel(
            CHANNEL_ID,
            "本地反代保活服务",
            NotificationManager.IMPORTANCE_LOW,
        ).apply {
            description = "保持 127.0.0.1:5123/res 反向代理在后台持续运行"
            setShowBadge(false)
        }
        manager.createNotificationChannel(channel)
    }

    private fun buildNotification(state: ProxyRuntimeState): Notification {
        val openIntent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
        }
        val openPendingIntent = PendingIntent.getActivity(
            this,
            0,
            openIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )

        val stopIntent = Intent(this, ProxyForegroundService::class.java).apply {
            action = ACTION_STOP
        }
        val stopPendingIntent = PendingIntent.getService(
            this,
            1,
            stopIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )

        val title = getString(R.string.app_name)
        val contentText = when (state.status) {
            ProxyServiceStatus.RUNNING -> {
                "运行中 ${state.config.localBaseUrl} · 请求 ${state.totalRequests} · ${formatByteCount(state.totalBytesTransferred)}"
            }

            ProxyServiceStatus.STARTING -> "正在启动 ${state.config.localBaseUrl}..."
            else -> "代理服务待命中"
        }

        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_proxy_notification)
            .setContentTitle(title)
            .setContentText(contentText)
            .setStyle(NotificationCompat.BigTextStyle().bigText("$contentText\n上游: ${state.config.upstreamPatternUrl}"))
            .setContentIntent(openPendingIntent)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setSilent(true)
            .setPriority(NotificationCompat.PRIORITY_LOW)
            .setForegroundServiceBehavior(NotificationCompat.FOREGROUND_SERVICE_IMMEDIATE)
            .addAction(0, "停止服务", stopPendingIntent)
            .build()
    }

    companion object {
        private const val CHANNEL_ID = "proxy_keep_alive_channel"
        private const val NOTIFICATION_ID = 5123
        private const val WAKE_LOCK_TAG = "StellaSoraProxy:CpuWakeLock"
        private const val WIFI_LOCK_TAG = "StellaSoraProxy:WifiLock"

        const val ACTION_START = "io.github.undefinedux.stellasoracncensorremover.action.START"
        const val ACTION_STOP = "io.github.undefinedux.stellasoracncensorremover.action.STOP"
        const val ACTION_REFRESH_WAKELOCK = "io.github.undefinedux.stellasoracncensorremover.action.REFRESH_WAKELOCK"

        fun start(context: Context) {
            val intent = Intent(context, ProxyForegroundService::class.java).apply {
                action = ACTION_START
            }
            ContextCompat.startForegroundService(context, intent)
        }

        fun stop(context: Context) {
            val intent = Intent(context, ProxyForegroundService::class.java).apply {
                action = ACTION_STOP
            }
            context.startService(intent)
        }

        fun refreshWakeLock(context: Context) {
            if (ProxyLogStore.state.value.status == ProxyServiceStatus.RUNNING) {
                val intent = Intent(context, ProxyForegroundService::class.java).apply {
                    action = ACTION_REFRESH_WAKELOCK
                }
                context.startService(intent)
            }
        }
    }
}
