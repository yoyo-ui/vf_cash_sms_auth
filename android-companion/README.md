# E-Wallets POS Companion (Native Android App)

Purpose-built native Kotlin Android companion app (`minSdk 24` — Android 7.0 through Android 15+) that replaces generic third-party SMS forwarder apps and old USB GSM modems.

## Why Use This Instead of Generic SMS Forwarders?
1. **Zero OTP Leak Risk (On-Device Screening):**
   - Strictly filters incoming SMS **on the phone** before any network call: only official alphanumeric e-wallet senders (`VF-CASH`, `ORANGE CASH`, `ETISALAT CASH` / `E& MONEY`, `WE PAY`) are accepted.
   - Numeric phone senders (`+201...`, `010...`) and any message containing OTP / verification / PIN keywords (`OTP`, `كود التحقق`, `رمز التفعيل`, `الرقم السري`, `متشاركش`) are blocked right on the device.
2. **Multi-Part Arabic UCS-2 Reassembly:**
   - Reassembles 3–4 segment Arabic Vodafone Cash SMS PDUs into one intact message before forwarding so `رقم العملية` at the end of the SMS is never cut off.
3. **Offline FIFO SQLite Outbox Queue:**
   - If shop Wi-Fi drops or the Windows POS PC is rebooting, incoming wallet SMS messages are stored in an encrypted/private local SQLite queue (`pos_outbox.db`) and flushed automatically in **strict chronological FIFO order** (preserving balance-continuity checks on the POS!) the instant Wi-Fi reconnects.
   - Stops retrying immediately on `401 Unauthorized` so a mistyped key never triggers the Desktop POS 5-attempt IP ban.
4. **Private-LAN Cleartext Guard:**
   - Allows `http://` **only** to private RFC-1918 LAN IPs (`192.168.x.x`, `10.x.x.x`, `172.16–31.x.x`). Public internet hosts require `https://` so your API key can never travel in cleartext across the internet.

## 5-Second QR Pairing With Desktop POS
1. On your Windows PC, open **E-Wallets Unified POS** -> **Settings & Controls**:
   - Select **Android Companion App (Local Wi-Fi Bridge)**, click **`Save All Settings`**, and start the system (**`▶ Start System`**).
   - Click **`📱 Pair Phone (QR)`** (or **`📱 Pair Phone`** on the Dashboard) to display the QR code.
2. On your Android phone, open **E-Wallets POS Companion** and tap **`Scan QR from PC`** (or point your phone's native camera at the QR code — `ewpos://pair` opens the app automatically; **`Paste Code`** is also available as a fallback).
3. Grant **SMS Access**, tap **`Allow Background`** (disables Android battery killing), and switch **Enable Live SMS Forwarding Bridge** ON.

## Build the `.apk`
- **Automatic (Zero Local SDK Needed):** Push to GitHub — [`.github/workflows/build-android.yml`](../.github/workflows/build-android.yml) runs `testDebugUnitTest` and uploads the ready-to-install **`POS_Companion_Android.apk`** artifact under the **Actions** tab (and attaches it to GitHub Releases on `v*` tags).
- **Android Studio / Local Gradle:** Open the `android-companion/` folder in Android Studio (JDK 17, Android SDK 34) and click **Build -> Build APK(s)**.
