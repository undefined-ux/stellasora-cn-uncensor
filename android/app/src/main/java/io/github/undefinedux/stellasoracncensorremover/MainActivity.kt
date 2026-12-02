package io.github.undefinedux.stellasoracncensorremover

import android.Manifest
import android.annotation.SuppressLint
import android.content.ClipData
import android.content.ClipboardManager
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.PowerManager
import android.provider.Settings
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.core.content.ContextCompat
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.lifecycleScope
import io.github.undefinedux.stellasoracncensorremover.proxy.AndroidResourceRouter
import io.github.undefinedux.stellasoracncensorremover.proxy.GameClientConfigManager
import io.github.undefinedux.stellasoracncensorremover.proxy.GameClientConfigUiState
import io.github.undefinedux.stellasoracncensorremover.proxy.ProxyConfig
import io.github.undefinedux.stellasoracncensorremover.proxy.ProxyLogStore
import io.github.undefinedux.stellasoracncensorremover.service.KeepAlivePreferences
import io.github.undefinedux.stellasoracncensorremover.service.ProxyForegroundService
import io.github.undefinedux.stellasoracncensorremover.shizuku.ShizukuConfigBridge
import io.github.undefinedux.stellasoracncensorremover.shizuku.ShizukuStatus
import io.github.undefinedux.stellasoracncensorremover.ui.KeepAliveUiState
import io.github.undefinedux.stellasoracncensorremover.ui.ProxyApp
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import okhttp3.OkHttpClient
import okhttp3.Request
import rikka.shizuku.Shizuku
import java.util.concurrent.TimeUnit

class MainActivity : ComponentActivity() {

    private sealed interface PendingConfigAction {
        data class Write(val url: String) : PendingConfigAction
        data object Clear : PendingConfigAction
    }

    private var keepAliveUiState by mutableStateOf(
        KeepAliveUiState(
            ignoringBatteryOptimizations = false,
            notificationPermissionGranted = true,
            wakeLockEnabled = true,
            autoStartOnBootEnabled = false,
        )
    )

    private var gameConfigUiState by mutableStateOf(GameClientConfigUiState())
    private var gameConfigUrl by mutableStateOf(ProxyConfig().localBaseUrl)
    private var gameConfigMessage by mutableStateOf<String?>(null)
    private var pendingConfigAction: PendingConfigAction? = null

    private val testHttpClient: OkHttpClient by lazy {
        OkHttpClient.Builder()
            .connectTimeout(10, TimeUnit.SECONDS)
            .readTimeout(15, TimeUnit.SECONDS)
            .followRedirects(false)
            .build()
    }

    private val notificationPermissionLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { granted ->
        refreshKeepAliveState()
        if (granted) {
            ProxyLogStore.logInfo("已授予通知权限，前台保活通知将正常显示")
        } else {
            ProxyLogStore.logWarn("通知权限被拒绝，可能影响系统后台保活表现")
        }
    }

    private val shizukuBinderReceivedListener = Shizuku.OnBinderReceivedListener {
        refreshGameConfigState()
    }

    private val shizukuBinderDeadListener = Shizuku.OnBinderDeadListener {
        ShizukuConfigBridge.unbindQuietly()
        refreshGameConfigState()
    }

    private val shizukuPermissionResultListener = Shizuku.OnRequestPermissionResultListener { requestCode, grantResult ->
        if (requestCode != ShizukuConfigBridge.REQUEST_CODE_SHIZUKU_PERMISSION) return@OnRequestPermissionResultListener
        val action = pendingConfigAction
        pendingConfigAction = null
        if (grantResult == PackageManager.PERMISSION_GRANTED) {
            ProxyLogStore.logInfo("已获得 Shizuku 授权，可直接读写游戏 client_config.ini")
            when (action) {
                is PendingConfigAction.Write -> performWriteGameConfig(action.url, promptPermissionIfNeeded = false, skipRoot = true)
                is PendingConfigAction.Clear -> performClearGameConfig(promptPermissionIfNeeded = false, skipRoot = true)
                null -> {
                    refreshGameConfigState()
                    gameConfigMessage = "Shizuku 授权成功，现在可一键写入 client_config.ini"
                }
            }
        } else {
            ProxyLogStore.logWarn("Shizuku 授权被拒绝")
            refreshGameConfigState()
            gameConfigMessage = "Shizuku 授权被拒绝，你仍可尝试系统目录授权或复制 JSON"
        }
    }

