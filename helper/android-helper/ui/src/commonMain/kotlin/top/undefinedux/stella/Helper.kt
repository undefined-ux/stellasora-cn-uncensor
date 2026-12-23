package top.undefinedux.stella

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.runtime.*
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.foundation.shape.CircleShape
import top.yukonga.miuix.kmp.basic.*
import top.yukonga.miuix.kmp.theme.ColorSchemeMode
import top.yukonga.miuix.kmp.theme.MiuixTheme
import top.yukonga.miuix.kmp.theme.ThemeController

enum class Action { Check, Download, Cancel, Install, Remove, Recover, Authorize, Shizuku, Root }

data class Status(
    val root: Boolean = false,
    val access: String = "等待连接",
    val message: String = "先从 CNB 检查 Android 补丁版本",
    val error: Boolean = false,
    val busy: Boolean = false,
    val downloading: Boolean = false,
    val release: String = "",
    val info: String = "",
    val count: Int = 0,
    val ready: Int = 0,
    val installed: String = "",
    val recovery: Boolean = false,
)

@Composable
fun Helper(state: Status, act: (Action) -> Unit) {
    MiuixTheme(controller = remember { ThemeController(ColorSchemeMode.System) }) {
        val colors = MiuixTheme.colorScheme
        var confirm by remember { mutableStateOf(false) }
        val idle = !state.busy
        val ready = state.count > 0 && state.count == state.ready
        Column(
            Modifier.fillMaxSize().background(colors.surface).safeDrawingPadding()
                .verticalScroll(rememberScrollState()).padding(18.dp),
            verticalArrangement = Arrangement.spacedBy(14.dp),
        ) {
            Spacer(Modifier.height(12.dp))
            Text("星塔补丁助手", fontSize = 30.sp, fontWeight = FontWeight.Bold)
            Card(Modifier.fillMaxWidth(), insideMargin = PaddingValues(20.dp)) {
                Column(verticalArrangement = Arrangement.spacedBy(12.dp)) {
                    Text("国服 Android  ·  CNB / patch", color = colors.primary, fontWeight = FontWeight.Medium)
                    Text(state.release.ifEmpty { "尚未检查版本" }, fontSize = 26.sp, fontWeight = FontWeight.Bold)
                    if (state.info.isNotEmpty()) {
                        Text(state.info, color = colors.onSurfaceVariantSummary, fontSize = 14.sp)
                        Box(Modifier.fillMaxWidth().height(7.dp).clip(CircleShape).background(colors.surfaceContainerHigh)) {
                            Box(Modifier.fillMaxHeight().fillMaxWidth(state.ready.toFloat() / state.count)
                                .clip(CircleShape).background(colors.primary))
                        }
                        Text("本地资源  ${state.ready} / ${state.count}", fontSize = 14.sp)
                    }
                    Text(state.message, color = if (state.error) colors.error else colors.onSurface)
                    Row(horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                        TextButton(text = "检查更新", modifier = Modifier.weight(1f),
                            enabled = idle, onClick = { act(Action.Check) })
                        TextButton(text = when {
                            state.downloading -> "暂停下载"
                            ready -> "校验缓存"
                            state.ready > 0 -> "继续下载"
                            else -> "下载补丁"
                        }, modifier = Modifier.weight(1f), colors = ButtonDefaults.textButtonColorsPrimary(),
                            enabled = idle || state.downloading,
                            onClick = { act(if (state.downloading) Action.Cancel else Action.Download) })
                    }
                }
            }
            Text("写入游戏", fontWeight = FontWeight.SemiBold, fontSize = 18.sp)
            Card(Modifier.fillMaxWidth(), insideMargin = PaddingValues(18.dp)) {
                Column(verticalArrangement = Arrangement.spacedBy(12.dp)) {
                    TabRowWithContour(tabs = listOf("Shizuku", "Root"),
                        selectedTabIndex = if (state.root) 1 else 0,
                        onTabSelected = { if (idle) act(if (it == 1) Action.Root else Action.Shizuku) },
                        modifier = Modifier.fillMaxWidth())
                    Text(if (state.root) "写入时会请求超级用户权限" else state.access,
                        color = colors.onSurfaceVariantSummary)
                    if (!state.root && state.access != "Shizuku 已授权") {
                        TextButton(text = "连接并授权", enabled = idle, modifier = Modifier.fillMaxWidth(),
                            onClick = { act(Action.Authorize) })
                    }
                    Text(if (state.installed.isEmpty()) "暂无安装记录" else "上次安装  ${state.installed}")
                    Text("请完全退出游戏。安装会更新资源和版本记录，并合并 client_config.ini。",
                        fontSize = 14.sp, color = colors.onSurfaceVariantSummary)
                    TextButton(text = if (state.recovery) "恢复上次未完成的写入" else "安装补丁",
                        modifier = Modifier.fillMaxWidth(), colors = ButtonDefaults.textButtonColorsPrimary(),
                        enabled = idle && (state.recovery || ready),
                        onClick = { confirm = false; act(if (state.recovery) Action.Recover else Action.Install) })
                    if (state.installed.isNotEmpty() && !state.recovery) {
                        if (confirm) Text("将移除上次安装且内容未变的资源和对应记录，保留下载缓存。")
                        Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                            if (confirm) TextButton(text = "取消", onClick = { confirm = false })
                            TextButton(text = if (confirm) "确认移除" else "移除补丁",
                                modifier = Modifier.weight(1f), enabled = idle, onClick = {
                                    if (confirm) act(Action.Remove)
                                    confirm = !confirm
                                })
                        }
                    }
                }
            }
        }
    }
}
