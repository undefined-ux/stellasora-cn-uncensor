package io.github.undefinedux.stellasoracncensorremover.proxy

/**
 * Pure-Kotlin lossless JSON object helper for Stella Sora's `client_config.ini`.
 *
 * Preserves all existing keys and arbitrary JSON value types (strings, numbers, booleans,
 * nulls, arrays, nested objects) when merging or removing `"LocalResServerUrl"`.
 */
object GameClientConfigJson {
    const val CONFIG_FILE_NAME = "client_config.ini"
    const val LOCAL_RES_SERVER_URL_KEY = "LocalResServerUrl"

    fun normalizeServerUrl(rawUrl: String): String {
        val trimmed = rawUrl.trim().trimEnd('/')
        require(trimmed.isNotEmpty()) { "反代地址不能为空" }
        val withScheme = if (
            trimmed.startsWith("http://", ignoreCase = true) ||
            trimmed.startsWith("https://", ignoreCase = true)
        ) {
            trimmed
        } else {
            "http://$trimmed"
        }
        require(!withScheme.any { it.isWhitespace() || it == '"' || it == '\\' }) {
            "反代地址包含非法字符"
        }
        return withScheme
    }

    fun buildConfigJson(existingContent: String?, serverUrl: String): String {
        val normalized = normalizeServerUrl(serverUrl)
        val entries = parseJsonObjectRawValues(existingContent)
        entries[LOCAL_RES_SERVER_URL_KEY] = "\"${escapeJson(normalized)}\""
        return formatJsonObjectRawValues(entries)
    }

    fun removeLocalResServerUrl(existingContent: String?): String? {
        val entries = parseJsonObjectRawValues(existingContent)
        entries.remove(LOCAL_RES_SERVER_URL_KEY)
        return if (entries.isEmpty()) null else formatJsonObjectRawValues(entries)
    }

    fun extractLocalResServerUrl(content: String?): String? {
        if (content.isNullOrBlank()) return null
        val raw = parseJsonObjectRawValues(content)[LOCAL_RES_SERVER_URL_KEY] ?: return null
        return unquoteJsonString(raw)
    }

    fun parseJsonObjectRawValues(text: String?): LinkedHashMap<String, String> {
        val result = linkedMapOf<String, String>()
        if (text.isNullOrBlank()) return result
        val trimmed = text.trim()
        if (!trimmed.startsWith('{') || !trimmed.endsWith('}')) return result

        var i = 1
        val n = trimmed.length - 1
        fun skipWs() {
            while (i < n && trimmed[i].isWhitespace()) i++
        }
        fun readQuotedRaw(): String? {
            skipWs()
            if (i >= n || trimmed[i] != '"') return null
            val start = i
            i++
            while (i < n) {
                val c = trimmed[i++]
                if (c == '\\' && i < n) {
                    i++
                } else if (c == '"') {
                    return trimmed.substring(start, i)
                }
            }
            return null
        }
        fun readValueRaw(): String? {
            skipWs()
            if (i >= n) return null
            return when (val c = trimmed[i]) {
                '"' -> readQuotedRaw()
                '{', '[' -> {
                    val open = c
                    val close = if (c == '{') '}' else ']'
                    val start = i
                    var depth = 0
                    var inStr = false
                    var escaped = false
                    while (i < n) {
                        val ch = trimmed[i++]
                        if (inStr) {
                            if (escaped) escaped = false
                            else if (ch == '\\') escaped = true
                            else if (ch == '"') inStr = false
                        } else {
                            when (ch) {
                                '"' -> inStr = true
                                open -> depth++
                                close -> {
                                    depth--
                                    if (depth == 0) return trimmed.substring(start, i)
                                }
                            }
                        }
                    }
                    null
                }
                else -> {
                    val start = i
                    while (i < n && trimmed[i] != ',' && !trimmed[i].isWhitespace()) i++
                    trimmed.substring(start, i).takeIf { it.isNotEmpty() }
                }
            }
        }

        while (i < n) {
            skipWs()
            if (i < n && trimmed[i] == ',') {
                i++
                continue
            }
            val keyRaw = readQuotedRaw() ?: break
            val key = unquoteJsonString(keyRaw) ?: break
            skipWs()
            if (i >= n || trimmed[i] != ':') break
            i++
            val valRaw = readValueRaw() ?: break
            result[key] = valRaw
        }
        return result
    }

    private fun unquoteJsonString(raw: String): String? {
        val trimmed = raw.trim()
        if (trimmed.length < 2 || !trimmed.startsWith('"') || !trimmed.endsWith('"')) return null
        val sb = StringBuilder()
        var i = 1
        val end = trimmed.length - 1
        while (i < end) {
            val c = trimmed[i++]
            if (c == '\\' && i < end) {
                when (val esc = trimmed[i++]) {
                    '"', '\\', '/' -> sb.append(esc)
                    'n' -> sb.append('\n')
                    'r' -> sb.append('\r')
                    't' -> sb.append('\t')
                    'b' -> sb.append('\b')
                    'f' -> sb.append('\u000C')
                    'u' -> {
                        if (i + 4 <= end) {
                            val code = trimmed.substring(i, i + 4).toIntOrNull(16)
                            if (code != null) {
                                sb.append(code.toChar())
                                i += 4
                            }
                        }
                    }
                    else -> sb.append(esc)
                }
            } else {
                sb.append(c)
            }
        }
        return sb.toString()
    }

    private fun formatJsonObjectRawValues(entries: Map<String, String>): String {
        val body = entries.entries.joinToString(",") { (k, rawVal) ->
            "\"${escapeJson(k)}\":$rawVal"
        }
        return "{$body}"
    }

    private fun escapeJson(s: String): String = buildString(s.length) {
        for (c in s) {
            when (c) {
                '\\' -> append("\\\\")
                '"' -> append("\\\"")
                '\n' -> append("\\n")
                '\r' -> append("\\r")
                '\t' -> append("\\t")
                else -> append(c)
            }
        }
    }
}
