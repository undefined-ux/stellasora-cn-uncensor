package io.github.undefinedux.stellasoracncensorremover.ui

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.BasicTextField
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.SolidColor
import androidx.compose.ui.input.nestedscroll.nestedScroll
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import io.github.undefinedux.stellasoracncensorremover.proxy.GameClientConfigManager
import io.github.undefinedux.stellasoracncensorremover.proxy.GameClientConfigUiState
import io.github.undefinedux.stellasoracncensorremover.proxy.GameConfigAccessMethod
import io.github.undefinedux.stellasoracncensorremover.proxy.LogLevel
import io.github.undefinedux.stellasoracncensorremover.proxy.ProxyLogEntry
import io.github.undefinedux.stellasoracncensorremover.proxy.ProxyLogStore
import io.github.undefinedux.stellasoracncensorremover.proxy.ProxyRuntimeState
import io.github.undefinedux.stellasoracncensorremover.proxy.ProxyServiceStatus
import io.github.undefinedux.stellasoracncensorremover.proxy.formatByteCount
import io.github.undefinedux.stellasoracncensorremover.shizuku.ShizukuStatus
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import top.yukonga.miuix.kmp.basic.BasicComponent
import top.yukonga.miuix.kmp.basic.ButtonDefaults
import top.yukonga.miuix.kmp.basic.Card
import top.yukonga.miuix.kmp.basic.HorizontalDivider
import top.yukonga.miuix.kmp.basic.Icon
import top.yukonga.miuix.kmp.basic.IconButton
import top.yukonga.miuix.kmp.basic.MiuixScrollBehavior
import top.yukonga.miuix.kmp.basic.NavigationBar
import top.yukonga.miuix.kmp.basic.NavigationBarItem
import top.yukonga.miuix.kmp.basic.Scaffold
import top.yukonga.miuix.kmp.basic.SmallTitle
import top.yukonga.miuix.kmp.basic.SmallTopAppBar
import top.yukonga.miuix.kmp.basic.SnackbarHost
import top.yukonga.miuix.kmp.basic.SnackbarHostState
import top.yukonga.miuix.kmp.basic.Switch
import top.yukonga.miuix.kmp.basic.TabRowWithContour
import top.yukonga.miuix.kmp.basic.Text
import top.yukonga.miuix.kmp.basic.TextButton
import top.yukonga.miuix.kmp.basic.TopAppBar
import top.yukonga.miuix.kmp.icon.MiuixIcons
import top.yukonga.miuix.kmp.icon.basic.ArrowRight
import top.yukonga.miuix.kmp.theme.ColorSchemeMode
import top.yukonga.miuix.kmp.theme.MiuixTheme
import top.yukonga.miuix.kmp.theme.ThemeController

data class KeepAliveUiState(
    val ignoringBatteryOptimizations: Boolean,
    val notificationPermissionGranted: Boolean,
    val wakeLockEnabled: Boolean,
    val autoStartOnBootEnabled: Boolean,
)

