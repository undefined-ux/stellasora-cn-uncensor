package io.github.undefinedux.stellasoracncensorremover.proxy

import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.runBlocking
import okhttp3.HttpUrl
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okio.Buffer
import java.io.IOException
import java.security.GeneralSecurityException
import java.security.SecureRandom
import javax.crypto.Cipher
import javax.crypto.spec.IvParameterSpec
import javax.crypto.spec.SecretKeySpec

enum class CdnRegion(val baseUrl: String, internal val indexKey: String) {
    CHINA("https://nova-static.yostar.cn", "Xf&FRcsYm48cJ2A@"),
    INTERNATIONAL(ProxyConfig.DEFAULT_UPSTREAM_BASE_URL, "owGYVDmfHrxi^4pm");

    fun resourceRoot(platform: CdnPlatform): HttpUrl = "$baseUrl/res/${platform.code}".toHttpUrl()
}

data class IndexedResource(
    val folder: String,
    val checksum: String,
    val version: Long = 0L,
    val folderHash: String = "",
)

/**
 * Decodes and encodes Stella Sora's AES-128-CBC + Protobuf `/meta/{and,win}.html` CDN index.
 */
class CdnIndex(private val client: OkHttpClient) {
    fun fetch(region: CdnRegion, platform: CdnPlatform = CdnPlatform.ANDROID): Map<String, IndexedResource> {
        val request = Request.Builder().url("${region.baseUrl}${platform.metaPath}").build()
        val encrypted = if (region == CdnRegion.INTERNATIONAL) readInternationalIndex(request) else client.readCdnFile(request)
        return decode(encrypted, region.indexKey, platform.mainManifest)
    }

    private fun readInternationalIndex(request: Request): ByteArray {
        val firstRequest = request.newBuilder().header("Range", "bytes=0-${INDEX_BLOCK_SIZE - 1}").build()
        val first = client.newCall(firstRequest).execute().use { response ->
            if (response.code != 206) return response.readCdnBody()
            val range = response.indexRange()
            if (range.start != 0 || range.end != minOf(range.total, INDEX_BLOCK_SIZE) - 1) {
                throw IOException("国际服资源索引返回了不匹配的首段范围")
            }
            val body = response.readIndexBlock(range)
            if (body.size == range.total) return body
            val etag = response.header("ETag")?.takeIf { it.startsWith('"') && it.endsWith('"') }
                ?: throw IOException("国际服资源索引缺少分段校验标记")
            FirstIndexBlock(body, range.total, etag)
        }

        val index = ByteArray(first.total)
        first.content.copyInto(index)
        runBlocking {
            (first.content.size until first.total step INDEX_BLOCK_SIZE).map { start ->
                async(indexTransfers) {
                    val end = minOf(start + INDEX_BLOCK_SIZE, first.total) - 1
                    val part = request.newBuilder()
                        .header("Range", "bytes=$start-$end")
                        .header("If-Range", first.etag)
                        .build()
                    client.newCall(part).execute().use { response ->
                        val expected = IndexRange(start, end, first.total)
                        if (response.code != 206 || response.header("ETag") != first.etag || response.indexRange() != expected) {
                            throw IOException("国际服资源索引在分段下载时发生变更")
                        }
                        response.readIndexBlock(expected).copyInto(index, start)
                    }
                }
            }.awaitAll()
        }
        return index
    }

    private fun Response.indexRange(): IndexRange {
        val match = header("Content-Range")?.let(indexRangePattern::matchEntire)
            ?: throw IOException("国际服资源索引的 Content-Range 无效")
        val (start, end, total) = match.destructured
        val parsed = IndexRange(start.toIntOrNull() ?: -1, end.toIntOrNull() ?: -1, total.toIntOrNull() ?: -1)
        if (parsed.total !in 1..MAX_CDN_FILE_SIZE || parsed.start < 0 || parsed.end !in parsed.start until parsed.total) {
            throw IOException("国际服资源索引的分段范围无效")
        }
        return parsed
    }

    private fun Response.readIndexBlock(range: IndexRange): ByteArray {
        val length = range.end - range.start + 1
        return readCdnBody(length.toLong()).also {
            if (it.size != length) throw IOException("国际服资源索引分段不完整")
        }
    }

    private data class FirstIndexBlock(val content: ByteArray, val total: Int, val etag: String)
    private data class IndexRange(val start: Int, val end: Int, val total: Int)

