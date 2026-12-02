package io.github.undefinedux.stellasoracncensorremover.proxy

import org.apache.commons.compress.compressors.bzip2.BZip2CompressorInputStream
import java.io.BufferedInputStream
import java.io.BufferedOutputStream
import java.io.ByteArrayInputStream
import java.io.DataInputStream
import java.io.EOFException
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.io.IOException
import java.io.InputStream
import java.io.RandomAccessFile
import java.security.DigestOutputStream
import java.security.MessageDigest
import java.util.zip.InflaterInputStream

/**
 * Pure-JVM/Android streaming binary patch applicators:
 * - [applyBsdiff4File] / [applyBsdiff4]: standard `BSDIFF40` (bzip2) used by CN/INTL CDN `p_k_u.*` patches.
 * - [applySspatch1]: compact `SSPATCH1` (zlib COPY/INSERT) deltas bundled in APK `assets/proxy/deltas/`.
 */
object DeltaPatcher {
    private val BSDIFF40_MAGIC = "BSDIFF40".toByteArray(Charsets.US_ASCII)
    private val SSPATCH1_MAGIC = "SSPATCH1".toByteArray(Charsets.US_ASCII)

    private const val OP_EOF = 0x00
    private const val OP_COPY = 0x01
    private const val OP_INSERT = 0x02
    private const val IO_BUF_SIZE = 64 * 1024

    fun md5Bytes(file: File): ByteArray {
        val md = MessageDigest.getInstance("MD5")
        val buf = ByteArray(IO_BUF_SIZE)
        FileInputStream(file).use { fis ->
            while (true) {
                val n = fis.read(buf)
                if (n <= 0) break
                md.update(buf, 0, n)
            }
        }
        return md.digest()
    }

    fun md5Hex(file: File): String = md5Bytes(file).toHex()

    fun md5Hex(bytes: ByteArray): String = MessageDigest.getInstance("MD5").digest(bytes).toHex()

    fun applyBsdiff4(oldBytes: ByteArray, patchBytes: ByteArray): ByteArray {
        val tmpOld = File.createTempFile("bsdiff-old-", ".bin")
        val tmpPatch = File.createTempFile("bsdiff-patch-", ".bin")
        val tmpOut = File.createTempFile("bsdiff-out-", ".bin")
        return try {
            tmpOld.writeBytes(oldBytes)
            tmpPatch.writeBytes(patchBytes)
            applyBsdiff4File(tmpOld, tmpPatch, tmpOut)
            tmpOut.readBytes()
        } finally {
            tmpOld.delete()
            tmpPatch.delete()
            tmpOut.delete()
        }
    }

