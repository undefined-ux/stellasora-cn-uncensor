package io.github.undefinedux.stellasoracncensorremover.desktop

import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.drawscope.DrawScope
import androidx.compose.ui.graphics.painter.Painter
import androidx.compose.ui.unit.dp
import androidx.compose.ui.window.Tray
import androidx.compose.ui.window.Window
import androidx.compose.ui.window.application
import androidx.compose.ui.window.rememberWindowState
import io.github.undefinedux.stellasoracncensorremover.proxy.ProxyLogStore
import io.github.undefinedux.stellasoracncensorremover.proxy.ProxyServiceStatus
import io.github.undefinedux.stellasoracncensorremover.ui.GameConfigCardUiState
import io.github.undefinedux.stellasoracncensorremover.ui.PlatformSettingItem
import io.github.undefinedux.stellasoracncensorremover.ui.PlatformSettingsSection
import io.github.undefinedux.stellasoracncensorremover.ui.PlatformTipsSection
import io.github.undefinedux.stellasoracncensorremover.ui.ProxyApp
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.awt.Desktop
import java.awt.Toolkit
import java.awt.datatransfer.StringSelection
import java.io.File
import javax.swing.JFileChooser
import javax.swing.UIManager

private const val APP_TITLE = "Stella Sora CN Uncensor"

