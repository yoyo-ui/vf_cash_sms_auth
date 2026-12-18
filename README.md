# E-Wallets Unified POS (Windows 7–11)

كاشير يقرأ رسائل استلام الفلوس من المحافظ الإلكترونية (فودافون كاش، أورنج كاش، اتصالات كاش، WE Pay)،
ويطبع إيصال قابل للتعديل بالكامل، ويسجّل العملية في ملف CSV وGoogle Sheets، ويعرض إجمالي اليوم والرصيد لكل محفظة.

A cashier POS desktop app that reads incoming "payment received" SMS messages from Egyptian e-wallets through a **USB GSM modem / Nokia phone** (or an **Android local Wi-Fi webhook**), validates per-wallet balance continuity, prints a customizable thermal receipt, logs to CSV + Google Sheets, and tracks daily per-wallet totals. Compatible with **Windows 7 SP1 through Windows 11** (Python 3.8+).

> **Security notice:** Read [SECURITY.md](SECURITY.md) before deployment. Carrier SMS can be spoofed via bulk-SMS gateways; keep `Require wallet balance in SMS` enabled and verify large orders in the official wallet app.

## Key Features
- **Dedicated Native Android Companion App ([`android-companion/`](android-companion/README.md)):** Replaces clunky generic SMS forwarders and old USB modems—includes 1-tap `ewpos://pair` pairing, multi-part Arabic SMS reassembly, on-device OTP/non-wallet blocking, private-LAN HTTP security enforcement, and an offline FIFO SQLite retry queue that auto-flushes when shop Wi-Fi reconnects.
- **Real Egyptian Carrier SMS Parser:** Handles Arabic & English formats across Vodafone Cash, Orange Cash, Etisalat Cash (`e& money`), and WE Pay—including thousands commas (`1,500.00`), Arabic-Indic digits (`٠-٩`), `+20` numbers, registered customer names (`المسجل بإسم ...`), recipient-wallet disambiguation (`على رقم محفظتك`), and optional InstaPay / Fawry / ATM deposit SMS.
- **Nokia / USB phone as modem:** COM Port `AUTO` (default for new installs) finds the port that answers `AT` (ports named Nokia/Modem/GSM first), and the app selects the SMS storage (`AT+CPMS` SIM/phone memory) before reading, which phones such as the Nokia 2690 need or else `AT+CMGL` returns `ERROR`. Not verified on real hardware yet.
- **ATM-style receipt:** Receipt Designer → Style: ATM prints dotted `LABEL ..... value` lines, dashed dividers and `*** TRANSACTION SUCCESSFUL ***` (the Custom Template, when on, still wins). Preview only; not checked on a real printer.
- **Test phone button (Settings):** finds the phone, shows its model and how many messages each storage (SIM/phone) holds, in plain words. It never reads or deletes messages. Works with both drivers (Gammu: runs `identify` and `getsmsfolders`, hides IMEI/IMSI).
- **SMS approval code (optional, off by default):** with an owner number set, approving a REVIEW payment needs a 6-digit one-time code that the USB phone SMS-es to the owner (10 min lifetime, 3 tries, max 10 SMS per hour, code kept in memory only). It only applies while the USB phone is connected; with no phone the normal confirmation is used. Balance-reply auto-approval and the chained auto-approval are not gated. Sending is not verified on a real phone.
- **Phone auto-detection + guidance:** the line under the title checks every 5 s (without opening any port) whether a phone-like COM port exists and tells the cashier what to do (PC Suite mode, close Nokia PC Suite, install the driver).
- **Check Balance (USSD):** dials `*9*13#`, types the wallet PIN you enter (masked, every time, never saved) and uses the carrier's real answer to confirm matching pending payments. AT driver only. Not verified on a real Nokia (needs `AT+CUSD` support).
- **Help tab** and a **Start / Stop button in the header on every tab** (F5 toggles it).
- **Gammu driver (optional):** Settings → *Modem driver: Gammu* polls `gammu getallsms` through a `gammu.exe` you install yourself (path + connection type, e.g. `at`). Processes only *UnRead* messages, once each, and never deletes from the phone. With *Test phone* the app tries the connection types itself (`at`, then Nokia's USB protocol `dku2`, `at115200`, `dku2at`, `dku5`) and fills the Connection box with the first one that lists the phone's SMS folders. Experimental: the output parser follows Gammu's documented layout but was not run against a real phone; if nothing is read, the raw output is written to the log.
- **USB GSM Modem UCS-2 Arabic & SIM Cleanup:** Automatically decodes `AT+CMGF=1` UCS-2 (UTF-16BE hex) Arabic SMS payloads and optionally deletes processed SIM slots (`AT+CMGD`) so the SIM card's 30–50 SMS memory never fills up.
- **Crash-Safe & Replay-Proof Persistence:** Atomic JSON writes (`.tmp` + `fsync` + `os.replace`) prevent power-cut corruption, backed by a local `sqlite3` WAL ledger (`seen_txns.sqlite`) for permanent historical transaction ID replay protection and Windows `icacls` file ACL lockdown.
- **Modern Cashier UI / UX (3 Tabs):**
  - **Dashboard:** Per-wallet KPI cards (daily total + tracked wallet balance), pending-review alert counter, instant search (Txn ID / phone / customer name / amount), status filter, row inspector, and built-in **Simulate SMS** tester (`F5` Start/Stop, `Ctrl+Enter` Approve, `Ctrl+P` Reprint).
  - **Receipt Designer & Auto-Detected Windows Printing:** Automatically discovers connected Windows printers (`winspool.drv` + live Plug-and-Play USB status — preferring connected thermal printers and skipping offline/virtual PDF queues), supports both **Windows Driver (Unicode / Arabic)** and **ESC/POS RAW (Thermal Cutter)** modes plus legacy Direct USB `VID:PID`, with live thermal paper preview (`58mm` / `80mm`), customizable branding/banners/footer, optional sender phone masking, deferred printing on `REVIEW`, or a full custom template.
  - **Settings & Controls:** One-click COM port scanner, baud/poll tuning, auto-detected LAN webhook URL + show/hide/copy API key, per-wallet enable toggles, min/max amount bounds, balance tolerance, and baseline reset after ATM cash-outs.

## Pair Your Phone in 5 Seconds (QR)
1. On your Windows PC, open **E-Wallets Unified POS** → **Settings & Controls**, select **Android Companion App (Local Wi-Fi Bridge)**, and click **Save All Settings** then **Start System (F5)**.
2. Click **`📱 Pair Phone (QR)`** (also available directly on the **Dashboard**).
3. On your Android phone, open **E-Wallets POS Companion** and tap **`Scan QR from PC`** (or point your phone's camera at the QR code). Keep the phone on the same Wi-Fi network.

## Supported Vodafone Cash SMS Types
Hardened against 1,500+ real Vodafone Cash carrier messages:
- **Incoming Customer Payments (`incoming`):** Arabic (`تم استلام مبلغ ...`) and English (`Received EGP... from 0020... Ref: ... Available Balance: ...`) P2P receipts, plus optional InstaPay/Fawry/ATM deposits.
- **Non-Sale Credits & Debits (`credit` / `debit`):** Outgoing transfers (`تم تحويل` / `transferred to`), bill/Fawry payments (`تم دفع`), ATM withdrawals (`تم سحب`), mobile recharges (`تم شحن` / `recharged`), refunds (`تم استرجاع`), and cashback/cash-in deposits (`تم إيداع`). Never logged as customer sales — optionally used by **Ledger Baseline Sync** to keep the tracked wallet balance accurate only when the balance chain matches (preserving anti-spoof continuity checks).
- **Balance-Inquiry Replies (`balance`):** Official English (`Your current Vodafone Cash balance is ...`) and Arabic (`رصيد حسابك في فودافون كاش الحالي ...` / `رصيد محفظتك الحالي ...` with both `HH:MM YY-MM-DD` and `DD-MM-YY HH:MM` timestamps) balance replies used to auto-confirm pending `REVIEW` sales and refresh wallet baselines.
- **Ignored (`otp` / `info`):** OTPs/ATM PINs (`الرقم السري`, `OTP`), confirmation prompts (`لتأكيد`), failed/insufficient-balance notices, bill reminders, and promos.

## Run from Source
```bat
py -3.8 -m pip install -r requirements.txt
py -3.8 pos_app.py
```

## Run Automated Tests
```bat
py -3.8 -m pip install -r requirements-dev.txt
py -3.8 -m pytest -q
```

## Build Standalone `.exe`
- **GitHub Actions:** Push to `main` (or tag `v1.x.x` for release artifacts) to build and `--selftest` both `x86` and `x64` Windows 7 executables on Python 3.8.
- **Locally:** Run `build_exe.bat`.

## Files That Must Never Be Committed
`credentials.json`, `vfcash_config.json`, `security_db.json`, `seen_txns.sqlite*`, `*.csv`, `*.log`, `sms-*.xml` (protected in `.gitignore`).