    /**
     * Streams a standard `BSDIFF40` patch from [patchFile] onto [oldFile], writing to [outFile]
     * and returning the lowercase MD5 hex of [outFile].
     */
    fun applyBsdiff4File(oldFile: File, patchFile: File, outFile: File): String {
        val patchBytes = patchFile.readBytes()
        if (patchBytes.size < 32 || !sliceEquals(patchBytes, 0, BSDIFF40_MAGIC)) {
            throw IOException("Invalid BSDIFF40 patch header")
        }

        val ctrlLen = readOfftin(patchBytes, 8)
        val diffLen = readOfftin(patchBytes, 16)
        val newSize = readOfftin(patchBytes, 24)
        if (ctrlLen < 0L || diffLen < 0L || newSize < 0L) {
            throw IOException("Corrupt BSDIFF40 header lengths: ctrl=$ctrlLen diff=$diffLen new=$newSize")
        }

        val ctrlEnd = 32L + ctrlLen
        val diffEnd = ctrlEnd + diffLen
        if (diffEnd > patchBytes.size.toLong()) {
            throw IOException("Truncated BSDIFF40 patch: diffEnd=$diffEnd > size=${patchBytes.size}")
        }

        val ctrlStream = BufferedInputStream(
            BZip2CompressorInputStream(ByteArrayInputStream(patchBytes, 32, ctrlLen.toInt())),
            IO_BUF_SIZE,
        )
        val diffStream = BufferedInputStream(
            BZip2CompressorInputStream(ByteArrayInputStream(patchBytes, ctrlEnd.toInt(), diffLen.toInt())),
            IO_BUF_SIZE,
        )
        val extraStream = BufferedInputStream(
            BZip2CompressorInputStream(
                ByteArrayInputStream(patchBytes, diffEnd.toInt(), patchBytes.size - diffEnd.toInt()),
            ),
            IO_BUF_SIZE,
        )

        val md = MessageDigest.getInstance("MD5")
        val ctrlBuf = ByteArray(24)
        val diffBuf = ByteArray(IO_BUF_SIZE)
        val oldBuf = ByteArray(IO_BUF_SIZE)
        val extraBuf = ByteArray(IO_BUF_SIZE)

        ctrlStream.use { ctrl ->
            diffStream.use { diff ->
                extraStream.use { extra ->
                    RandomAccessFile(oldFile, "r").use { oldRaf ->
                        val oldLen = oldRaf.length()
                        DigestOutputStream(BufferedOutputStream(FileOutputStream(outFile), IO_BUF_SIZE), md).use { out ->
                            var oldPos = 0L
                            var newPos = 0L
                            while (newPos < newSize) {
                                readFully(ctrl, ctrlBuf, 0, 24)
                                val addLen = readOfftin(ctrlBuf, 0)
                                val copyLen = readOfftin(ctrlBuf, 8)
                                val seekLen = readOfftin(ctrlBuf, 16)
                                if (addLen < 0L || copyLen < 0L || newPos + addLen > newSize) {
                                    throw IOException("Corrupt BSDIFF40 control tuple")
                                }

                                // 1. Add block: diff[i] + old[oldPos + i]
                                var remAdd = addLen
                                while (remAdd > 0L) {
                                    val chunk = minOf(remAdd, IO_BUF_SIZE.toLong()).toInt()
                                    readFully(diff, diffBuf, 0, chunk)
                                    val chunkOldStart = oldPos
                                    val chunkOldEnd = oldPos + chunk
                                    if (chunkOldStart >= 0L && chunkOldEnd <= oldLen) {
                                        oldRaf.seek(chunkOldStart)
                                        oldRaf.readFully(oldBuf, 0, chunk)
                                        for (i in 0 until chunk) {
                                            diffBuf[i] = ((diffBuf[i].toInt() + oldBuf[i].toInt()) and 0xFF).toByte()
                                        }
                                    } else {
                                        // Boundary overlap (oldPos < 0 or past EOF): zero-pad out-of-range old bytes
                                        val validStart = maxOf(0L, chunkOldStart)
                                        val validEnd = minOf(oldLen, chunkOldEnd)
                                        if (validEnd > validStart) {
                                            val validLen = (validEnd - validStart).toInt()
                                            val bufOffset = (validStart - chunkOldStart).toInt()
                                            oldRaf.seek(validStart)
                                            oldRaf.readFully(oldBuf, 0, validLen)
                                            for (i in 0 until validLen) {
                                                val idx = bufOffset + i
                                                diffBuf[idx] = ((diffBuf[idx].toInt() + oldBuf[i].toInt()) and 0xFF).toByte()
                                            }
                                        }
                                    }
                                    out.write(diffBuf, 0, chunk)
                                    oldPos += chunk
                                    newPos += chunk
                                    remAdd -= chunk
                                }

                                // 2. Extra literal copy block
                                if (newPos + copyLen > newSize) {
                                    throw IOException("Corrupt BSDIFF40 extra copy length")
                                }
                                var remCopy = copyLen
                                while (remCopy > 0L) {
                                    val chunk = minOf(remCopy, IO_BUF_SIZE.toLong()).toInt()
                                    readFully(extra, extraBuf, 0, chunk)
                                    out.write(extraBuf, 0, chunk)
                                    newPos += chunk
                                    remCopy -= chunk
                                }

                                oldPos += seekLen
                            }
                            out.flush()
                        }
                    }
                }
            }
        }
        return md.digest().toHex()
    }

