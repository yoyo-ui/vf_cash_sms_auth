package eg.ewallets.poscompanion

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.NetworkRequest
import android.os.Build
import android.os.IBinder
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.launch

class PosForegroundService : Service() {

    private val serviceScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private var networkCallback: ConnectivityManager.NetworkCallback? = null

    override fun onCreate() {
        super.onCreate()
        isRunning = true
        ensureChannel()
        val notification = buildStatusNotification()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(
                NOTIFICATION_ID,
                notification,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC
            )
        } else {
            startForeground(NOTIFICATION_ID, notification)
        }
        registerWifiReconnectTrigger()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_STOP -> {
                stopForeground(STOP_FOREGROUND_REMOVE)
                stopSelf()
                return START_NOT_STICKY
            }
            else -> {
                updateNotification()
                serviceScope.launch {
                    val drained = OutboxFlusher.flushPending(applicationContext)
                    if (!drained) {
                        SyncWorker.enqueueImmediate(applicationContext)
                    }
                    updateNotification()
                }
            }
        }
        return START_STICKY
    }

    override fun onDestroy() {
        isRunning = false
        unregisterWifiReconnectTrigger()
        serviceScope.cancel()
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    private fun registerWifiReconnectTrigger() {
        val cm = getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager ?: return
        val cb = object : ConnectivityManager.NetworkCallback() {
            override fun onAvailable(network: Network) {
                serviceScope.launch {
                    OutboxFlusher.flushPending(applicationContext)
                    updateNotification()
                }
            }
        }
        try {
            val req = NetworkRequest.Builder()
                .addCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
                .build()
            cm.registerNetworkCallback(req, cb)
            networkCallback = cb
        } catch (_: Exception) {
        }
    }

    private fun unregisterWifiReconnectTrigger() {
        val cm = getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager ?: return
        networkCallback?.let {
            try {
                cm.unregisterNetworkCallback(it)
            } catch (_: Exception) {
            }
        }
        networkCallback = null
    }

    private fun ensureChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val channel = NotificationChannel(
                CHANNEL_ID,
                "E-Wallets POS Live Bridge",
                NotificationManager.IMPORTANCE_LOW
            ).apply {
                description = "Keeps the e-wallet SMS receiver active and flushes queued payments over shop Wi-Fi"
                setShowBadge(false)
            }
            val nm = getSystemService(NotificationManager::class.java)
            nm?.createNotificationChannel(channel)
        }
    }

    private fun buildStatusNotification(): Notification {
        val prefs = AppPrefs(this)
        val pending = OutboxDatabase.getInstance(this).countPending()
        val openIntent = Intent(this, MainActivity::class.java)
        val piFlags = PendingIntent.FLAG_UPDATE_CURRENT or
            (if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) PendingIntent.FLAG_IMMUTABLE else 0)
        val contentPi = PendingIntent.getActivity(this, 0, openIntent, piFlags)

        val title = if (pending > 0) {
            "POS Bridge Active • $pending queued for retry"
        } else {
            "POS Bridge Active • ${prefs.deliveredCount} synced"
        }

        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_launcher)
            .setContentTitle(title)
            .setContentText(prefs.lastStatusMessage)
            .setContentIntent(contentPi)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setPriority(NotificationCompat.PRIORITY_LOW)
            .build()
    }

    private fun updateNotification() {
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager ?: return
        nm.notify(NOTIFICATION_ID, buildStatusNotification())
    }

    companion object {
        private const val CHANNEL_ID = "ewallets_pos_bridge_channel"
        private const val NOTIFICATION_ID = 4758
        private const val ACTION_KICK = "eg.ewallets.poscompanion.ACTION_KICK"
        private const val ACTION_STOP = "eg.ewallets.poscompanion.ACTION_STOP"

        @Volatile
        private var isRunning = false

        fun startOrKick(context: Context) {
            val app = context.applicationContext
            val intent = Intent(app, PosForegroundService::class.java).setAction(ACTION_KICK)
            try {
                ContextCompat.startForegroundService(app, intent)
            } catch (_: Exception) {
                SyncWorker.enqueueImmediate(app)
            }
        }

        fun stop(context: Context) {
            val app = context.applicationContext
            if (!isRunning) return
            try {
                app.startService(Intent(app, PosForegroundService::class.java).setAction(ACTION_STOP))
            } catch (_: Exception) {
            }
        }

        fun refreshNotificationIfRunning(context: Context) {
            if (!isRunning) return
            startOrKick(context)
        }
    }
}
