package io.github.undefinedux.stellasoracncensorremover.service

import android.content.Context
import android.content.SharedPreferences

object KeepAlivePreferences {
    private const val PREF_NAME = "proxy_keep_alive_prefs"
    private const val KEY_WAKE_LOCK = "wake_lock_enabled"
    private const val KEY_AUTO_START_BOOT = "auto_start_boot"
    private const val KEY_DESIRED_RUNNING = "desired_running"

    private fun prefs(context: Context): SharedPreferences =
        context.applicationContext.getSharedPreferences(PREF_NAME, Context.MODE_PRIVATE)

    fun isWakeLockEnabled(context: Context): Boolean =
        prefs(context).getBoolean(KEY_WAKE_LOCK, true)

    fun setWakeLockEnabled(context: Context, enabled: Boolean) {
        prefs(context).edit().putBoolean(KEY_WAKE_LOCK, enabled).apply()
    }

    fun isAutoStartOnBootEnabled(context: Context): Boolean =
        prefs(context).getBoolean(KEY_AUTO_START_BOOT, false)

    fun setAutoStartOnBootEnabled(context: Context, enabled: Boolean) {
        prefs(context).edit().putBoolean(KEY_AUTO_START_BOOT, enabled).apply()
    }

    fun isDesiredRunning(context: Context): Boolean =
        prefs(context).getBoolean(KEY_DESIRED_RUNNING, false)

    fun setDesiredRunning(context: Context, running: Boolean) {
        prefs(context).edit().putBoolean(KEY_DESIRED_RUNNING, running).apply()
    }
}
