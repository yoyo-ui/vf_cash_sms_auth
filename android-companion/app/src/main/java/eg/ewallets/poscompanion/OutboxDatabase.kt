package eg.ewallets.poscompanion

import android.content.ContentValues
import android.content.Context
import android.database.sqlite.SQLiteDatabase
import android.database.sqlite.SQLiteOpenHelper

data class OutboxItem(
    val id: Long,
    val sender: String,
    val message: String,
    val maskedPreview: String,
    val status: String,
    val attempts: Int,
    val lastError: String,
    val createdAtMs: Long
)

class OutboxDatabase(context: Context) :
    SQLiteOpenHelper(context.applicationContext, "pos_outbox.db", null, 1) {

    companion object {
        const val STATUS_PENDING = "PENDING"
        const val STATUS_DELIVERED = "DELIVERED"
        const val STATUS_AUTH_ERROR = "AUTH_ERROR"

        @Volatile
        private var instance: OutboxDatabase? = null

        fun getInstance(context: Context): OutboxDatabase {
            return instance ?: synchronized(this) {
                instance ?: OutboxDatabase(context).also { instance = it }
            }
        }
    }

    override fun onCreate(db: SQLiteDatabase) {
        db.execSQL(
            """
            CREATE TABLE outbox_sms (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sender TEXT NOT NULL,
                message TEXT NOT NULL,
                masked_preview TEXT NOT NULL,
                status TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                created_at_ms INTEGER NOT NULL
            )
            """.trimIndent()
        )
        db.execSQL("CREATE INDEX idx_outbox_status_id ON outbox_sms(status, id ASC)")
    }

    override fun onUpgrade(db: SQLiteDatabase, oldVersion: Int, newVersion: Int) {
        // Schema v1
    }

    @Synchronized
    fun enqueue(sender: String, fullMessage: String): Long {
        val db = writableDatabase
        val values = ContentValues().apply {
            put("sender", sender)
            put("message", fullMessage)
            put("masked_preview", WalletFilter.buildMaskedPreview(fullMessage))
            put("status", STATUS_PENDING)
            put("attempts", 0)
            put("last_error", "")
            put("created_at_ms", System.currentTimeMillis())
        }
        val rowId = db.insert("outbox_sms", null, values)
        pruneOldDelivered(db)
        return rowId
    }

    @Synchronized
    fun getPendingFifo(limit: Int = 50): List<OutboxItem> {
        val list = mutableListOf<OutboxItem>()
        readableDatabase.query(
            "outbox_sms",
            null,
            "status = ?",
            arrayOf(STATUS_PENDING),
            null,
            null,
            "id ASC",
            limit.toString()
        ).use { c ->
            while (c.moveToNext()) {
                list.add(readRow(c))
            }
        }
        return list
    }

    @Synchronized
    fun getRecentActivity(limit: Int = 40): List<OutboxItem> {
        val list = mutableListOf<OutboxItem>()
        readableDatabase.query(
            "outbox_sms",
            null,
            null,
            null,
            null,
            null,
            "id DESC",
            limit.toString()
        ).use { c ->
            while (c.moveToNext()) {
                list.add(readRow(c))
            }
        }
        return list
    }

    @Synchronized
    fun countPending(): Int {
        readableDatabase.rawQuery(
            "SELECT COUNT(*) FROM outbox_sms WHERE status IN (?, ?)",
            arrayOf(STATUS_PENDING, STATUS_AUTH_ERROR)
        ).use { c ->
            return if (c.moveToFirst()) c.getInt(0) else 0
        }
    }

    @Synchronized
    fun markDelivered(id: Long) {
        val values = ContentValues().apply {
            put("status", STATUS_DELIVERED)
            put("message", "") // wipe full raw body once delivered; keep only masked_preview for privacy
            put("last_error", "")
        }
        writableDatabase.update("outbox_sms", values, "id = ?", arrayOf(id.toString()))
    }

    @Synchronized
    fun recordAttemptFailure(id: Long, attempts: Int, errorMsg: String, isAuthFailure: Boolean) {
        val values = ContentValues().apply {
            put("status", if (isAuthFailure) STATUS_AUTH_ERROR else STATUS_PENDING)
            put("attempts", attempts)
            put("last_error", errorMsg.take(140))
        }
        writableDatabase.update("outbox_sms", values, "id = ?", arrayOf(id.toString()))
    }

    @Synchronized
    fun resetAuthErrorsToPending(): Int {
        val values = ContentValues().apply {
            put("status", STATUS_PENDING)
            put("last_error", "")
        }
        return writableDatabase.update(
            "outbox_sms",
            values,
            "status = ?",
            arrayOf(STATUS_AUTH_ERROR)
        )
    }

    private fun pruneOldDelivered(db: SQLiteDatabase) {
        db.execSQL(
            """
            DELETE FROM outbox_sms
            WHERE status = '$STATUS_DELIVERED'
              AND id NOT IN (
                  SELECT id FROM outbox_sms ORDER BY id DESC LIMIT 120
              )
            """.trimIndent()
        )
    }

    private fun readRow(c: android.database.Cursor): OutboxItem {
        return OutboxItem(
            id = c.getLong(c.getColumnIndexOrThrow("id")),
            sender = c.getString(c.getColumnIndexOrThrow("sender")),
            message = c.getString(c.getColumnIndexOrThrow("message")),
            maskedPreview = c.getString(c.getColumnIndexOrThrow("masked_preview")),
            status = c.getString(c.getColumnIndexOrThrow("status")),
            attempts = c.getInt(c.getColumnIndexOrThrow("attempts")),
            lastError = c.getString(c.getColumnIndexOrThrow("last_error")),
            createdAtMs = c.getLong(c.getColumnIndexOrThrow("created_at_ms"))
        )
    }
}
