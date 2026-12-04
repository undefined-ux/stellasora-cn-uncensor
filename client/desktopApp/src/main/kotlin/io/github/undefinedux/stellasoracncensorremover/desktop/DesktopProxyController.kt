package io.github.undefinedux.stellasoracncensorremover.desktop

import io.github.undefinedux.stellasoracncensorremover.proxy.CdnPlatform
import io.github.undefinedux.stellasoracncensorremover.proxy.ProxyConfig
import io.github.undefinedux.stellasoracncensorremover.proxy.ProxyLogStore
import io.github.undefinedux.stellasoracncensorremover.proxy.ProxyRouteStore
import io.github.undefinedux.stellasoracncensorremover.proxy.ProxyServiceStatus
import io.github.undefinedux.stellasoracncensorremover.proxy.ReverseProxyServer
import io.github.undefinedux.stellasoracncensorremover.proxy.StoreProxyEventSink
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.OkHttpClient
import okhttp3.Request
import java.io.File
import java.util.concurrent.TimeUnit

class DesktopProxyController {
    private var server: ReverseProxyServer? = null
    private var lastWinSummary: PatchSourceSummary = PatchSourceSummary(
        kind = PatchSourceKind.DYNAMIC_ONLY,
        location = DesktopPreferences.defaultUserPatchDir(CdnPlatform.WINDOWS.code).absolutePath,
    )

    private val testClient: OkHttpClient by lazy {
        OkHttpClient.Builder()
            .connectTimeout(10, TimeUnit.SECONDS)
            .readTimeout(15, TimeUnit.SECONDS)
            .followRedirects(false)
            .build()
    }

    val currentPatchSummary: PatchSourceSummary
        get() = lastWinSummary

    @Synchronized
    fun refreshPatchSummary(customPatchDirPath: String): PatchSourceSummary {
        val customDir = customPatchDirPath.trim().takeIf { it.isNotEmpty() }?.let(::File)
        val winStore = FileBackedProxyRouteStore.loadDualSource(
            platform = CdnPlatform.WINDOWS,
            customExternalDir = customDir,
            eventSink = null,
        )
        lastWinSummary = winStore?.toSummary() ?: PatchSourceSummary(
            kind = PatchSourceKind.DYNAMIC_ONLY,
            location = customDir?.absolutePath
                ?: DesktopPreferences.defaultUserPatchDir(CdnPlatform.WINDOWS.code).absolutePath,
        )
        return lastWinSummary
    }

    @Synchronized
    fun start(customPatchDirPath: String): PatchSourceSummary {
        if (server?.isRunning == true) return lastWinSummary

        val config = ProxyConfig(defaultPlatform = CdnPlatform.WINDOWS)
        ProxyLogStore.setStatus(ProxyServiceStatus.STARTING, config)

        try {
            val customDir = customPatchDirPath.trim().takeIf { it.isNotEmpty() }?.let(::File)
            val stores = linkedMapOf<CdnPlatform, ProxyRouteStore>()

            val winStore = FileBackedProxyRouteStore.loadDualSource(
                platform = CdnPlatform.WINDOWS,
                customExternalDir = customDir,
                eventSink = StoreProxyEventSink,
            )
            if (winStore != null) {
                stores[CdnPlatform.WINDOWS] = winStore
                lastWinSummary = winStore.toSummary()
            } else {
                lastWinSummary = PatchSourceSummary(
                    kind = PatchSourceKind.DYNAMIC_ONLY,
                    location = customDir?.absolutePath
                        ?: DesktopPreferences.defaultUserPatchDir(CdnPlatform.WINDOWS.code).absolutePath,
                )
                ProxyLogStore.logInfo("未检测到本地 Windows 规则库，已自动启用在线动态路由模式")
            }

            // Optionally load Android patch store if present alongside, enabling LAN Android proxying too
            FileBackedProxyRouteStore.loadDualSource(
                platform = CdnPlatform.ANDROID,
                customExternalDir = customDir,
                eventSink = StoreProxyEventSink,
            )?.let { stores[CdnPlatform.ANDROID] = it }

            val newServer = ReverseProxyServer(
                config = config,
                eventSink = StoreProxyEventSink,
                routeStores = stores,
            )
            newServer.start()
            server = newServer
            ProxyLogStore.setStatus(ProxyServiceStatus.RUNNING, config)
            return lastWinSummary
        } catch (e: Exception) {
            val msg = "无法启动反代服务 (${config.bindHost}:${config.bindPort}): ${e.message ?: e.javaClass.simpleName}"
            ProxyLogStore.logError(msg)
            ProxyLogStore.setStatus(ProxyServiceStatus.ERROR, config, error = msg)
            server = null
            return lastWinSummary
        }
    }

    @Synchronized
    fun stop() {
        server?.stop()
        server = null
        if (ProxyLogStore.state.value.status != ProxyServiceStatus.ERROR) {
            ProxyLogStore.setStatus(ProxyServiceStatus.STOPPED)
        }
    }

    @Synchronized
    fun restartIfRunning(customPatchDirPath: String): PatchSourceSummary {
        return if (server?.isRunning == true) {
            stop()
            start(customPatchDirPath)
        } else {
            refreshPatchSummary(customPatchDirPath)
        }
    }

    suspend fun runConnectivitySelfTest(): String = withContext(Dispatchers.IO) {
        val url = "${ProxyConfig().localBaseUrl}${CdnPlatform.WINDOWS.resourcePrefix}/${CdnPlatform.WINDOWS.mainManifest}"
        val request = Request.Builder().url(url).head().build()
        try {
            testClient.newCall(request).execute().use { response ->
                if (response.isSuccessful) {
                    "连通性正常：Windows 资源清单返回 HTTP ${response.code}"
                } else {
                    "连通性测试失败：Windows 资源清单返回 HTTP ${response.code}"
                }
            }
        } catch (e: Exception) {
            "连通性测试失败：${e.message ?: e.javaClass.simpleName}"
        }
    }
}