fun main() = application {
    runCatching { UIManager.setLookAndFeel(UIManager.getSystemLookAndFeelClassName()) }

    val controller = remember { DesktopProxyController() }
    var settings by remember { mutableStateOf(DesktopPreferences.load()) }
    var windowVisible by remember { mutableStateOf(true) }
    var snackbarMessage by remember { mutableStateOf<String?>(null) }
    var gameConfigState by remember { mutableStateOf(WindowsGameConfigManager.readStatus(settings.gameDirPath)) }
    var patchSummary by remember { mutableStateOf(controller.refreshPatchSummary(settings.customPatchDirPath)) }

    val runtimeState by ProxyLogStore.state.collectAsState()
    val scope = rememberCoroutineScope()

    // Auto-populate detected Windows game dir on first launch
    LaunchedEffect(Unit) {
        if (settings.gameDirPath.isBlank()) {
            val detected = withContext(Dispatchers.IO) { WindowsGameConfigManager.autoDetectGameDir() }
            if (detected != null) {
                val updated = settings.copy(gameDirPath = detected.absolutePath)
                settings = updated
                DesktopPreferences.save(updated)
                gameConfigState = withContext(Dispatchers.IO) { WindowsGameConfigManager.readStatus(updated.gameDirPath) }
            }
        }
        if (settings.autoStartProxyOnLaunch) {
            patchSummary = withContext(Dispatchers.IO) { controller.start(settings.customPatchDirPath) }
        }
    }

    val isRunning = runtimeState.status == ProxyServiceStatus.RUNNING
    val trayIcon = remember(isRunning) { TrayStatusIconPainter(running = isRunning) }

    Tray(
        icon = trayIcon,
        tooltip = if (isRunning) "$APP_TITLE · 运行中 (${runtimeState.config.localBaseUrl})" else "$APP_TITLE · 已停止",
        onAction = { windowVisible = true },
        menu = {
            Item(if (windowVisible) "隐藏主窗口" else "显示主窗口") {
                windowVisible = !windowVisible
            }
            Item(if (isRunning) "停止反代服务" else "启动反代服务") {
                scope.launch(Dispatchers.IO) {
                    if (isRunning) {
                        controller.stop()
                    } else {
                        patchSummary = controller.start(settings.customPatchDirPath)
                    }
                }
            }
            Separator()
            Item("退出程序") {
                controller.stop()
                exitApplication()
            }
        },
    )

    if (windowVisible) {
        val windowState = rememberWindowState(width = 520.dp, height = 820.dp)
        Window(
            onCloseRequest = {
                if (settings.minimizeToTrayOnClose) {
                    windowVisible = false
                } else {
                    controller.stop()
                    exitApplication()
                }
            },
            state = windowState,
            title = APP_TITLE,
            icon = trayIcon,
        ) {
            ProxyApp(
                appName = APP_TITLE,
                uptimePrefix = "本地反代已运行",
                gameConfigState = buildDesktopGameConfigCard(gameConfigState),
                gameConfigUrl = settings.customServerUrl,
                snackbarMessage = snackbarMessage,
                onSnackbarMessageConsumed = { snackbarMessage = null },
                onGameConfigUrlChanged = { updatedUrl ->
                    settings = settings.copy(customServerUrl = updatedUrl)
                    DesktopPreferences.save(settings)
                },
                onWriteGameConfig = { url ->
                    scope.launch {
                        val res = withContext(Dispatchers.IO) {
                            WindowsGameConfigManager.writeProxyUrl(settings.gameDirPath, url)
                        }
                        if (res.needsDirectorySelection) {
                            val picked = pickDirectory("选择《星塔旅人》游戏目录", settings.gameDirPath)
                            if (picked != null) {
                                settings = settings.copy(gameDirPath = picked.absolutePath)
                                DesktopPreferences.save(settings)
                                val retry = withContext(Dispatchers.IO) {
                                    WindowsGameConfigManager.writeProxyUrl(picked.absolutePath, url)
                                }
                                logConfigOp(retry)
                                snackbarMessage = retry.message
                                gameConfigState = withContext(Dispatchers.IO) {
                                    WindowsGameConfigManager.readStatus(picked.absolutePath)
                                }
                            } else {
                                snackbarMessage = "已取消选择游戏目录"
                            }
                        } else {
                            logConfigOp(res)
                            snackbarMessage = res.message
                            gameConfigState = withContext(Dispatchers.IO) {
                                WindowsGameConfigManager.readStatus(settings.gameDirPath)
                            }
                        }
                    }
                },
                onClearGameConfig = {
                    scope.launch {
                        val res = withContext(Dispatchers.IO) {
                            WindowsGameConfigManager.clearProxyConfig(settings.gameDirPath)
                        }
                        logConfigOp(res)
                        snackbarMessage = res.message
                        gameConfigState = withContext(Dispatchers.IO) {
                            WindowsGameConfigManager.readStatus(settings.gameDirPath)
                        }
                    }
                },
                onSecondaryGameConfigAction = {
                    scope.launch {
                        val picked = pickDirectory("选择《星塔旅人》游戏目录", settings.gameDirPath)
                        if (picked != null) {
                            settings = settings.copy(gameDirPath = picked.absolutePath)
                            DesktopPreferences.save(settings)
                            gameConfigState = withContext(Dispatchers.IO) {
                                WindowsGameConfigManager.readStatus(picked.absolutePath)
                            }
                            snackbarMessage = "已选择游戏目录：${picked.absolutePath}"
                        }
                    }
                },
                onToggleProxy = { start ->
                    scope.launch(Dispatchers.IO) {
                        if (start) {
                            patchSummary = controller.start(settings.customPatchDirPath)
                        } else {
                            controller.stop()
                        }
                    }
                },
                onCopyText = { _, text ->
                    runCatching {
                        Toolkit.getDefaultToolkit().systemClipboard.setContents(StringSelection(text), null)
                    }
                },
                onTestProxy = { controller.runConnectivitySelfTest() },
                settingsSections = listOf(
                    buildPatchSourceSection(
                        summary = patchSummary,
                        hasCustomDir = settings.customPatchDirPath.isNotBlank(),
                        onPickPatchDir = {
                            scope.launch {
                                val picked = pickDirectory(
                                    "选择外置补丁目录（含 routes.db 与 deltas/）",
                                    settings.customPatchDirPath.ifBlank { DesktopPreferences.defaultUserPatchDir("win").absolutePath },
                                )
                                if (picked != null) {
                                    settings = settings.copy(customPatchDirPath = picked.absolutePath)
                                    DesktopPreferences.save(settings)
                                    patchSummary = withContext(Dispatchers.IO) {
                                        controller.restartIfRunning(picked.absolutePath)
                                    }
                                    snackbarMessage = "已切换补丁目录：${patchSummary.kind.label} (${patchSummary.routeCount} 条规则)"
                                }
                            }
                        },
                        onResetPatchDir = {
                            scope.launch {
                                settings = settings.copy(customPatchDirPath = "")
                                DesktopPreferences.save(settings)
                                patchSummary = withContext(Dispatchers.IO) {
                                    controller.restartIfRunning("")
                                }
                                snackbarMessage = "已恢复默认补丁加载顺序：${patchSummary.kind.label}"
                            }
                        },
                        onOpenUserPatchDir = {
                            val dir = DesktopPreferences.defaultUserPatchDir("win").apply { mkdirs() }
                            runCatching {
                                if (Desktop.isDesktopSupported()) {
                                    Desktop.getDesktop().open(dir)
                                }
                            }.onFailure {
                                snackbarMessage = "用户补丁目录：${dir.absolutePath}"
                            }
                        },
                    ),
                    buildDesktopBehaviorSection(
                        settings = settings,
                        onMinimizeToTrayChanged = { enabled ->
                            settings = settings.copy(minimizeToTrayOnClose = enabled)
                            DesktopPreferences.save(settings)
                        },
                        onAutoStartProxyChanged = { enabled ->
                            settings = settings.copy(autoStartProxyOnLaunch = enabled)
                            DesktopPreferences.save(settings)
                        },
                        onAutoStartLoginChanged = { enabled ->
                            val (ok, msg) = WindowsAutoStartManager.setEnabled(enabled)
                            if (ok) {
                                settings = settings.copy(autoStartOnLogin = enabled)
                                DesktopPreferences.save(settings)
                            }
                            snackbarMessage = msg
                        },
                    ),
                ),
                tipsSection = PlatformTipsSection(
                    title = "Windows 使用与补丁加载说明",
                    body = "1. 点击「选择游戏目录」定位到《星塔旅人》PC 客户端目录，随后一键写入 client_config.ini。\n" +
                        "2. 补丁资源按优先级自动加载：外置指定目录 → 程序同级 proxy/win → 用户数据目录 → 程序内置差分；均缺失时自动回退在线动态路由。\n" +
                        "3. 本程序同时兼容 /res/win/* 与 /res/and/* 请求，关闭窗口后可在系统托盘中保持后台运行。",
                ),
            )
        }
    }
}

