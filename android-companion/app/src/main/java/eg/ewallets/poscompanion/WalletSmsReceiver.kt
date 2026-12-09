package eg.ewallets.poscompanion

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.provider.Telephony

class WalletSmsReceiver : BroadcastReceiver() {

    override fun onReceive(context: Context, intent: Intent?) {
        if (intent?.action != Telephony.Sms.Intents.SMS_RECEIVED_ACTION) return

        val prefs = AppPrefs(context)
        if (!prefs.bridgeEnabled) return

        val parts = Telephony.Sms.Intents.getMessagesFromIntent(intent)
        if (parts.isNullOrEmpty()) return

        // Group multi-part UCS-2 Arabic SMS segments by originating address so 4-part VF-Cash SMS stays intact
        val grouped = linkedMapOf<String, StringBuilder>()
        for (sms in parts) {
            val sender = sms?.displayOriginatingAddress ?: sms?.originatingAddress ?: continue
            val body = sms.displayMessageBody ?: sms.messageBody ?: ""
            grouped.getOrPut(sender) { StringBuilder() }.append(body)
        }

        var enqueuedAny = false
        val enabled = prefs.enabledWallets
        val extra = prefs.extraSenders

        for ((rawSender, fullBodyBuilder) in grouped) {
            val fullBody = fullBodyBuilder.toString().trim()
            val canonicalWallet = WalletFilter.resolveCanonicalWallet(rawSender, enabled, extra)
            if (canonicalWallet == null || !WalletFilter.isSafeWalletBody(fullBody)) {
                prefs.incrementBlocked()
                continue
            }

            OutboxDatabase.getInstance(context).enqueue(canonicalWallet, fullBody)
            enqueuedAny = true
        }

        if (enqueuedAny) {
            PosForegroundService.startOrKick(context)
            SyncWorker.enqueueImmediate(context)
        } else {
            context.sendBroadcast(
                Intent(OutboxFlusher.ACTION_UI_REFRESH).setPackage(context.packageName)
            )
        }
    }
}

class BootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent?) {
        val action = intent?.action ?: return
        if (action == Intent.ACTION_BOOT_COMPLETED || action == Intent.ACTION_MY_PACKAGE_REPLACED) {
            val prefs = AppPrefs(context)
            if (prefs.bridgeEnabled) {
                PosForegroundService.startOrKick(context)
                SyncWorker.enqueueImmediate(context)
            }
        }
    }
}