@Composable
fun ProxyApp(
    appName: String,
    keepAliveState: KeepAliveUiState,
    gameConfigState: GameClientConfigUiState,
    gameConfigUrl: String,
    gameConfigMessage: String?,
    onGameConfigMessageConsumed: () -> Unit,
    onGameConfigUrlChanged: (String) -> Unit,
    onWriteGameConfig: (String) -> Unit,
    onClearGameConfig: () -> Unit,
    onRequestShizukuOrSaf: () -> Unit,
    onToggleProxy: (Boolean) -> Unit,
    onCopyText: (label: String, text: String) -> Unit,
    onTestProxy: suspend () -> String,
    onRequestBatteryOptimization: () -> Unit,
    onRequestNotificationPermission: () -> Unit,
    onWakeLockChanged: (Boolean) -> Unit,
    onAutoStartBootChanged: (Boolean) -> Unit,
) {
    val themeController = remember { ThemeController(ColorSchemeMode.System) }

    MiuixTheme(controller = themeController) {
        val runtimeState by ProxyLogStore.state.collectAsState()
        val logs by ProxyLogStore.logs.collectAsState()
        var selectedTab by rememberSaveable { mutableIntStateOf(0) }
        var logFilterIndex by rememberSaveable { mutableIntStateOf(0) }
        var autoScrollLogs by rememberSaveable { mutableStateOf(true) }
        var isTesting by remember { mutableStateOf(false) }

        val snackbarHostState = remember { SnackbarHostState() }
        val coroutineScope = rememberCoroutineScope()
        val overviewScrollBehavior = MiuixScrollBehavior()

        val filteredLogs = remember(logs, logFilterIndex) {
            when (logFilterIndex) {
                1 -> logs.filter { it.method != null }
                2 -> logs.filter { it.level == LogLevel.ERROR || it.level == LogLevel.WARN }
                else -> logs
            }
        }

        val showToast: (String) -> Unit = { msg ->
            coroutineScope.launch {
                snackbarHostState.showSnackbar(msg)
            }
        }

        LaunchedEffect(gameConfigMessage) {
            if (!gameConfigMessage.isNullOrBlank()) {
                snackbarHostState.showSnackbar(gameConfigMessage)
                onGameConfigMessageConsumed()
            }
        }

        Scaffold(
            topBar = {
                if (selectedTab == 0) {
                    TopAppBar(
                        title = appName,
                        largeTitle = "本地反代",
                        subtitle = when (runtimeState.status) {
                            ProxyServiceStatus.RUNNING -> "运行中 · ${runtimeState.config.localPatternUrl}"
                            ProxyServiceStatus.STARTING -> "正在启动服务..."
                            ProxyServiceStatus.ERROR -> "启动异常"
                            ProxyServiceStatus.STOPPED -> "未运行 · 点击下方按钮启动"
                        },
                        scrollBehavior = overviewScrollBehavior,
                    )
                } else {
                    SmallTopAppBar(
                        title = "实时日志",
                        subtitle = "共 ${filteredLogs.size} 条",
                        actions = {
                            IconButton(
                                onClick = {
                                    if (filteredLogs.isEmpty()) {
                                        showToast("暂无可复制的日志")
                                    } else {
                                        val content = filteredLogs.joinToString("\n") { it.toPlainTextLine() }
                                        onCopyText("ProxyLogs", content)
                                        showToast("已复制 ${filteredLogs.size} 条日志")
                                    }
                                }
                            ) {
                                Icon(
                                    imageVector = AppIcons.Copy,
                                    contentDescription = "复制日志",
                                    tint = MiuixTheme.colorScheme.onSurface,
                                    modifier = Modifier.size(20.dp),
                                )
                            }
                            IconButton(
                                onClick = {
                                    ProxyLogStore.clearLogs()
                                    showToast("已清空日志")
                                }
                            ) {
                                Icon(
                                    imageVector = AppIcons.Trash,
                                    contentDescription = "清空日志",
                                    tint = MiuixTheme.colorScheme.onSurface,
                                    modifier = Modifier.size(20.dp),
                                )
                            }
                        },
                    )
                }
            },
            bottomBar = {
                NavigationBar {
                    NavigationBarItem(
                        selected = selectedTab == 0,
                        onClick = { selectedTab = 0 },
                        icon = AppIcons.Server,
                        label = "概览",
                    )
                    NavigationBarItem(
                        selected = selectedTab == 1,
                        onClick = { selectedTab = 1 },
                        icon = AppIcons.Terminal,
                        label = "日志 (${logs.size})",
                    )
                }
            },
            snackbarHost = {
                SnackbarHost(state = snackbarHostState)
            },
        ) { innerPadding ->
            if (selectedTab == 0) {
                OverviewTab(
                    contentPadding = innerPadding,
                    scrollBehaviorModifier = Modifier.nestedScroll(overviewScrollBehavior.nestedScrollConnection),
                    runtimeState = runtimeState,
                    recentLogs = logs.takeLast(5).reversed(),
                    keepAliveState = keepAliveState,
                    gameConfigState = gameConfigState,
                    gameConfigUrl = gameConfigUrl,
                    isTesting = isTesting,
                    onToggleProxy = onToggleProxy,
                    onCopyLocalUrl = {
                        onCopyText("LocalProxyUrl", runtimeState.config.localBaseUrl)
                        showToast("已复制 ${runtimeState.config.localBaseUrl}")
                    },
                    onGameConfigUrlChanged = onGameConfigUrlChanged,
                    onWriteGameConfig = { onWriteGameConfig(gameConfigUrl) },
                    onClearGameConfig = onClearGameConfig,
                    onRequestShizukuOrSaf = onRequestShizukuOrSaf,
                    onCopyGameConfigJson = {
                        val previewJson = runCatching {
                            GameClientConfigManager.buildConfigJson(null, gameConfigUrl)
                        }.getOrElse {
                            GameClientConfigManager.buildConfigJson(null, runtimeState.config.localBaseUrl)
                        }
                        onCopyText("ClientConfigJson", previewJson)
                        showToast("已复制 $previewJson")
                    },
                    onTestConnectivity = {
                        if (!isTesting) {
                            isTesting = true
                            coroutineScope.launch {
                                val result = onTestProxy()
                                isTesting = false
                                showToast(result)
                            }
                        }
                    },
                    onOpenAllLogs = { selectedTab = 1 },
                    onResetStats = {
                        ProxyLogStore.resetStats()
                        showToast("统计数据已重置")
                    },
                    onRequestBatteryOptimization = onRequestBatteryOptimization,
                    onRequestNotificationPermission = onRequestNotificationPermission,
                    onWakeLockChanged = onWakeLockChanged,
                    onAutoStartBootChanged = onAutoStartBootChanged,
                )
            } else {
                LogsTab(
                    contentPadding = innerPadding,
                    logs = filteredLogs,
                    filterIndex = logFilterIndex,
                    onFilterChanged = { logFilterIndex = it },
                    autoScroll = autoScrollLogs,
                    onAutoScrollChanged = { autoScrollLogs = it },
                )
            }
        }
    }
}