    /**
     * Streams an `SSPATCH1` COPY/INSERT delta from [patchStream] onto [srcFile], writing to [outFile].
     * Strictly verifies source MD5, target size, and target MD5; returns lowercase target MD5 hex.
     */
    fun applySspatch1(srcFile: File, patchStream: InputStream, outFile: File): String {
        val bufferedPatch = BufferedInputStream(patchStream, IO_BUF_SIZE)
        val header = ByteArray(48)
        readFully(bufferedPatch, header, 0, 48)
        if (!sliceEquals(header, 0, SSPATCH1_MAGIC)) {
            throw IOException("Invalid SSPATCH1 header magic")
        }

        val targetSize = readBigEndianLong(header, 8)
        if (targetSize < 0L) {
            throw IOException("Invalid SSPATCH1 target size: $targetSize")
        }
        val expectedSrcMd5 = header.copyOfRange(16, 32)
        val expectedDstMd5 = header.copyOfRange(32, 48)

        val actualSrcMd5 = md5Bytes(srcFile)
        if (!actualSrcMd5.contentEquals(expectedSrcMd5)) {
            throw IOException(
                "SSPATCH1 source MD5 mismatch: got ${actualSrcMd5.toHex()}, expected ${expectedSrcMd5.toHex()}",
            )
        }

        val md = MessageDigest.getInstance("MD5")
        val buf = ByteArray(IO_BUF_SIZE)
        var written = 0L

        DataInputStream(BufferedInputStream(InflaterInputStream(bufferedPatch), IO_BUF_SIZE)).use { ops ->
            RandomAccessFile(srcFile, "r").use { srcRaf ->
                val srcLen = srcRaf.length()
                DigestOutputStream(BufferedOutputStream(FileOutputStream(outFile), IO_BUF_SIZE), md).use { out ->
                    while (true) {
                        val op = ops.read()
                        if (op == -1 || op == OP_EOF) break
                        when (op) {
                            OP_COPY -> {
                                val srcOff = ops.readLong()
                                val length = ops.readInt().toLong() and 0xFFFFFFFFL
                                if (srcOff < 0L || srcOff + length > srcLen) {
                                    throw IOException("SSPATCH1 COPY out of bounds: $srcOff+$length > $srcLen")
                                }
                                srcRaf.seek(srcOff)
                                var rem = length
                                while (rem > 0L) {
                                    val chunk = minOf(rem, IO_BUF_SIZE.toLong()).toInt()
                                    srcRaf.readFully(buf, 0, chunk)
                                    out.write(buf, 0, chunk)
                                    rem -= chunk
                                    written += chunk
                                }
                            }

                            OP_INSERT -> {
                                val length = ops.readInt().toLong() and 0xFFFFFFFFL
                                var rem = length
                                while (rem > 0L) {
                                    val chunk = minOf(rem, IO_BUF_SIZE.toLong()).toInt()
                                    ops.readFully(buf, 0, chunk)
                                    out.write(buf, 0, chunk)
                                    rem -= chunk
                                    written += chunk
                                }
                            }

                            else -> throw IOException("Unknown SSPATCH1 opcode: $op")
                        }
                    }
                    out.flush()
                }
            }
        }

        if (written != targetSize) {
            outFile.delete()
            throw IOException("SSPATCH1 target size mismatch: got $written, expected $targetSize")
        }
        val actualDstMd5 = md.digest()
        if (!actualDstMd5.contentEquals(expectedDstMd5)) {
            outFile.delete()
            throw IOException(
                "SSPATCH1 target MD5 mismatch: got ${actualDstMd5.toHex()}, expected ${expectedDstMd5.toHex()}",
            )
        }
        return actualDstMd5.toHex()
    }

    private fun readOfftin(buf: ByteArray, offset: Int): Long {
        var y = (buf[offset + 7].toLong() and 0x7FL)
        y = (y shl 8) or (buf[offset + 6].toLong() and 0xFFL)
        y = (y shl 8) or (buf[offset + 5].toLong() and 0xFFL)
        y = (y shl 8) or (buf[offset + 4].toLong() and 0xFFL)
        y = (y shl 8) or (buf[offset + 3].toLong() and 0xFFL)
        y = (y shl 8) or (buf[offset + 2].toLong() and 0xFFL)
        y = (y shl 8) or (buf[offset + 1].toLong() and 0xFFL)
        y = (y shl 8) or (buf[offset].toLong() and 0xFFL)
        return if ((buf[offset + 7].toInt() and 0x80) != 0) -y else y
    }

    private fun readBigEndianLong(buf: ByteArray, offset: Int): Long {
        var v = 0L
        for (i in 0 until 8) {
            v = (v shl 8) or (buf[offset + i].toLong() and 0xFFL)
        }
        return v
    }

    private fun sliceEquals(data: ByteArray, offset: Int, expected: ByteArray): Boolean {
        if (offset + expected.size > data.size) return false
        for (i in expected.indices) {
            if (data[offset + i] != expected[i]) return false
        }
        return true
    }

    private fun readFully(stream: InputStream, buf: ByteArray, off: Int, len: Int) {
        var pos = 0
        while (pos < len) {
            val n = stream.read(buf, off + pos, len - pos)
            if (n < 0) throw EOFException("Unexpected EOF after $pos/$len bytes")
            pos += n
        }
    }

    private fun ByteArray.toHex(): String = joinToString("") { "%02x".format(it.toInt() and 0xFF) }
}
