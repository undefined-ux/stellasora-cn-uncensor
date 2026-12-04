package io.github.undefinedux.stellasoracncensorremover

import io.github.undefinedux.stellasoracncensorremover.proxy.GameClientConfigManager
import io.github.undefinedux.stellasoracncensorremover.shizuku.GameConfigUserService
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class AndroidConfigSecurityTest {

    @Test
    fun shizukuUserService_onlyAllowsStellaSoraClientConfigPath() {
        assertEquals(
            GameClientConfigManager.CONFIG_FILE_PATH,
            GameConfigUserService.validateAllowedConfigPath(GameClientConfigManager.DISPLAY_CONFIG_PATH)?.path,
        )
        assertEquals(
            GameClientConfigManager.CONFIG_FILE_PATH,
            GameConfigUserService.validateAllowedConfigPath(GameClientConfigManager.CONFIG_FILE_PATH)?.path,
        )
        assertNull(GameConfigUserService.validateAllowedConfigPath("/etc/hosts"))
        assertNull(GameConfigUserService.validateAllowedConfigPath("/sdcard/Android/data/other.pkg/files/client_config.ini"))
        assertNull(GameConfigUserService.validateAllowedConfigPath("/tmp/not_allowed.ini"))
    }
}