@Composable
private fun OverviewTab(
    contentPadding: PaddingValues,
    scrollBehaviorModifier: Modifier,
    runtimeState: ProxyRuntimeState,
    recentLogs: List<ProxyLogEntry>,
    keepAliveState: KeepAliveUiState,
    gameConfigState: GameClientConfigUiState,
    gameConfigUrl: String,
    isTesting: Boolean,
    onToggleProxy: (Boolean) -> Unit,
    onCopyLocalUrl: () -> Unit,
    onGameConfigUrlChanged: (String) -> Unit,
    onWriteGameConfig: () -> Unit,
    onClearGameConfig: () -> Unit,
    onRequestShizukuOrSaf: () -> Unit,
    onCopyGameConfigJson: () -> Unit,
    onTestConnectivity: () -> Unit,
    onOpenAllLogs: () -> Unit,
    onResetStats: () -> Unit,
    onRequestBatteryOptimization: () -> Unit,
    onRequestNotificationPermission: () -> Unit,
    onWakeLockChanged: (Boolean) -> Unit,
    onAutoStartBootChanged: (Boolean) -> Unit,
) {
    val isRunning = runtimeState.status == ProxyServiceStatus.RUNNING
    val isStarting = runtimeState.status == ProxyServiceStatus.STARTING
    var uptimeText by remember(runtimeState.startedAtMs) { mutableStateOf("") }

    LaunchedEffect(runtimeState.startedAtMs, runtimeState.status) {
        val startedAt = runtimeState.startedAtMs
        if (startedAt == null || runtimeState.status != ProxyServiceStatus.RUNNING) {
            uptimeText = ""
            return@LaunchedEffect
        }
        while (true) {
            uptimeText = formatDuration(System.currentTimeMillis() - startedAt)
            delay(1_000L)
        }
    }

    LazyColumn(
        modifier = Modifier
            .fillMaxSize()
            .then(scrollBehaviorModifier),
        contentPadding = PaddingValues(
            top = contentPadding.calculateTopPadding() + 8.dp,
            bottom = contentPadding.calculateBottomPadding() + 20.dp,
        ),
    ) {
        // 1. Proxy Status & Master Control Card
        item(key = "status_card") {
            Card(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(horizontal = 12.dp),
                insideMargin = PaddingValues(16.dp),
            ) {
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.SpaceBetween,
                ) {
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        val indicatorColor = when (runtimeState.status) {
                            ProxyServiceStatus.RUNNING -> Color(0xFF22C55E)
                            ProxyServiceStatus.STARTING -> Color(0xFFF59E0B)
                            ProxyServiceStatus.ERROR -> MiuixTheme.colorScheme.error
                            ProxyServiceStatus.STOPPED -> MiuixTheme.colorScheme.onSurfaceVariantSummary
                        }
                        Box(
                            modifier = Modifier
                                .size(10.dp)
                                .clip(CircleShape)
                                .background(indicatorColor)
                        )
                        Spacer(modifier = Modifier.width(10.dp))
                        Column {
                            Text(
                                text = when (runtimeState.status) {
                                    ProxyServiceStatus.RUNNING -> "反向代理运行中"
                                    ProxyServiceStatus.STARTING -> "正在启动反代..."
                                    ProxyServiceStatus.ERROR -> "反代启动失败"
                                    ProxyServiceStatus.STOPPED -> "反向代理已停止"
                                },
                                style = MiuixTheme.textStyles.headline1,
                                fontWeight = FontWeight.SemiBold,
                            )
                            if (uptimeText.isNotEmpty()) {
                                Text(
                                    text = "后台保活已运行 $uptimeText",
                                    style = MiuixTheme.textStyles.footnote1,
                                    color = MiuixTheme.colorScheme.onSurfaceVariantSummary,
                                )
                            } else if (!runtimeState.lastError.isNullOrBlank()) {
                                Text(
                                    text = runtimeState.lastError,
                                    style = MiuixTheme.textStyles.footnote1,
                                    color = MiuixTheme.colorScheme.error,
                                )
                            }
                        }
                    }

                    Switch(
                        checked = isRunning || isStarting,
                        onCheckedChange = { checked -> onToggleProxy(checked) },
                    )
                }

                Spacer(modifier = Modifier.height(14.dp))

                // Mapping Info Box
                Column(
                    modifier = Modifier
                        .fillMaxWidth()
                        .clip(RoundedCornerShape(12.dp))
                        .background(MiuixTheme.colorScheme.surfaceContainerHigh)
                        .padding(12.dp),
                    verticalArrangement = Arrangement.spacedBy(6.dp),
                ) {
                    EndpointRow(label = "本地监听", value = runtimeState.config.localPatternUrl)
                    EndpointRow(label = "上游目标", value = runtimeState.config.upstreamPatternUrl)
                }

                Spacer(modifier = Modifier.height(14.dp))

                // Primary Start/Stop Button
                TextButton(
                    text = when {
                        isRunning -> "停止反代服务"
                        isStarting -> "正在启动..."
                        else -> "启动反代服务"
                    },
                    onClick = { onToggleProxy(!isRunning) },
                    enabled = !isStarting,
                    modifier = Modifier.fillMaxWidth(),
                    colors = if (isRunning) {
                        ButtonDefaults.textButtonColors(
                            color = MiuixTheme.colorScheme.errorContainer,
                            textColor = MiuixTheme.colorScheme.error,
                        )
                    } else {
                        ButtonDefaults.textButtonColorsPrimary()
                    },
                )

                Spacer(modifier = Modifier.height(10.dp))

                // Secondary quick actions
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.spacedBy(10.dp),
                ) {
                    TextButton(
                        text = "复制地址",
                        onClick = onCopyLocalUrl,
                        modifier = Modifier.weight(1f),
                    )
                    TextButton(
                        text = if (isTesting) "测试中..." else "连通性测试",
                        onClick = onTestConnectivity,
                        enabled = isRunning && !isTesting,
                        modifier = Modifier.weight(1f),
                    )
                }
            }
        }

        // 1.5 Game client_config.ini Writer Card
        item(key = "game_config_title") {
            Spacer(modifier = Modifier.height(8.dp))
            SmallTitle(text = "游戏反代配置")
        }

        item(key = "game_config_card") {
            Card(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(horizontal = 12.dp),
                insideMargin = PaddingValues(16.dp),
            ) {
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.SpaceBetween,
                ) {
                    Column(modifier = Modifier.weight(1f)) {
                        Row(
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.spacedBy(8.dp),
                        ) {
                            Text(
                                text = GameClientConfigManager.CONFIG_FILE_NAME,
                                style = MiuixTheme.textStyles.headline2,
                                fontWeight = FontWeight.SemiBold,
                            )
                            val channelLabel = when {
                                gameConfigState.accessMethod == GameConfigAccessMethod.ROOT -> "Root"
                                gameConfigState.rootAvailable && gameConfigState.shizukuStatus != ShizukuStatus.AUTHORIZED -> "Root 优先"
                                else -> gameConfigState.shizukuStatus.label
                            }
                            val channelPositive = gameConfigState.accessMethod == GameConfigAccessMethod.ROOT ||
                                gameConfigState.shizukuStatus == ShizukuStatus.AUTHORIZED ||
                                gameConfigState.rootAvailable
                            StatusTag(
                                text = channelLabel,
                                positive = channelPositive,
                            )
                        }
                        Spacer(modifier = Modifier.height(4.dp))
                        Text(
                            text = gameConfigState.statusDetail,
                            style = MiuixTheme.textStyles.footnote1,
                            color = MiuixTheme.colorScheme.onSurfaceVariantSummary,
                        )
                    }
                    Spacer(modifier = Modifier.width(8.dp))
                    val isConfigured = !gameConfigState.configuredUrl.isNullOrBlank()
                    val statusLabel = when {
                        isConfigured -> "已写入"
                        gameConfigState.accessMethod == GameConfigAccessMethod.NONE -> "待授权"
                        else -> "未配置"
                    }
                    StatusTag(text = statusLabel, positive = isConfigured)
                }

                Spacer(modifier = Modifier.height(12.dp))

                Column(
                    modifier = Modifier
                        .fillMaxWidth()
                        .clip(RoundedCornerShape(12.dp))
                        .background(MiuixTheme.colorScheme.surfaceContainerHigh)
                        .padding(12.dp),
                    verticalArrangement = Arrangement.spacedBy(8.dp),
                ) {
                    Text(
                        text = GameClientConfigManager.DISPLAY_CONFIG_PATH,
                        style = MiuixTheme.textStyles.footnote2.copy(fontFamily = FontFamily.Monospace),
                        color = MiuixTheme.colorScheme.onSurfaceVariantSummary,
                    )
                    HorizontalDivider()
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        Text(
                            text = "URL",
                            style = MiuixTheme.textStyles.footnote1,
                            color = MiuixTheme.colorScheme.onSurfaceVariantSummary,
                            modifier = Modifier.width(40.dp),
                        )
                        BasicTextField(
                            value = gameConfigUrl,
                            onValueChange = onGameConfigUrlChanged,
                            singleLine = true,
                            textStyle = MiuixTheme.textStyles.footnote1.copy(
                                fontFamily = FontFamily.Monospace,
                                color = MiuixTheme.colorScheme.onSurface,
                            ),
                            cursorBrush = SolidColor(MiuixTheme.colorScheme.primary),
                            modifier = Modifier.weight(1f),
                        )
                    }
                    val previewJson = remember(gameConfigUrl, runtimeState.config.localBaseUrl) {
                        runCatching { GameClientConfigManager.buildConfigJson(null, gameConfigUrl) }
                            .getOrElse { """{"LocalResServerUrl":"${runtimeState.config.localBaseUrl}"}""" }
                    }
                    Text(
                        text = previewJson,
                        style = MiuixTheme.textStyles.footnote2.copy(fontFamily = FontFamily.Monospace),
                        color = MiuixTheme.colorScheme.onSurfaceVariantSummary,
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis,
                    )
                }

                Spacer(modifier = Modifier.height(12.dp))

                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.spacedBy(10.dp),
                ) {
                    TextButton(
                        text = "写入反代配置",
                        onClick = onWriteGameConfig,
                        modifier = Modifier.weight(1f),
                        colors = ButtonDefaults.textButtonColorsPrimary(),
                    )
                    TextButton(
                        text = "移除配置",
                        onClick = onClearGameConfig,
                        modifier = Modifier.weight(1f),
                    )
                }

                Spacer(modifier = Modifier.height(8.dp))

                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.spacedBy(10.dp),
                ) {
                    val authBtnText = when (gameConfigState.shizukuStatus) {
                        ShizukuStatus.AUTHORIZED -> "刷新配置状态"
                        else -> if (gameConfigState.hasSafPermission) "重新授权目录" else "授权游戏目录"
                    }
                    TextButton(
                        text = authBtnText,
                        onClick = onRequestShizukuOrSaf,
                        modifier = Modifier.weight(1f),
                    )
                    TextButton(
                        text = "复制 JSON",
                        onClick = onCopyGameConfigJson,
                        modifier = Modifier.weight(1f),
                    )
                }
            }
        }

        // 2. Traffic Stats
        item(key = "stats_title") {
            Spacer(modifier = Modifier.height(8.dp))
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(end = 16.dp),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.SpaceBetween,
            ) {
                SmallTitle(text = "运行统计")
                if (runtimeState.totalRequests > 0 || runtimeState.errorCount > 0) {
                    TextButton(
                        text = "重置",
                        onClick = onResetStats,
                        minHeight = 28.dp,
                        insideMargin = PaddingValues(horizontal = 10.dp, vertical = 4.dp),
                        textStyle = MiuixTheme.textStyles.footnote1,
                    )
                }
            }
        }

        item(key = "stats_card") {
            Card(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(horizontal = 12.dp),
                insideMargin = PaddingValues(vertical = 14.dp, horizontal = 8.dp),
            ) {
                Row(modifier = Modifier.fillMaxWidth()) {
                    StatCell(
                        label = "请求总数",
                        value = runtimeState.totalRequests.toString(),
                        modifier = Modifier.weight(1f),
                    )
                    StatCell(
                        label = "活跃连接",
                        value = runtimeState.activeConnections.toString(),
                        modifier = Modifier.weight(1f),
                    )
                    StatCell(
                        label = "错误数",
                        value = runtimeState.errorCount.toString(),
                        valueColor = if (runtimeState.errorCount > 0) {
                            MiuixTheme.colorScheme.error
                        } else {
                            MiuixTheme.colorScheme.onSurface
                        },
                        modifier = Modifier.weight(1f),
                    )
                    StatCell(
                        label = "传输流量",
                        value = formatByteCount(runtimeState.totalBytesTransferred),
                        modifier = Modifier.weight(1f),
                    )
                }
            }
        }

        // 3. Recent Logs Preview (visible immediately on main screen)
        item(key = "recent_logs_title") {
            Spacer(modifier = Modifier.height(8.dp))
            SmallTitle(text = "实时日志")
        }

        item(key = "recent_logs_card") {
            Card(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(horizontal = 12.dp),
            ) {
                if (recentLogs.isEmpty()) {
                    Box(
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(horizontal = 16.dp, vertical = 18.dp),
                    ) {
                        Text(
                            text = "暂无日志记录，启动反代后所有请求与状态日志将在此实时显示。",
                            style = MiuixTheme.textStyles.body2,
                            color = MiuixTheme.colorScheme.onSurfaceVariantSummary,
                        )
                    }
                } else {
                    Column(
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(horizontal = 12.dp, vertical = 10.dp),
                        verticalArrangement = Arrangement.spacedBy(8.dp),
                    ) {
                        recentLogs.forEachIndexed { idx, entry ->
                            LogEntryRow(entry = entry)
                            if (idx < recentLogs.lastIndex) {
                                HorizontalDivider()
                            }
                        }
                    }
                }
                HorizontalDivider()
                BasicComponent(
                    title = "查看完整实时日志",
                    summary = "支持筛选、自动滚动与一键复制",
                    onClick = onOpenAllLogs,
                    endActions = {
                        Icon(
                            imageVector = MiuixIcons.Basic.ArrowRight,
                            contentDescription = null,
                            tint = MiuixTheme.colorScheme.onSurfaceVariantActions,
                            modifier = Modifier.size(16.dp),
                        )
                    },
                )
            }
        }

        // 4. Keep-Alive Settings
        item(key = "keep_alive_title") {
            Spacer(modifier = Modifier.height(8.dp))
            SmallTitle(text = "后台保活配置")
        }

        item(key = "keep_alive_card") {
            Card(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(horizontal = 12.dp),
            ) {
                BasicComponent(
                    title = "忽略电池优化",
                    summary = if (keepAliveState.ignoringBatteryOptimizations) {
                        "已豁免，系统不会主动休眠后台进程"
                    } else {
                        "未豁免，建议开启以防切后台被系统回收"
                    },
                    onClick = onRequestBatteryOptimization,
                    endActions = {
                        StatusTag(
                            text = if (keepAliveState.ignoringBatteryOptimizations) "已开启" else "去设置",
                            positive = keepAliveState.ignoringBatteryOptimizations,
                        )
                        Spacer(modifier = Modifier.width(6.dp))
                        Icon(
                            imageVector = MiuixIcons.Basic.ArrowRight,
                            contentDescription = null,
                            tint = MiuixTheme.colorScheme.onSurfaceVariantActions,
                            modifier = Modifier.size(16.dp),
                        )
                    },
                )
                HorizontalDivider(modifier = Modifier.padding(horizontal = 16.dp))
                BasicComponent(
                    title = "前台常驻通知权限",
                    summary = if (keepAliveState.notificationPermissionGranted) {
                        "已授权，前台保活通知可正常显示"
                    } else {
                        "未授权，开启后可显著提升后台存活率"
                    },
                    onClick = onRequestNotificationPermission,
                    endActions = {
                        StatusTag(
                            text = if (keepAliveState.notificationPermissionGranted) "已授权" else "去授权",
                            positive = keepAliveState.notificationPermissionGranted,
                        )
                        Spacer(modifier = Modifier.width(6.dp))
                        Icon(
                            imageVector = MiuixIcons.Basic.ArrowRight,
                            contentDescription = null,
                            tint = MiuixTheme.colorScheme.onSurfaceVariantActions,
                            modifier = Modifier.size(16.dp),
                        )
                    },
                )
                HorizontalDivider(modifier = Modifier.padding(horizontal = 16.dp))
                BasicComponent(
                    title = "CPU 与 Wi-Fi 唤醒锁",
                    summary = "持有 WakeLock 防止息屏或切后台时断流",
                    onClick = { onWakeLockChanged(!keepAliveState.wakeLockEnabled) },
                    endActions = {
                        Switch(
                            checked = keepAliveState.wakeLockEnabled,
                            onCheckedChange = onWakeLockChanged,
                        )
                    },
                )
                HorizontalDivider(modifier = Modifier.padding(horizontal = 16.dp))
                BasicComponent(
                    title = "开机自动启动反代",
                    summary = "设备重启完成后自动拉起本地反代服务",
                    onClick = { onAutoStartBootChanged(!keepAliveState.autoStartOnBootEnabled) },
                    endActions = {
                        Switch(
                            checked = keepAliveState.autoStartOnBootEnabled,
                            onCheckedChange = onAutoStartBootChanged,
                        )
                    },
                )
            }
        }

        // 5. HyperOS / MIUI Keep-Alive Tips
        item(key = "tips_title") {
            Spacer(modifier = Modifier.height(8.dp))
            SmallTitle(text = "保活建议")
        }

        item(key = "tips_card") {
            Card(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(horizontal = 12.dp),
                insideMargin = PaddingValues(16.dp),
            ) {
                Text(
                    text = "1. 在系统「省电策略」中设为无限制（上方点击忽略电池优化）。\n" +
                        "2. 在多任务后台界面下拉锁定本应用，防止一键清理结束进程。\n" +
                        "3. 若使用小米 / HyperOS，可在应用信息中开启「自启动」。",
                    style = MiuixTheme.textStyles.body2,
                    color = MiuixTheme.colorScheme.onSurfaceVariantSummary,
                    lineHeight = 20.sp,
                )
            }
        }
    }
}