private fun buildDesktopGameConfigCard(state: WindowsGameConfigState): GameConfigCardUiState {
    val isConfigured = !state.configuredUrl.isNullOrBlank()
    val hasDir = state.gameDir != null
    return GameConfigCardUiState(
        fileName = WindowsGameConfigManager.CONFIG_FILE_NAME,
        displayPath = state.configFile?.absolutePath ?: "未选择游戏目录（点击下方「选择游戏目录」）",
        channelLabel = if (hasDir) "直接读写" else "待选择目录",
        channelPositive = hasDir,
        statusTagLabel = when {
            isConfigured -> "已写入"
            hasDir -> "未配置"
            else -> "待选择"
        },
        statusTagPositive = isConfigured,
        statusDetail = state.statusDetail,
        secondaryActionLabel = if (hasDir) "更换游戏目录" else "选择游戏目录",
    )
}

private fun buildPatchSourceSection(
    summary: PatchSourceSummary,
    hasCustomDir: Boolean,
    onPickPatchDir: () -> Unit,
    onResetPatchDir: () -> Unit,
    onOpenUserPatchDir: () -> Unit,
): PlatformSettingsSection {
    val detail = if (summary.routeCount > 0) {
        "${summary.routeCount} 条规则 (alias=${summary.aliasCount}, delta=${summary.deltaCount}, local=${summary.localCount})" +
            (if (summary.resVer.isNotBlank()) " · RES=${summary.resVer}" else "") +
            "\n${summary.location}"
    } else {
        "未发现本地 routes.db，将自动使用国际服动态路由（可放入用户补丁目录或指定外置目录）"
    }

    val items = buildList {
        add(
            PlatformSettingItem.Action(
                key = "patch_source_select",
                title = "Windows 补丁规则库",
                summary = detail,
                tagText = summary.kind.label,
                tagPositive = summary.routeCount > 0,
                onClick = onPickPatchDir,
            ),
        )
        add(
            PlatformSettingItem.Action(
                key = "open_user_patch_dir",
                title = "打开用户补丁覆盖目录",
                summary = DesktopPreferences.defaultUserPatchDir("win").absolutePath,
                tagText = "打开目录",
                tagPositive = true,
                onClick = onOpenUserPatchDir,
            ),
        )
        if (hasCustomDir) {
            add(
                PlatformSettingItem.Action(
                    key = "reset_patch_dir",
                    title = "清除自定义补丁目录",
                    summary = "恢复自动优先探测外置默认目录与内置差分包",
                    tagText = "恢复默认",
                    tagPositive = false,
                    onClick = onResetPatchDir,
                ),
            )
        }
    }
    return PlatformSettingsSection(title = "补丁资源（双源优先加载）", items = items)
}

