package io.github.undefinedux.stellasoracncensorremover.proxy

import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlin.math.roundToLong

expect fun currentTimeMillis(): Long

expect fun formatLogTimestamp(timestampMs: Long): String

expect fun nextLogId(): Long

enum class ProxyServiceStatus {
    STOPPED,
    STARTING,
    RUNNING,
    ERROR,
}

enum class LogLevel {
    INFO,
    REQUEST,
    WARN,
    ERROR,
}

data class ProxyLogEntry(
    val id: Long,
    val timestampMs: Long,
    val level: LogLevel,
    val message: String,
    val method: String? = null,
    val path: String? = null,
    val statusCode: Int? = null,
    val durationMs: Long? = null,
    val bytesTransferred: Long? = null,
) {
    fun formatTimestamp(): String = formatLogTimestamp(timestampMs)

    fun toPlainTextLine(): String = buildString {
        append('[')
        append(formatTimestamp())
        append("] ")
        if (method != null && path != null) {
            append(method)
            append(' ')
            append(path)
            if (statusCode != null) {
                append(" -> ")
                append(statusCode)
            }
            if (durationMs != null) {
                append(" (")
                append(durationMs)
                append("ms")
                if (bytesTransferred != null) {
                    append(", ")
                    append(formatByteCount(bytesTransferred))
                }
                append(')')
            }
            if (message.isNotBlank()) {
                append(" | ")
                append(message)
            }
        } else {
            append('[')
            append(level.name)
            append("] ")
            append(message)
        }
    }
}

data class ProxyRuntimeState(
    val status: ProxyServiceStatus = ProxyServiceStatus.STOPPED,
    val config: ProxyConfig = ProxyConfig(),
    val startedAtMs: Long? = null,
    val lastError: String? = null,
    val totalRequests: Long = 0,
    val activeConnections: Int = 0,
    val errorCount: Long = 0,
    val totalBytesTransferred: Long = 0,
)

object ProxyLogStore {
    private const val MAX_LOG_ENTRIES = 800

    private val _state = MutableStateFlow(ProxyRuntimeState())
    val state: StateFlow<ProxyRuntimeState> = _state.asStateFlow()

    private val _logs = MutableStateFlow<List<ProxyLogEntry>>(emptyList())
    val logs: StateFlow<List<ProxyLogEntry>> = _logs.asStateFlow()

    fun setStatus(
        status: ProxyServiceStatus,
        config: ProxyConfig = _state.value.config,
        error: String? = null,
    ) {
        _state.update { current ->
            current.copy(
                status = status,
                config = config,
                startedAtMs = when (status) {
                    ProxyServiceStatus.RUNNING -> current.startedAtMs ?: currentTimeMillis()
                    ProxyServiceStatus.STOPPED, ProxyServiceStatus.ERROR -> null
                    ProxyServiceStatus.STARTING -> null
                },
                lastError = error,
                activeConnections = if (status == ProxyServiceStatus.STOPPED) 0 else current.activeConnections,
            )
        }
    }

    fun onConnectionOpened() {
        _state.update { it.copy(activeConnections = it.activeConnections + 1) }
    }

    fun onConnectionClosed() {
        _state.update { it.copy(activeConnections = (it.activeConnections - 1).coerceAtLeast(0)) }
    }

    fun recordRequestCompleted(bytesTransferred: Long, isError: Boolean) {
        _state.update { current ->
            current.copy(
                totalRequests = current.totalRequests + 1,
                errorCount = current.errorCount + if (isError) 1 else 0,
                totalBytesTransferred = current.totalBytesTransferred + bytesTransferred.coerceAtLeast(0L),
            )
        }
    }

    fun logInfo(message: String) {
        append(
            ProxyLogEntry(
                id = nextLogId(),
                timestampMs = currentTimeMillis(),
                level = LogLevel.INFO,
                message = message,
            )
        )
    }

    fun logWarn(message: String) {
        append(
            ProxyLogEntry(
                id = nextLogId(),
                timestampMs = currentTimeMillis(),
                level = LogLevel.WARN,
                message = message,
            )
        )
    }

    fun logError(message: String, method: String? = null, path: String? = null, durationMs: Long? = null) {
        append(
            ProxyLogEntry(
                id = nextLogId(),
                timestampMs = currentTimeMillis(),
                level = LogLevel.ERROR,
                message = message,
                method = method,
                path = path,
                durationMs = durationMs,
            )
        )
    }

    fun logRequest(
        method: String,
        path: String,
        statusCode: Int,
        durationMs: Long,
        bytesTransferred: Long,
        message: String = "",
    ) {
        val level = when {
            statusCode >= 500 -> LogLevel.ERROR
            statusCode >= 400 -> LogLevel.WARN
            else -> LogLevel.REQUEST
        }
        append(
            ProxyLogEntry(
                id = nextLogId(),
                timestampMs = currentTimeMillis(),
                level = level,
                message = message,
                method = method,
                path = path,
                statusCode = statusCode,
                durationMs = durationMs,
                bytesTransferred = bytesTransferred,
            )
        )
    }

    fun clearLogs() {
        _logs.value = emptyList()
    }

    fun resetStats() {
        _state.update { current ->
            current.copy(
                totalRequests = 0,
                errorCount = 0,
                totalBytesTransferred = 0,
            )
        }
    }

    private fun append(entry: ProxyLogEntry) {
        _logs.update { existing ->
            if (existing.size >= MAX_LOG_ENTRIES) {
                existing.drop(existing.size - MAX_LOG_ENTRIES + 1) + entry
            } else {
                existing + entry
            }
        }
    }
}

fun formatByteCount(bytes: Long): String {
    if (bytes < 1024L) return "$bytes B"
    val kb = bytes / 1024.0
    if (kb < 1024.0) return "${formatDecimal(kb, 1)} KB"
    val mb = kb / 1024.0
    if (mb < 1024.0) return "${formatDecimal(mb, 2)} MB"
    val gb = mb / 1024.0
    return "${formatDecimal(gb, 2)} GB"
}

fun formatDuration(millis: Long): String {
    val totalSeconds = (millis / 1000L).coerceAtLeast(0L)
    val hours = totalSeconds / 3600L
    val minutes = (totalSeconds % 3600L) / 60L
    val seconds = totalSeconds % 60L
    val mm = minutes.toString().padStart(2, '0')
    val ss = seconds.toString().padStart(2, '0')
    return if (hours > 0L) {
        "${hours.toString().padStart(2, '0')}:$mm:$ss"
    } else {
        "$mm:$ss"
    }
}

private fun formatDecimal(value: Double, decimals: Int): String {
    val factor = when (decimals) {
        1 -> 10L
        2 -> 100L
        else -> 1L
    }
    val scaled = (value * factor).roundToLong()
    val whole = scaled / factor
    val frac = (scaled % factor).toString().padStart(decimals, '0')
    return "$whole.$frac"
}
