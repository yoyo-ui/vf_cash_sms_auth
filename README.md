# E-Wallets Unified POS (Windows 7)

كاشير يقرأ رسائل استلام الفلوس من المحافظ الإلكترونية (فودافون كاش، أورنج كاش، اتصالات كاش، WE Pay)،
ويطبع إيصال، ويسجّل العملية في ملف CSV وGoogle Sheets، ويعرض إجمالي اليوم لكل محفظة.

A cashier tool that reads "payment received" SMS from Egyptian e-wallets through a **USB modem / Nokia phone**
(or an Android webhook), prints a receipt, logs to CSV and Google Sheets and shows per-wallet daily totals.
Targets **Windows 7** (Python 3.8).

> **Status:** logic is covered by automated tests (`tests/`). It has **not** been tested with a real modem,
> printer or Windows 7 machine in CI. Run it on the real hardware once before relying on it.
> Read [SECURITY.md](SECURITY.md) first: an SMS can be forged.

## Features
- USB modem / Nokia mode (AT commands, auto-reconnect) and Android webhook mode (Flask).
- Receipt printing (ESC/POS USB), offline CSV backup, Google Sheets upload with a retry queue.
- Fraud checks: sender whitelist, replay protection, **per-wallet balance continuity**, `REVIEW` flow.
- **Approve** button for flagged payments, **smart auto-approval** for payments chained to an approved one
  (with an amount limit), and **balance-reply confirmation**: dial the wallet's balance code on the phone and the
  reply SMS confirms matching payments (optional "armed" mode).
- Reprint, per-wallet filter and totals, midnight reset, single-instance lock, rotating log.

## Run from source
```bat
py -3.8 -m pip install -r requirements.txt
py -3.8 pos_app.py
```

## Build the exe
**GitHub Actions (recommended):** push to `main` to build, or push a tag like `v1.0.0` to also publish a release.
It builds on **Python 3.8**, for **x86 and x64**, runs the tests, smoke-tests the exe (`--selftest`) and uploads
`POS_App_Win7_x86.exe` / `POS_App_Win7_x64.exe` with SHA-256 files. On a 32-bit or unknown Windows 7, use x86.

**Locally:** run `build_exe.bat` on a machine with Python 3.8.

**On the Windows 7 PC** you need Service Pack 1 and the Universal C Runtime update (KB2999226). If it won't
start, install those first. The USB receipt printer needs a libusb-compatible driver (e.g. via Zadig).

## First-time setup
1. Settings tab: pick the mode, COM port (or Wi-Fi port), and printer IDs.
2. Webhook mode only: press *Generate new key* and put the key in the Android app.
3. Optional: put `credentials.json` (Google service account) next to the exe and enable Sheets.
4. Press **Start System**.

## Tests
```bat
py -3.8 -m pip install -r requirements-dev.txt
py -3.8 -m pytest -q
```

## Files that must never be committed
`credentials.json`, `vfcash_config.json`, `security_db.json`, `*.csv`, `*.log` (see `.gitignore`).

## Contributing
See [CLAUDE.md](CLAUDE.md): small surgical changes, tests first, Python 3.8 syntax only, security checks stay.
No license file is included yet: choose one before making the repo public.