@Composable
private fun LogsTab(
    contentPadding: PaddingValues,
    logs: List<ProxyLogEntry>,
    filterIndex: Int,
    onFilterChanged: (Int) -> Unit,
    autoScroll: Boolean,
    onAutoScrollChanged: (Boolean) -> Unit,
) {
    val listState = rememberLazyListState()

    LaunchedEffect(logs.size, autoScroll) {
        if (autoScroll && logs.isNotEmpty()) {
            listState.animateScrollToItem(logs.lastIndex)
        }
    }

    Column(
        modifier = Modifier
            .fillMaxSize()
            .padding(
                top = contentPadding.calculateTopPadding(),
                bottom = contentPadding.calculateBottomPadding(),
            )
    ) {
        // Filter & Auto-scroll controls
        Column(
            modifier = Modifier
                .fillMaxWidth()
                .padding(horizontal = 12.dp, vertical = 8.dp),
            verticalArrangement = Arrangement.spacedBy(8.dp),
        ) {
            TabRowWithContour(
                tabs = listOf("全部", "仅请求", "警告与错误"),
                selectedTabIndex = filterIndex,
                onTabSelected = onFilterChanged,
                modifier = Modifier.fillMaxWidth(),
            )
            Card(
                modifier = Modifier.fillMaxWidth(),
            ) {
                BasicComponent(
                    title = "自动滚动到最新日志",
                    insideMargin = PaddingValues(horizontal = 16.dp, vertical = 10.dp),
                    onClick = { onAutoScrollChanged(!autoScroll) },
                    endActions = {
                        Switch(
                            checked = autoScroll,
                            onCheckedChange = onAutoScrollChanged,
                        )
                    },
                )
            }
        }

        // Log stream container
        Card(
            modifier = Modifier
                .fillMaxWidth()
                .weight(1f)
                .padding(start = 12.dp, end = 12.dp, bottom = 12.dp),
        ) {
            if (logs.isEmpty()) {
                Box(
                    modifier = Modifier.fillMaxSize(),
                    contentAlignment = Alignment.Center,
                ) {
                    Text(
                        text = "暂无符合条件的日志",
                        style = MiuixTheme.textStyles.body2,
                        color = MiuixTheme.colorScheme.onSurfaceVariantSummary,
                    )
                }
            } else {
                LazyColumn(
                    state = listState,
                    modifier = Modifier.fillMaxSize(),
                    contentPadding = PaddingValues(horizontal = 12.dp, vertical = 10.dp),
                    verticalArrangement = Arrangement.spacedBy(8.dp),
                ) {
                    items(items = logs, key = { it.id }) { entry ->
                        LogEntryRow(entry = entry)
                        Spacer(modifier = Modifier.height(6.dp))
                        HorizontalDivider()
                    }
                }
            }
        }
    }
}

