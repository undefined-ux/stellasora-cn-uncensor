package io.github.undefinedux.stellasoracncensorremover.proxy

import java.io.File
import java.io.InputStream

data class LocalAssetPayload(
    val size: Long,
    val openStream: () -> InputStream,
)

interface ProxyRouteStore {
    val routesByFilename: Map<String, ProxyRouteEntry>
    val meta: Map<String, String>
    val cacheDir: File?
    fun openLocalAsset(entry: ProxyRouteEntry): LocalAssetPayload?
    fun openDeltaPatch(entry: ProxyRouteEntry): InputStream?
}

class InMemoryProxyRouteStore(
    override val routesByFilename: Map<String, ProxyRouteEntry>,
    private val localBytes: Map<String, ByteArray> = emptyMap(),
    private val deltaBytes: Map<String, ByteArray> = emptyMap(),
    override val cacheDir: File? = null,
    override val meta: Map<String, String> = emptyMap(),
) : ProxyRouteStore {
    override fun openLocalAsset(entry: ProxyRouteEntry): LocalAssetPayload? {
        val bytes = localBytes[entry.proxyTarget] ?: localBytes[entry.filename] ?: return null
        return LocalAssetPayload(size = bytes.size.toLong()) { bytes.inputStream() }
    }

    override fun openDeltaPatch(entry: ProxyRouteEntry): InputStream? {
        val bytes = deltaBytes[entry.proxyTarget] ?: deltaBytes[entry.filename] ?: return null
        return bytes.inputStream()
    }
}
