package eg.ewallets.poscompanion

import java.net.URI

data class PairingConfig(
    val serverUrl: String,
    val apiKey: String
)

object WalletFilter {

    val CANONICAL_WALLETS = listOf(
        "VF-CASH",
        "ORANGE CASH",
        "ETISALAT CASH",
        "WE PAY"
    )

    private val ALIAS_TO_CANONICAL = mapOf(
        "VF-CASH" to "VF-CASH",
        "ORANGE CASH" to "ORANGE CASH",
        "ORANGECASH" to "ORANGE CASH",
        "ETISALAT CASH" to "ETISALAT CASH",
        "ETISALATCASH" to "ETISALAT CASH",
        "E-CASH" to "ETISALAT CASH",
        "E& MONEY" to "ETISALAT CASH",
        "E&MONEY" to "ETISALAT CASH",
        "WE PAY" to "WE PAY",
        "WEPAY" to "WE PAY"
    )

    private val NUMERIC_SENDER_REGEX = Regex("^[+\\d\\s\\-()]+$")

    // Never forward OTPs, login codes, PIN resets, or verification codes off the phone
    private val OTP_BLOCK_REGEX = Regex(
        "(?:\\bOTP\\b|verification\\s*code|security\\s*code|secret\\s*code|one[- ]time\\s*password|" +
            "رمز\\s*التفعيل|رمز\\s*التحقق|كود\\s*التحقق|كود\\s*التفعيل|الرقم\\s*السري|كلمة\\s*السر|متشاركش)",
        setOf(RegexOption.IGNORE_CASE)
    )

    // Only forward incoming wallet payment notifications or official balance-inquiry replies
    private val WALLET_CONTENT_REGEX = Regex(
        "(?:استلام|استلمت|إيداع|ايداع|received|added|deposited|" +
            "رصيدك|رصيد\\s*محفظتك|رصيد\\s*حسابك|balance\\s+is)",
        setOf(RegexOption.IGNORE_CASE)
    )

    fun resolveCanonicalWallet(
        rawSender: String?,
        enabledWallets: Set<String>,
        extraSendersCsv: String = ""
    ): String? {
        val cleaned = rawSender?.trim()?.uppercase() ?: return null
        if (cleaned.isEmpty() || NUMERIC_SENDER_REGEX.matches(cleaned)) {
            return null
        }

        val canonical = ALIAS_TO_CANONICAL[cleaned]
        if (canonical != null) {
            return if (enabledWallets.contains(canonical)) canonical else null
        }

        val extras = extraSendersCsv
            .split(",")
            .map { it.trim().uppercase() }
            .filter { it.isNotEmpty() && !NUMERIC_SENDER_REGEX.matches(it) }
            .toSet()

        return if (extras.contains(cleaned)) cleaned else null
    }

    fun isSafeWalletBody(messageBody: String?): Boolean {
        val body = messageBody?.trim() ?: return false
        if (body.isEmpty()) return false
        if (OTP_BLOCK_REGEX.containsMatchIn(body)) return false
        return WALLET_CONTENT_REGEX.containsMatchIn(body)
    }

    fun buildMaskedPreview(messageBody: String): String {
        val compact = messageBody.replace(Regex("\\s+"), " ").trim()
        val maskedPhones = compact.replace(Regex("(?:\\+?20|0020)?(0?1[0125]\\d{8})")) { m ->
            val d = m.groupValues[1].let { if (it.startsWith("0")) it else "0$it" }
            if (d.length >= 7) d.take(3) + "****" + d.takeLast(4) else "****"
        }
        return if (maskedPhones.length > 96) maskedPhones.take(96) + "…" else maskedPhones
    }

    /**
     * Enforces transport security:
     * - https:// is allowed on any valid host.
     * - http:// is ONLY allowed on private RFC-1918 LAN addresses (192.168.x.x, 10.x.x.x, 172.16-31.x.x, localhost, .local)
     *   so the API key is never transmitted in cleartext over the public internet.
     */
    fun isAllowedEndpointUrl(rawUrl: String?): Boolean {
        val trimmed = rawUrl?.trim() ?: return false
        if (trimmed.isEmpty()) return false
        val uri = try {
            URI(trimmed)
        } catch (_: Exception) {
            return false
        }
        val scheme = uri.scheme?.lowercase() ?: return false
        val host = uri.host?.lowercase() ?: return false
        if (host.isEmpty()) return false

        if (scheme == "https") return true
        if (scheme != "http") return false

        return isPrivateLanHost(host)
    }

    fun isPrivateLanHost(host: String): Boolean {
        val h = host.trim().lowercase()
        if (h == "localhost" || h == "127.0.0.1" || h.endsWith(".local") || h.endsWith(".lan")) {
            return true
        }
        val parts = h.split(".")
        if (parts.size == 4 && parts.all { it.toIntOrNull() in 0..255 }) {
            val a = parts[0].toInt()
            val b = parts[1].toInt()
            if (a == 10) return true
            if (a == 192 && b == 168) return true
            if (a == 172 && b in 16..31) return true
            if (a == 127) return true
        }
        return false
    }

    /**
     * Parses desktop POS pairing URI:
     *   ewpos://pair?url=http://192.168.1.15:5000/vfcash&key=0123456789abcdef...
     */
    fun parsePairingCode(rawInput: String?): PairingConfig? {
        val text = rawInput?.trim() ?: return null
        if (!text.startsWith("ewpos://", ignoreCase = true)) return null
        return try {
            val qIndex = text.indexOf('?')
            if (qIndex < 0) return null
            val query = text.substring(qIndex + 1)
            var url = ""
            var key = ""
            for (pair in query.split("&")) {
                val eq = pair.indexOf('=')
                if (eq <= 0) continue
                val k = java.net.URLDecoder.decode(pair.substring(0, eq), "UTF-8").lowercase()
                val v = java.net.URLDecoder.decode(pair.substring(eq + 1), "UTF-8").trim()
                if (k == "url") url = v
                if (k == "key") key = v
            }
            if (url.isNotEmpty() && key.isNotEmpty()) PairingConfig(normalizeEndpointUrl(url), key) else null
        } catch (_: Exception) {
            null
        }
    }

    fun normalizeEndpointUrl(rawUrl: String): String {
        val t = rawUrl.trim().trimEnd('/')
        if (t.isEmpty()) return ""
        return if (t.endsWith("/vfcash", ignoreCase = true)) t else "$t/vfcash"
    }

    fun derivePingUrl(vfcashUrl: String): String {
        val norm = normalizeEndpointUrl(vfcashUrl)
        return if (norm.isEmpty()) "" else "$norm/ping"
    }
}
