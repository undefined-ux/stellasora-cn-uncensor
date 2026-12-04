package io.github.undefinedux.stellasoracncensorremover.proxy

enum class RouteAction {
    ALIAS,
    LOCAL,
    DELTA,
}

data class BaseChainStep(
    val op: String,
    val region: String,
    val file: String,
    val url: String,
    val md5: String,
    val targetMd5: String,
)

data class ProxyRouteEntry(
    val filename: String,
    val action: RouteAction,
    val strategy: String,
    val layer: String,
    val requestPath: String,
    val cnRequestPath: String,
    val proxyTarget: String,
    val officialMd5: String,
    val officialSize: Long,
    val officialCrc: String,
    val targetMd5: String,
    val targetSha256: String,
    val targetSize: Long,
    val targetCrc: String,
    val baseChain: List<BaseChainStep> = emptyList(),
)

/**
 * Pure-Kotlin lightweight parser for the `baseChain` array stored in `routes.recipe_json`,
 * avoiding platform JSON dependencies across Android and Desktop JVM.
 */
fun parseBaseChainFromRecipeJson(recipeJson: String): List<BaseChainStep> {
    val keyIdx = recipeJson.indexOf("\"baseChain\"")
    if (keyIdx < 0) return emptyList()
    val arrStart = recipeJson.indexOf('[', keyIdx)
    if (arrStart < 0) return emptyList()
    val arrEnd = findMatchingBracket(recipeJson, arrStart, '[', ']')
    if (arrEnd <= arrStart) return emptyList()

    val steps = mutableListOf<BaseChainStep>()
    var pos = arrStart + 1
    while (pos < arrEnd) {
        val objStart = recipeJson.indexOf('{', pos)
        if (objStart < 0 || objStart >= arrEnd) break
        val objEnd = findMatchingBracket(recipeJson, objStart, '{', '}')
        if (objEnd <= objStart || objEnd > arrEnd) break
        val objText = recipeJson.substring(objStart, objEnd + 1)
        val fields = parseFlatJsonStringMap(objText)
        val op = fields["op"]
        val url = fields["url"]
        if (!op.isNullOrEmpty() && !url.isNullOrEmpty()) {
            steps.add(
                BaseChainStep(
                    op = op,
                    region = fields["region"].orEmpty(),
                    file = fields["file"].orEmpty(),
                    url = url,
                    md5 = fields["md5"].orEmpty().lowercase(),
                    targetMd5 = fields["targetMd5"].orEmpty().lowercase(),
                ),
            )
        }
        pos = objEnd + 1
    }
    return steps
}

private fun findMatchingBracket(text: String, openPos: Int, openChar: Char, closeChar: Char): Int {
    var depth = 0
    var inString = false
    var escaped = false
    for (i in openPos until text.length) {
        val c = text[i]
        if (inString) {
            if (escaped) {
                escaped = false
            } else if (c == '\\') {
                escaped = true
            } else if (c == '"') {
                inString = false
            }
            continue
        }
        when (c) {
            '"' -> inString = true
            openChar -> depth++
            closeChar -> {
                depth--
                if (depth == 0) return i
            }
        }
    }
    return -1
}

private fun parseFlatJsonStringMap(objText: String): Map<String, String> {
    val result = linkedMapOf<String, String>()
    var i = 0
    val n = objText.length
    fun readQuoted(): String? {
        while (i < n && objText[i] != '"') i++
        if (i >= n) return null
        i++
        val sb = StringBuilder()
        while (i < n) {
            val c = objText[i++]
            if (c == '\\' && i < n) {
                val esc = objText[i++]
                when (esc) {
                    '"', '\\', '/' -> sb.append(esc)
                    'n' -> sb.append('\n')
                    'r' -> sb.append('\r')
                    't' -> sb.append('\t')
                    else -> sb.append(esc)
                }
            } else if (c == '"') {
                return sb.toString()
            } else {
                sb.append(c)
            }
        }
        return null
    }
    while (i < n) {
        val key = readQuoted() ?: break
        while (i < n && objText[i] != ':') i++
        if (i >= n) break
        i++
        while (i < n && objText[i].isWhitespace()) i++
        if (i < n && objText[i] == '"') {
            val value = readQuoted() ?: break
            result[key] = value
        }
    }
    return result
}
