package io.github.undefinedux.stellasoracncensorremover.ui

import io.github.undefinedux.stellasoracncensorremover.proxy.GameClientConfigJson

data class GameConfigCardUiState(
    val fileName: String = GameClientConfigJson.CONFIG_FILE_NAME,
    val displayPath: String = "",
    val channelLabel: String = "",
    val channelPositive: Boolean = false,
    val statusTagLabel: String = "未配置",
    val statusTagPositive: Boolean = false,
    val statusDetail: String = "",
    val secondaryActionLabel: String = "刷新配置状态",
)

sealed interface PlatformSettingItem {
    val key: String
    val title: String
    val summary: String

    data class Action(
        override val key: String,
        override val title: String,
        override val summary: String,
        val tagText: String,
        val tagPositive: Boolean,
        val onClick: () -> Unit,
    ) : PlatformSettingItem

    data class Toggle(
        override val key: String,
        override val title: String,
        override val summary: String,
        val checked: Boolean,
        val onCheckedChange: (Boolean) -> Unit,
    ) : PlatformSettingItem
}

data class PlatformSettingsSection(
    val title: String,
    val items: List<PlatformSettingItem>,
)

data class PlatformTipsSection(
    val title: String,
    val body: String,
)
