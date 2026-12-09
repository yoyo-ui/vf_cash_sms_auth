package eg.ewallets.poscompanion

import android.os.Build
import org.json.JSONObject
import java.io.OutputStreamWriter
import java.net.HttpURLConnection
import java.net.URL

sealed class DeliveryOutcome {
    object Delivered : DeliveryOutcome()
    data class AuthRejected(val detail: String) : DeliveryOutcome()
    data class TransientFailure(val detail: String) : DeliveryOutcome()
}

object PosHttpClient {

    private const val CONNECT_TIMEOUT_MS = 7000
    private const val READ_TIMEOUT_MS = 10000

    fun sendSmsToPos(serverUrl: String, apiKey: String, sender: String, message: String): DeliveryOutcome {
        val normalizedUrl = WalletFilter.normalizeEndpointUrl(serverUrl)
        if (!WalletFilter.isAllowedEndpointUrl(normalizedUrl)) {
            return DeliveryOutcome.AuthRejected("Blocked unsafe URL: HTTP is only allowed on private LAN IPs (use HTTPS otherwise)")
        }
        if (apiKey.isBlank()) {
            return DeliveryOutcome.AuthRejected("Missing API Key")
        }

        val payload = JSONObject().apply {
            put("key", apiKey)
            put("sender", sender)
            put("message", message)
        }
        return postJson(normalizedUrl, payload)
    }

    fun pingPos(serverUrl: String, apiKey: String): DeliveryOutcome {
        val normalizedUrl = WalletFilter.normalizeEndpointUrl(serverUrl)
        if (!WalletFilter.isAllowedEndpointUrl(normalizedUrl)) {
            return DeliveryOutcome.AuthRejected("Unsafe URL: use a local Wi-Fi IP (192.168.x.x / 10.x.x.x) or HTTPS")
        }
        if (apiKey.isBlank()) {
            return DeliveryOutcome.AuthRejected("Enter or paste your Desktop POS API Key first")
        }

        val pingUrl = WalletFilter.derivePingUrl(normalizedUrl)
        val payload = JSONObject().apply {
            put("key", apiKey)
            put("device", "${Build.MANUFACTURER} ${Build.MODEL}")
        }
        return postJson(pingUrl, payload)
    }

    private fun postJson(targetUrl: String, payload: JSONObject): DeliveryOutcome {
        var conn: HttpURLConnection? = null
        return try {
            conn = (URL(targetUrl).openConnection() as HttpURLConnection).apply {
                requestMethod = "POST"
                connectTimeout = CONNECT_TIMEOUT_MS
                readTimeout = READ_TIMEOUT_MS
                doOutput = true
                useCaches = false
                setRequestProperty("Content-Type", "application/json; charset=utf-8")
                setRequestProperty("Accept", "application/json, text/plain")
            }

            OutputStreamWriter(conn.outputStream, Charsets.UTF_8).use { writer ->
                writer.write(payload.toString())
                writer.flush()
            }

            val code = conn.responseCode
            when (code) {
                in 200..299 -> DeliveryOutcome.Delivered
                401 -> DeliveryOutcome.AuthRejected("401 Unauthorized — API Key does not match Desktop POS")
                400 -> DeliveryOutcome.AuthRejected("400 Bad Request rejected by Desktop POS")
                429 -> DeliveryOutcome.TransientFailure("429 Rate limited by POS (wait 5 min)")
                503 -> DeliveryOutcome.TransientFailure("503 POS listener is STOPPED — click 'Start System' on PC")
                else -> DeliveryOutcome.TransientFailure("HTTP $code from POS")
            }
        } catch (e: Exception) {
            DeliveryOutcome.TransientFailure("${e.javaClass.simpleName}: ${e.message ?: "Network unreachable"}")
        } finally {
            try {
                conn?.disconnect()
            } catch (_: Exception) {
            }
        }
    }
}
