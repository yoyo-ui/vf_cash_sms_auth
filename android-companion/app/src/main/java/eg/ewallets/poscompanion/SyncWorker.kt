package eg.ewallets.poscompanion

import android.content.Context
import android.content.Intent
import androidx.work.BackoffPolicy
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import java.util.concurrent.TimeUnit

object OutboxFlusher {
    const val ACTION_UI_REFRESH = "eg.ewallets.poscompanion.ACTION_UI_REFRESH"
    private val flushMutex = Mutex()

    /**
     * Flushes pending wallet SMS messages in strict FIFO order so per-wallet balance continuity
     * on the Desktop POS always receives consecutive payments in exact chronological order.
     * Returns true if queue is completely drained, false if transient retry is still needed.
     */
    suspend fun flushPending(context: Context): Boolean = flushMutex.withLock {
        withContext(Dispatchers.IO) {
            val appContext = context.applicationContext
            val prefs = AppPrefs(appContext)
            val db = OutboxDatabase.getInstance(appContext)
            val pending = db.getPendingFifo(limit = 50)
            if (pending.isEmpty()) {
                notifyUi(appContext)
                return@withContext true
            }

            val url = prefs.serverUrl
            val key = prefs.apiKey

            for (item in pending) {
                when (val outcome = PosHttpClient.sendSmsToPos(url, key, item.sender, item.message)) {
                    is DeliveryOutcome.Delivered -> {
                        db.markDelivered(item.id)
                        prefs.incrementDelivered()
                        prefs.lastStatusMessage = "Synced ${item.sender} (#${item.id})"
                        notifyUi(appContext)
                    }
                    is DeliveryOutcome.AuthRejected -> {
                        // Stop flushing immediately on 401 so we never trigger the POS 5-attempt IP ban
                        db.recordAttemptFailure(item.id, item.attempts + 1, outcome.detail, isAuthFailure = true)
                        prefs.lastStatusMessage = outcome.detail
                        notifyUi(appContext)
                        return@withContext true
                    }
                    is DeliveryOutcome.TransientFailure -> {
                        // Preserve strict FIFO ordering: stop here and retry when Wi-Fi / POS comes back online
                        db.recordAttemptFailure(item.id, item.attempts + 1, outcome.detail, isAuthFailure = false)
                        prefs.lastStatusMessage = "Queued (retrying): ${outcome.detail}"
                        notifyUi(appContext)
                        return@withContext false
                    }
                }
            }
            true
        }
    }

    private fun notifyUi(context: Context) {
        context.sendBroadcast(Intent(ACTION_UI_REFRESH).setPackage(context.packageName))
        PosForegroundService.refreshNotificationIfRunning(context)
    }
}

class SyncWorker(appContext: Context, params: WorkerParameters) : CoroutineWorker(appContext, params) {

    override suspend fun doWork(): Result {
        val allDrained = OutboxFlusher.flushPending(applicationContext)
        return if (allDrained) Result.success() else Result.retry()
    }

    companion object {
        private const val UNIQUE_WORK_NAME = "pos_outbox_fifo_sync"

        fun enqueueImmediate(context: Context) {
            val constraints = Constraints.Builder()
                .setRequiredNetworkType(NetworkType.CONNECTED)
                .build()

            val request = OneTimeWorkRequestBuilder<SyncWorker>()
                .setConstraints(constraints)
                .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 15, TimeUnit.SECONDS)
                .build()

            WorkManager.getInstance(context.applicationContext)
                .enqueueUniqueWork(UNIQUE_WORK_NAME, ExistingWorkPolicy.KEEP, request)
        }
    }
}