private fun buildDesktopBehaviorSection(
    settings: DesktopSettings,
    onMinimizeToTrayChanged: (Boolean) -> Unit,
    onAutoStartProxyChanged: (Boolean) -> Unit,
    onAutoStartLoginChanged: (Boolean) -> Unit,
): PlatformSettingsSection = PlatformSettingsSection(
    title = "桌面运行配置",
    items = listOf(
        PlatformSettingItem.Toggle(
            key = "minimize_to_tray",
            title = "关闭窗口时最小化到系统托盘",
            summary = "点击右上角关闭按钮后继续在后台运行反代服务",
            checked = settings.minimizeToTrayOnClose,
            onCheckedChange = onMinimizeToTrayChanged,
        ),
        PlatformSettingItem.Toggle(
            key = "auto_start_proxy",
            title = "启动程序时自动开启反代",
            summary = "打开客户端后自动监听 127.0.0.1:5123",
            checked = settings.autoStartProxyOnLaunch,
            onCheckedChange = onAutoStartProxyChanged,
        ),
        PlatformSettingItem.Toggle(
            key = "auto_start_login",
            title = "Windows 开机自动启动",
            summary = "登录 Windows 时自动拉起本程序（需使用正式安装包）",
            checked = settings.autoStartOnLogin,
            onCheckedChange = onAutoStartLoginChanged,
        ),
    ),
)

private fun logConfigOp(result: WindowsGameConfigOpResult) {
    if (result.success) ProxyLogStore.logInfo(result.message) else ProxyLogStore.logWarn(result.message)
}

private suspend fun pickDirectory(title: String, initialPath: String): File? = withContext(Dispatchers.IO) {
    val chooser = JFileChooser().apply {
        dialogTitle = title
        fileSelectionMode = JFileChooser.DIRECTORIES_ONLY
        isAcceptAllFileFilterUsed = false
        val start = initialPath.trim().takeIf { it.isNotEmpty() }?.let(::File)
        if (start != null && start.exists()) {
            currentDirectory = start
        }
    }
    val result = chooser.showOpenDialog(null)
    if (result == JFileChooser.APPROVE_OPTION) chooser.selectedFile else null
}

private class TrayStatusIconPainter(private val running: Boolean) : Painter() {
    override val intrinsicSize: Size = Size(32f, 32f)

    override fun DrawScope.onDraw() {
        drawCircle(color = if (running) Color(0xFF16A34A) else Color(0xFF475569))
        drawCircle(
            color = Color.White,
            radius = size.minDimension * 0.24f,
        )
    }
}