@Composable
private fun EndpointRow(label: String, value: String) {
    Row(
        modifier = Modifier.fillMaxWidth(),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Text(
            text = label,
            style = MiuixTheme.textStyles.footnote1,
            color = MiuixTheme.colorScheme.onSurfaceVariantSummary,
            modifier = Modifier.width(64.dp),
        )
        Text(
            text = value,
            style = MiuixTheme.textStyles.footnote1.copy(fontFamily = FontFamily.Monospace),
            color = MiuixTheme.colorScheme.onSurface,
            maxLines = 1,
            overflow = TextOverflow.Ellipsis,
        )
    }
}

@Composable
private fun StatCell(
    label: String,
    value: String,
    modifier: Modifier = Modifier,
    valueColor: Color = MiuixTheme.colorScheme.onSurface,
) {
    Column(
        modifier = modifier,
        horizontalAlignment = Alignment.CenterHorizontally,
    ) {
        Text(
            text = value,
            style = MiuixTheme.textStyles.headline2,
            fontWeight = FontWeight.SemiBold,
            color = valueColor,
            maxLines = 1,
            overflow = TextOverflow.Ellipsis,
        )
        Spacer(modifier = Modifier.height(4.dp))
        Text(
            text = label,
            style = MiuixTheme.textStyles.footnote2,
            color = MiuixTheme.colorScheme.onSurfaceVariantSummary,
        )
    }
}

