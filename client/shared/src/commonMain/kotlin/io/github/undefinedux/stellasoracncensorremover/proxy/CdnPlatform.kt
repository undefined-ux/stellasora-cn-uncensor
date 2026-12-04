package io.github.undefinedux.stellasoracncensorremover.proxy

enum class CdnPlatform(
    val code: String,
    val mainManifest: String,
    val addManifest: String,
    val displayName: String,
) {
    ANDROID("and", "ss_and.mani", "ss_and_add.mani", "Android"),
    WINDOWS("win", "ss_win.mani", "ss_win_add.mani", "Windows");

    val metaPath: String
        get() = "/meta/$code.html"

    val resourcePrefix: String
        get() = "/res/$code"

    companion object {
        fun fromCode(code: String): CdnPlatform? =
            entries.firstOrNull { it.code.equals(code, ignoreCase = true) }
    }
}
