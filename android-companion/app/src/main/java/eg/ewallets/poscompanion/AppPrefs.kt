package eg.ewallets.poscompanion

import android.content.Context
import android.content.SharedPreferences
import androidx.security.crypto.EncryptedSharedPreferences
import androidx.security.crypto.MasterKey

class AppPrefs(context: Context) {

    private val prefs: SharedPreferences = createSecurePrefs(context.applicationContext)

    private fun createSecurePrefs(appContext: Context): SharedPreferences {
        return try {
            val masterKey = MasterKey.Builder(appContext)
                .setKeyScheme(MasterKey.KeyScheme.AES256_GCM)
                .build()
            EncryptedSharedPreferences.create(
                appContext,
                "ewallets_pos_secure_prefs",
                masterKey,
                EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
                EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM
            )
        } catch (_: Exception) {
            appContext.getSharedPreferences("ewallets_pos_fallback_prefs", Context.MODE_PRIVATE)
        }
    }

    var serverUrl: String
        get() = prefs.getString("server_url", "http://192.168.1.10:5000/vfcash") ?: ""
        set(value) = prefs.edit().putString("server_url", WalletFilter.normalizeEndpointUrl(value)).apply()

    var apiKey: String
        get() = prefs.getString("api_key", "") ?: ""
        set(value) = prefs.edit().putString("api_key", value.trim()).apply()

    var bridgeEnabled: Boolean
        get() = prefs.getBoolean("bridge_enabled", false)
        set(value) = prefs.edit().putBoolean("bridge_enabled", value).apply()

    var enabledWallets: Set<String>
        get() = prefs.getStringSet("enabled_wallets", WalletFilter.CANONICAL_WALLETS.toSet())
            ?: WalletFilter.CANONICAL_WALLETS.toSet()
        set(value) = prefs.edit().putStringSet("enabled_wallets", value).apply()

    var extraSenders: String
        get() = prefs.getString("extra_senders", "") ?: ""
        set(value) = prefs.edit().putString("extra_senders", value.trim()).apply()

    var deliveredCount: Int
        get() = prefs.getInt("delivered_count", 0)
        set(value) = prefs.edit().putInt("delivered_count", value).apply()

    var blockedCount: Int
        get() = prefs.getInt("blocked_count", 0)
        set(value) = prefs.edit().putInt("blocked_count", value).apply()

    var lastStatusMessage: String
        get() = prefs.getString("last_status", "Ready to pair with Desktop POS") ?: ""
        set(value) = prefs.edit().putString("last_status", value).apply()

    fun incrementDelivered() {
        deliveredCount += 1
    }

    fun incrementBlocked() {
        blockedCount += 1
    }
}