    private val safDirectoryLauncher = registerForActivityResult(
        ActivityResultContracts.OpenDocumentTree()
    ) { treeUri ->
        val action = pendingConfigAction
        pendingConfigAction = null
        if (treeUri == null) {
            gameConfigMessage = "已取消目录授权（Android 14+ 建议使用 Root / Shizuku 写入，或复制 JSON）"
            return@registerForActivityResult
        }
        GameClientConfigManager.saveSafTreeUri(this, treeUri)
        ProxyLogStore.logInfo("已获得游戏目录 SAF 读写授权：$treeUri")
        when (action) {
            is PendingConfigAction.Write -> performWriteGameConfig(action.url, promptPermissionIfNeeded = false, skipRoot = true)
            is PendingConfigAction.Clear -> performClearGameConfig(promptPermissionIfNeeded = false, skipRoot = true)
            null -> {
                refreshGameConfigState()
                gameConfigMessage = "目录授权成功，现在可一键写入 client_config.ini"
            }
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()
        runCatching {
            Shizuku.addBinderReceivedListenerSticky(shizukuBinderReceivedListener)
            Shizuku.addBinderDeadListener(shizukuBinderDeadListener)
            Shizuku.addRequestPermissionResultListener(shizukuPermissionResultListener)
        }
        gameConfigUrl = GameClientConfigManager.getSavedCustomUrl(this, ProxyConfig().localBaseUrl)
        refreshKeepAliveState()
        refreshGameConfigState()

        setContent {
            val lifecycleOwner = LocalLifecycleOwner.current
            DisposableEffect(lifecycleOwner) {
                val observer = LifecycleEventObserver { _, event ->
                    if (event == Lifecycle.Event.ON_RESUME) {
                        refreshKeepAliveState()
                        refreshGameConfigState()
                    }
                }
                lifecycleOwner.lifecycle.addObserver(observer)
                onDispose { lifecycleOwner.lifecycle.removeObserver(observer) }
            }

            ProxyApp(
                appName = getString(R.string.app_name),
                keepAliveState = keepAliveUiState,
                gameConfigState = gameConfigUiState,
                gameConfigUrl = gameConfigUrl,
                gameConfigMessage = gameConfigMessage,
                onGameConfigMessageConsumed = { gameConfigMessage = null },
                onGameConfigUrlChanged = { updated ->
                    gameConfigUrl = updated
                    GameClientConfigManager.saveCustomUrl(this, updated)
                },
                onWriteGameConfig = { url -> performWriteGameConfig(url, promptPermissionIfNeeded = true) },
                onClearGameConfig = { performClearGameConfig(promptPermissionIfNeeded = true) },
                onRequestShizukuOrSaf = { handleAuthorizeGameConfigClick() },
                onToggleProxy = { start ->
                    if (start) {
                        ensureNotificationPermissionIfNeeded()
                        ProxyForegroundService.start(this)
                    } else {
                        ProxyForegroundService.stop(this)
                    }
                },
                onCopyText = { label, text ->
                    val clipboard = getSystemService(ClipboardManager::class.java)
                    clipboard.setPrimaryClip(ClipData.newPlainText(label, text))
                },
                onTestProxy = { runConnectivitySelfTest() },
                onRequestBatteryOptimization = { requestIgnoreBatteryOptimizations() },
                onRequestNotificationPermission = { requestOrOpenNotificationSettings() },
                onWakeLockChanged = { enabled ->
                    KeepAlivePreferences.setWakeLockEnabled(this, enabled)
                    ProxyForegroundService.refreshWakeLock(this)
                    refreshKeepAliveState()
                },
                onAutoStartBootChanged = { enabled ->
                    KeepAlivePreferences.setAutoStartOnBootEnabled(this, enabled)
                    refreshKeepAliveState()
                    ProxyLogStore.logInfo(if (enabled) "已开启开机自启动反代" else "已关闭开机自启动反代")
                },
            )
        }
    }

    private fun refreshKeepAliveState() {
        val pm = getSystemService(PowerManager::class.java)
        val ignoringBattery = pm.isIgnoringBatteryOptimizations(packageName)
        val notificationGranted = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            ContextCompat.checkSelfPermission(
                this,
                Manifest.permission.POST_NOTIFICATIONS,
            ) == PackageManager.PERMISSION_GRANTED
        } else {
            true
        }
        keepAliveUiState = KeepAliveUiState(
            ignoringBatteryOptimizations = ignoringBattery,
            notificationPermissionGranted = notificationGranted,
            wakeLockEnabled = KeepAlivePreferences.isWakeLockEnabled(this),
            autoStartOnBootEnabled = KeepAlivePreferences.isAutoStartOnBootEnabled(this),
        )
    }