    companion object {
        private const val IV_SIZE = 16
        private const val INDEX_BLOCK_SIZE = 512 * 1024
        private val indexTransfers = Dispatchers.IO.limitedParallelism(6)
        private val indexRangePattern = Regex("bytes ([0-9]+)-([0-9]+)/([0-9]+)")
        private val folderHash = Regex("[0-9a-f]{32}")

        fun decode(
            encrypted: ByteArray,
            key: String,
            expectedMainManifest: String = CdnPlatform.ANDROID.mainManifest,
        ): Map<String, IndexedResource> {
            if (encrypted.size <= IV_SIZE) throw IOException("资源索引不完整")
            val plaintext = try {
                val cipher = Cipher.getInstance("AES/CBC/PKCS5Padding")
                cipher.init(
                    Cipher.DECRYPT_MODE,
                    SecretKeySpec(key.toByteArray(Charsets.UTF_8), "AES"),
                    IvParameterSpec(encrypted, 0, IV_SIZE),
                )
                cipher.doFinal(encrypted, IV_SIZE, encrypted.size - IV_SIZE)
            } catch (e: GeneralSecurityException) {
                throw IOException("无法解码资源索引", e)
            }

            val index = Buffer().write(plaintext)
            val folders = mutableMapOf<String, IndexedResource>()
            while (!index.exhausted()) {
                val tag = index.readVarint()
                if (tag != 10L) {
                    index.skipField(tag)
                    continue
                }
                val entry = Buffer()
                index.readFully(entry, index.readLength())
                var filename = ""
                var checksum = ""
                var version = 0L
                var hash = ""
                while (!entry.exhausted()) {
                    val field = entry.readVarint()
                    when (field) {
                        10L -> filename = entry.readUtf8(entry.readLength())
                        18L -> checksum = entry.readUtf8(entry.readLength())
                        24L -> version = entry.readVarint()
                        34L -> hash = entry.readUtf8(entry.readLength())
                        else -> entry.skipField(field)
                    }
                }
                if (filename.isNotEmpty() && '/' !in filename && version > 0 && folderHash.matches(hash)) {
                    folders[filename] = IndexedResource("$version/$hash", checksum, version, hash)
                }
            }
            if (expectedMainManifest !in folders) throw IOException("资源索引缺少主清单 ($expectedMainManifest)")
            return folders
        }

        fun encode(entries: Map<String, IndexedResource>, key: String): ByteArray {
            val payload = Buffer()
            for ((filename, resource) in entries) {
                if (resource.version <= 0L || resource.folderHash.isEmpty()) continue
                val entry = Buffer()
                entry.writeTagAndString(10, filename)
                entry.writeTagAndString(18, resource.checksum)
                entry.writeByte(24)
                entry.writeVarint(resource.version)
                entry.writeTagAndString(34, resource.folderHash)
                payload.writeByte(10)
                payload.writeVarint(entry.size)
                payload.writeAll(entry)
            }
            val plaintext = payload.readByteArray()
            val iv = ByteArray(IV_SIZE).also { SecureRandom().nextBytes(it) }
            val cipher = Cipher.getInstance("AES/CBC/PKCS5Padding")
            cipher.init(
                Cipher.ENCRYPT_MODE,
                SecretKeySpec(key.toByteArray(Charsets.UTF_8), "AES"),
                IvParameterSpec(iv),
            )
            val encrypted = cipher.doFinal(plaintext)
            return ByteArray(iv.size + encrypted.size).apply {
                iv.copyInto(this, 0)
                encrypted.copyInto(this, iv.size)
            }
        }

        private fun Buffer.writeTagAndString(tag: Int, value: String) {
            val bytes = value.toByteArray(Charsets.UTF_8)
            writeByte(tag)
            writeVarint(bytes.size.toLong())
            write(bytes)
        }

        private fun Buffer.writeVarint(value: Long) {
            var v = value
            while (true) {
                if ((v and 0x7FL.inv()) == 0L) {
                    writeByte(v.toInt())
                    return
                }
                writeByte(((v and 0x7FL) or 0x80L).toInt())
                v = v ushr 7
            }
        }

        private fun Buffer.readVarint(): Long {
            var result = 0L
            for (shift in 0..63 step 7) {
                val byte = readByte().toInt() and 0xff
                if (shift == 63 && byte > 1) break
                result = result or ((byte and 0x7f).toLong() shl shift)
                if (byte < 0x80) return result
            }
            throw IOException("资源索引的整数无效")
        }

        private fun Buffer.readLength(): Long {
            val length = readVarint()
            if (length !in 0..size) throw IOException("资源索引的字段长度无效")
            return length
        }

        private fun Buffer.skipField(tag: Long) {
            when (tag and 7) {
                0L -> readVarint()
                1L -> skip(8)
                2L -> skip(readLength())
                5L -> skip(4)
                else -> throw IOException("资源索引的字段类型无效")
            }
        }
    }
}

private const val MAX_CDN_FILE_SIZE = 16 * 1024 * 1024

internal fun OkHttpClient.readCdnFile(request: Request): ByteArray = newCall(request).execute().use { it.readCdnBody() }

private fun Response.readCdnBody(limit: Long = MAX_CDN_FILE_SIZE.toLong()): ByteArray {
    if (!isSuccessful) throw IOException("${request.url.host}${request.url.encodedPath} HTTP $code")
    val source = body?.source() ?: throw IOException("CDN 响应为空")
    if (source.request(limit + 1)) throw IOException("CDN 清单超过大小限制")
    return source.readByteArray()
}
