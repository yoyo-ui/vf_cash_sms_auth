package eg.ewallets.poscompanion

import android.Manifest
import android.annotation.SuppressLint
import android.content.BroadcastReceiver
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.PowerManager
import android.provider.Settings
import android.text.InputType
import android.view.View
import android.widget.Button
import android.widget.CheckBox
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity
import androidx.appcompat.widget.SwitchCompat
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat
import com.journeyapps.barcodescanner.ScanContract
import com.journeyapps.barcodescanner.ScanOptions
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

class MainActivity : AppCompatActivity() {

    private val uiScope = CoroutineScope(SupervisorJob() + Dispatchers.Main)
    private lateinit var prefs: AppPrefs
    private lateinit var db: OutboxDatabase

    private lateinit var statusPill: TextView
    private lateinit var permissionCard: LinearLayout
    private lateinit var permissionSummary: TextView
    private lateinit var grantSmsBtn: Button
    private lateinit var batteryBtn: Button

    private lateinit var bridgeSwitch: SwitchCompat
    private lateinit var urlInput: EditText
    private lateinit var keyInput: EditText
    private lateinit var toggleKeyBtn: Button
    private lateinit var connectionFeedback: TextView

    private lateinit var cbVf: CheckBox
    private lateinit var cbOrange: CheckBox
    private lateinit var cbEtisalat: CheckBox
    private lateinit var cbWe: CheckBox

    private lateinit var kpiSynced: TextView
    private lateinit var kpiQueued: TextView
    private lateinit var kpiBlocked: TextView
    private lateinit var activityLogText: TextView

    private var keyVisible = false

    private val qrScanLauncher = registerForActivityResult(ScanContract()) { result ->
        val c = result.contents
        if (c.isNullOrBlank()) {
            setFeedback("QR scan cancelled.", isError = true)
        } else if (!applyPairingString(c)) {
            setFeedback("Not an E-Wallets POS pairing QR. On the PC open Settings → Pair Phone (QR).", isError = true)
        }
    }