    private fun ensureNotificationPermissionIfNeeded() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            val granted = ContextCompat.checkSelfPermission(
                this,
                Manifest.permission.POST_NOTIFICATIONS,
            ) == PackageManager.PERMISSION_GRANTED
            if (!granted) {
                notificationPermissionLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
            }
        }
    }

    private fun requestOrOpenNotificationSettings() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
            !keepAliveUiState.notificationPermissionGranted
        ) {
            if (shouldShowRequestPermissionRationale(Manifest.permission.POST_NOTIFICATIONS)) {
                notificationPermissionLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
            } else {
                notificationPermissionLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
            }
        } else {
            val intent = Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS).apply {
                putExtra(Settings.EXTRA_APP_PACKAGE, packageName)
            }
            runCatching { startActivity(intent) }
        }
    }

    @SuppressLint("BatteryLife")
    private fun requestIgnoreBatteryOptimizations() {
        val pm = getSystemService(PowerManager::class.java)
        if (!pm.isIgnoringBatteryOptimizations(packageName)) {
            val intent = Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS).apply {
                data = Uri.parse("package:$packageName")
            }
            val launched = runCatching { startActivity(intent) }.isSuccess
            if (!launched) {
                runCatching {
                    startActivity(Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS))
                }
            }
        } else {
            runCatching {
                startActivity(Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS))
            }
        }
    }

    override fun onDestroy() {
        runCatching {
            Shizuku.removeBinderReceivedListener(shizukuBinderReceivedListener)
            Shizuku.removeBinderDeadListener(shizukuBinderDeadListener)
            Shizuku.removeRequestPermissionResultListener(shizukuPermissionResultListener)
        }
        ShizukuConfigBridge.unbindQuietly()
        super.onDestroy()
    }

    private fun refreshGameConfigState() {
        lifecycleScope.launch {
            val state = withContext(Dispatchers.IO) {
                GameClientConfigManager.readStatus(this@MainActivity)
            }
            gameConfigUiState = state
        }
    }

    private fun handleAuthorizeGameConfigClick() {
        when (gameConfigUiState.shizukuStatus) {
            ShizukuStatus.AUTHORIZED -> {
                refreshGameConfigState()
                gameConfigMessage = "已通过 Shizuku 刷新配置状态"
            }
            else -> launchSafPicker(null)
        }
    }

    private fun requestShizukuPermission(pending: PendingConfigAction?) {
        pendingConfigAction = pending
        if (!ShizukuConfigBridge.requestPermission()) {
            pendingConfigAction = null
            gameConfigMessage = "Shizuku 当前未运行或版本不兼容，请先在 Shizuku 中启动服务"
            refreshGameConfigState()
        }
    }

    private fun launchSafPicker(pending: PendingConfigAction?) {
        pendingConfigAction = pending
        runCatching {
            safDirectoryLauncher.launch(GameClientConfigManager.buildSafInitialUri())
        }.onFailure { e ->
            pendingConfigAction = null
            gameConfigMessage = "无法打开系统目录选择器：${e.message}"
        }
    }

    private fun performWriteGameConfig(url: String, promptPermissionIfNeeded: Boolean, skipRoot: Boolean = false) {
        lifecycleScope.launch {
            val result = withContext(Dispatchers.IO) {
                GameClientConfigManager.writeProxyUrl(this@MainActivity, url, skipRoot = skipRoot)
            }
            if (!result.success && promptPermissionIfNeeded) {
                if (result.needsShizukuPermission) {
                    requestShizukuPermission(PendingConfigAction.Write(url))
                    return@launch
                }
                if (result.needsSafGrant) {
                    launchSafPicker(PendingConfigAction.Write(url))
                    return@launch
                }
            }
            if (result.success) {
                ProxyLogStore.logInfo(result.message)
            } else {
                ProxyLogStore.logWarn(result.message)
            }
            gameConfigMessage = result.message
            refreshGameConfigState()
        }
    }

    private fun performClearGameConfig(promptPermissionIfNeeded: Boolean, skipRoot: Boolean = false) {
        lifecycleScope.launch {
            val result = withContext(Dispatchers.IO) {
                GameClientConfigManager.clearProxyConfig(this@MainActivity, skipRoot = skipRoot)
            }
            if (!result.success && promptPermissionIfNeeded) {
                if (result.needsShizukuPermission) {
                    requestShizukuPermission(PendingConfigAction.Clear)
                    return@launch
                }
                if (result.needsSafGrant) {
                    launchSafPicker(PendingConfigAction.Clear)
                    return@launch
                }
            }
            if (result.success) {
                ProxyLogStore.logInfo(result.message)
            } else {
                ProxyLogStore.logWarn(result.message)
            }
            gameConfigMessage = result.message
            refreshGameConfigState()
        }
    }

    private suspend fun runConnectivitySelfTest(): String = withContext(Dispatchers.IO) {
        val url = "${ProxyConfig().localBaseUrl}/res/and/${AndroidResourceRouter.MAIN_MANIFEST}"
        val request = Request.Builder()
            .url(url)
            .head()
            .build()
        try {
            testHttpClient.newCall(request).execute().use { response ->
                if (response.isSuccessful) {
                    "连通性正常：资源清单返回 HTTP ${response.code}"
                } else {
                    "连通性测试失败：资源清单返回 HTTP ${response.code}"
                }
            }
        } catch (e: Exception) {
            "连通性测试失败：${e.message ?: e.javaClass.simpleName}"
        }
    }
}
