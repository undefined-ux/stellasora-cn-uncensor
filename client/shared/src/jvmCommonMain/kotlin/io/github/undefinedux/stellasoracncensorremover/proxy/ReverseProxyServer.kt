package io.github.undefinedux.stellasoracncensorremover.proxy

import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import okhttp3.ConnectionPool
import okhttp3.Dispatcher
import okhttp3.MediaType.Companion.toMediaTypeOrNull
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import okio.BufferedSink
import java.io.BufferedInputStream
import java.io.BufferedOutputStream
import java.io.ByteArrayOutputStream
import java.io.EOFException
import java.io.IOException
import java.io.InputStream
import java.io.OutputStream
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.ServerSocket
import java.net.Socket
import java.net.SocketException
import java.net.SocketTimeoutException
import java.net.URI
import java.nio.charset.StandardCharsets
import java.util.Locale
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

interface ProxyEventSink {
    fun onInfo(message: String)
    fun onWarn(message: String)
    fun onError(message: String, method: String? = null, path: String? = null, durationMs: Long? = null)
    fun onRequest(
        method: String,
        path: String,
        statusCode: Int,
        durationMs: Long,
        bytesTransferred: Long,
        message: String = "",
    )
    fun onConnectionOpened()
    fun onConnectionClosed()
}

object StoreProxyEventSink : ProxyEventSink {
    override fun onInfo(message: String) = ProxyLogStore.logInfo(message)
    override fun onWarn(message: String) = ProxyLogStore.logWarn(message)
    override fun onError(message: String, method: String?, path: String?, durationMs: Long?) {
        ProxyLogStore.recordRequestCompleted(0L, isError = true)
        ProxyLogStore.logError(message, method, path, durationMs)
    }

    override fun onRequest(
        method: String,
        path: String,
        statusCode: Int,
        durationMs: Long,
        bytesTransferred: Long,
        message: String,
    ) {
        ProxyLogStore.recordRequestCompleted(bytesTransferred, isError = statusCode >= 500)
        ProxyLogStore.logRequest(method, path, statusCode, durationMs, bytesTransferred, message)
    }

    override fun onConnectionOpened() = ProxyLogStore.onConnectionOpened()
    override fun onConnectionClosed() = ProxyLogStore.onConnectionClosed()
}