@Composable
private fun StatusTag(text: String, positive: Boolean) {
    val bgColor = if (positive) {
        Color(0xFF22C55E).copy(alpha = 0.14f)
    } else {
        Color(0xFFF59E0B).copy(alpha = 0.16f)
    }
    val fgColor = if (positive) Color(0xFF16A34A) else Color(0xFFD97706)
    Box(
        modifier = Modifier
            .clip(RoundedCornerShape(6.dp))
            .background(bgColor)
            .padding(horizontal = 8.dp, vertical = 3.dp),
    ) {
        Text(
            text = text,
            fontSize = 11.sp,
            fontWeight = FontWeight.Medium,
            color = fgColor,
        )
    }
}

@Composable
private fun LogEntryRow(entry: ProxyLogEntry) {
    val badgeText = entry.statusCode?.toString() ?: when (entry.level) {
        LogLevel.INFO -> "INFO"
        LogLevel.REQUEST -> "REQ"
        LogLevel.WARN -> "WARN"
        LogLevel.ERROR -> "ERR"
    }
    val badgeColor = when {
        entry.statusCode != null -> when (entry.statusCode) {
            in 200..299 -> Color(0xFF16A34A)
            in 300..399 -> Color(0xFF2563EB)
            in 400..499 -> Color(0xFFD97706)
            else -> MiuixTheme.colorScheme.error
        }

        entry.level == LogLevel.ERROR -> MiuixTheme.colorScheme.error
        entry.level == LogLevel.WARN -> Color(0xFFD97706)
        else -> MiuixTheme.colorScheme.primary
    }

    Column(
        modifier = Modifier.fillMaxWidth(),
        verticalArrangement = Arrangement.spacedBy(3.dp),
    ) {
        Row(
            modifier = Modifier.fillMaxWidth(),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.spacedBy(6.dp),
        ) {
            Text(
                text = entry.formatTimestamp(),
                fontSize = 11.sp,
                fontFamily = FontFamily.Monospace,
                color = MiuixTheme.colorScheme.onSurfaceVariantSummary,
            )
            Box(
                modifier = Modifier
                    .clip(RoundedCornerShape(4.dp))
                    .background(badgeColor.copy(alpha = 0.14f))
                    .padding(horizontal = 5.dp, vertical = 1.dp),
            ) {
                Text(
                    text = badgeText,
                    fontSize = 10.sp,
                    fontWeight = FontWeight.SemiBold,
                    fontFamily = FontFamily.Monospace,
                    color = badgeColor,
                )
            }
            if (entry.method != null) {
                Text(
                    text = entry.method,
                    fontSize = 11.sp,
                    fontWeight = FontWeight.SemiBold,
                    fontFamily = FontFamily.Monospace,
                    color = MiuixTheme.colorScheme.onSurface,
                )
            }
            Spacer(modifier = Modifier.weight(1f))
            if (entry.durationMs != null) {
                val meta = buildString {
                    append(entry.durationMs)
                    append("ms")
                    if (entry.bytesTransferred != null && entry.bytesTransferred > 0) {
                        append(" · ")
                        append(formatByteCount(entry.bytesTransferred))
                    }
                }
                Text(
                    text = meta,
                    fontSize = 10.sp,
                    fontFamily = FontFamily.Monospace,
                    color = MiuixTheme.colorScheme.onSurfaceVariantSummary,
                )
            }
        }

        if (entry.path != null) {
            Text(
                text = entry.path,
                fontSize = 12.sp,
                fontFamily = FontFamily.Monospace,
                color = MiuixTheme.colorScheme.onSurface,
                maxLines = 2,
                overflow = TextOverflow.Ellipsis,
            )
        }
        if (entry.message.isNotBlank()) {
            Text(
                text = entry.message,
                fontSize = 12.sp,
                fontFamily = FontFamily.Monospace,
                color = if (entry.level == LogLevel.ERROR) {
                    MiuixTheme.colorScheme.error
                } else {
                    MiuixTheme.colorScheme.onSurfaceVariantSummary
                },
            )
        }
    }
}

private fun formatDuration(millis: Long): String {
    val totalSeconds = (millis / 1000L).coerceAtLeast(0L)
    val hours = totalSeconds / 3600L
    val minutes = (totalSeconds % 3600L) / 60L
    val seconds = totalSeconds % 60L
    return if (hours > 0) {
        String.format(java.util.Locale.US, "%02d:%02d:%02d", hours, minutes, seconds)
    } else {
        String.format(java.util.Locale.US, "%02d:%02d", minutes, seconds)
    }
}