    private val refreshReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context?, intent: Intent?) {
            refreshDashboardState()
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)

        prefs = AppPrefs(this)
        db = OutboxDatabase.getInstance(this)

        bindViews()
        loadSavedSettingsIntoViews()
        handleDeepLinkIntent(intent)
        refreshDashboardState()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        handleDeepLinkIntent(intent)
    }

    override fun onResume() {
        super.onResume()
        val filter = IntentFilter(OutboxFlusher.ACTION_UI_REFRESH)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            registerReceiver(refreshReceiver, filter, Context.RECEIVER_NOT_EXPORTED)
        } else {
            @Suppress("UnspecifiedRegisterReceiverFlag")
            registerReceiver(refreshReceiver, filter)
        }
        refreshPermissionBanner()
        refreshDashboardState()
    }

    override fun onPause() {
        try {
            unregisterReceiver(refreshReceiver)
        } catch (_: Exception) {
        }
        super.onPause()
    }

    override fun onDestroy() {
        uiScope.cancel()
        super.onDestroy()
    }

    private fun bindViews() {
        statusPill = findViewById(R.id.statusPill)
        permissionCard = findViewById(R.id.permissionCard)
        permissionSummary = findViewById(R.id.permissionSummary)
        grantSmsBtn = findViewById(R.id.btnGrantSms)
        batteryBtn = findViewById(R.id.btnBatteryOpt)

        bridgeSwitch = findViewById(R.id.switchBridgeActive)
        urlInput = findViewById(R.id.inputServerUrl)
        keyInput = findViewById(R.id.inputApiKey)
        toggleKeyBtn = findViewById(R.id.btnToggleKey)
        connectionFeedback = findViewById(R.id.txtConnectionFeedback)

        cbVf = findViewById(R.id.cbWalletVf)
        cbOrange = findViewById(R.id.cbWalletOrange)
        cbEtisalat = findViewById(R.id.cbWalletEtisalat)
        cbWe = findViewById(R.id.cbWalletWe)

        kpiSynced = findViewById(R.id.txtKpiSynced)
        kpiQueued = findViewById(R.id.txtKpiQueued)
        kpiBlocked = findViewById(R.id.txtKpiBlocked)
        activityLogText = findViewById(R.id.txtActivityFeed)

        grantSmsBtn.setOnClickListener { requestSmsAndNotificationPermissions() }
        batteryBtn.setOnClickListener { requestUnrestrictedBattery() }

        findViewById<Button>(R.id.btnScanQr).setOnClickListener { launchQrScanner() }
        findViewById<Button>(R.id.btnPastePairing).setOnClickListener { pastePairingFromClipboard() }
        toggleKeyBtn.setOnClickListener { toggleApiKeyVisibility() }
        findViewById<Button>(R.id.btnSaveAndPing).setOnClickListener { saveConfigAndPingPos() }
        findViewById<Button>(R.id.btnRetryQueue).setOnClickListener { retryQueuedNow() }

        bridgeSwitch.setOnCheckedChangeListener { _, isChecked ->
            if (isChecked && !hasSmsPermission()) {
                bridgeSwitch.isChecked = false
                requestSmsAndNotificationPermissions()
                Toast.makeText(this, "Grant SMS permission first so wallet messages can be read.", Toast.LENGTH_LONG).show()
                return@setOnCheckedChangeListener
            }
            saveCurrentFormToPrefs()
            prefs.bridgeEnabled = isChecked
            if (isChecked) {
                PosForegroundService.startOrKick(this)
                SyncWorker.enqueueImmediate(this)
            } else {
                PosForegroundService.stop(this)
            }
            refreshDashboardState()
        }

        val walletListener = View.OnClickListener { saveCurrentFormToPrefs() }
        cbVf.setOnClickListener(walletListener)
        cbOrange.setOnClickListener(walletListener)
        cbEtisalat.setOnClickListener(walletListener)
        cbWe.setOnClickListener(walletListener)
    }

    private fun loadSavedSettingsIntoViews() {
        urlInput.setText(prefs.serverUrl)
        keyInput.setText(prefs.apiKey)
        val enabled = prefs.enabledWallets
        cbVf.isChecked = enabled.contains("VF-CASH")
        cbOrange.isChecked = enabled.contains("ORANGE CASH")
        cbEtisalat.isChecked = enabled.contains("ETISALAT CASH")
        cbWe.isChecked = enabled.contains("WE PAY")
        bridgeSwitch.isChecked = prefs.bridgeEnabled && hasSmsPermission()
    }

    private fun saveCurrentFormToPrefs() {
        prefs.serverUrl = urlInput.text?.toString() ?: ""
        prefs.apiKey = keyInput.text?.toString() ?: ""
        val selected = mutableSetOf<String>()
        if (cbVf.isChecked) selected.add("VF-CASH")
        if (cbOrange.isChecked) selected.add("ORANGE CASH")
        if (cbEtisalat.isChecked) selected.add("ETISALAT CASH")
        if (cbWe.isChecked) selected.add("WE PAY")
        if (selected.isEmpty()) {
            selected.add("VF-CASH")
            cbVf.isChecked = true
        }
        prefs.enabledWallets = selected
    }

    private fun handleDeepLinkIntent(intent: Intent?) {
        val dataStr = intent?.dataString ?: return
        applyPairingString(dataStr)
    }

    private fun launchQrScanner() {
        val options = ScanOptions()
            .setDesiredBarcodeFormats(ScanOptions.QR_CODE)
            .setPrompt("Point the camera at the QR code on the Desktop POS")
            .setBeepEnabled(false)
            .setOrientationLocked(false)
        qrScanLauncher.launch(options)
    }

    private fun pastePairingFromClipboard() {
        val cm = getSystemService(Context.CLIPBOARD_SERVICE) as? ClipboardManager
        val clipText = cm?.primaryClip?.getItemAt(0)?.coerceToText(this)?.toString()?.trim()
        if (clipText.isNullOrEmpty()) {
            setFeedback("Clipboard is empty. Tap 'Scan QR from PC' or click 'Copy Pairing Code' in Desktop POS Settings.", isError = true)
            return
        }
        if (!applyPairingString(clipText)) {
            setFeedback("Clipboard does not contain an ewpos://pair?... code.", isError = true)
        }
    }

    private fun applyPairingString(raw: String): Boolean {
        val parsed = WalletFilter.parsePairingCode(raw) ?: return false
        urlInput.setText(parsed.serverUrl)
        keyInput.setText(parsed.apiKey)
        saveCurrentFormToPrefs()
        db.resetAuthErrorsToPending()
        setFeedback("Paired URL & API Key loaded! Testing connection to Desktop POS…", isError = false)
        saveConfigAndPingPos()
        return true
    }

    private fun toggleApiKeyVisibility() {
        keyVisible = !keyVisible
        keyInput.inputType = if (keyVisible) {
            InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_VISIBLE_PASSWORD
        } else {
            InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
        }
        keyInput.setSelection(keyInput.text?.length ?: 0)
        toggleKeyBtn.text = if (keyVisible) "Hide" else "Show"
    }

    private fun saveConfigAndPingPos() {
        saveCurrentFormToPrefs()
        val url = prefs.serverUrl
        val key = prefs.apiKey

        if (!WalletFilter.isAllowedEndpointUrl(url)) {
            setFeedback("Blocked: HTTP is only allowed on private Wi-Fi IPs (192.168.x.x / 10.x.x.x). Use HTTPS otherwise.", isError = true)
            return
        }
        if (key.isBlank()) {
            setFeedback("Please paste your Pairing Code or enter the API Key from Desktop POS Settings.", isError = true)
            return
        }

        setFeedback("Connecting to $url …", isError = false)
        uiScope.launch {
            val outcome = withContext(Dispatchers.IO) {
                PosHttpClient.pingPos(url, key)
            }
            when (outcome) {
                is DeliveryOutcome.Delivered -> {
                    db.resetAuthErrorsToPending()
                    prefs.lastStatusMessage = "Connected to Desktop POS"
                    setFeedback("✓ Connected to Desktop POS! Ready to forward wallet payments.", isError = false)
                    if (prefs.bridgeEnabled) {
                        PosForegroundService.startOrKick(this@MainActivity)
                    }
                }
                is DeliveryOutcome.AuthRejected -> {
                    setFeedback("✗ ${outcome.detail}", isError = true)
                }
                is DeliveryOutcome.TransientFailure -> {
                    setFeedback("⚠ ${outcome.detail}", isError = true)
                }
            }
            refreshDashboardState()
        }
    }

    private fun retryQueuedNow() {
        saveCurrentFormToPrefs()
        db.resetAuthErrorsToPending()
        setFeedback("Flushing queued wallet messages in FIFO order…", isError = false)
        uiScope.launch {
            val drained = OutboxFlusher.flushPending(this@MainActivity)
            refreshDashboardState()
            if (drained && db.countPending() == 0) {
                setFeedback("✓ All queued wallet messages delivered!", isError = false)
            } else {
                setFeedback("Some items remain queued (${prefs.lastStatusMessage}). Will auto-retry.", isError = true)
                SyncWorker.enqueueImmediate(this@MainActivity)
            }
        }
    }

    private fun setFeedback(msg: String, isError: Boolean) {
        connectionFeedback.text = msg
        connectionFeedback.setTextColor(
            ContextCompat.getColor(
                this,
                if (isError) R.color.pos_danger_fg else R.color.pos_success_fg
            )
        )
    }

    private fun hasSmsPermission(): Boolean {
        return ContextCompat.checkSelfPermission(this, Manifest.permission.RECEIVE_SMS) ==
            PackageManager.PERMISSION_GRANTED
    }

    private fun isIgnoringBatteryOptimizations(): Boolean {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.M) return true
        val pm = getSystemService(Context.POWER_SERVICE) as? PowerManager ?: return true
        return pm.isIgnoringBatteryOptimizations(packageName)
    }

    private fun requestSmsAndNotificationPermissions() {
        val perms = mutableListOf(Manifest.permission.RECEIVE_SMS)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            perms.add(Manifest.permission.POST_NOTIFICATIONS)
        }
        ActivityCompat.requestPermissions(this, perms.toTypedArray(), 101)
    }

    @SuppressLint("BatteryLife")
    private fun requestUnrestrictedBattery() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M && !isIgnoringBatteryOptimizations()) {
            try {
                val intent = Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS).apply {
                    data = Uri.parse("package:$packageName")
                }
                startActivity(intent)
            } catch (_: Exception) {
                startActivity(Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS))
            }
        }
    }

    override fun onRequestPermissionsResult(
        requestCode: Int,
        permissions: Array<out String>,
        grantResults: IntArray
    ) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        refreshPermissionBanner()
        refreshDashboardState()
    }

    private fun refreshPermissionBanner() {
        val smsOk = hasSmsPermission()
        val battOk = isIgnoringBatteryOptimizations()

        if (smsOk && battOk) {
            permissionCard.visibility = View.GONE
            return
        }

        permissionCard.visibility = View.VISIBLE
        grantSmsBtn.visibility = if (smsOk) View.GONE else View.VISIBLE
        batteryBtn.visibility = if (battOk) View.GONE else View.VISIBLE

        permissionSummary.text = when {
            !smsOk && !battOk -> "Required: Grant SMS receive permission and allow unrestricted background battery so Android never misses a payment."
            !smsOk -> "Required: Grant SMS receive permission so wallet payment notifications can be captured."
            else -> "Recommended: Disable battery optimization so Xiaomi/Samsung/Oppo will not pause the bridge while the screen is off."
        }
    }

    private fun refreshDashboardState() {
        val active = prefs.bridgeEnabled && hasSmsPermission()
        val pendingCount = db.countPending()

        if (active) {
            statusPill.text = if (pendingCount > 0) "● ACTIVE ($pendingCount QUEUED)" else "● ACTIVE"
            statusPill.setTextColor(ContextCompat.getColor(this, R.color.pos_success_fg))
            statusPill.setBackgroundResource(R.drawable.bg_status_active)
        } else {
            statusPill.text = "● PAUSED"
            statusPill.setTextColor(ContextCompat.getColor(this, R.color.pos_danger_fg))
            statusPill.setBackgroundResource(R.drawable.bg_status_paused)
        }

        kpiSynced.text = prefs.deliveredCount.toString()
        kpiQueued.text = pendingCount.toString()
        kpiBlocked.text = prefs.blockedCount.toString()

        val recent = db.getRecentActivity(limit = 25)
        if (recent.isEmpty()) {
            activityLogText.text = "No wallet SMS messages received yet.\nOnly official VF-Cash, Orange Cash, Etisalat Cash, and WE Pay messages are captured; personal SMS & OTPs are ignored on-device."
        } else {
            val fmt = SimpleDateFormat("HH:mm:ss", Locale.US)
            val lines = recent.joinToString("\n\n") { item ->
                val timeStr = fmt.format(Date(item.createdAtMs))
                val badge = when (item.status) {
                    OutboxDatabase.STATUS_DELIVERED -> "[✓ SENT]"
                    OutboxDatabase.STATUS_AUTH_ERROR -> "[✗ KEY ERR]"
                    else -> "[↻ QUEUED #${item.attempts}]"
                }
                val errSuffix = if (item.lastError.isNotEmpty()) "\n   ↳ ${item.lastError}" else ""
                "$timeStr  $badge  ${item.sender}\n   ${item.maskedPreview}$errSuffix"
            }
            activityLogText.text = lines
        }
    }
}
