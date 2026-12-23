package top.undefinedux.stella

import android.app.Application
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.viewModels
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.lifecycle.AndroidViewModel
import androidx.core.content.edit
import androidx.lifecycle.viewModelScope
import kotlinx.coroutines.*
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import org.json.JSONObject
import rikka.shizuku.Shizuku
import java.io.File

class MainActivity : ComponentActivity() {
    private val model by viewModels<HelperModel>()
    private val permission = Shizuku.OnRequestPermissionResultListener { _, _ -> model.refreshAccess() }
    private val connected = Shizuku.OnBinderReceivedListener { model.refreshAccess() }
    private val died = Shizuku.OnBinderDeadListener { model.refreshAccess() }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()
        Shizuku.addRequestPermissionResultListener(permission)
        Shizuku.addBinderReceivedListenerSticky(connected)
        Shizuku.addBinderDeadListener(died)
        setContent {
            val status by model.state.collectAsState()
            Helper(status, model::act)
        }
    }

    override fun onResume() {
        super.onResume()
        model.refreshAccess()
    }

    override fun onDestroy() {
        Shizuku.removeRequestPermissionResultListener(permission)
        Shizuku.removeBinderReceivedListener(connected)
        Shizuku.removeBinderDeadListener(died)
        super.onDestroy()
    }
}

class HelperModel(private val app: Application) : AndroidViewModel(app) {
    private companion object {
        // A recreated activity must wait for any ongoing publication to finish.
        val operations = Mutex()
    }
    private val dir = app.filesDir
    private val prefs = app.getSharedPreferences("settings", 0)
    val state = MutableStateFlow(Status(root = prefs.getBoolean("root", false)))
    private var patch: Patch? = null
    private var job: Job? = null
    private val cnb = Cnb(report = ::report)

    init {
        start {
            val cached = File(dir, "manifest.json")
            if (cached.exists()) {
                val json = JSONObject(cached.readText())
                patch = Patch.parse(json.getString("versions"), json.getString("mani"))
                report("已读取上次清单，可检查更新或继续下载")
            }
        }
    }

    fun refreshAccess() {
        val access = runCatching {
            when {
                !Shizuku.pingBinder() -> "请启动 Shizuku"
                authorized() -> "Shizuku 已授权"
                else -> "Shizuku 待授权"
            }
        }.getOrDefault("请启动 Shizuku")
        state.update { it.copy(access = access) }
    }

    private fun report(message: String) = state.update { it.copy(message = message) }

    private fun refreshFiles() {
        val p = patch
        val installed = runCatching { JSONObject(File(dir, "installed.json").readText()).optString("release") }
            .getOrDefault("")
        val cached = p?.files?.count { it.cached(dir).length() == it.bytes } ?: 0
        state.update {
            it.copy(
                installed = installed, recovery = File(dir, "pending.json").exists(),
                release = p?.release.orEmpty(), count = p?.files?.size ?: 0, ready = cached,
                info = if (p == null) "" else "国服 ${p.cn}  ·  v${p.client}  ·  ${p.bytes / 1048576} MiB",
            )
        }
    }

    @OptIn(DelicateCoroutinesApi::class)
    private fun start(download: Boolean = false, work: suspend () -> Unit) {
        if (state.value.busy) return
        state.update { it.copy(busy = true, downloading = download, error = false) }
        job = viewModelScope.launch(Dispatchers.IO, start = CoroutineStart.ATOMIC) {
            try {
                operations.withLock { work() }
            } catch (_: CancellationException) {
                report("已暂停，已完成的文件会保留")
            } catch (e: Exception) {
                state.update { it.copy(error = true, message = e.message ?: "操作失败，请重试") }
            } finally {
                refreshFiles()
                state.update { it.copy(busy = false, downloading = false) }
            }
        }
    }

    fun act(action: Action) {
        if (action == Action.Cancel && state.value.downloading) {
            job?.cancel()
            return
        }
        if (state.value.busy) return
        when (action) {
            Action.Check -> start {
                report("正在获取 CNB 清单…")
                patch = cnb.latest(dir)
                report("已获取最新清单")
            }
            Action.Download -> start(true) {
                report("正在检查补丁…")
                val p = patch ?: cnb.latest(dir).also { patch = it }
                refreshFiles()
                state.update { it.copy(ready = 0) }
                cnb.downloadAll(dir, p.files, p.release) { completed ->
                    state.update { it.copy(ready = it.ready + completed) }
                }
                val hashes = p.files.map { it.md5 }.toSet()
                dir.listFiles()?.filter { it.name.matches(Regex("[0-9a-f]{32}")) && it.name !in hashes }
                    ?.forEach { it.delete() }
                report("全部文件已校验，可以离线安装")
            }
            Action.Authorize -> runCatching {
                check(Shizuku.pingBinder() && !Shizuku.isPreV11()) { "请启动 Shizuku 11 或更高版本" }
                if (!authorized()) Shizuku.requestPermission(11)
            }.onFailure { report(it.message ?: "授权失败") }.let { refreshAccess() }
            Action.Root, Action.Shizuku -> {
                val root = action == Action.Root
                prefs.edit { putBoolean("root", root) }
                state.update { it.copy(root = root) }
                refreshAccess()
            }
            Action.Install, Action.Remove, Action.Recover -> start {
                report("正在连接游戏目录…")
                withAccess(app, state.value.root) { access ->
                    val installer = Installer(dir, access, ::report)
                    when (action) {
                        Action.Install -> {
                            installer.apply(checkNotNull(patch))
                            app.cacheDir?.listFiles()?.forEach { it.deleteRecursively() }
                        }
                        Action.Remove -> installer.apply(null)
                        else -> installer.recover()
                    }
                }
                report(when (action) {
                    Action.Install -> "已安装并复核，已清理应用缓存，可以启动游戏"
                    Action.Remove -> "已移除补丁"
                    else -> "已恢复写入前的文件"
                })
            }
            Action.Cancel -> Unit
        }
    }
}
