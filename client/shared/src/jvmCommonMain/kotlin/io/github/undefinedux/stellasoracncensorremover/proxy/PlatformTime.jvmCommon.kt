package io.github.undefinedux.stellasoracncensorremover.proxy

import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.concurrent.atomic.AtomicLong

private val logIdGenerator = AtomicLong(1L)

actual fun currentTimeMillis(): Long = System.currentTimeMillis()

actual fun formatLogTimestamp(timestampMs: Long): String {
    val formatter = SimpleDateFormat("HH:mm:ss.SSS", Locale.US)
    return formatter.format(Date(timestampMs))
}

actual fun nextLogId(): Long = logIdGenerator.getAndIncrement()
