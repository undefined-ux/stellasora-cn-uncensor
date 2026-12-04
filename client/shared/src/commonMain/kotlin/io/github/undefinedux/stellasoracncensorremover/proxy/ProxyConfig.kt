package io.github.undefinedux.stellasoracncensorremover.proxy

data class ProxyConfig(
    val bindHost: String = DEFAULT_BIND_HOST,
    val bindPort: Int = DEFAULT_BIND_PORT,
    val mountPath: String = DEFAULT_MOUNT_PATH,
    val upstreamBaseUrl: String = DEFAULT_UPSTREAM_BASE_URL,
    val defaultPlatform: CdnPlatform = CdnPlatform.ANDROID,
) {
    val localBaseUrl: String
        get() = "http://$bindHost:$bindPort$normalizedMountPath"

    val localPatternUrl: String
        get() = "$localBaseUrl/*"

    val upstreamPatternUrl: String
        get() = "$normalizedUpstreamBaseUrl/*"

    val normalizedMountPath: String
        get() {
            val trimmed = mountPath.trim().trimEnd('/')
            return if (trimmed.isEmpty() || trimmed.startsWith("/")) trimmed else "/$trimmed"
        }

    val normalizedUpstreamBaseUrl: String
        get() = upstreamBaseUrl.trim().trimEnd('/')

    companion object {
        const val DEFAULT_BIND_HOST = "127.0.0.1"
        const val DEFAULT_BIND_PORT = 5123
        const val DEFAULT_MOUNT_PATH = ""
        const val DEFAULT_UPSTREAM_BASE_URL = "https://nova-static.stargazer-games.com"
    }
}