class ReverseProxyServer(
    val config: ProxyConfig = ProxyConfig(),
    private val eventSink: ProxyEventSink = StoreProxyEventSink,
    upstreamClient: OkHttpClient? = null,
    private val routeStores: Map<CdnPlatform, ProxyRouteStore> = emptyMap(),
) {
    constructor(
        config: ProxyConfig = ProxyConfig(),
        eventSink: ProxyEventSink = StoreProxyEventSink,
        upstreamClient: OkHttpClient? = null,
        routeStore: ProxyRouteStore?,
    ) : this(
        config = config,
        eventSink = eventSink,
        upstreamClient = upstreamClient,
        routeStores = if (routeStore != null) mapOf(config.defaultPlatform to routeStore) else emptyMap(),
    )

    private val running = AtomicBoolean(false)
    private var serverSocket: ServerSocket? = null
    private var scope: CoroutineScope? = null
    private var acceptJob: Job? = null
    private val ownsClient = upstreamClient == null

    private val client: OkHttpClient = upstreamClient ?: OkHttpClient.Builder()
        .dispatcher(
            Dispatcher().apply {
                maxRequests = 64
                maxRequestsPerHost = 32
            }
        )
        .connectionPool(ConnectionPool(16, 5, TimeUnit.MINUTES))
        .connectTimeout(15, TimeUnit.SECONDS)
        .readTimeout(60, TimeUnit.SECONDS)
        .writeTimeout(60, TimeUnit.SECONDS)
        .followRedirects(false)
        .followSslRedirects(false)
        .retryOnConnectionFailure(true)
        .build()

    private val resourceRouter = if (
        config.normalizedMountPath.isEmpty() &&
        config.normalizedUpstreamBaseUrl == ProxyConfig.DEFAULT_UPSTREAM_BASE_URL
    ) ResourceRouter(client, eventSink, routeStores, config.defaultPlatform) else null

    val boundPort: Int
        get() = serverSocket?.localPort ?: config.bindPort

    val isRunning: Boolean
        get() = running.get()

    @Synchronized
    fun start() {
        if (!running.compareAndSet(false, true)) return

        val socket = ServerSocket()
        try {
            socket.reuseAddress = true
            socket.bind(InetSocketAddress(InetAddress.getByName(config.bindHost), config.bindPort), 128)
            serverSocket = socket
        } catch (e: Exception) {
            running.set(false)
            runCatching { socket.close() }
            throw e
        }

        val serverScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        scope = serverScope
        eventSink.onInfo(
            "反代已启动: http://${config.bindHost}:${socket.localPort}${config.normalizedMountPath}/* -> ${config.upstreamPatternUrl}"
        )

        acceptJob = serverScope.launch {
            while (isActive && running.get()) {
                val clientSocket = try {
                    socket.accept()
                } catch (_: SocketException) {
                    break
                } catch (e: IOException) {
                    if (running.get()) {
                        eventSink.onWarn("接收连接异常: ${e.message}")
                    }
                    continue
                }

                launch {
                    handleClientConnection(clientSocket)
                }
            }
        }
    }

    @Synchronized
    fun stop() {
        if (!running.compareAndSet(true, false)) return

        runCatching { serverSocket?.close() }
        serverSocket = null
        acceptJob?.cancel()
        acceptJob = null
        scope?.cancel()
        scope = null

        if (ownsClient) {
            client.dispatcher.cancelAll()
            client.connectionPool.evictAll()
        }
        eventSink.onInfo("反代服务已停止")
    }

    fun mapTargetToUpstream(rawTarget: String): String? {
        val normalizedTarget = extractPathAndQuery(rawTarget)
        val queryIdx = normalizedTarget.indexOf('?')
        val rawPath = if (queryIdx >= 0) normalizedTarget.substring(0, queryIdx) else normalizedTarget
        val rawQuery = if (queryIdx >= 0) normalizedTarget.substring(queryIdx) else ""
        val mount = config.normalizedMountPath

        val suffix = when {
            mount.isNotEmpty() && rawPath == mount -> ""
            rawPath.startsWith("$mount/") -> rawPath.removePrefix(mount)
            else -> return null
        }

        return "${config.normalizedUpstreamBaseUrl}$suffix$rawQuery"
    }

    private fun extractPathAndQuery(rawTarget: String): String {
        if (rawTarget.startsWith("/")) return rawTarget
        if (rawTarget.startsWith("http://", ignoreCase = true) ||
            rawTarget.startsWith("https://", ignoreCase = true)
        ) {
            val uri = runCatching { URI(rawTarget) }.getOrNull()
            if (uri != null) {
                val path = uri.rawPath.takeIf { !it.isNullOrEmpty() } ?: "/"
                val query = uri.rawQuery?.let { "?$it" } ?: ""
                return "$path$query"
            }
        }
        return rawTarget
    }

    private fun handleClientConnection(socket: Socket) {
        eventSink.onConnectionOpened()
        try {
            socket.tcpNoDelay = true
            val input = BufferedInputStream(socket.getInputStream())
            val output = BufferedOutputStream(socket.getOutputStream(), SOCKET_WRITE_BUFFER_SIZE)
            val responseBuffer = ByteArray(RESPONSE_BUFFER_SIZE)

            while (running.get() && !socket.isClosed) {
                socket.soTimeout = KEEP_ALIVE_IDLE_TIMEOUT_MS
                val request = try {
                    readHttpRequest(input)
                } catch (_: SocketTimeoutException) {
                    break
                } catch (_: EOFException) {
                    break
                } catch (_: SocketException) {
                    break
                } catch (e: BadRequestException) {
                    writeSimpleResponse(
                        output = output,
                        statusCode = 400,
                        reason = "Bad Request",
                        body = e.message ?: "Bad Request",
                        keepAlive = false,
                    )
                    eventSink.onWarn("无效 HTTP 请求: ${e.message}")
                    break
                }

                if (request == null) break

                socket.soTimeout = ACTIVE_TRANSFER_TIMEOUT_MS
                val keepAlive = shouldKeepAlive(request)

                val shouldContinue = processSingleRequest(request, input, output, responseBuffer, keepAlive)
                if (!shouldContinue || !keepAlive) {
                    break
                }
            }
        } catch (_: CancellationException) {
            // Normal shutdown
        } catch (_: SocketException) {
            // Peer closed connection
        } catch (e: Exception) {
            if (running.get()) {
                eventSink.onWarn("连接处理异常: ${e.javaClass.simpleName}: ${e.message}")
            }
        } finally {
            runCatching { socket.close() }
            eventSink.onConnectionClosed()
        }
    }

    private fun processSingleRequest(
        request: ParsedHttpRequest,
        input: BufferedInputStream,
        output: OutputStream,
        responseBuffer: ByteArray,
        keepAlive: Boolean,
    ): Boolean {
        val startNs = System.nanoTime()
        val upstreamUrl = mapTargetToUpstream(request.target)
        if (upstreamUrl == null) {
            val body = "Not Found. Proxy is mounted at ${config.normalizedMountPath}\n"
            writeSimpleResponse(output, 404, "Not Found", body, keepAlive = false)
            val durationMs = elapsedMs(startNs)
            eventSink.onRequest(
                method = request.method,
                path = request.target,
                statusCode = 404,
                durationMs = durationMs,
                bytesTransferred = body.length.toLong(),
                message = "未匹配挂载路径 ${config.normalizedMountPath}",
            )
            return false
        }

        val expectHeader = request.firstHeader("expect")
        if (expectHeader != null && expectHeader.equals("100-continue", ignoreCase = true)) {
            output.write("HTTP/1.1 100 Continue\r\n\r\n".toByteArray(StandardCharsets.US_ASCII))
            output.flush()
        }

        val requestBody = buildUpstreamRequestBody(request, input)
        val connectionListedHeaders = parseConnectionHeaders(request.headers)
        val okRequestBuilder = Request.Builder().url(upstreamUrl)

        var hasAcceptEncoding = false
        for ((name, value) in request.headers) {
            val lower = name.lowercase(Locale.US)
            if (lower == "host" || lower == "content-length" || lower in HOP_BY_HOP_HEADERS || lower in connectionListedHeaders) {
                continue
            }
            if (lower == "accept-encoding") {
                hasAcceptEncoding = true
            }
            okRequestBuilder.addHeader(name, value)
        }
        if (!hasAcceptEncoding) {
            okRequestBuilder.header("Accept-Encoding", "identity")
        }

        okRequestBuilder.method(request.method, requestBody)

        val response: Response = try {
            val upstreamRequest = okRequestBuilder.build()
            resourceRouter?.execute(upstreamRequest) ?: client.newCall(upstreamRequest).execute()
        } catch (e: Exception) {
            val durationMs = elapsedMs(startNs)
            val errMsg = "${e.javaClass.simpleName}: ${e.message ?: "上游请求失败"}"
            eventSink.onError(errMsg, method = request.method, path = request.target, durationMs = durationMs)
            runCatching {
                writeSimpleResponse(
                    output = output,
                    statusCode = 502,
                    reason = "Bad Gateway",
                    body = "Bad Gateway: $errMsg\n",
                    keepAlive = false,
                )
            }
            return false
        }

        response.use { upstreamResponse ->
            return writeUpstreamResponse(
                request = request,
                upstreamResponse = upstreamResponse,
                output = output,
                buffer = responseBuffer,
                keepAlive = keepAlive,
                startNs = startNs,
            )
        }
    }

    private fun writeUpstreamResponse(
        request: ParsedHttpRequest,
        upstreamResponse: Response,
        output: OutputStream,
        buffer: ByteArray,
        keepAlive: Boolean,
        startNs: Long,
    ): Boolean {
        val statusCode = upstreamResponse.code
        val reason = upstreamResponse.message.ifBlank { defaultReasonPhrase(statusCode) }
        val responseHasBody = request.method != "HEAD" &&
            statusCode !in 100..199 &&
            statusCode != 204 &&
            statusCode != 304

        val respHopByHop = parseConnectionHeaders(
            upstreamResponse.headers.toMultimap().flatMap { (k, values) -> values.map { k to it } }
        )

        val upstreamContentLength = upstreamResponse.header("Content-Length")?.trim()?.toLongOrNull()
        val useChunked = responseHasBody && (upstreamContentLength == null || upstreamContentLength < 0L)

        val headerBuilder = StringBuilder(512)
        headerBuilder.append("HTTP/1.1 ").append(statusCode).append(' ').append(reason).append("\r\n")

        val headers = upstreamResponse.headers
        for (i in 0 until headers.size) {
            val name = headers.name(i)
            val lower = name.lowercase(Locale.US)
            if (lower in HOP_BY_HOP_HEADERS || lower in respHopByHop) {
                continue
            }
            if (useChunked && lower == "content-length") {
                continue
            }
            var value = headers.value(i)
            if (lower == "location") {
                value = rewriteLocationHeader(value)
            }
            headerBuilder.append(name).append(": ").append(value).append("\r\n")
        }

        if (useChunked) {
            headerBuilder.append("Transfer-Encoding: chunked\r\n")
        }

        headerBuilder.append("Connection: ").append(if (keepAlive) "keep-alive" else "close").append("\r\n")
        headerBuilder.append("\r\n")

        output.write(headerBuilder.toString().toByteArray(StandardCharsets.ISO_8859_1))

        var bytesTransferred = 0L
        if (responseHasBody) {
            val bodyStream = upstreamResponse.body?.byteStream()
            if (bodyStream != null) {
                try {
                    if (useChunked || (upstreamContentLength ?: 0) >= SOCKET_WRITE_BUFFER_SIZE) output.flush()
                    if (useChunked) {
                        while (true) {
                            val read = bodyStream.read(buffer)
                            if (read <= 0) break
                            val chunkHeader = "${read.toString(16)}\r\n".toByteArray(StandardCharsets.US_ASCII)
                            output.write(chunkHeader)
                            output.write(buffer, 0, read)
                            output.write(CRLF_BYTES)
                            output.flush()
                            bytesTransferred += read
                        }
                        output.write(ZERO_CHUNK_BYTES)
                    } else {
                        while (true) {
                            val read = bodyStream.read(buffer)
                            if (read <= 0) break
                            output.write(buffer, 0, read)
                            bytesTransferred += read
                        }
                    }
                    output.flush()
                } catch (e: IOException) {
                    val durationMs = elapsedMs(startNs)
                    eventSink.onError(
                        "流式传输中断 (${formatByteCount(bytesTransferred)}): ${e.message}",
                        method = request.method,
                        path = request.target,
                        durationMs = durationMs,
                    )
                    return false
                }
            } else {
                if (useChunked) {
                    output.write(ZERO_CHUNK_BYTES)
                }
                output.flush()
            }
        } else {
            output.flush()
        }

        val durationMs = elapsedMs(startNs)
        eventSink.onRequest(
            method = request.method,
            path = request.target,
            statusCode = statusCode,
            durationMs = durationMs,
            bytesTransferred = bytesTransferred,
            message = if (statusCode >= 400) "上游 ${upstreamResponse.request.url.toString().substringBefore('?')}" else "",
        )
        return true
    }

    private fun rewriteLocationHeader(location: String): String {
        val upstreamBase = config.normalizedUpstreamBaseUrl
        if (location.equals(upstreamBase, ignoreCase = true) ||
            location.startsWith("$upstreamBase/", ignoreCase = true) ||
            location.startsWith("$upstreamBase?", ignoreCase = true)
        ) {
            val suffix = location.substring(upstreamBase.length)
            return "http://${config.bindHost}:$boundPort${config.normalizedMountPath}$suffix"
        }
        return location
    }

    private fun buildUpstreamRequestBody(
        request: ParsedHttpRequest,
        input: BufferedInputStream,
    ): RequestBody? {
        val transferEncoding = request.firstHeader("transfer-encoding")
        val isChunked = transferEncoding?.lowercase(Locale.US)?.contains("chunked") == true
        val contentLength = request.firstHeader("content-length")?.trim()?.toLongOrNull() ?: 0L
        val mediaType = request.firstHeader("content-type")?.toMediaTypeOrNull()

        if (isChunked) {
            return object : RequestBody() {
                override fun contentType() = mediaType
                override fun isOneShot() = true
                override fun writeTo(sink: BufferedSink) {
                    copyChunkedInputToSink(input, sink)
                }
            }
        }

        if (contentLength > 0L) {
            return object : RequestBody() {
                override fun contentType() = mediaType
                override fun contentLength() = contentLength
                override fun isOneShot() = true
                override fun writeTo(sink: BufferedSink) {
                    var remaining = contentLength
                    val buffer = ByteArray(IO_BUFFER_SIZE)
                    while (remaining > 0L) {
                        val toRead = minOf(buffer.size.toLong(), remaining).toInt()
                        val read = input.read(buffer, 0, toRead)
                        if (read == -1) throw EOFException("Unexpected EOF while reading request body")
                        sink.write(buffer, 0, read)
                        remaining -= read
                    }
                }
            }
        }

        return if (request.method in METHODS_REQUIRING_BODY) {
            ByteArray(0).toRequestBody(mediaType)
        } else {
            null
        }
    }

    private fun copyChunkedInputToSink(input: BufferedInputStream, sink: BufferedSink) {
        val buffer = ByteArray(IO_BUFFER_SIZE)
        while (true) {
            val sizeLine = readHttpLine(input) ?: throw EOFException("Unexpected EOF in chunked body")
            val chunkSizeStr = sizeLine.substringBefore(';').trim()
            val chunkSize = chunkSizeStr.toLongOrNull(16)
                ?: throw BadRequestException("Invalid chunk size: $chunkSizeStr")
            if (chunkSize == 0L) {
                while (true) {
                    val trailer = readHttpLine(input) ?: break
                    if (trailer.isEmpty()) break
                }
                break
            }
            var remaining = chunkSize
            while (remaining > 0L) {
                val toRead = minOf(buffer.size.toLong(), remaining).toInt()
                val read = input.read(buffer, 0, toRead)
                if (read == -1) throw EOFException("Unexpected EOF in chunk data")
                sink.write(buffer, 0, read)
                remaining -= read
            }
            readHttpLine(input)
        }
    }

    private fun readHttpRequest(input: BufferedInputStream): ParsedHttpRequest? {
        var requestLine: String?
        while (true) {
            requestLine = readHttpLine(input) ?: return null
            if (requestLine.isNotEmpty()) break
        }

        val parts = requestLine.split(' ')
        if (parts.size != 3) {
            throw BadRequestException("Malformed request line: $requestLine")
        }
        val method = parts[0].uppercase(Locale.US)
        val target = parts[1]
        val version = parts[2].uppercase(Locale.US)
        if (!version.startsWith("HTTP/1.")) {
            throw BadRequestException("Unsupported HTTP version: $version")
        }

        val headers = mutableListOf<Pair<String, String>>()
        while (true) {
            val line = readHttpLine(input) ?: throw EOFException("Unexpected EOF in headers")
            if (line.isEmpty()) break
            if (headers.size >= MAX_HEADER_COUNT) {
                throw BadRequestException("Too many headers")
            }
            val colon = line.indexOf(':')
            if (colon <= 0) {
                throw BadRequestException("Malformed header: $line")
            }
            val name = line.substring(0, colon).trim()
            val value = line.substring(colon + 1).trim()
            headers.add(name to value)
        }

        return ParsedHttpRequest(method = method, target = target, version = version, headers = headers)
    }

    private fun readHttpLine(input: InputStream): String? {
        val baos = ByteArrayOutputStream(128)
        var prevWasCr = false
        var count = 0
        while (true) {
            val b = input.read()
            if (b == -1) {
                return if (count == 0) null else baos.toString(StandardCharsets.ISO_8859_1.name())
            }
            if (b == '\n'.code) {
                val bytes = baos.toByteArray()
                val len = if (prevWasCr && bytes.isNotEmpty()) bytes.size - 1 else bytes.size
                return String(bytes, 0, len, StandardCharsets.ISO_8859_1)
            }
            if (count >= MAX_HEADER_LINE_LENGTH) {
                throw BadRequestException("Header line exceeds limit")
            }
            baos.write(b)
            prevWasCr = b == '\r'.code
            count++
        }
    }

    private fun shouldKeepAlive(request: ParsedHttpRequest): Boolean {
        val connectionValues = request.headers
            .filter { it.first.equals("connection", ignoreCase = true) }
            .flatMap { it.second.split(',') }
            .map { it.trim().lowercase(Locale.US) }

        if ("close" in connectionValues) return false
        if (request.version == "HTTP/1.1") return true
        return "keep-alive" in connectionValues
    }

    private fun parseConnectionHeaders(headers: List<Pair<String, String>>): Set<String> {
        val result = mutableSetOf<String>()
        for ((name, value) in headers) {
            if (name.equals("connection", ignoreCase = true)) {
                value.split(',').forEach { token ->
                    val trimmed = token.trim().lowercase(Locale.US)
                    if (trimmed.isNotEmpty()) result.add(trimmed)
                }
            }
        }
        return result
    }

    private fun writeSimpleResponse(
        output: OutputStream,
        statusCode: Int,
        reason: String,
        body: String,
        keepAlive: Boolean,
    ) {
        val bodyBytes = body.toByteArray(StandardCharsets.UTF_8)
        val headers = buildString {
            append("HTTP/1.1 ").append(statusCode).append(' ').append(reason).append("\r\n")
            append("Content-Type: text/plain; charset=utf-8\r\n")
            append("Content-Length: ").append(bodyBytes.size).append("\r\n")
            append("Connection: ").append(if (keepAlive) "keep-alive" else "close").append("\r\n")
            append("\r\n")
        }
        output.write(headers.toByteArray(StandardCharsets.ISO_8859_1))
        output.write(bodyBytes)
        output.flush()
    }

    private fun elapsedMs(startNs: Long): Long = (System.nanoTime() - startNs) / 1_000_000L

    private fun defaultReasonPhrase(code: Int): String = when (code) {
        200 -> "OK"
        201 -> "Created"
        204 -> "No Content"
        206 -> "Partial Content"
        301 -> "Moved Permanently"
        302 -> "Found"
        304 -> "Not Modified"
        307 -> "Temporary Redirect"
        308 -> "Permanent Redirect"
        400 -> "Bad Request"
        401 -> "Unauthorized"
        403 -> "Forbidden"
        404 -> "Not Found"
        416 -> "Range Not Satisfiable"
        500 -> "Internal Server Error"
        502 -> "Bad Gateway"
        503 -> "Service Unavailable"
        504 -> "Gateway Timeout"
        else -> "OK"
    }

    private data class ParsedHttpRequest(
        val method: String,
        val target: String,
        val version: String,
        val headers: List<Pair<String, String>>,
    ) {
        fun firstHeader(name: String): String? =
            headers.firstOrNull { it.first.equals(name, ignoreCase = true) }?.second
    }

    private class BadRequestException(message: String) : IOException(message)

    companion object {
        private const val IO_BUFFER_SIZE = 64 * 1024
        private const val SOCKET_WRITE_BUFFER_SIZE = 8 * 1024
        private const val RESPONSE_BUFFER_SIZE = 32 * 1024
        private const val MAX_HEADER_LINE_LENGTH = 16 * 1024
        private const val MAX_HEADER_COUNT = 128
        private const val KEEP_ALIVE_IDLE_TIMEOUT_MS = 30_000
        private const val ACTIVE_TRANSFER_TIMEOUT_MS = 120_000

        private val CRLF_BYTES = "\r\n".toByteArray(StandardCharsets.US_ASCII)
        private val ZERO_CHUNK_BYTES = "0\r\n\r\n".toByteArray(StandardCharsets.US_ASCII)

        private val HOP_BY_HOP_HEADERS = setOf(
            "connection",
            "keep-alive",
            "proxy-authenticate",
            "proxy-authorization",
            "te",
            "trailers",
            "transfer-encoding",
            "upgrade",
        )

        private val METHODS_REQUIRING_BODY = setOf("POST", "PUT", "PATCH", "PROPPATCH", "REPORT")
    }
}
