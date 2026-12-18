import csv
import hmac
import json
import logging
import os
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from datetime import datetime
from logging.handlers import RotatingFileHandler
from tkinter import messagebox, simpledialog, ttk
from urllib.parse import quote as url_quote

import gspread
import serial
try:
    from escpos.printer import Usb
except Exception as _escpos_import_err:
    Usb = None
    _ESCPOS_IMPORT_ERROR = _escpos_import_err
else:
    _ESCPOS_IMPORT_ERROR = None
from flask import Flask, abort, request
from oauth2client.service_account import ServiceAccountCredentials
from plyer import notification
from werkzeug.serving import make_server


def mask_phone(phone):
    """Masks phone number for logs and optional customer receipts."""
    p = str(phone or "")
    return p if len(p) < 6 else p[:3] + "****" + p[-4:]


# ==========================================
# 1. Design Tokens (8pt Spacing + WCAG AA/AAA Contrast)
# ==========================================
THEME = {
    "bg_app": "#F4F6F9",
    "bg_card": "#FFFFFF",
    "bg_header": "#0F172A",
    "fg_header": "#F8FAFC",
    "fg_header_sub": "#CBD5E1",
    "fg_primary": "#111827",
    "fg_secondary": "#4B5563",
    "border": "#D0D7DE",
    "primary": "#1D4ED8",
    "primary_active": "#1E40AF",
    "success_fg": "#15803D",
    "success_bg": "#DCFCE7",
    "success_alt": "#ECFDF5",
    "danger_fg": "#B91C1C",
    "danger_bg": "#FEE2E2",
    "warning_fg": "#B45309",
    "warning_bg": "#FEF3C7",
    "paper_desk": "#1E293B",
    "paper_bg": "#FFFDF7",
    "paper_fg": "#111827",
}


# ==========================================
# 2. Logging & OS File Security Setup
# ==========================================
CONFIG_FILE = "vfcash_config.json"
BACKUP_FILE = "vfcash_offline_backup.csv"
SECURITY_DB_FILE = "security_db.json"
SEEN_SQLITE_FILE = "seen_txns.sqlite"

# True: an SMS with no balance figure is marked REVIEW (a forged message can't skip the balance check by omitting it).
# Can also be controlled from Settings ("require_balance"), defaulting to True.
REQUIRE_BALANCE = True

# Canonical wallet aliases
WALLET_ALIASES = {
    "ORANGECASH": "ORANGE CASH",
    "ETISALATCASH": "ETISALAT CASH",
    "E-CASH": "ETISALAT CASH",
    "E& MONEY": "ETISALAT CASH",
    "E&MONEY": "ETISALAT CASH",
    "WEPAY": "WE PAY",
}

CANONICAL_WALLETS = ("VF-CASH", "ORANGE CASH", "ETISALAT CASH", "WE PAY")

DEFAULT_RECEIPT_TEMPLATE = (
    "Wallet  : {wallet}\n"
    "Amount  : {amount} EGP\n"
    "Sender  : {sender}\n"
    "Name    : {sender_name}\n"
    "Trans ID: {txn_id}\n"
    "Date    : {date} {time}"
)

_secured_files = set()

# Digit & punctuation normalization table (Arabic-Indic + Eastern Arabic -> ASCII)
_DIGIT_TRANSLATION = str.maketrans({
    "٠": "0", "١": "1", "٢": "2", "٣": "3", "٤": "4",
    "٥": "5", "٦": "6", "٧": "7", "٨": "8", "٩": "9",
    "۰": "0", "۱": "1", "۲": "2", "۳": "3", "۴": "4",
    "۵": "5", "۶": "6", "۷": "7", "۸": "8", "۹": "9",
    "٫": ".", "٬": ",", "،": ",", "؛": ";", "：": ":",
    "\u200e": "", "\u200f": "", "\u061c": "", "\ufeff": "",
})

# Balance-inquiry replies ("Your current Vodafone Cash balance is 77.04 LE ...", "رصيد حسابك في فودافون كاش الحالي 38.04 جنيه.")
BALANCE_RES = [
    re.compile(r"balance\s+is\s*:?\s*(?:EGP|LE|L\.E\.?)?\s*([\d,]+(?:\.\d+)?)", re.IGNORECASE),
    re.compile(
        r"(?:رصيدك|رصيد\s*محفظتك|رصيد\s*حسابك(?:\s*ف[ىي]\s*فودافون\s*كاش)?)(?:\s*الحالي)?[^\d\r\n]{0,25}([\d,]+(?:\.\d+)?)",
        re.IGNORECASE,
    ),
]
VERIFY_SETTLE_MS = 10000      # wait this long after a balance reply before acting (a conflicting reply can still arrive)
VERIFY_WINDOW_SEC = 180       # two different balances inside this window = conflict, nothing is approved
VERIFY_MAX_AGE_SEC = 600      # ignore a balance reply whose own timestamp is older than this
APPROVAL_CODE_TTL_SEC = 600   # SMS approval code lifetime
APPROVAL_CODE_TRIES = 3       # wrong entries before the code is burnt
MAX_APPROVAL_SMS_PER_HOUR = 10  # caps SMS cost if someone keeps triggering reviews


def parse_balance_sms_timestamp(norm_text):
    """Parses timestamps from both English and Arabic Vodafone Cash balance-inquiry replies.
    Supports time-first ('تاريخ العملية: 18:20 26-12-10' -> %H:%M %y-%m-%d) and
    date-first ('Trx date: 07-12-26 16:36' / 'Transaction date: 15-06-25 17:24' -> %d-%m-%y %H:%M).
    Returns (matched_str, datetime) or (None, None)."""
    m_time_first = re.search(
        r"(?:تاريخ\s*العملية|Trx\s*date|Transaction\s*date)\s*[:=]?\s*(\d{1,2}:\d{2}\s+\d{2,4}-\d{1,2}-\d{1,2})",
        norm_text,
        re.IGNORECASE,
    )
    if m_time_first:
        raw = re.sub(r"\s+", " ", m_time_first.group(1)).strip()
        for fmt in ("%H:%M %y-%m-%d", "%H:%M %Y-%m-%d", "%H:%M %d-%m-%y", "%H:%M %d-%m-%Y"):
            try:
                return raw, datetime.strptime(raw, fmt)
            except ValueError:
                pass
        return raw, None

    m_date_first = re.search(
        r"(?:Trx\s*date|Transaction\s*date|تاريخ\s*العملية)\s*[:=]?\s*(\d{1,2}-\d{1,2}-\d{2,4}\s+\d{1,2}:\d{2})",
        norm_text,
        re.IGNORECASE,
    )
    if m_date_first:
        raw = re.sub(r"\s+", " ", m_date_first.group(1)).strip()
        for fmt in ("%d-%m-%y %H:%M", "%d-%m-%Y %H:%M", "%Y-%m-%d %H:%M", "%y-%m-%d %H:%M"):
            try:
                return raw, datetime.strptime(raw, fmt)
            except ValueError:
                pass
        return raw, None

    return None, None


def normalize_sms_text(text):
    """Normalizes Arabic-Indic digits, punctuation, and valid thousands commas (1,500.00 -> 1500.00)."""
    if not isinstance(text, str):
        return ""
    s = text.translate(_DIGIT_TRANSLATION)
    # Remove thousands separators only when grouped in 3 digits (preserves malformed '1.2.3' so validation rejects it)
    while True:
        nxt = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", s)
        if nxt == s:
            break
        s = nxt
    return s


def decode_ucs2_hex(text):
    """Decodes GSM modem UCS-2 (UTF-16BE) hex output if text is a valid UCS-2 hex payload.
    Leaves normal ASCII/UTF-8 strings and plain decimal numbers untouched."""
    if not isinstance(text, str):
        return ""
    stripped = text.strip()
    if len(stripped) < 8 or len(stripped) % 4 != 0:
        return text
    if not re.fullmatch(r"[0-9A-Fa-f]+", stripped):
        return text
    try:
        raw = bytes.fromhex(stripped)
        decoded = raw.decode("utf-16-be")
    except Exception:
        return text
    # Validate that every codepoint belongs to expected SMS ranges (ASCII/Latin/Arabic/punctuation), not CJK noise
    valid_chars = 0
    has_letter_or_space = False
    for ch in decoded:
        cp = ord(ch)
        if ch in ("\r", "\n", "\t"):
            valid_chars += 1
        elif 0x20 <= cp <= 0x7E or 0x00A0 <= cp <= 0x024F or 0x0600 <= cp <= 0x06FF or 0x2000 <= cp <= 0x206F or 0xFE70 <= cp <= 0xFEFF:
            valid_chars += 1
            if ch == " " or ch.isalpha() or (0x0600 <= cp <= 0x06FF):
                has_letter_or_space = True
        else:
            return text
    if valid_chars == len(decoded) and has_letter_or_space:
        return decoded
    return text


# ---------------------------------------------------------------- USB modem helpers (Nokia & other AT phones)
MODEM_STORAGES = ("SM", "ME")          # SIM / phone memory: a phone that boots with none selected answers ERROR to AT+CMGL
MODEM_PORT_HINTS = ("nokia", "modem", "gsm", "mobile", "phone", "handset")
_AT_FINAL = re.compile(r"(?m)^(OK|ERROR|\+CM[ES] ERROR.*)\s*$")


def _list_serial_ports():
    from serial.tools import list_ports
    return list(list_ports.comports())


def at_exchange(ser, cmd, stop_event=None, timeout=3.0):
    """Send one AT command and wait for the modem's final OK / ERROR. Returns (ok, reply_text)."""
    ser.write(cmd.encode("ascii") + b"\r")
    reply = ""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if stop_event is not None:
            if stop_event.wait(0.1):
                break
        else:
            time.sleep(0.1)
        chunk = ser.read_all()
        reply += chunk.decode("utf-8", errors="ignore") if isinstance(chunk, (bytes, bytearray)) else str(chunk)
        if _AT_FINAL.search(reply):
            break
    final = _AT_FINAL.search(reply)
    return bool(final and final.group(1) == "OK"), reply


def select_modem_storages(ser, stop_event=None):
    """Put the modem in text mode and find which AT+CPMS storage commands it accepts.
    Returns the list of accepted commands (may be empty: then the modem is polled as-is)."""
    at_exchange(ser, "AT+CMGF=1", stop_event)
    accepted = []
    for storage in MODEM_STORAGES:
        for cmd in (f'AT+CPMS="{storage}"', f'AT+CPMS="{storage}","{storage}","{storage}"'):
            ok, _ = at_exchange(ser, cmd, stop_event)
            if ok:
                accepted.append(cmd)
                break
    return accepted


def _looks_like_modem(info):
    text = f"{getattr(info, 'description', '')} {getattr(info, 'hwid', '')}".lower()
    return any(h in text for h in MODEM_PORT_HINTS)


PHONE_HELP = ("Plug the phone in with its USB cable and choose 'PC Suite' mode on the phone (not Mass Storage / Data transfer). "
              "Close Nokia PC Suite if it is open (it keeps the port busy) and install the Nokia USB driver if Windows asks for it.")


def describe_phone_state():
    """Passive check (opens no port): (found, one-line message with guidance)."""
    try:
        infos = _list_serial_ports()
    except Exception:
        infos = []
    modem = [i for i in infos if _looks_like_modem(i)]
    if modem:
        return True, f"Phone found: {modem[0].description} on {modem[0].device}"
    if infos:
        return False, f"COM ports found ({', '.join(i.device for i in infos)}) but none looks like a phone. {PHONE_HELP}"
    return False, f"No phone found. {PHONE_HELP}"


def find_modem_port(baud, preferred="", probe_timeout=1.5):
    """Return the COM port that answers 'AT' with OK, or None.
    Ports whose Windows name looks like a modem/phone (e.g. 'Nokia ... USB Modem') are tried alone first;
    other ports (printers, scanners...) are only poked when no port looks like a modem."""
    try:
        infos = _list_serial_ports()
    except Exception:
        return None

    modem_like = [i for i in infos if _looks_like_modem(i)]
    candidates = modem_like or infos
    for info in sorted(candidates, key=lambda i: i.device != preferred):
        ser = None
        try:
            ser = serial.Serial(info.device, baud, timeout=1)
            ok, _ = at_exchange(ser, "AT", None, probe_timeout)
            if ok:
                return info.device
        except Exception:
            pass
        finally:
            if ser is not None:
                try:
                    ser.close()
                except Exception:
                    pass
    return None


def valid_sms(number, text):
    """Number and text go straight into an AT / gammu command line, so only plain digits and printable ASCII pass."""
    return bool(re.fullmatch(r"\+?\d{8,15}", str(number)) and re.fullmatch(r"[ -~]{1,160}", str(text)))


def _wait_for(ser, pattern, timeout, stop_event=None):
    """Read from the modem until `pattern` shows up. Returns (text_so_far, matched)."""
    buf, deadline = "", time.time() + timeout
    while time.time() < deadline:
        if stop_event is not None:
            if stop_event.wait(0.1):
                break
        else:
            time.sleep(0.1)
        chunk = ser.read_all()
        buf += chunk.decode("utf-8", errors="ignore") if isinstance(chunk, (bytes, bytearray)) else str(chunk)
        if re.search(pattern, buf):
            return buf, True
    return buf, False


def send_sms_at(ser, number, text, stop_event=None):
    """Send one text-mode SMS (AT+CMGS). Returns True only when the modem confirmed with OK."""
    if not valid_sms(number, text):
        return False
    ser.write(f'AT+CMGS="{number}"\r'.encode("ascii"))
    reply, _ = _wait_for(ser, r"(?m)(>|^ERROR)", 5, stop_event)
    if ">" not in reply:
        if "ERROR" not in reply:
            ser.write(b"\x1b")                    # ESC cancels a half-started send
        return False
    ser.write(text.encode("ascii") + b"\x1a")     # Ctrl-Z ends the message
    reply, _ = _wait_for(ser, r"(?m)^(OK|ERROR|\+CM[ES] ERROR.*)\s*$", 30, stop_event)
    return bool(re.search(r"(?m)^OK\s*$", reply))


HELP_TEXT = """HELP / مساعدة

1) توصيل الموبايل / Connect the phone
 - وصّل الكابل واختار وضع "PC Suite" على الموبايل (مش Mass Storage).
   Plug the USB cable and choose "PC Suite" mode on the phone.
 - اقفل Nokia PC Suite لو مفتوح، لأنه بيمسك المنفذ. / Close Nokia PC Suite if it is open.
 - الشريط تحت اسم البرنامج بيقولك لو الموبايل ظاهر. / The line under the title shows if the phone is seen.
 - في Settings سيب COM Port على AUTO واضغط Test phone.

2) التشغيل / Start
 - زرار ▶ Start فوق على اليمين، أو اضغط F5 (نفس الزرار بيوقف). / Top-right Start button, or press F5 (it also stops).
 - لازم الشريط الأخضر RUNNING يظهر. / The badge must turn to RUNNING.

3) الحالات / Statuses
 - PAID / OK: العملية اتحققت والرصيد مطابق. / verified, the balance matches.
 - NEEDS REVIEW: الرصيد مش مطابق. افتح تطبيق المحفظة، اتأكد من الرصيد الحقيقي، وبعدين Approve Selected (Ctrl+Enter).
   Check the real balance in the wallet app first, then approve.

4) Check Balance (USSD)
 - زرار 💰 Check Balance بيطلب *9*13# ويدخل الرقم السري PIN مرة واحدة ويرجّع الرصيد الحقيقي، ولو مطابق بيأكد العمليات المعلّقة.
   It dials *9*13#, sends the PIN once and uses the real balance to confirm pending payments.
 - الـPIN بتكتبه كل مرة، مش بيتحفظ في أي ملف ولا لوج. / The PIN is typed every time and never saved to a file or log.
 - بيشتغل مع الـ AT driver والبرنامج شغّال بس. / Works only with the AT driver while the system is running.

5) لو مفيش رسايل بتتقرا / If no SMS is read
 - Test phone → ابعتلي النتيجة. / Run Test phone and send the result.
 - لو فشل AT جرّب Modem driver = Gammu (محتاج gammu.exe)، واضغط Test phone: بيجرب أنواع الاتصال (منها بروتوكول نوكيا dku2) ويكتب الصح في خانة Connection، اضغط Save بعدها.
 - ملف pos_system.log جنب البرنامج فيه التفاصيل. / pos_system.log next to the program has the details.
"""

VF_BALANCE_USSD = "*9*13#"        # shortcut: Vodafone Cash only; other wallets need their own code
_USSD_REPLY = re.compile(r'\+CUSD:\s*(\d)(?:\s*,\s*"([^"]*)"(?:\s*,\s*(\d+))?)?')
_USSD_DONE = r'\+CUSD:\s*\d\s*,\s*"[^"]*"\s*,\s*\d+|\+CUSD:\s*\d\s*[\r\n]'


def parse_ussd_reply(raw):
    """'+CUSD: 1,"text",15' -> (1, 'text'). Status 1 = the network waits for input. UCS-2 hex text (dcs 72) is decoded."""
    m = _USSD_REPLY.search(str(raw))
    return (int(m.group(1)), decode_ucs2_hex(m.group(2) or "")) if m else None


def ussd_balance(ser, pin, stop_event=None, timeout=30):
    """Vodafone Cash balance by USSD: *9*13#, then the wallet PIN. The PIN goes to the modem once; it is never logged or kept."""
    if not re.fullmatch(r"\d{4,8}", str(pin)):
        raise ValueError("PIN must be 4 to 8 digits.")
    try:
        ser.write(f'AT+CUSD=1,"{VF_BALANCE_USSD}",15\r'.encode("ascii"))
        reply, ok = _wait_for(ser, _USSD_DONE, timeout, stop_event)
        parsed = parse_ussd_reply(reply) if ok else None
        if parsed is None:
            raise RuntimeError("The network did not answer the USSD request.")
        if parsed[0] == 1:                                     # the network asks for the PIN
            ser.write(f'AT+CUSD=1,"{pin}",15\r'.encode("ascii"))
            reply, ok = _wait_for(ser, _USSD_DONE, timeout, stop_event)
            parsed = parse_ussd_reply(reply) if ok else None
            if parsed is None:
                raise RuntimeError("The network did not answer after the PIN.")
        for rx in BALANCE_RES:
            m = rx.search(normalize_sms_text(parsed[1]))
            if m:
                return float(m.group(1).replace(",", ""))
        raise RuntimeError("Could not read a balance from the reply (wrong PIN?).")
    finally:
        ser.write(b"AT+CUSD=2\r")                             # always close the session
        _wait_for(ser, r"(?m)^OK", min(2, timeout), stop_event)


def write_gammurc(port, connection):
    """Temp gammu config for one run (the caller deletes it). Values come from settings, so they are validated first."""
    if not re.fullmatch(r"[A-Za-z0-9._\\-]+", str(port)) or not re.fullmatch(r"[A-Za-z0-9_]+", str(connection)):
        raise RuntimeError("Invalid COM port or Gammu connection name in settings.")
    fd, path = tempfile.mkstemp(suffix=".gammurc")
    with os.fdopen(fd, "w", encoding="ascii") as cfg:
        cfg.write(f"[gammu]\nport = {str(port).lower()}:\nconnection = {connection}\n")
    return path


GAMMU_CONNECTIONS = ("dku2", "at115200", "dku2at", "dku5")   # tried after the configured one; dku2 = Nokia's own USB protocol


def _gammu_try(exe, port, connection):
    """One connection attempt: (model_lines, sms_folder_count, error_text). Never lists, reads or deletes a message."""
    cfg = write_gammurc(port, connection)
    try:
        rc, ident = _run_gammu(exe, cfg, ["identify"], timeout=20)
        if rc != 0:
            return [], 0, ident.strip()[:120] or f"exit code {rc}"
        shown = [l.strip() for l in ident.splitlines() if re.match(r"\s*(Manufacturer|Model|Firmware)\b", l)]   # IMEI / IMSI stay hidden
        rc, folders = _run_gammu(exe, cfg, ["getsmsfolders"], timeout=20)
        n = len(re.findall(r"(?m)^\s*\d+\.\s", folders)) if rc == 0 else 0
        return shown, n, "" if n else (folders.strip()[:120] or f"exit code {rc}")
    except subprocess.TimeoutExpired:
        return [], 0, "timed out"
    finally:
        try:
            os.remove(cfg)
        except OSError:
            pass


def _gammu_phone_test(settings, baud):
    """Test phone for the Gammu driver: tries the configured connection, then the Nokia ones, until one lists SMS folders."""
    exe = str(settings.get("gammu_path", "") or "gammu").strip()
    configured = str(settings.get("gammu_connection", "") or "at").strip()
    out, port = [], str(settings.get("com_port", "AUTO")).strip()
    detected = [None]

    def com_port():
        if port.upper() not in ("", "AUTO"):
            return port
        if detected[0] is None:
            detected[0] = find_modem_port(baud) or ""
            if detected[0]:
                out.append(f"Found the phone on {detected[0]}.")
        return detected[0] or None

    try:
        for conn in [configured] + [c for c in GAMMU_CONNECTIONS if c != configured]:
            use_port = "usb" if conn.lower().startswith("dku") else com_port()   # dku2/dku5 find the phone through the Nokia driver
            if use_port is None:
                out.append(f"Connection {conn}: skipped (no COM port answered AT).")
                continue
            shown, n, err = _gammu_try(exe, use_port, conn)
            if n:
                return out + shown + [f"Phone has {n} SMS folders.",
                                      f"OK: Gammu works with Connection = {conn}. Type it in the Connection box and press Save."]
            out.append(f"Connection {conn}: " + ("connected but no SMS folder" if shown else "failed") + f" ({err})")
            if "already opened" in err:
                break   # the port is held by another program: the other connections would only wait and fail the same way
    except FileNotFoundError:
        return out + [f"Could not run '{exe}'. Set the gammu.exe path in Settings (Modem driver row)."]
    except Exception as e:
        return out + [f"Gammu test failed: {e}"]
    if any("already opened" in l for l in out):
        out.append(f"{detected[0] or port} is busy: another program holds it. Close Nokia PC Suite / Nokia Suite / Ovi Suite, any other copy of this "
                   "app and gammu.exe (check Task Manager > Processes), then unplug the phone, plug it back in and press Test phone again.")
    state = describe_phone_state()[1]
    return out + [state] + ([] if PHONE_HELP in state else [PHONE_HELP])


def run_phone_test(settings):
    """Plain-words check of the USB phone for the Settings page. It only COUNTS stored messages:
    listing, reading or deleting would mark payments as read and lose them."""
    try:
        baud = int(settings.get("serial_baud", 9600))
    except (TypeError, ValueError):
        baud = 9600
    if str(settings.get("modem_driver", "AT")).upper() == "GAMMU":
        return _gammu_phone_test(settings, baud)
    out = []
    port = str(settings.get("com_port", "AUTO")).strip()
    if port.upper() in ("", "AUTO"):
        port = find_modem_port(baud)
        if not port:
            return ["No COM port answered like a phone.", describe_phone_state()[1]]
        out.append(f"Found the phone on {port}.")
    ser = None
    try:
        ser = serial.Serial(port, baud, timeout=2)
        if not at_exchange(ser, "AT")[0]:
            return out + [f"{port} did not answer 'AT'. Wrong port, or another program is using it (press Stop first)."]
        _, ati = at_exchange(ser, "ATI")
        model = [l.strip() for l in ati.splitlines() if l.strip() and l.strip() not in ("ATI", "OK")]
        out.append(f"Phone: {model[0] if model else 'unknown model'}")
        at_exchange(ser, "AT+CMGF=1")
        found = 0
        for st in MODEM_STORAGES:
            ok, reply = at_exchange(ser, f'AT+CPMS="{st}"')
            m = re.search(r"\+CPMS:\s*(\d+),(\d+)", reply)
            if ok and m:
                found += 1
                out.append(f"Storage {st}: {m.group(1)} of {m.group(2)} messages stored.")
            else:
                out.append(f"Storage {st}: not supported by this phone.")
        if found:
            out.append("OK: the phone looks ready.")
        else:
            out.append("Problem: the phone accepts no message storage (SM/ME), so reading will probably fail.")
            for cmd in ("AT+CPIN?", "AT+CMGF=1", "AT+CPMS?", "AT+CPMS=?"):   # raw answers show why: no SIM, SIM PIN, or no SMS over AT
                reply = " ".join(l.strip() for l in at_exchange(ser, cmd)[1].splitlines() if l.strip() and l.strip() != cmd)
                out.append(f"{cmd} -> {reply[:90] or '(no answer)'}")
    except Exception as e:
        out.append(f"Could not open {port}: {e}")
    finally:
        if ser is not None:
            try:
                ser.close()
            except Exception:
                pass
    return out


# ---------------------------------------------------------------- Gammu backend (alternative to raw AT commands)
_GAMMU_LOCATION = re.compile(r"^Location\s+(\d+),\s*folder\s+\"([^\"]*)\"")
_GAMMU_HEADER = re.compile(r"^([A-Za-z][A-Za-z ]*?)\s*:\s*(.*)$")
_GAMMU_SUMMARY = re.compile(r"^\d+\s+SMS\s+parts?\s+in\s+\d+\s+SMS\s+sequences?", re.IGNORECASE)


def decode_process_output(raw):
    """Gammu prints in the console code page: try UTF-8, then Windows Arabic (cp1256)."""
    if not isinstance(raw, (bytes, bytearray)):
        return str(raw)
    for enc in ("utf-8", "cp1256"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1")


def parse_gammu_sms(text):
    """Parse `gammu getallsms` output into [{'locations': [...], 'folder', 'sender', 'status', 'body'}].
    Unknown layouts give an empty list (the caller logs the raw output so the parser can be fixed)."""
    messages, cur, locs, state = [], None, [], ""

    def close():
        nonlocal cur
        if cur is not None and cur.get("sender"):
            cur["body"] = "\n".join(cur["lines"]).strip()
            del cur["lines"]
            messages.append(cur)
        cur = None

    for raw_line in str(text).splitlines():
        line = raw_line.rstrip("\r\n")
        m = _GAMMU_LOCATION.match(line.strip())
        if m:
            if state in ("body", "header"):
                close()
                locs = []
            locs.append(m.group(1))
            folder = m.group(2)
            state = "locations"
            continue
        if _GAMMU_SUMMARY.match(line.strip()):
            close()
            locs, state = [], ""
            continue
        if state == "locations":
            if line.strip().lower() == "sms message":
                cur = {"locations": list(locs), "folder": folder, "sender": "", "status": "", "lines": []}
                state = "header"
            continue
        if state == "header":
            if not line.strip():
                state = "body"
                continue
            h = _GAMMU_HEADER.match(line.strip())
            if h:
                key, val = h.group(1).strip().lower(), h.group(2).strip().strip('"')
                if key == "remote number":
                    cur["sender"] = val
                elif key == "status":
                    cur["status"] = val
            continue
        if state == "body":
            cur["lines"].append(line)
    close()
    return messages


def _run_gammu(exe, config_path, args, timeout=60):
    """Run gammu.exe once. Returns (return_code, output_text). No shell is involved."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    proc = subprocess.run([exe, "-c", config_path] + list(args), stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, timeout=timeout, creationflags=flags)
    return proc.returncode, decode_process_output(proc.stdout)


def atm_line(label, value, width):
    """'AMOUNT ........ 500.00 EGP' filled with dots to exactly `width`; a value too long for one line is wrapped right-aligned."""
    value = str(value)
    if len(label) + len(value) + 3 <= width:
        return [label + " " + "." * (width - len(label) - len(value) - 2) + " " + value]
    return [label] + [value[i:i + width].rjust(width) for i in range(0, len(value), width)]


def sanitize_csv_cell(value):
    """Prevents spreadsheet formula injection (=, +, -, @) while preserving numeric values and leading-zero phones."""
    s = str(value if value is not None else "")
    if not s:
        return s
    if s[0] in ("=", "+", "-", "@"):
        try:
            float(s)
            return s
        except ValueError:
            return "'" + s
    return s


_LEADING_EN_DATE_RE = re.compile(
    r"^[A-Z][a-z]{2}\s+\d{1,2},\s+\d{4}\s+\d{1,2}:\d{2}:\d{2}\s+[AP]M:\s*"
)
_TXN_ID_RE = re.compile(
    r"(?:رقم\s*العملية|رقم\s*المرجع|عملية\s*رقم|عملية|Transaction\s*ID|Transaction|Txn\s*ID|Txn|Trx\s*ID|Op(?:eration)?\s*ID|Ref(?:erence)?)"
    r"[^\d\r\n]{0,15}(\d{6,20})",
    re.IGNORECASE,
)


def classify_wallet_sms(sms_text):
    """Classifies a wallet SMS into one of: 'otp', 'info', 'credit', 'debit', 'incoming', 'balance'.
    Uses only the normalized leading head of the message so marketing/promo tails never misclassify."""
    clean = normalize_sms_text(sms_text).strip()
    if not clean:
        return "info"
    clean = _LEADING_EN_DATE_RE.sub("", clean).strip()
    head = clean[:90]

    # 1. OTP / PIN / ATM secret codes — never process as financial events
    if re.search(r"(?:الرقم\s*السري|\bOTP\b|كلمة\s*السر|verification\s*code)", head, re.IGNORECASE):
        return "otp"

    # 2. Failed transactions, insufficient balance, confirmation prompts
    if re.search(
        r"(?:Transaction\s+failed|لا\s*يمكن|insufficient|لعدم\s*وجود\s*رصيد|^لتأكيد|^To\s+confirm)",
        head,
        re.IGNORECASE,
    ):
        return "info"

    # 3. Non-sale credits: refunds, wallet cash-in deposits without a customer sender phone, cashback credits
    if re.search(r"(?:استرجاع|استرداد|refund)", head, re.IGNORECASE):
        return "credit"
    if re.search(r"[إا]يداع\s+مبلغ\s+[\d.]+\s*جني[هة]\s+من\s+محفظة", head, re.IGNORECASE):
        return "credit"
    if re.search(r"^تم\s*[إا]يداع", head):
        has_sender_phone = bool(
            re.search(r"(?:من\s+رقم|من)\s*[:=]?\s*(?:\+?20|0020)?0?1[0125]\d{8}(?!\d)", clean)
        )
        has_deposit_channel = bool(
            re.search(r"(?:instapay|انستاباي|إنستاباي|fawry|فوري|\bATM\b|ماكينة|صراف)", head, re.IGNORECASE)
        )
        if not has_sender_phone and not has_deposit_channel:
            return "credit"

    # 4. Outgoing debits: payments, transfers out, ATM withdrawals, recharges, bill payments
    if re.search(
        r"(?:تم\s*دفع|تم\s*تحويل|تم\s*سحب|تم\s*شحن|transferred\s+to|recharged|has\s+been\s+paid)",
        head,
        re.IGNORECASE,
    ):
        return "debit"

    # 5. Incoming customer payments
    if re.search(
        r"(?:تم\s*استلام|استلمت|\breceived\b|credited|deposited|added|Amount|^تم\s*[إا]يداع)",
        head,
        re.IGNORECASE,
    ):
        return "incoming"

    # 6. Pure balance-inquiry replies
    if re.search(
        r"(?:balance\s+is|رصيد\s*محفظتك\s*الحالي|رصيدك\s*الحالي|رصيد\s*حسابك|Available\s+Balance)",
        head,
        re.IGNORECASE,
    ):
        return "balance"

    return "info"


def parse_payment_sms(sms_text, allow_non_phone_deposits=True):
    """Parses Egyptian e-wallet incoming payment SMS (Vodafone Cash, Orange Cash, Etisalat Cash, WE Pay).
    Returns dict with keys: amount_str, balance_str, has_balance, sender_phone, sender_name, raw_txn, or None."""
    clean = normalize_sms_text(sms_text)
    if not clean:
        return None
    if classify_wallet_sms(sms_text) != "incoming":
        return None

    # 1. Amount: supports Arabic ('مبلغ 500.00 جنيه', 'بمبلغ 110') and English ('Amount 100', 'Received EGP200')
    amount_match = re.search(
        r"(?:مبلغ|بمبلغ|Amount|received|added|deposited)\s*[:=]?\s*(?:EGP|LE|L\.E\.?)?\s*([\d\.]+)",
        clean,
        re.IGNORECASE,
    )

    # 2. Balance: supports 'رصيدك الحالي: 594.04 جنيه', 'رصيد محفظتك 1200', 'Available Balance: 227.10'
    balance_match = re.search(
        r"(?:رصيدك(?:\s*الحالي)?|رصيد\s*محفظتك(?:\s*الحالي)?|رصيد|Balance)\s*[:=]?\s*[^\d\r\n]{0,25}([\d\.]+)",
        clean,
        re.IGNORECASE,
    )

    # 3. Strip recipient's own wallet reference ('على رقم محفظتك 01055431933') before extracting sender phone
    without_own_wallet = re.sub(
        r"(?:على\s+)?رقم\s+محفظتك\s*[:=]?\s*(?:\+?20|0020)?0?\d{9,11}",
        " ",
        clean,
        flags=re.IGNORECASE,
    )

    sender_phone = None
    # Prefer Egyptian mobile pattern with optional +20 / 0020 country code
    eg_phone = re.search(
        r"(?:من\s+رقم|من|from)\s*[:=]?\s*(?:\+?20|0020)?(01[0125]\d{8}|1[0125]\d{8})(?!\d)",
        without_own_wallet,
        re.IGNORECASE,
    )
    if eg_phone:
        digits = eg_phone.group(1)
        sender_phone = digits if digits.startswith("0") else ("0" + digits)
    else:
        generic_phone = re.search(
            r"(?:(?:من\s+رقم|من|from)[^\d\r\n]{0,16}([0-9]{10,14})|رقم(?!\s*(?:العملية|المرجع))[^\d\r\n]{0,16}([0-9]{11}))(?!\d)",
            without_own_wallet,
            re.IGNORECASE,
        )
        if generic_phone:
            sender_phone = generic_phone.group(1) or generic_phone.group(2)
        elif allow_non_phone_deposits:
            if re.search(r"(?:instapay|انستاباي|إنستاباي)", without_own_wallet, re.IGNORECASE):
                sender_phone = "INSTAPAY"
            elif re.search(r"(?:fawry|فوري)", without_own_wallet, re.IGNORECASE):
                sender_phone = "FAWRY"
            elif re.search(r"(?:\bATM\b|ماكينة|صراف)", without_own_wallet, re.IGNORECASE):
                sender_phone = "ATM"

    # 4. Registered sender name ('المسجل بإسم SAYED RAMDAN...' / 'المسجل باسم Hamada M Eissa Ali')
    sender_name = ""
    name_match = re.search(
        r"(?:المسجل\s+ب[إأآا]سم|registered\s+(?:to|name|by))\s*[:=]?\s*(.+?)"
        r"(?=\s+على\s+رقم|\s+بتاريخ|\s+تاريخ\s+العملية|\s+رصيدك|[;\r\n]|(?:\.\s)|$)",
        clean,
        re.IGNORECASE,
    )
    if name_match:
        sender_name = re.sub(r"\s+", " ", name_match.group(1)).strip(" .;:-")

    # 5. Transaction / Operation ID ('رقم العملية: 026608897651', 'Txn 111111111', 'Ref: 009949743282')
    trans_match = _TXN_ID_RE.search(clean)

    if not (amount_match and sender_phone and trans_match):
        return None

    amount_str = amount_match.group(1).rstrip(".")
    balance_str = balance_match.group(1).rstrip(".") if balance_match else None
    if not amount_str:
        return None

    return {
        "amount_str": amount_str,
        "balance_str": balance_str if balance_str else None,
        "has_balance": bool(balance_str),
        "sender_phone": sender_phone,
        "sender_name": sender_name,
        "raw_txn": trans_match.group(1),
    }


def parse_wallet_ledger_sms(sms_text):
    """Parses non-sale wallet credit/debit SMS (transfers out, withdrawals, recharges, refunds, cash-in)
    so the POS can keep its tracked balance baseline in sync when the balance chain matches."""
    kind = classify_wallet_sms(sms_text)
    if kind not in ("credit", "debit"):
        return None

    clean = normalize_sms_text(sms_text).strip()
    clean = _LEADING_EN_DATE_RE.sub("", clean).strip()
    head = clean[:140]

    amount_str = None
    fee = 0.0

    # Mobile recharge in Arabic reports the actual wallet deduction (incl. tax) via 'وخصم X'
    deduct_m = re.search(r"وخصم\s*([\d\.]+)", clean)
    if deduct_m:
        amount_str = deduct_m.group(1).rstrip(".")
    else:
        for pat in (
            r"(?:مبلغ|amount(?:\s+of)?)\s*[:=]?\s*(?:EGP|LE|L\.E\.?)?\s*([\d\.]+)",
            r"(?:EGP|LE|L\.E\.?)\s*([\d\.]+)",
            r"([\d\.]+)\s*(?:جنيه|جنية|ج(?=\s|[.,;]|$)|L\.?\s*E\.?\b|EGP)",
        ):
            m = re.search(pat, head, re.IGNORECASE)
            if m:
                amount_str = m.group(1).rstrip(".")
                break
        fee_m = re.search(
            r"(?:fee\s+is|مصاريف\s+الخدمة|رسوم\s+الخدمة)\s*[:=]?\s*(?:EGP|LE|L\.E\.?)?\s*([\d\.]+)",
            clean,
            re.IGNORECASE,
        )
        if fee_m:
            try:
                fee = float(fee_m.group(1).rstrip("."))
            except ValueError:
                fee = 0.0

    if not amount_str:
        return None
    try:
        amount = float(amount_str)
    except ValueError:
        return None
    if amount <= 0:
        return None

    bal_m = re.search(
        r"(?:balance\s+is|Available\s+Balance|رصيد\s*محفظتك\s*الحالي|رصيد\s*حسابك(?:\s*ف[ىي]\s*فودافون\s*كاش)?\s*الحالي|رصيدك\s*الحالي)"
        r"\s*[:=]?\s*(?:EGP|LE|L\.E\.?)?\s*([\d\.]+)",
        clean,
        re.IGNORECASE,
    )
    balance = None
    if bal_m:
        try:
            balance = float(bal_m.group(1).rstrip("."))
        except ValueError:
            balance = None

    txn_m = _TXN_ID_RE.search(clean)
    raw_txn = txn_m.group(1) if txn_m else None

    return {
        "kind": kind,
        "amount": amount,
        "fee": fee,
        "balance": balance,
        "raw_txn": raw_txn,
    }


def build_qr_matrix(data):
    """Returns a 2D list of booleans representing a QR code for `data`, or None if qrcode is unavailable."""
    try:
        import qrcode
    except Exception:
        return None
    try:
        qr = qrcode.QRCode(
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=1,
            border=4,
        )
        qr.add_data(str(data))
        qr.make(fit=True)
        return qr.get_matrix()
    except Exception:
        return None


def secure_file(filepath):
    if not os.path.exists(filepath):
        return
    if filepath in _secured_files:   # icacls once per file per run
        return
    try:
        username = os.environ.get("USERNAME")
        if os.name == "nt" and username:
            subprocess.run(
                ["icacls", filepath, "/inheritance:r", "/grant", f"{username}:F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            _secured_files.add(filepath)
    except Exception as e:
        logger.error(f"Failed to secure {filepath}: {e}")


def atomic_write_json(filepath, payload):
    """Crash-safe JSON write via temp file + fsync + os.replace + Windows ACL re-application."""
    tmp = filepath + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp, filepath)
        _secured_files.discard(filepath)
        secure_file(filepath)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        raise


class SecureRotatingFileHandler(RotatingFileHandler):
    # RotatingFileHandler that re-applies the Windows ACL after every rollover
    def doRollover(self):
        super().doRollover()
        try:
            names = [self.baseFilename] + [f"{self.baseFilename}.{i}" for i in range(1, self.backupCount + 1)]
            for n in names:
                _secured_files.discard(n)
                secure_file(n)
        except Exception:
            pass


logger = logging.getLogger("POS_System")
logger.setLevel(logging.DEBUG)
if not logger.handlers:
    log_handler = SecureRotatingFileHandler("pos_system.log", maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8")
    log_formatter = logging.Formatter("%(asctime)s - %(levelname)s - [%(threadName)s] - %(message)s")
    log_handler.setFormatter(log_formatter)
    logger.addHandler(log_handler)

werk_log = logging.getLogger("werkzeug")
werk_log.setLevel(logging.ERROR)

logger.info("=== System Started (Phase 3 - Enhanced Edition) ===")

secure_file("pos_system.log")
secure_file("credentials.json")


def get_single_instance_lock():
    global instance_lock
    instance_lock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        instance_lock.bind(("127.0.0.1", 47582))
        return True
    except socket.error:
        return False


def detect_lan_ip():
    """Detects primary local Wi-Fi/LAN IP address without sending external packets."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
    except Exception:
        ip = "127.0.0.1"
    finally:
        try:
            s.close()
        except Exception:
            pass
    return ip


# ==========================================
# 2B. Windows Connected Printer Auto-Detection & Native Printing
# ==========================================
KNOWN_POS_USB_VIDS = {
    "04b8": "Epson",
    "0416": "Winbond/Xprinter",
    "1fc9": "NXP/Xprinter",
    "0483": "STM/Xprinter",
    "0fe6": "Rongta/Kontron",
    "1504": "Bixolon",
    "0519": "Star Micronics",
    "0525": "Sewoo/PLX",
    "20d1": "HPRT",
    "1d90": "Citizen",
    "6868": "Zjiang",
    "0471": "POS Thermal",
}

_THERMAL_PRINTER_RE = re.compile(
    r"(?:pos|thermal|receipt|\b58\b|\b80\b|58mm|80mm|epson|tm-|xprinter|xp-|rongta|rp-|rp58|rp80|"
    r"bixolon|srp-|star|tsp|hprt|gprinter|gp-|citizen|sewoo|zjiang|zj-)",
    re.IGNORECASE,
)

_VIRTUAL_PRINTER_RE = re.compile(
    r"(?:microsoft\s+print\s+to\s+pdf|xps\s+document\s+writer|onenote|\bfax\b|rustdesk|"
    r"send\s+to|adobe\s+pdf|foxit|cutepdf|pdfcreator)",
    re.IGNORECASE,
)

_VIRTUAL_PORT_PREFIXES = ("PORTPROMPT:", "FILE:", "NUL:", "SHRFAX:", "XPSPORT:")
_USB_VID_PID_RE = re.compile(r"VID_([0-9A-Fa-f]{4})&PID_([0-9A-Fa-f]{4})")


def scan_live_pnp_printers():
    """Returns (present_queue_names_lower_set, usb_devices_list) from Windows Plug-and-Play (setupapi.dll).
    Only currently connected/powered-on devices are returned (DIGCF_PRESENT). Safe on 32-bit & 64-bit Windows."""
    if os.name != "nt":
        return set(), []
    try:
        import ctypes
        from ctypes import wintypes

        setupapi = ctypes.WinDLL("setupapi.dll", use_last_error=True)

        class GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32

        class SP_DEVINFO_DATA(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("ClassGuid", GUID),
                ("DevInst", wintypes.DWORD),
                ("Reserved", ULONG_PTR),
            ]

        DIGCF_PRESENT = 0x00000002
        DIGCF_ALLCLASSES = 0x00000004
        SPDRP_DEVICEDESC = 0x00000000
        SPDRP_HARDWAREID = 0x00000001
        SPDRP_SERVICE = 0x00000004
        SPDRP_CLASS = 0x00000007
        SPDRP_FRIENDLYNAME = 0x0000000C

        setupapi.SetupDiGetClassDevsW.argtypes = [
            ctypes.POINTER(GUID), wintypes.LPCWSTR, wintypes.HWND, wintypes.DWORD,
        ]
        setupapi.SetupDiGetClassDevsW.restype = ctypes.c_void_p
        setupapi.SetupDiEnumDeviceInfo.argtypes = [
            ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(SP_DEVINFO_DATA),
        ]
        setupapi.SetupDiEnumDeviceInfo.restype = wintypes.BOOL
        setupapi.SetupDiGetDeviceRegistryPropertyW.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(SP_DEVINFO_DATA), wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD), wintypes.LPBYTE, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        setupapi.SetupDiGetDeviceRegistryPropertyW.restype = wintypes.BOOL
        setupapi.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
        setupapi.SetupDiDestroyDeviceInfoList.restype = wintypes.BOOL

        def _get_prop(h_info, dev_info, prop):
            buf = (ctypes.c_wchar * 512)()
            req = wintypes.DWORD(0)
            reg_type = wintypes.DWORD(0)
            ok = setupapi.SetupDiGetDeviceRegistryPropertyW(
                h_info, ctypes.byref(dev_info), prop, ctypes.byref(reg_type),
                ctypes.cast(buf, wintypes.LPBYTE), ctypes.sizeof(buf), ctypes.byref(req),
            )
            if not ok or req.value < 2:
                return ""
            raw = ctypes.wstring_at(buf, req.value // 2)
            return " | ".join([part for part in raw.split("\x00") if part])

        present_queues = set()
        usb_by_id = {}

        h_devs = setupapi.SetupDiGetClassDevsW(None, None, None, DIGCF_PRESENT | DIGCF_ALLCLASSES)
        invalid_handle = ctypes.c_void_p(-1).value
        if not h_devs or h_devs == invalid_handle:
            return set(), []

        try:
            idx = 0
            dev = SP_DEVINFO_DATA()
            dev.cbSize = ctypes.sizeof(SP_DEVINFO_DATA)
            while setupapi.SetupDiEnumDeviceInfo(h_devs, idx, ctypes.byref(dev)):
                idx += 1
                cls_name = _get_prop(h_devs, dev, SPDRP_CLASS).strip().lower()
                svc_name = _get_prop(h_devs, dev, SPDRP_SERVICE).strip().lower()
                hwid = _get_prop(h_devs, dev, SPDRP_HARDWAREID)

                if cls_name == "printqueue":
                    q_name = (_get_prop(h_devs, dev, SPDRP_FRIENDLYNAME) or _get_prop(h_devs, dev, SPDRP_DEVICEDESC)).strip()
                    if q_name:
                        present_queues.add(q_name.lower())
                    continue

                m = _USB_VID_PID_RE.search(hwid)
                if not m:
                    continue
                vid = m.group(1).lower()
                pid = m.group(2).lower()
                is_printer_usb = (
                    svc_name in ("usbprint", "winusb", "libusb0", "libusbk")
                    or cls_name == "printer"
                    or vid in KNOWN_POS_USB_VIDS
                )
                if not is_printer_usb:
                    continue

                friendly = (_get_prop(h_devs, dev, SPDRP_FRIENDLYNAME) or _get_prop(h_devs, dev, SPDRP_DEVICEDESC)).strip()
                if not friendly:
                    vendor = KNOWN_POS_USB_VIDS.get(vid, "USB Printer")
                    friendly = f"{vendor} ({vid}:{pid})"
                key = (vid, pid)
                existing = usb_by_id.get(key)
                if existing is None or (existing.get("service") not in ("usbprint", "winusb", "libusb0", "libusbk") and svc_name in ("usbprint", "winusb", "libusb0", "libusbk")):
                    usb_by_id[key] = {
                        "vid": vid,
                        "pid": pid,
                        "name": friendly,
                        "service": svc_name,
                    }
        finally:
            setupapi.SetupDiDestroyDeviceInfoList(h_devs)

        return present_queues, list(usb_by_id.values())
    except Exception as e:
        logger.debug(f"scan_live_pnp_printers failed: {e}")
        return set(), []


def detect_windows_printers(_pnp_result=None):
    """Enumerates Windows printers via winspool.drv (EnumPrintersW + GetDefaultPrinterW) and cross-checks
    live PnP USB/PrintQueue presence so unplugged printers are marked offline."""
    if os.name != "nt":
        return []
    try:
        import ctypes
        from ctypes import wintypes

        winspool = ctypes.WinDLL("winspool.drv", use_last_error=True)

        PRINTER_ENUM_LOCAL = 0x00000002
        PRINTER_ENUM_CONNECTIONS = 0x00000004
        PRINTER_ATTRIBUTE_WORK_OFFLINE = 0x00000400
        PRINTER_STATUS_OFFLINE = 0x00000080
        PRINTER_STATUS_NOT_AVAILABLE = 0x00001000

        class PRINTER_INFO_2W(ctypes.Structure):
            _fields_ = [
                ("pServerName", wintypes.LPWSTR),
                ("pPrinterName", wintypes.LPWSTR),
                ("pShareName", wintypes.LPWSTR),
                ("pPortName", wintypes.LPWSTR),
                ("pDriverName", wintypes.LPWSTR),
                ("pComment", wintypes.LPWSTR),
                ("pLocation", wintypes.LPWSTR),
                ("pDevMode", wintypes.LPVOID),
                ("pSepFile", wintypes.LPWSTR),
                ("pPrintProcessor", wintypes.LPWSTR),
                ("pDatatype", wintypes.LPWSTR),
                ("pParameters", wintypes.LPWSTR),
                ("pSecurityDescriptor", wintypes.LPVOID),
                ("Attributes", wintypes.DWORD),
                ("Priority", wintypes.DWORD),
                ("DefaultPriority", wintypes.DWORD),
                ("StartTime", wintypes.DWORD),
                ("UntilTime", wintypes.DWORD),
                ("Status", wintypes.DWORD),
                ("cJobs", wintypes.DWORD),
                ("AveragePPM", wintypes.DWORD),
            ]

        winspool.EnumPrintersW.argtypes = [
            wintypes.DWORD, wintypes.LPWSTR, wintypes.DWORD,
            wintypes.LPBYTE, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
        ]
        winspool.EnumPrintersW.restype = wintypes.BOOL
        winspool.GetDefaultPrinterW.argtypes = [wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        winspool.GetDefaultPrinterW.restype = wintypes.BOOL

        default_name = ""
        cch = wintypes.DWORD(0)
        winspool.GetDefaultPrinterW(None, ctypes.byref(cch))
        if cch.value:
            buf = ctypes.create_unicode_buffer(cch.value)
            if winspool.GetDefaultPrinterW(buf, ctypes.byref(cch)):
                default_name = buf.value.strip()

        flags = PRINTER_ENUM_LOCAL | PRINTER_ENUM_CONNECTIONS
        needed = wintypes.DWORD(0)
        returned = wintypes.DWORD(0)
        winspool.EnumPrintersW(flags, None, 2, None, 0, ctypes.byref(needed), ctypes.byref(returned))
        if not needed.value:
            return []

        raw = (ctypes.c_byte * needed.value)()
        if not winspool.EnumPrintersW(
            flags, None, 2, ctypes.cast(raw, wintypes.LPBYTE), needed.value,
            ctypes.byref(needed), ctypes.byref(returned),
        ):
            return []

        present_queues, usb_devs = _pnp_result if _pnp_result is not None else scan_live_pnp_printers()
        has_live_usbprint = any(d.get("service") == "usbprint" for d in usb_devs)

        arr = ctypes.cast(raw, ctypes.POINTER(PRINTER_INFO_2W))
        printers = []
        for i in range(returned.value):
            pi = arr[i]
            name = (pi.pPrinterName or "").strip()
            if not name:
                continue
            port = (pi.pPortName or "").strip()
            driver = (pi.pDriverName or "").strip()
            attrs = int(pi.Attributes)
            status = int(pi.Status)

            is_default = bool(default_name and name.lower() == default_name.lower())
            is_virtual = bool(_VIRTUAL_PRINTER_RE.search(f"{name} {driver}")) or port.upper().startswith(_VIRTUAL_PORT_PREFIXES)
            spool_offline = bool(attrs & PRINTER_ATTRIBUTE_WORK_OFFLINE) or bool(status & (PRINTER_STATUS_OFFLINE | PRINTER_STATUS_NOT_AVAILABLE))
            if not is_virtual and port.upper().startswith("USB"):
                if (present_queues and name.lower() not in present_queues) or not has_live_usbprint:
                    spool_offline = True

            is_offline = spool_offline and not is_virtual
            is_connected = (not is_offline) and (not is_virtual)
            is_thermal = (not is_virtual) and bool(_THERMAL_PRINTER_RE.search(f"{name} {driver}"))

            printers.append({
                "name": name,
                "port": port,
                "driver": driver,
                "is_default": is_default,
                "is_offline": is_offline,
                "is_virtual": is_virtual,
                "is_thermal": is_thermal,
                "is_connected": is_connected,
            })

        printers.sort(key=lambda p: (
            not p["is_connected"],
            not (p["is_connected"] and p["is_thermal"]),
            not p["is_default"],
            p["is_virtual"],
            p["name"].lower(),
        ))
        return printers
    except Exception as e:
        logger.debug(f"detect_windows_printers failed: {e}")
        return []


def choose_best_printer(win_printers, usb_devices, fallback_vid="04b8", fallback_pid="0202", usb_backend_available=True):
    """Selects the best currently connected physical printer.
    Never auto-selects offline printers or virtual PDF/XPS/OneNote printers."""
    connected = [p for p in (win_printers or []) if p.get("is_connected") and not p.get("is_virtual")]
    if connected:
        thermal = [p for p in connected if p.get("is_thermal")]
        if thermal:
            thermal.sort(key=lambda p: (not p.get("is_default"), p.get("name", "").lower()))
            chosen = thermal[0]
            return {"backend": "windows", "printer_name": chosen["name"], "reason": "Connected thermal printer", "printer": chosen}
        defaults = [p for p in connected if p.get("is_default")]
        if defaults:
            chosen = defaults[0]
            return {"backend": "windows", "printer_name": chosen["name"], "reason": "Connected default printer", "printer": chosen}
        chosen = connected[0]
        return {"backend": "windows", "printer_name": chosen["name"], "reason": "Connected Windows printer", "printer": chosen}

    if usb_backend_available and usb_devices:
        fv = str(fallback_vid or "").strip().lower()
        fp = str(fallback_pid or "").strip().lower()
        for d in usb_devices:
            if d.get("vid", "").lower() == fv and d.get("pid", "").lower() == fp:
                return {"backend": "usb", "vid": d["vid"], "pid": d["pid"], "name": d.get("name", ""), "reason": "Connected USB POS printer"}
        for d in usb_devices:
            if d.get("service", "").lower() in ("winusb", "libusb0", "libusbk"):
                return {"backend": "usb", "vid": d["vid"], "pid": d["pid"], "name": d.get("name", ""), "reason": "Connected USB POS printer"}
        d = usb_devices[0]
        return {"backend": "usb", "vid": d["vid"], "pid": d["pid"], "name": d.get("name", ""), "reason": "Connected USB POS printer"}

    return None


def build_escpos_raw_bytes(parts, copies=1, is_reprint=False, do_cut=True):
    """Builds a raw ESC/POS byte payload (for Windows Spooler RAW mode) without needing libusb/Zadig."""
    all_text = "\n".join([
        parts.get("shop_name", ""),
        parts.get("subtitle", ""),
        parts.get("body_text", ""),
        parts.get("status_banner", ""),
        parts.get("footer", ""),
    ])
    has_non_ascii = any(ord(ch) > 127 for ch in all_text)

    def _enc(text):
        if has_non_ascii:
            return text.encode("cp1256", errors="replace")
        return text.encode("ascii", errors="replace")

    buf = bytearray()
    count = 1 if is_reprint else max(1, min(3, int(copies or 1)))
    for _ in range(count):
        buf.extend(b"\x1b@")  # ESC @ Initialize
        if has_non_ascii:
            buf.extend(b"\x1bt\x16")  # Select CP1256 / Arabic codepage on ESC/POS printers
        # Shop name: center + bold + double width/height
        buf.extend(b"\x1ba\x01\x1bE\x01\x1d!\x11")
        buf.extend(_enc(parts.get("shop_name", "") + "\n"))
        # Divider: center + bold + normal size
        buf.extend(b"\x1d!\x00\x1ba\x01\x1bE\x01")
        buf.extend(_enc(parts.get("divider", "") + "\n"))
        if parts.get("subtitle"):
            buf.extend(b"\x1ba\x01\x1bE\x00")
            buf.extend(_enc(parts["subtitle"] + "\n"))
        buf.extend(b"\n")
        if is_reprint:
            buf.extend(b"\x1ba\x01\x1bE\x01")
            buf.extend(b"*** REPRINT ***\n\n")
        if parts.get("body_text"):
            buf.extend(b"\x1ba\x00\x1bE\x00\x1d!\x00")
            buf.extend(_enc(parts["body_text"] + "\n\n"))
        buf.extend(b"\x1ba\x01\x1bE\x01")
        buf.extend(_enc(parts.get("status_banner", "") + "\n"))
        if parts.get("footer"):
            buf.extend(b"\x1ba\x01\x1bE\x00")
            buf.extend(_enc("\n" + parts["footer"] + "\n"))
        buf.extend(b"\n\n\n\n")
        if do_cut:
            buf.extend(b"\x1dV\x42\x00")  # GS V 66 0 partial cut
    return bytes(buf)


def print_windows_raw(printer_name, raw_bytes, doc_name="E-Wallets POS Receipt"):
    """Sends raw ESC/POS bytes directly to an installed Windows printer via winspool.drv."""
    if os.name != "nt":
        raise RuntimeError("Windows spooler printing is only available on Windows.")
    import ctypes
    from ctypes import wintypes

    winspool = ctypes.WinDLL("winspool.drv", use_last_error=True)

    class DOC_INFO_1W(ctypes.Structure):
        _fields_ = [
            ("pDocName", wintypes.LPWSTR),
            ("pOutputFile", wintypes.LPWSTR),
            ("pDatatype", wintypes.LPWSTR),
        ]

    winspool.OpenPrinterW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
    winspool.OpenPrinterW.restype = wintypes.BOOL
    winspool.StartDocPrinterW.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p]
    winspool.StartDocPrinterW.restype = wintypes.DWORD
    winspool.StartPagePrinter.argtypes = [ctypes.c_void_p]
    winspool.StartPagePrinter.restype = wintypes.BOOL
    winspool.WritePrinter.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    winspool.WritePrinter.restype = wintypes.BOOL
    winspool.EndPagePrinter.argtypes = [ctypes.c_void_p]
    winspool.EndPagePrinter.restype = wintypes.BOOL
    winspool.EndDocPrinter.argtypes = [ctypes.c_void_p]
    winspool.EndDocPrinter.restype = wintypes.BOOL
    winspool.ClosePrinter.argtypes = [ctypes.c_void_p]
    winspool.ClosePrinter.restype = wintypes.BOOL

    h_printer = ctypes.c_void_p()
    if not winspool.OpenPrinterW(printer_name, ctypes.byref(h_printer), None):
        raise OSError(ctypes.get_last_error(), f"OpenPrinterW failed for '{printer_name}'")
    try:
        di = DOC_INFO_1W(doc_name, None, "RAW")
        job_id = winspool.StartDocPrinterW(h_printer, 1, ctypes.byref(di))
        if job_id == 0:
            raise OSError(ctypes.get_last_error(), f"StartDocPrinterW failed for '{printer_name}'")
        try:
            if not winspool.StartPagePrinter(h_printer):
                raise OSError(ctypes.get_last_error(), f"StartPagePrinter failed for '{printer_name}'")
            try:
                written = wintypes.DWORD(0)
                if not winspool.WritePrinter(h_printer, raw_bytes, len(raw_bytes), ctypes.byref(written)):
                    raise OSError(ctypes.get_last_error(), f"WritePrinter failed for '{printer_name}'")
                if written.value != len(raw_bytes):
                    raise OSError(f"Incomplete write to '{printer_name}': {written.value}/{len(raw_bytes)} bytes")
            finally:
                winspool.EndPagePrinter(h_printer)
        finally:
            winspool.EndDocPrinter(h_printer)
    finally:
        winspool.ClosePrinter(h_printer)


def print_windows_gdi(printer_name, parts, width_cols=32, copies=1, is_reprint=False, doc_name="E-Wallets POS Receipt"):
    """Prints a formatted Unicode (Arabic + English) receipt via Windows GDI (gdi32.dll + user32.dll).
    Works with any Windows thermal driver, office laser/inkjet printer, or PDF printer."""
    if os.name != "nt":
        raise RuntimeError("Windows GDI printing is only available on Windows.")
    import ctypes
    from ctypes import wintypes

    gdi32 = ctypes.WinDLL("gdi32.dll", use_last_error=True)
    user32 = ctypes.WinDLL("user32.dll", use_last_error=True)

    class DOCINFOW(ctypes.Structure):
        _fields_ = [
            ("cbSize", ctypes.c_int),
            ("lpszDocName", wintypes.LPCWSTR),
            ("lpszOutput", wintypes.LPCWSTR),
            ("lpszDatatype", wintypes.LPCWSTR),
            ("fwType", wintypes.DWORD),
        ]

    gdi32.CreateDCW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p]
    gdi32.CreateDCW.restype = ctypes.c_void_p
    gdi32.DeleteDC.argtypes = [ctypes.c_void_p]
    gdi32.DeleteDC.restype = wintypes.BOOL
    gdi32.StartDocW.argtypes = [ctypes.c_void_p, ctypes.POINTER(DOCINFOW)]
    gdi32.StartDocW.restype = ctypes.c_int
    gdi32.EndDoc.argtypes = [ctypes.c_void_p]
    gdi32.EndDoc.restype = ctypes.c_int
    gdi32.StartPage.argtypes = [ctypes.c_void_p]
    gdi32.StartPage.restype = ctypes.c_int
    gdi32.EndPage.argtypes = [ctypes.c_void_p]
    gdi32.EndPage.restype = ctypes.c_int
    gdi32.GetDeviceCaps.argtypes = [ctypes.c_void_p, ctypes.c_int]
    gdi32.GetDeviceCaps.restype = ctypes.c_int
    gdi32.SetBkMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
    gdi32.SetBkMode.restype = ctypes.c_int
    gdi32.SetTextColor.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    gdi32.SetTextColor.restype = wintypes.DWORD
    gdi32.CreateFontW.argtypes = [
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        wintypes.LPCWSTR,
    ]
    gdi32.CreateFontW.restype = ctypes.c_void_p
    gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    gdi32.SelectObject.restype = ctypes.c_void_p
    gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
    gdi32.DeleteObject.restype = wintypes.BOOL
    user32.DrawTextW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(wintypes.RECT), wintypes.UINT]
    user32.DrawTextW.restype = ctypes.c_int

    HORZRES, VERTRES, LOGPIXELSX, LOGPIXELSY = 8, 10, 88, 90
    DT_LEFT, DT_CENTER, DT_WORDBREAK, DT_CALCRECT, DT_NOPREFIX = 0x0000, 0x0001, 0x0010, 0x0400, 0x0800

    hdc = gdi32.CreateDCW("WINSPOOL", printer_name, None, None)
    if not hdc:
        raise OSError(ctypes.get_last_error(), f"CreateDCW failed for '{printer_name}'")

    try:
        di = DOCINFOW()
        di.cbSize = ctypes.sizeof(DOCINFOW)
        di.lpszDocName = doc_name
        di.lpszOutput = None
        di.lpszDatatype = None
        di.fwType = 0
        if gdi32.StartDocW(hdc, ctypes.byref(di)) <= 0:
            raise OSError(ctypes.get_last_error(), f"StartDocW failed for '{printer_name}'")

        try:
            horz_res = max(180, gdi32.GetDeviceCaps(hdc, HORZRES))
            vert_res = max(200, gdi32.GetDeviceCaps(hdc, VERTRES))
            dpi_x = max(72, gdi32.GetDeviceCaps(hdc, LOGPIXELSX))
            dpi_y = max(72, gdi32.GetDeviceCaps(hdc, LOGPIXELSY))
            cols = max(24, min(64, int(width_cols or 32)))
            strip_w = min(horz_res, max(180, int((2.15 if cols <= 34 else 2.95) * dpi_x)))
            pad = max(4, int(0.06 * dpi_x))
            x0 = max(4, int(0.15 * dpi_x)) if horz_res > int(3.5 * dpi_x) else pad
            x1 = min(horz_res - pad, x0 + strip_w - 2 * pad)
            if x1 <= x0 + 60:
                x0, x1 = 4, horz_res - 4

            base_h = max(12, int((x1 - x0) / max(cols * 0.62, 16)))
            title_h = max(16, int(base_h * 1.45))

            font_title = gdi32.CreateFontW(-title_h, 0, 0, 0, 700, 0, 0, 0, 1, 0, 0, 0, 0, "Consolas")
            font_bold = gdi32.CreateFontW(-base_h, 0, 0, 0, 700, 0, 0, 0, 1, 0, 0, 0, 0, "Consolas")
            font_reg = gdi32.CreateFontW(-base_h, 0, 0, 0, 400, 0, 0, 0, 1, 0, 0, 0, 0, "Consolas")

            blocks = [
                (parts.get("shop_name", ""), font_title, DT_CENTER),
                (parts.get("divider", ""), font_bold, DT_CENTER),
            ]
            if parts.get("subtitle"):
                blocks.append((parts["subtitle"], font_reg, DT_CENTER))
            blocks.append(("", font_reg, DT_LEFT))
            if is_reprint:
                blocks.append(("*** REPRINT ***", font_bold, DT_CENTER))
                blocks.append(("", font_reg, DT_LEFT))
            if parts.get("body_text"):
                for line in parts["body_text"].splitlines():
                    blocks.append((line, font_reg, DT_LEFT))
                blocks.append(("", font_reg, DT_LEFT))
            for line in parts.get("status_banner", "").splitlines():
                blocks.append((line, font_bold, DT_CENTER))
            if parts.get("footer"):
                blocks.append(("", font_reg, DT_LEFT))
                for line in parts["footer"].splitlines():
                    blocks.append((line, font_reg, DT_CENTER))

            count = 1 if is_reprint else max(1, min(3, int(copies or 1)))
            try:
                for _ in range(count):
                    if gdi32.StartPage(hdc) <= 0:
                        raise OSError(ctypes.get_last_error(), f"StartPage failed for '{printer_name}'")
                    try:
                        gdi32.SetBkMode(hdc, 1)
                        gdi32.SetTextColor(hdc, 0x000000)
                        top_margin = max(6, int(0.08 * dpi_y))
                        y = top_margin
                        line_gap = max(2, int(base_h * 0.2))
                        old_font = gdi32.SelectObject(hdc, font_reg)
                        try:
                            for text_line, fnt, align_flag in blocks:
                                if not text_line:
                                    y += int(base_h * 0.7)
                                    continue
                                gdi32.SelectObject(hdc, fnt)
                                rc_calc = wintypes.RECT(x0, y, x1, y + base_h)
                                flags = align_flag | DT_WORDBREAK | DT_NOPREFIX
                                h_px = user32.DrawTextW(hdc, text_line, -1, ctypes.byref(rc_calc), flags | DT_CALCRECT)
                                h_px = max(base_h, h_px)
                                if y + h_px > vert_res - top_margin:
                                    gdi32.EndPage(hdc)
                                    gdi32.StartPage(hdc)
                                    gdi32.SetBkMode(hdc, 1)
                                    gdi32.SetTextColor(hdc, 0x000000)
                                    gdi32.SelectObject(hdc, fnt)
                                    y = top_margin
                                rc_draw = wintypes.RECT(x0, y, x1, y + h_px + line_gap)
                                user32.DrawTextW(hdc, text_line, -1, ctypes.byref(rc_draw), flags)
                                y += h_px + line_gap
                        finally:
                            if old_font:
                                gdi32.SelectObject(hdc, old_font)
                    finally:
                        gdi32.EndPage(hdc)
            finally:
                for fnt in (font_title, font_bold, font_reg):
                    if fnt:
                        gdi32.DeleteObject(fnt)
        finally:
            gdi32.EndDoc(hdc)
    finally:
        gdi32.DeleteDC(hdc)


class EWalletsPOSApp:
    def __init__(self, root):
        self.root = root
        self.root.title("E-Wallets Unified POS (Windows 7-11)")
        self.root.geometry("1120x760")
        self.root.minsize(940, 640)
        try:
            self.root.configure(bg=THEME["bg_app"])
        except Exception:
            pass

        self._configure_styles()

        self.is_running = False
        self.state_lock = threading.RLock()   # guards security_db / sheets_queue / ip_bans / sqlite
        self.stop_event = threading.Event()
        self.http_server = None
        self.worker = None
        self.rows_by_iid = {}
        self.recent_balance_msgs = []     # (timestamp, wallet, balance) of balance replies seen lately
        self.verify_armed_until = 0.0
        self.modem_jobs = []              # callables(ser) run by the listener thread that owns the phone
        self.sms_outbox, self.modem_ready = [], False      # SMS waiting for the listener thread / phone connected & initialised
        self.approval_codes, self.approval_sms_times = {}, []   # txn -> {code, exp, tries} (memory only) / send times
        self.flask_app = Flask(__name__)

        self.ip_bans = {}
        self.ip_attempts = {}

        self.daily_totals = {}
        self.current_date_str = datetime.now().strftime("%Y-%m-%d")
        self.sheets_queue = []
        self.sheets_worker_running = False
        self._cached_sheet = None
        self._cached_sheet_name = None

        self.setup_flask_routes()
        self.load_settings()
        self.load_security_db()
        self._init_seen_sqlite()

        self._build_top_header()

        self.notebook = ttk.Notebook(root)
        self.notebook.pack(fill="both", expand=True, padx=16, pady=(8, 16))

        self.tab_dashboard = ttk.Frame(self.notebook, style="App.TFrame")
        self.tab_receipt = ttk.Frame(self.notebook, style="App.TFrame")
        self.tab_settings = ttk.Frame(self.notebook, style="App.TFrame")

        self.notebook.add(self.tab_dashboard, text="  Dashboard  ")
        self.notebook.add(self.tab_receipt, text="  Receipt Designer  ")
        self.notebook.add(self.tab_settings, text="  Settings & Controls  ")
        self.tab_help = ttk.Frame(self.notebook, style="App.TFrame")
        self.notebook.add(self.tab_help, text="  Help  ")

        self.build_dashboard()
        self.build_receipt_designer()
        self.build_settings()
        self.build_help()
        self.load_history_to_dashboard()

        try:
            self.notebook.bind("<<NotebookTabChanged>>", self._on_notebook_tab_changed)
        except Exception:
            pass

        self._bind_shortcuts()
        self._refresh_phone_status()
        self.check_security_warnings()

        self.root.protocol("WM_DELETE_WINDOW", self.on_closing)

        # Start background Sheets Queue Worker
        self.start_sheets_worker()
        self.root.after(60000, self.daily_tick)
        self.root.after(4000, self._printer_hotplug_tick)

    def _configure_styles(self):
        style = ttk.Style()
        style.theme_use("clam")
        style.configure("App.TFrame", background=THEME["bg_app"])
        style.configure("Card.TFrame", background=THEME["bg_card"], relief="solid", borderwidth=1)
        style.configure("TFrame", background=THEME["bg_app"])
        style.configure("TLabelframe", background=THEME["bg_card"], borderwidth=1, relief="solid")
        style.configure("TLabelframe.Label", background=THEME["bg_card"], foreground=THEME["fg_primary"], font=("Segoe UI", 10, "bold"))
        style.configure("TNotebook", background=THEME["bg_app"], borderwidth=0)
        style.configure("TNotebook.Tab", font=("Segoe UI", 10, "bold"), padding=(16, 8))
        style.map(
            "TNotebook.Tab",
            background=[("selected", THEME["bg_card"]), ("!selected", "#E2E8F0")],
            foreground=[("selected", THEME["primary"]), ("!selected", THEME["fg_secondary"])],
        )
        style.configure("Treeview.Heading", font=("Segoe UI", 10, "bold"), background="#E2E8F0", foreground=THEME["fg_primary"], padding=(8, 6))
        style.configure("Treeview", font=("Segoe UI", 10), rowheight=32, background=THEME["bg_card"], fieldbackground=THEME["bg_card"], foreground=THEME["fg_primary"])
        style.map("Treeview", background=[("selected", "#DBEAFE")], foreground=[("selected", "#1E3A8A")])

        style.configure("TButton", font=("Segoe UI", 10, "bold"), padding=(12, 7))
        style.configure("Primary.TButton", font=("Segoe UI", 10, "bold"), padding=(16, 8), background=THEME["primary"], foreground="#FFFFFF")
        style.map(
            "Primary.TButton",
            background=[("active", THEME["primary_active"]), ("disabled", "#94A3B8")],
            foreground=[("disabled", "#F1F5F9")],
        )
        style.configure("Success.TButton", font=("Segoe UI", 10, "bold"), padding=(14, 8), background=THEME["success_fg"], foreground="#FFFFFF")
        style.map("Success.TButton", background=[("active", "#166534"), ("disabled", "#94A3B8")])
        style.configure("Danger.TButton", font=("Segoe UI", 10, "bold"), padding=(14, 8), background=THEME["danger_fg"], foreground="#FFFFFF")
        style.map("Danger.TButton", background=[("active", "#991B1B"), ("disabled", "#94A3B8")])

        style.configure("TLabel", font=("Segoe UI", 10), background=THEME["bg_app"], foreground=THEME["fg_primary"])
        style.configure("Card.TLabel", font=("Segoe UI", 10), background=THEME["bg_card"], foreground=THEME["fg_primary"])
        style.configure("Muted.TLabel", font=("Segoe UI", 9), background=THEME["bg_card"], foreground=THEME["fg_secondary"])
        style.configure("Header.TLabel", font=("Segoe UI", 14, "bold"), background=THEME["bg_app"], foreground=THEME["fg_primary"])
        style.configure("TCheckbutton", font=("Segoe UI", 10), background=THEME["bg_card"], foreground=THEME["fg_primary"])
        style.configure("TRadiobutton", font=("Segoe UI", 10), background=THEME["bg_card"], foreground=THEME["fg_primary"])

    def _build_top_header(self):
        header = tk.Frame(self.root, bg=THEME["bg_header"], padx=20, pady=12)
        header.pack(fill="x")

        left = tk.Frame(header, bg=THEME["bg_header"])
        left.pack(side="left")
        tk.Label(
            left,
            text="E-Wallets Unified POS",
            font=("Segoe UI", 15, "bold"),
            bg=THEME["bg_header"],
            fg=THEME["fg_header"],
        ).pack(anchor="w")
        tk.Label(
            left,
            text="Vodafone Cash  •  Orange Cash  •  Etisalat Cash  •  WE Pay",
            font=("Segoe UI", 9),
            bg=THEME["bg_header"],
            fg=THEME["fg_header_sub"],
        ).pack(anchor="w")
        self.phone_label = tk.Label(left, text="📱 …", font=("Segoe UI", 9), bg=THEME["bg_header"], fg=THEME["fg_header_sub"])
        self.phone_label.pack(anchor="w")

        right = tk.Frame(header, bg=THEME["bg_header"])
        right.pack(side="right")
        self.status_label = tk.Label(
            right,
            text="● STOPPED",
            font=("Segoe UI", 11, "bold"),
            bg="#FEE2E2",
            fg=THEME["danger_fg"],
            padx=14,
            pady=6,
        )
        self.status_label.pack(side="right")
        self.stop_btn = ttk.Button(right, text="■ Stop", style="Danger.TButton", command=self.stop_system_ui, state="disabled")
        self.stop_btn.pack(side="right", padx=(0, 10))
        self.start_btn = ttk.Button(right, text="▶ Start System (F5)", style="Primary.TButton", command=self.start_system)
        self.start_btn.pack(side="right", padx=(0, 6))

    def build_help(self):
        box = tk.Text(self.tab_help, wrap="word", font=("Segoe UI", 11), relief="flat", padx=18, pady=14, bg=THEME["bg_card"])
        box.insert("1.0", HELP_TEXT)
        box.config(state="disabled")
        sb = ttk.Scrollbar(self.tab_help, command=box.yview)
        box.config(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        box.pack(fill="both", expand=True, padx=16, pady=16)

    def _bind_shortcuts(self):
        try:
            self.root.bind("<F5>", lambda e: self.stop_system_ui() if self.is_running else self.start_system())
            self.root.bind("<Control-p>", lambda e: self.reprint_selected())
            self.root.bind("<Control-Return>", lambda e: self.approve_selected())
        except Exception:
            pass

    def on_closing(self):
        logger.info("Closing system...")
        self.is_running = False
        self.stop_event.set()
        self.sheets_worker_running = False
        srv, self.http_server = self.http_server, None
        if srv is not None:
            try:
                threading.Thread(target=srv.shutdown, daemon=True).start()
            except Exception:
                pass
        self.root.destroy()

    def check_security_warnings(self):
        if self.settings.get("api_key") == "123456789":
            logger.warning("Default API key in use!")
            messagebox.showwarning(
                "Security Warning",
                "You are using the default API key (123456789).\nGenerate a new one from Settings & Controls.",
            )

    # ==========================================
    # 3. Settings & Durable Persistence
    # ==========================================
    @staticmethod
    def default_settings_dict(api_key=None):
        return {
            "mode": "serial",
            "com_port": "AUTO",
            "serial_baud": "9600",
            "modem_driver": "AT",
            "approval_sms_enabled": False,
            "approval_owner_phone": "",
            "gammu_path": "gammu",
            "gammu_connection": "at",
            "serial_poll_sec": "3",
            "delete_sim_sms": True,
            "flask_port": "5000",
            "api_key": api_key or secrets.token_hex(16),
            "webhook_max_attempts": "5",
            "webhook_ban_minutes": "5",
            "enabled_wallets": list(CANONICAL_WALLETS),
            "extra_senders": "",
            "allow_non_phone_deposits": True,
            "track_ledger_balance": True,
            "require_balance": True,
            "balance_tolerance": "0.10",
            "min_amount": "0.01",
            "max_amount": "200000",
            "auto_approve_enabled": True,
            "auto_approve_max": "1000",
            "balance_verify_enabled": True,
            "verify_require_arm": False,
            "arm_duration_sec": "180",
            "notifications_enabled": True,
            "sheets_enabled": False,
            "sheet_name": "VFCash_Log",
            "printer_mode": "auto",
            "printer_name": "",
            "printer_win_datatype": "gdi",
            "printer_vid": "04b8",
            "printer_pid": "0202",
            # Editable receipt settings
            "auto_print_enabled": True,
            "print_on_review": True,
            "receipt_width": "32",
            "receipt_style": "classic",
            "receipt_copies": "1",
            "receipt_cut": True,
            "receipt_shop_name": "E-WALLET PAYMENT",
            "receipt_subtitle": "",
            "receipt_paid_banner": "--- PAID ---",
            "receipt_review_banner": "--- NEEDS REVIEW ---\nCHECK APP BALANCE",
            "receipt_footer": "",
            "receipt_show_wallet": True,
            "receipt_show_amount": True,
            "receipt_show_sender": True,
            "receipt_mask_sender": False,
            "receipt_show_sender_name": True,
            "receipt_show_txn": True,
            "receipt_show_datetime": True,
            "receipt_use_custom_template": False,
            "receipt_custom_template": DEFAULT_RECEIPT_TEMPLATE,
        }

    def load_settings(self):
        defaults = self.default_settings_dict()
        if os.path.exists(CONFIG_FILE):
            try:
                with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    self.settings = {**defaults, **loaded}
                else:
                    self.settings = defaults
                logger.info("Settings loaded.")
            except Exception as e:
                logger.error(f"Error reading settings: {e}", exc_info=True)
                self.settings = defaults
        else:
            self.settings = defaults

    def _init_seen_sqlite(self):
        """Creates a durable SQLite table for unlimited historical transaction ID replay protection."""
        with self.state_lock:
            try:
                conn = sqlite3.connect(SEEN_SQLITE_FILE)
                try:
                    conn.execute("PRAGMA journal_mode=WAL")
                    conn.execute(
                        "CREATE TABLE IF NOT EXISTS seen_txns ("
                        "txn_id TEXT PRIMARY KEY, "
                        "created_at TEXT NOT NULL)"
                    )
                    now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    existing = self.security_db.get("processed_ids", [])
                    if existing:
                        conn.executemany(
                            "INSERT OR IGNORE INTO seen_txns (txn_id, created_at) VALUES (?, ?)",
                            [(str(tid), now_iso) for tid in existing],
                        )
                    conn.commit()
                finally:
                    conn.close()
                secure_file(SEEN_SQLITE_FILE)
            except Exception as e:
                logger.error(f"SQLite replay ledger init error: {e}")

    def _has_seen_txn_durable(self, unique_txn_id):
        if unique_txn_id in self.security_db["processed_ids"]:
            return True
        if not os.path.exists(SEEN_SQLITE_FILE):
            return False
        try:
            conn = sqlite3.connect(SEEN_SQLITE_FILE)
            try:
                cur = conn.execute("SELECT 1 FROM seen_txns WHERE txn_id = ? LIMIT 1", (unique_txn_id,))
                return cur.fetchone() is not None
            finally:
                conn.close()
        except Exception:
            return False

    def _record_seen_txn_durable(self, unique_txn_id):
        if unique_txn_id not in self.security_db["processed_ids"]:
            self.security_db["processed_ids"].append(unique_txn_id)
        try:
            if os.path.exists(SEEN_SQLITE_FILE):
                conn = sqlite3.connect(SEEN_SQLITE_FILE)
                try:
                    conn.execute(
                        "INSERT OR IGNORE INTO seen_txns (txn_id, created_at) VALUES (?, ?)",
                        (unique_txn_id, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
                    )
                    conn.commit()
                finally:
                    conn.close()
        except Exception as e:
            logger.error(f"SQLite record error: {e}")

    def load_security_db(self):
        if os.path.exists(SECURITY_DB_FILE):
            try:
                with open(SECURITY_DB_FILE, "r", encoding="utf-8") as f:
                    self.security_db = json.load(f)
            except Exception as e:
                logger.error(f"Error reading DB: {e}", exc_info=True)
                self.security_db = {"last_balance": None, "processed_ids": [], "pending_sheets": []}
        else:
            self.security_db = {"last_balance": None, "processed_ids": [], "pending_sheets": []}

        self.security_db.setdefault("processed_ids", [])
        if not isinstance(self.security_db.get("balances"), dict):
            self.security_db["balances"] = {}
        if not isinstance(self.security_db.get("pending_balances"), dict):
            self.security_db["pending_balances"] = {}
        if not isinstance(self.security_db.get("balance_seq"), dict):
            self.security_db["balance_seq"] = {}
        if not isinstance(self.security_db.get("seq"), int):
            self.security_db["seq"] = 0
        self.security_db.pop("last_balance", None)
        self._migrate_db()
        if not isinstance(self.security_db.get("pending_sheets"), list):
            self.security_db["pending_sheets"] = []
        self.sheets_queue = self.security_db["pending_sheets"]

    def _migrate_db(self):
        try:
            db = self.security_db
            bal, seqs = db["balances"], db["balance_seq"]
            for w, v in list(bal.items()):
                if isinstance(v, dict):
                    bal[w] = float(v.get("val", v.get("balance", 0)))
                    seqs[w] = int(v.get("seq", 0))
                else:
                    try:
                        bal[w] = float(v)
                    except (TypeError, ValueError):
                        del bal[w]
            pend = db["pending_balances"]
            for k, v in list(pend.items()):
                wallet = k.rsplit("_", 1)[0]
                if isinstance(v, dict):
                    val = v.get("balance", v.get("val"))
                    if val is None:
                        del pend[k]
                        continue
                    pend[k] = dict(v, wallet=wallet, balance=float(val), seq=int(v.get("seq", 0)))
                else:
                    pend[k] = {"wallet": wallet, "balance": float(v), "seq": 0}
            if isinstance(db.get("txn_counter"), int):
                db["seq"] = max(db["seq"], db["txn_counter"])
        except Exception as e:
            logger.error(f"DB migration problem: {e}", exc_info=True)

    def save_security_db(self):
        with self.state_lock:
            self.security_db["processed_ids"] = self.security_db["processed_ids"][-5000:]
            self.security_db["pending_sheets"] = self.sheets_queue
            try:
                atomic_write_json(SECURITY_DB_FILE, self.security_db)
            except Exception as e:
                logger.error(f"Error saving DB: {e}", exc_info=True)

    def save_offline_backup(self, data_list):
        with self.state_lock:
            file_exists = os.path.isfile(BACKUP_FILE)
            safe_row = [sanitize_csv_cell(x) for x in data_list]
            try:
                with open(BACKUP_FILE, "a", encoding="utf-8-sig", newline="") as f:
                    writer = csv.writer(f)
                    if not file_exists:
                        writer.writerow(["Date", "Time", "Wallet", "Txn", "Amount", "Sender", "Status", "SenderName"])
                    writer.writerow(safe_row)
                secure_file(BACKUP_FILE)
                logger.info(f"Saved local backup: {data_list[3]}")
            except Exception as e:
                logger.error(f"Failed local backup: {e}", exc_info=True)

    @staticmethod
    def _needs_review(status):
        s = str(status).upper()
        return "REVIEW" in s and "APPROVED" not in s

    def update_csv_status(self, txn_id, new_status):
        with self.state_lock:
            if not os.path.exists(BACKUP_FILE):
                return False
            tmp = BACKUP_FILE + ".tmp"
            try:
                rows, found = [], False
                with open(BACKUP_FILE, "r", encoding="utf-8-sig", newline="") as f:
                    for row in csv.reader(f):
                        if len(row) >= 6 and row[3] == txn_id:
                            if len(row) > 6:
                                row[6] = sanitize_csv_cell(new_status)
                            else:
                                row.append(sanitize_csv_cell(new_status))
                            found = True
                        rows.append(row)
                if not found:
                    return False
                with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
                    csv.writer(f).writerows(rows)
                os.replace(tmp, BACKUP_FILE)
                _secured_files.discard(BACKUP_FILE)
                secure_file(BACKUP_FILE)
                return True
            except Exception as e:
                logger.error(f"Failed to update CSV status for {txn_id}: {e}", exc_info=True)
                try:
                    os.remove(tmp)
                except Exception:
                    pass
                return False

    # ==========================================
    # 4. Tab 1: Dashboard (UI / UX)
    # ==========================================
    def build_dashboard(self):
        # Top KPI Summary Strip
        kpi_row = ttk.Frame(self.tab_dashboard, style="App.TFrame")
        kpi_row.pack(fill="x", padx=16, pady=(16, 8))

        # Hero Totals & Review Badge Card
        self.totals_frame = tk.Frame(kpi_row, bg=THEME["bg_card"], highlightthickness=1, highlightbackground=THEME["border"], padx=16, pady=12)
        self.totals_frame.pack(fill="x")
        self.update_totals_display()

        # Filter & Instant Search Bar
        filter_card = tk.Frame(self.tab_dashboard, bg=THEME["bg_card"], highlightthickness=1, highlightbackground=THEME["border"], padx=12, pady=8)
        filter_card.pack(fill="x", padx=16, pady=8)

        tk.Label(filter_card, text="Wallet:", font=("Segoe UI", 10, "bold"), bg=THEME["bg_card"], fg=THEME["fg_primary"]).pack(side="left", padx=(0, 4))
        self.filter_var = tk.StringVar(value="All")
        wallets = ["All", "VF-CASH", "ORANGE CASH", "ETISALAT CASH", "WE PAY"]
        filter_combo = ttk.Combobox(filter_card, textvariable=self.filter_var, values=wallets, state="readonly", width=15)
        filter_combo.pack(side="left", padx=(0, 12))
        filter_combo.bind("<<ComboboxSelected>>", self.apply_filter)

        tk.Label(filter_card, text="Status:", font=("Segoe UI", 10, "bold"), bg=THEME["bg_card"], fg=THEME["fg_primary"]).pack(side="left", padx=(0, 4))
        self.status_filter_var = tk.StringVar(value="All Statuses")
        status_combo = ttk.Combobox(
            filter_card,
            textvariable=self.status_filter_var,
            values=["All Statuses", "Needs Review Only", "Verified / OK Only"],
            state="readonly",
            width=18,
        )
        status_combo.pack(side="left", padx=(0, 12))
        status_combo.bind("<<ComboboxSelected>>", self.apply_filter)

        tk.Label(filter_card, text="Search:", font=("Segoe UI", 10, "bold"), bg=THEME["bg_card"], fg=THEME["fg_primary"]).pack(side="left", padx=(0, 4))
        self.search_var = tk.StringVar(value="")
        search_entry = ttk.Entry(filter_card, textvariable=self.search_var, width=26)
        search_entry.pack(side="left", padx=(0, 6))
        search_entry.bind("<KeyRelease>", self.apply_filter)
        ttk.Button(filter_card, text="Clear", command=self._clear_filters).pack(side="left", padx=(0, 8))

        ttk.Button(filter_card, text="📱 Pair Phone", command=self.show_pairing_qr).pack(side="right", padx=(6, 0))
        self.verify_label = ttk.Label(filter_card, text="", style="Muted.TLabel")
        self.verify_label.pack(side="right", padx=6)

        # Table Container with Scrollbar & Empty-State Banner
        table_wrap = tk.Frame(self.tab_dashboard, bg=THEME["bg_card"], highlightthickness=1, highlightbackground=THEME["border"])
        table_wrap.pack(fill="both", expand=True, padx=16, pady=(0, 8))

        self.empty_state_label = tk.Label(
            table_wrap,
            text="No transactions recorded yet. Press 'Start System (F5)' or use 'Simulate SMS' to test a sample payment.",
            font=("Segoe UI", 10),
            bg="#F8FAFC",
            fg=THEME["fg_secondary"],
            pady=8,
        )
        self.empty_state_label.pack(fill="x")

        # Keep indices 0..6 identical to CSV & tests (status=6, sender_name=7), while displaying Customer Name next to Sender
        columns = ("date", "time", "wallet", "txn_id", "amount", "sender", "status", "sender_name")
        display_cols = ("date", "time", "wallet", "txn_id", "amount", "sender", "sender_name", "status")
        self.tree = ttk.Treeview(table_wrap, columns=columns, displaycolumns=display_cols, show="headings", height=11)

        headings = {
            "date": ("Date", 90, "center"),
            "time": ("Time", 78, "center"),
            "wallet": ("Wallet", 105, "center"),
            "txn_id": ("Transaction ID", 155, "center"),
            "amount": ("Amount (EGP)", 105, "e"),
            "sender": ("Sender Phone", 115, "center"),
            "sender_name": ("Customer Name", 185, "w"),
            "status": ("Status", 175, "center"),
        }
        for col, (label, width, anchor) in headings.items():
            self.tree.heading(col, text=label)
            self.tree.column(col, width=width, anchor=anchor)

        self.tree.tag_configure("ok", background=THEME["success_bg"], foreground="#14532D")
        self.tree.tag_configure("ok_alt", background=THEME["success_alt"], foreground="#14532D")
        self.tree.tag_configure("review", background=THEME["danger_bg"], foreground="#7F1D1D")

        tree_scroll = ttk.Scrollbar(table_wrap, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=tree_scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        tree_scroll.pack(side="right", fill="y")
        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)

        # Selected Transaction Inspector Bar
        inspector = tk.Frame(self.tab_dashboard, bg=THEME["bg_card"], highlightthickness=1, highlightbackground=THEME["border"], padx=12, pady=8)
        inspector.pack(fill="x", padx=16, pady=(0, 8))
        self.inspector_label = tk.Label(
            inspector,
            text="Select any transaction row to inspect full details, approve a flagged payment, or reprint its receipt.",
            font=("Segoe UI", 9),
            bg=THEME["bg_card"],
            fg=THEME["fg_secondary"],
            anchor="w",
        )
        self.inspector_label.pack(side="left", fill="x", expand=True)
        ttk.Button(inspector, text="Copy Txn ID", command=self.copy_selected_txn_id).pack(side="right", padx=(8, 0))

        # Action Toolbar
        btn_frame = ttk.Frame(self.tab_dashboard, style="App.TFrame")
        btn_frame.pack(fill="x", padx=16, pady=(0, 8))

        self.approve_btn = ttk.Button(btn_frame, text="✓ Approve Selected", style="Success.TButton", command=self.approve_selected)
        self.approve_btn.pack(side="left", padx=(0, 8))

        self.reprint_btn = ttk.Button(btn_frame, text="🖨 Reprint Receipt", command=self.reprint_selected)
        self.reprint_btn.pack(side="left", padx=(0, 8))

        self.arm_btn = ttk.Button(btn_frame, text="⏱ Expect Balance Check", command=self.arm_verify)
        self.arm_btn.pack(side="left", padx=(0, 8))

        self.ussd_btn = ttk.Button(btn_frame, text="💰 Check Balance (USSD)", command=self.check_balance_ussd)
        self.ussd_btn.pack(side="left", padx=(0, 8))

        ttk.Button(btn_frame, text="🧪 Simulate SMS", command=self.open_simulate_sms_dialog).pack(side="right")

    def _clear_filters(self):
        self.filter_var.set("All")
        if hasattr(self, "status_filter_var"):
            self.status_filter_var.set("All Statuses")
        if hasattr(self, "search_var"):
            self.search_var.set("")
        self.apply_filter()

    def _row_matches_filters(self, row):
        if len(row) < 6:
            return False
        selected_wallet = self.filter_var.get().upper() if hasattr(self, "filter_var") else "ALL"
        wallet = str(row[2]).upper()
        if selected_wallet != "ALL" and selected_wallet not in wallet:
            return False

        status = str(row[6]) if len(row) > 6 else "OK"
        needs_rev = self._needs_review(status)
        status_mode = self.status_filter_var.get() if hasattr(self, "status_filter_var") else "All Statuses"
        if status_mode == "Needs Review Only" and not needs_rev:
            return False
        if status_mode == "Verified / OK Only" and needs_rev:
            return False

        query = self.search_var.get().strip().lower() if hasattr(self, "search_var") else ""
        if query:
            haystack = " ".join(str(x) for x in row).lower()
            if query not in haystack:
                return False
        return True

    def _insert_row(self, values, tag):
        padded = list(values)
        while len(padded) < 8:
            padded.append("OK" if len(padded) == 6 else "")
        actual_tag = tag
        if tag == "ok" and len(self.rows_by_iid) % 2 == 1:
            actual_tag = "ok_alt"
        iid = self.tree.insert("", 0, values=padded[:8], tags=(actual_tag,))
        # Treeview hands numbers back as ints (sender 0100... loses its leading zero), so keep the real strings
        self.rows_by_iid[iid] = tuple(str(v) for v in padded[:8])
        self._refresh_empty_state()

    def _refresh_empty_state(self):
        lbl = getattr(self, "empty_state_label", None)
        if lbl is None:
            return
        try:
            if self.rows_by_iid:
                lbl.pack_forget()
            else:
                lbl.pack(fill="x", before=self.tree)
        except Exception:
            pass

    def _on_tree_select(self, event=None):
        lbl = getattr(self, "inspector_label", None)
        if lbl is None:
            return
        sel = self.tree.selection()
        if not sel:
            lbl.config(text="Select any transaction row to inspect full details, approve a flagged payment, or reprint its receipt.")
            return
        row = self.rows_by_iid.get(sel[0])
        if not row:
            return
        padded = list(row) + [""] * (8 - len(row))
        date, time_str, wallet, txn_id, amount, sender, status, s_name = padded[:8]
        cust = f"  |  Name: {s_name}" if s_name else ""
        action_hint = "  -> Action: Verify wallet app balance, then press 'Approve Selected'." if self._needs_review(status) else "  -> Verified payment."
        lbl.config(
            text=f"[{wallet}] {amount} EGP from {sender}{cust}  |  Txn: {txn_id}  |  {status}{action_hint}",
            fg=THEME["danger_fg"] if self._needs_review(status) else THEME["fg_primary"],
        )

    def copy_selected_txn_id(self):
        sel = self.tree.selection()
        if not sel or sel[0] not in self.rows_by_iid:
            messagebox.showinfo("Copy Transaction ID", "Select a transaction row first.")
            return
        txn_id = self.rows_by_iid[sel[0]][3]
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(txn_id)
            if hasattr(self, "inspector_label"):
                self.inspector_label.config(text=f"Copied Transaction ID to clipboard: {txn_id}", fg=THEME["primary"])
        except Exception:
            pass

    def apply_filter(self, event=None):
        for item in self.tree.get_children():
            self.tree.delete(item)
        self.rows_by_iid.clear()
        self._refresh_empty_state()

        if not os.path.exists(BACKUP_FILE):
            return
        try:
            with open(BACKUP_FILE, "r", encoding="utf-8-sig") as f:
                reader = csv.reader(f)
                next(reader, None)
                for row in reader:
                    if len(row) >= 6 and self._row_matches_filters(row):
                        status = row[6] if len(row) > 6 else "OK"
                        tag = "review" if self._needs_review(status) else "ok"
                        self._insert_row(row, tag)
            self.update_totals_display()
        except Exception as e:
            logger.error(f"Filter error: {e}")

    def update_totals_display(self):
        if not hasattr(self, "totals_frame"):
            return
        for widget in self.totals_frame.winfo_children():
            widget.destroy()

        grand_total = round(sum(self.daily_totals.values()), 2)
        pending_count = len(self.security_db.get("pending_balances", {})) if hasattr(self, "security_db") else 0
        balances = self.security_db.get("balances", {}) if hasattr(self, "security_db") else {}

        left = tk.Frame(self.totals_frame, bg=THEME["bg_card"])
        left.pack(side="left", anchor="w")
        tk.Label(left, text="TODAY'S VERIFIED TOTAL", font=("Segoe UI", 9, "bold"), bg=THEME["bg_card"], fg=THEME["fg_secondary"]).pack(anchor="w")
        tk.Label(left, text=f"{grand_total:,.2f} EGP", font=("Segoe UI", 20, "bold"), bg=THEME["bg_card"], fg=THEME["success_fg"]).pack(anchor="w")

        # Pending review alert badge (icon + text + high-contrast color)
        badge_bg = THEME["danger_bg"] if pending_count > 0 else "#F1F5F9"
        badge_fg = THEME["danger_fg"] if pending_count > 0 else THEME["fg_secondary"]
        badge_txt = f"! {pending_count} Pending Review" if pending_count > 0 else "✓ 0 Pending Review"
        tk.Label(
            self.totals_frame,
            text=badge_txt,
            font=("Segoe UI", 10, "bold"),
            bg=badge_bg,
            fg=badge_fg,
            padx=12,
            pady=6,
        ).pack(side="right", padx=(12, 0))

        # Per-wallet mini cards
        cards_wrap = tk.Frame(self.totals_frame, bg=THEME["bg_card"])
        cards_wrap.pack(side="right")
        for w_name in CANONICAL_WALLETS:
            w_tot = self.daily_totals.get(w_name, 0.0)
            w_bal = balances.get(w_name)
            card = tk.Frame(cards_wrap, bg="#F8FAFC", highlightthickness=1, highlightbackground=THEME["border"], padx=10, pady=4)
            card.pack(side="left", padx=4)
            tk.Label(card, text=w_name, font=("Segoe UI", 8, "bold"), bg="#F8FAFC", fg=THEME["fg_secondary"]).pack(anchor="w")
            tk.Label(card, text=f"{w_tot:,.2f} EGP", font=("Segoe UI", 10, "bold"), bg="#F8FAFC", fg=THEME["fg_primary"]).pack(anchor="w")
            bal_str = f"Bal: {w_bal:,.2f}" if w_bal is not None else "Bal: --"
            tk.Label(card, text=bal_str, font=("Segoe UI", 8), bg="#F8FAFC", fg=THEME["fg_secondary"]).pack(anchor="w")

    def open_simulate_sms_dialog(self):
        dlg = tk.Toplevel(self.root)
        dlg.title("Simulate / Test Wallet SMS")
        dlg.geometry("620x420")
        dlg.configure(bg=THEME["bg_card"])
        dlg.transient(self.root)
        dlg.bind("<Escape>", lambda e: dlg.destroy())

        body = tk.Frame(dlg, bg=THEME["bg_card"], padx=16, pady=16)
        body.pack(fill="both", expand=True)

        tk.Label(body, text="Test SMS Parser & Fraud Rules Locally", font=("Segoe UI", 12, "bold"), bg=THEME["bg_card"], fg=THEME["fg_primary"]).pack(anchor="w")
        tk.Label(
            body,
            text="Paste a real wallet SMS or load a sample below. Note: simulated payments are processed into your local log/table.",
            font=("Segoe UI", 9),
            bg=THEME["bg_card"],
            fg=THEME["fg_secondary"],
        ).pack(anchor="w", pady=(2, 12))

        top_row = tk.Frame(body, bg=THEME["bg_card"])
        top_row.pack(fill="x", pady=(0, 8))
        tk.Label(top_row, text="Sender ID:", font=("Segoe UI", 10, "bold"), bg=THEME["bg_card"]).pack(side="left")
        sender_var = tk.StringVar(value="VF-CASH")
        ttk.Combobox(top_row, textvariable=sender_var, values=list(CANONICAL_WALLETS), width=18).pack(side="left", padx=8)

        sms_box = tk.Text(body, height=9, font=("Consolas", 10), relief="solid", borderwidth=1, padx=8, pady=8)
        sms_box.pack(fill="both", expand=True, pady=(0, 10))

        def load_sample_ar():
            rand_tx = str(int(time.time() * 1000))[-12:]
            cur_bal = self.security_db.get("balances", {}).get("VF-CASH", 94.04)
            new_bal = round(cur_bal + 500.0, 2)
            sample = (
                "تم استلام مبلغ 500.00 جنيه من 01220146998؛\n"
                "المسجل بإسم SAYED RAMDAN MAHMOUD ABDELGELIL\n"
                f"على رقم محفظتك 01055431933 بتاريخ 16:35 26-12-07.\n"
                f"رصيدك الحالي: {new_bal:.2f} جنيه\n"
                f"رقم العملية: {rand_tx}\n"
                "تقدر تتابع كل مصروفاتك من تاريخ المعاملات على أبلكيشن أنا فودافون http://vf.eg/vfcash"
            )
            sender_var.set("VF-CASH")
            sms_box.delete("1.0", tk.END)
            sms_box.insert("1.0", sample)

        def load_sample_bal():
            rand_tx = str(int(time.time() * 1000))[-12:]
            cur_bal = self.security_db.get("balances", {}).get("VF-CASH", 594.04)
            now_stamp = datetime.now().strftime("%d-%m-%y %H:%M")
            sample = (
                f"Your current Vodafone Cash balance is {cur_bal:.2f} LE.\n"
                f"Trx date: {now_stamp}\n"
                f"Trx ID: {rand_tx}.\n"
                "You can now easily track your remaining daily and monthly wallet limits through:\n"
                "http://vf.eg/vfcash?id=WalletLimits"
            )
            sender_var.set("VF-CASH")
            sms_box.delete("1.0", tk.END)
            sms_box.insert("1.0", sample)

        def load_sample_bal_ar():
            rand_tx = str(int(time.time() * 1000))[-12:]
            cur_bal = self.security_db.get("balances", {}).get("VF-CASH", 38.04)
            now_stamp = datetime.now().strftime("%H:%M %y-%m-%d")
            sample = (
                f"رصيد حسابك في فودافون كاش الحالي {cur_bal:.2f} جنيه.\n"
                f"تاريخ العملية: {now_stamp}\n"
                f"رقم العملية: {rand_tx}.\n"
                "دلوقتي تقدر تتابع المتبقي من الحد اليومي والشهري لمحفظتك بسهولة من خلال:\n"
                "http://vf.eg/vfcash?id=WalletLimits"
            )
            sender_var.set("VF-CASH")
            sms_box.delete("1.0", tk.END)
            sms_box.insert("1.0", sample)

        load_sample_ar()

        actions = tk.Frame(body, bg=THEME["bg_card"])
        actions.pack(fill="x")
        ttk.Button(actions, text="Arabic Payment", command=load_sample_ar).pack(side="left", padx=(0, 6))
        ttk.Button(actions, text="Arabic Balance", command=load_sample_bal_ar).pack(side="left", padx=(0, 6))
        ttk.Button(actions, text="English Balance", command=load_sample_bal).pack(side="left")

        def run_sim():
            self.process_sms(sender_var.get().strip(), sms_box.get("1.0", tk.END).strip())
            self.update_totals_display()
            dlg.destroy()

        ttk.Button(actions, text="Close (Esc)", command=dlg.destroy).pack(side="right")
        ttk.Button(actions, text="Process SMS", style="Primary.TButton", command=run_sim).pack(side="right", padx=8)

    # ==========================================
    # 5. Tab 2: Editable Receipt Designer (Live Preview)
    # ==========================================
    def build_receipt_designer(self):
        outer = ttk.Frame(self.tab_receipt, style="App.TFrame")
        outer.pack(fill="both", expand=True, padx=16, pady=16)

        # Left Pane: Scrollable Controls
        left_wrap = tk.Frame(outer, bg=THEME["bg_card"], highlightthickness=1, highlightbackground=THEME["border"])
        left_wrap.pack(side="left", fill="both", expand=True, padx=(0, 12))

        r_canvas = tk.Canvas(left_wrap, bg=THEME["bg_card"], highlightthickness=0)
        r_scroll = ttk.Scrollbar(left_wrap, orient="vertical", command=r_canvas.yview)
        r_form = tk.Frame(r_canvas, bg=THEME["bg_card"], padx=16, pady=16)

        r_form.bind("<Configure>", lambda e: r_canvas.configure(scrollregion=r_canvas.bbox("all")))
        r_win = r_canvas.create_window((0, 0), window=r_form, anchor="nw")
        r_canvas.bind("<Configure>", lambda e: r_canvas.itemconfigure(r_win, width=e.width))
        r_canvas.configure(yscrollcommand=r_scroll.set)
        self._bind_mousewheel(r_canvas)

        r_canvas.pack(side="left", fill="both", expand=True)
        r_scroll.pack(side="right", fill="y")

        tk.Label(r_form, text="Editable Receipt Designer", font=("Segoe UI", 13, "bold"), bg=THEME["bg_card"], fg=THEME["fg_primary"]).pack(anchor="w")
        tk.Label(
            r_form,
            text="Customize branding, fields, paper size, or write a custom receipt template. Preview updates live on the right.",
            font=("Segoe UI", 9),
            bg=THEME["bg_card"],
            fg=THEME["fg_secondary"],
        ).pack(anchor="w", pady=(2, 12))

        # Section A: Printing Behavior & Paper Size
        sec_print = ttk.LabelFrame(r_form, text=" 1. Print Behavior & Paper Format ", padding=12)
        sec_print.pack(fill="x", pady=(0, 12))

        self.auto_print_var = tk.BooleanVar(value=bool(self.settings.get("auto_print_enabled", True)))
        self.print_review_var = tk.BooleanVar(value=bool(self.settings.get("print_on_review", True)))
        self.receipt_cut_var = tk.BooleanVar(value=bool(self.settings.get("receipt_cut", True)))
        self.receipt_width_var = tk.StringVar(value=str(self.settings.get("receipt_width", "32")))
        self.receipt_copies_var = tk.StringVar(value=str(self.settings.get("receipt_copies", "1")))
        self.receipt_style_var = tk.StringVar(value="ATM" if str(self.settings.get("receipt_style", "classic")).lower() == "atm" else "Classic")

        ttk.Checkbutton(sec_print, text="Auto-print receipt when payment arrives", variable=self.auto_print_var, command=self._refresh_receipt_preview).grid(row=0, column=0, columnspan=2, sticky="w", pady=3)
        ttk.Checkbutton(sec_print, text="Also print 'NEEDS REVIEW' receipts immediately (uncheck to print only verified)", variable=self.print_review_var, command=self._refresh_receipt_preview).grid(row=1, column=0, columnspan=2, sticky="w", pady=3)
        ttk.Checkbutton(sec_print, text="Auto-cut paper after printing", variable=self.receipt_cut_var).grid(row=2, column=0, columnspan=2, sticky="w", pady=3)

        tk.Label(sec_print, text="Paper Width:", bg=THEME["bg_card"], font=("Segoe UI", 10)).grid(row=3, column=0, sticky="w", pady=6)
        width_box = ttk.Combobox(sec_print, textvariable=self.receipt_width_var, values=["32", "42", "48"], state="readonly", width=12)
        width_box.grid(row=3, column=1, sticky="w", pady=6, padx=8)
        width_box.bind("<<ComboboxSelected>>", lambda e: self._refresh_receipt_preview())
        tk.Label(sec_print, text="(32 = 58mm thermal, 48 = 80mm thermal)", bg=THEME["bg_card"], fg=THEME["fg_secondary"], font=("Segoe UI", 8)).grid(row=3, column=2, sticky="w")

        tk.Label(sec_print, text="Style:", bg=THEME["bg_card"], font=("Segoe UI", 10)).grid(row=5, column=0, sticky="w", pady=4)
        style_box = ttk.Combobox(sec_print, textvariable=self.receipt_style_var, values=["Classic", "ATM"], state="readonly", width=12)
        style_box.grid(row=5, column=1, sticky="w", pady=4, padx=8)
        style_box.bind("<<ComboboxSelected>>", lambda e: self._refresh_receipt_preview())
        tk.Label(sec_print, text="(ATM = dotted lines like a bank receipt; ignored when Custom Template is on)", bg=THEME["bg_card"], fg=THEME["fg_secondary"], font=("Segoe UI", 8)).grid(row=5, column=2, sticky="w")

        tk.Label(sec_print, text="Copies:", bg=THEME["bg_card"], font=("Segoe UI", 10)).grid(row=4, column=0, sticky="w", pady=4)
        ttk.Combobox(sec_print, textvariable=self.receipt_copies_var, values=["1", "2"], state="readonly", width=12).grid(row=4, column=1, sticky="w", pady=4, padx=8)

        # Section B: Branding & Banners
        sec_brand = ttk.LabelFrame(r_form, text=" 2. Store Header, Status Banners & Footer ", padding=12)
        sec_brand.pack(fill="x", pady=(0, 12))

        self.rcpt_shop_var = tk.StringVar(value=str(self.settings.get("receipt_shop_name", "E-WALLET PAYMENT")))
        self.rcpt_sub_var = tk.StringVar(value=str(self.settings.get("receipt_subtitle", "")))
        self.rcpt_paid_var = tk.StringVar(value=str(self.settings.get("receipt_paid_banner", "--- PAID ---")))
        self.rcpt_rev_var = tk.StringVar(value=str(self.settings.get("receipt_review_banner", "--- NEEDS REVIEW --- | CHECK APP BALANCE")).replace("\n", " | "))
        self.rcpt_foot_var = tk.StringVar(value=str(self.settings.get("receipt_footer", "")))

        brand_fields = [
            ("Store / Header Title:", self.rcpt_shop_var, "e.g. AL-BARAKA MARKET"),
            ("Subtitle / Phone (optional):", self.rcpt_sub_var, "e.g. Branch 1 - Tel: 01000000000"),
            ("Verified Status Banner:", self.rcpt_paid_var, "Printed when payment is OK"),
            ("Review Warning Banner:", self.rcpt_rev_var, "Use ' | ' for a new line"),
            ("Thank-You Footer (optional):", self.rcpt_foot_var, "e.g. Thank you for shopping with us!"),
        ]
        for idx, (lbl_txt, var, hint) in enumerate(brand_fields):
            tk.Label(sec_brand, text=lbl_txt, bg=THEME["bg_card"], font=("Segoe UI", 10)).grid(row=idx, column=0, sticky="w", pady=4)
            ent = ttk.Entry(sec_brand, textvariable=var, width=32)
            ent.grid(row=idx, column=1, sticky="ew", pady=4, padx=8)
            ent.bind("<KeyRelease>", lambda e: self._refresh_receipt_preview())
            tk.Label(sec_brand, text=hint, bg=THEME["bg_card"], fg=THEME["fg_secondary"], font=("Segoe UI", 8)).grid(row=idx, column=2, sticky="w")
        sec_brand.columnconfigure(1, weight=1)

        # Section C: Visible Fields OR Custom Template
        sec_fields = ttk.LabelFrame(r_form, text=" 3. Receipt Body Fields & Custom Template ", padding=12)
        sec_fields.pack(fill="x", pady=(0, 12))

        self.rcpt_show_wallet = tk.BooleanVar(value=bool(self.settings.get("receipt_show_wallet", True)))
        self.rcpt_show_amount = tk.BooleanVar(value=bool(self.settings.get("receipt_show_amount", True)))
        self.rcpt_show_sender = tk.BooleanVar(value=bool(self.settings.get("receipt_show_sender", True)))
        self.rcpt_mask_sender = tk.BooleanVar(value=bool(self.settings.get("receipt_mask_sender", False)))
        self.rcpt_show_name = tk.BooleanVar(value=bool(self.settings.get("receipt_show_sender_name", True)))
        self.rcpt_show_txn = tk.BooleanVar(value=bool(self.settings.get("receipt_show_txn", True)))
        self.rcpt_show_dt = tk.BooleanVar(value=bool(self.settings.get("receipt_show_datetime", True)))
        self.rcpt_use_custom = tk.BooleanVar(value=bool(self.settings.get("receipt_use_custom_template", False)))

        checks = [
            ("Show Wallet Name (VF-CASH, ...)", self.rcpt_show_wallet, 0, 0),
            ("Show Payment Amount (EGP)", self.rcpt_show_amount, 0, 1),
            ("Show Sender Phone Number", self.rcpt_show_sender, 1, 0),
            ("Mask Sender Phone (012****6998)", self.rcpt_mask_sender, 1, 1),
            ("Show Registered Customer Name", self.rcpt_show_name, 2, 0),
            ("Show Transaction Reference ID", self.rcpt_show_txn, 2, 1),
            ("Show Date & Time", self.rcpt_show_dt, 3, 0),
        ]
        for txt, var, r_i, c_i in checks:
            ttk.Checkbutton(sec_fields, text=txt, variable=var, command=self._refresh_receipt_preview).grid(row=r_i, column=c_i, sticky="w", pady=3, padx=(0, 12))

        ttk.Separator(sec_fields, orient="horizontal").grid(row=4, column=0, columnspan=2, sticky="ew", pady=10)
        ttk.Checkbutton(
            sec_fields,
            text="Use Custom Free-Form Body Template (advanced layout control)",
            variable=self.rcpt_use_custom,
            command=self._refresh_receipt_preview,
        ).grid(row=5, column=0, columnspan=2, sticky="w", pady=(0, 6))

        chips_frame = tk.Frame(sec_fields, bg=THEME["bg_card"])
        chips_frame.grid(row=6, column=0, columnspan=2, sticky="w", pady=(0, 6))
        tk.Label(chips_frame, text="Insert tag:", bg=THEME["bg_card"], fg=THEME["fg_secondary"], font=("Segoe UI", 8, "bold")).pack(side="left", padx=(0, 4))
        for token in ("{wallet}", "{amount}", "{sender}", "{sender_name}", "{txn_id}", "{date}", "{time}", "{divider}"):
            b = tk.Button(
                chips_frame,
                text=token,
                font=("Consolas", 8),
                bg="#EFF6FF",
                fg=THEME["primary"],
                relief="flat",
                padx=5,
                pady=2,
                command=lambda t=token: self._insert_template_token(t),
            )
            b.pack(side="left", padx=2)

        self.rcpt_template_text = tk.Text(sec_fields, height=7, font=("Consolas", 10), relief="solid", borderwidth=1, padx=8, pady=6)
        self.rcpt_template_text.grid(row=7, column=0, columnspan=2, sticky="ew")
        self.rcpt_template_text.insert("1.0", str(self.settings.get("receipt_custom_template", DEFAULT_RECEIPT_TEMPLATE)))
        self.rcpt_template_text.bind("<KeyRelease>", lambda e: self._refresh_receipt_preview())
        sec_fields.columnconfigure(0, weight=1)
        sec_fields.columnconfigure(1, weight=1)

        tpl_btns = tk.Frame(sec_fields, bg=THEME["bg_card"])
        tpl_btns.grid(row=8, column=0, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Button(tpl_btns, text="Reset Default Template", command=self._reset_receipt_template).pack(side="left")

        # Right Pane: Live Thermal Paper Preview
        right_desk = tk.Frame(outer, bg=THEME["paper_desk"], width=360, padx=20, pady=16)
        right_desk.pack(side="right", fill="y")
        right_desk.pack_propagate(False)

        top_prev = tk.Frame(right_desk, bg=THEME["paper_desk"])
        top_prev.pack(fill="x", pady=(0, 10))
        tk.Label(top_prev, text="LIVE THERMAL PREVIEW", font=("Segoe UI", 10, "bold"), bg=THEME["paper_desk"], fg="#F8FAFC").pack(side="left")
        self.preview_review_toggle = tk.BooleanVar(value=False)
        tk.Checkbutton(
            top_prev,
            text="Preview REVIEW state",
            variable=self.preview_review_toggle,
            command=self._refresh_receipt_preview,
            bg=THEME["paper_desk"],
            fg="#CBD5E1",
            selectcolor=THEME["paper_desk"],
            activebackground=THEME["paper_desk"],
            font=("Segoe UI", 9),
        ).pack(side="right")

        paper_card = tk.Frame(right_desk, bg=THEME["paper_bg"], padx=14, pady=14, highlightthickness=1, highlightbackground="#94A3B8")
        paper_card.pack(fill="both", expand=True)

        self.receipt_preview_box = tk.Text(
            paper_card,
            font=("Consolas", 10),
            bg=THEME["paper_bg"],
            fg=THEME["paper_fg"],
            relief="flat",
            state="disabled",
            wrap="none",
        )
        self.receipt_preview_box.pack(fill="both", expand=True)

        prev_actions = tk.Frame(right_desk, bg=THEME["paper_desk"])
        prev_actions.pack(fill="x", pady=(12, 0))
        ttk.Button(prev_actions, text="💾 Save Receipt Design", style="Primary.TButton", command=self.save_settings).pack(fill="x", pady=(0, 6))
        ttk.Button(prev_actions, text="🖨 Test Print Sample", command=self.test_print_sample).pack(fill="x")

        self._refresh_receipt_preview()

    def _insert_template_token(self, token):
        try:
            self.rcpt_use_custom.set(True)
            self.rcpt_template_text.insert(tk.INSERT, token)
            self._refresh_receipt_preview()
        except Exception:
            pass

    def _reset_receipt_template(self):
        self.rcpt_template_text.delete("1.0", tk.END)
        self.rcpt_template_text.insert("1.0", DEFAULT_RECEIPT_TEMPLATE)
        self._refresh_receipt_preview()

    def _current_receipt_cfg(self):
        """Reads live receipt UI variables if initialized, otherwise falls back to saved self.settings."""
        if hasattr(self, "rcpt_shop_var"):
            return {
                "receipt_width": self.receipt_width_var.get(),
                "receipt_style": self.receipt_style_var.get().lower(),
                "receipt_shop_name": self.rcpt_shop_var.get().strip() or "E-WALLET PAYMENT",
                "receipt_subtitle": self.rcpt_sub_var.get().strip(),
                "receipt_paid_banner": self.rcpt_paid_var.get().strip() or "--- PAID ---",
                "receipt_review_banner": self.rcpt_rev_var.get().replace(" | ", "\n").strip() or "--- NEEDS REVIEW ---\nCHECK APP BALANCE",
                "receipt_footer": self.rcpt_foot_var.get().strip(),
                "receipt_show_wallet": self.rcpt_show_wallet.get(),
                "receipt_show_amount": self.rcpt_show_amount.get(),
                "receipt_show_sender": self.rcpt_show_sender.get(),
                "receipt_mask_sender": self.rcpt_mask_sender.get(),
                "receipt_show_sender_name": self.rcpt_show_name.get(),
                "receipt_show_txn": self.rcpt_show_txn.get(),
                "receipt_show_datetime": self.rcpt_show_dt.get(),
                "receipt_use_custom_template": self.rcpt_use_custom.get(),
                "receipt_custom_template": self.rcpt_template_text.get("1.0", tk.END).rstrip("\n"),
            }
        return self.settings

    def format_receipt_parts(self, wallet_name, amount, sender, trans_id, date, time_str, needs_review, is_reprint=False, sender_name="", cfg=None):
        """Builds structured receipt sections (header_title, subtitle, body_text, status_banner, footer, width)
        from current editable receipt configuration."""
        c = cfg or self.settings
        try:
            width = max(24, min(64, int(c.get("receipt_width", 32))))
        except (TypeError, ValueError):
            width = 32

        divider = "=" * min(width, 32)
        dash_div = "-" * min(width, 32)
        disp_sender = mask_phone(sender) if c.get("receipt_mask_sender", False) else str(sender)
        raw_txn = str(trans_id).split("_", 1)[-1] if "_" in str(trans_id) else str(trans_id)
        status_banner = (
            str(c.get("receipt_review_banner", "--- NEEDS REVIEW ---\nCHECK APP BALANCE"))
            if needs_review
            else str(c.get("receipt_paid_banner", "--- PAID ---"))
        )
        shop_name = str(c.get("receipt_shop_name", "E-WALLET PAYMENT")).strip() or "E-WALLET PAYMENT"
        subtitle = str(c.get("receipt_subtitle", "")).strip()
        footer = str(c.get("receipt_footer", "")).strip()

        atm = str(c.get("receipt_style", "classic")).lower() == "atm" and not c.get("receipt_use_custom_template", False)
        if atm:
            divider = "-" * width
            if not needs_review:
                status_banner = "*** TRANSACTION SUCCESSFUL ***"       # shortcut: fixed text in ATM style, use the custom template to change it
        if atm:
            fields = [
                ("receipt_show_wallet", "WALLET", wallet_name),
                ("receipt_show_amount", "AMOUNT", f"{amount} EGP"),
                ("receipt_show_sender", "FROM", disp_sender),
                ("receipt_show_sender_name", "NAME", sender_name),
                ("receipt_show_txn", "REF NO", raw_txn),
                ("receipt_show_datetime", "DATE", date),
                ("receipt_show_datetime", "TIME", time_str),
            ]
            body_text = "\n".join(
                line for flag, label, value in fields if c.get(flag, True) and value
                for line in atm_line(label, value, width)
            )
        elif c.get("receipt_use_custom_template", False):
            tpl = str(c.get("receipt_custom_template", DEFAULT_RECEIPT_TEMPLATE))
            tokens = {
                "{shop_name}": shop_name,
                "{shop_subtitle}": subtitle,
                "{wallet}": str(wallet_name),
                "{amount}": str(amount),
                "{sender}": disp_sender,
                "{sender_masked}": mask_phone(sender),
                "{sender_name}": str(sender_name or "-"),
                "{txn_id}": str(trans_id),
                "{raw_txn}": raw_txn,
                "{date}": str(date),
                "{time}": str(time_str),
                "{status}": status_banner,
                "{footer}": footer,
                "{divider}": dash_div,
            }
            body_lines = []
            for line in tpl.splitlines():
                if "{sender_name}" in line and not sender_name:
                    continue
                rendered = line
                for k, v in tokens.items():
                    rendered = rendered.replace(k, v)
                body_lines.append(rendered)
            body_text = "\n".join(body_lines)
        else:
            lines = []
            if c.get("receipt_show_wallet", True):
                lines.append(f"Wallet  : {wallet_name}")
            if c.get("receipt_show_amount", True):
                lines.append(f"Amount  : {amount} EGP")
            if c.get("receipt_show_sender", True):
                lines.append(f"Sender  : {disp_sender}")
            if c.get("receipt_show_sender_name", True) and sender_name:
                lines.append(f"Name    : {sender_name}")
            if c.get("receipt_show_txn", True):
                lines.append(f"Trans ID: {trans_id}")
            if c.get("receipt_show_datetime", True):
                lines.append(f"Date    : {date} {time_str}")
            body_text = "\n".join(lines)

        return {
            "width": width,
            "divider": divider,
            "shop_name": shop_name,
            "subtitle": subtitle,
            "is_reprint": is_reprint,
            "body_text": body_text,
            "status_banner": status_banner,
            "footer": footer,
        }

    def render_receipt_preview_text(self, wallet_name, amount, sender, trans_id, date, time_str, needs_review, is_reprint=False, sender_name="", cfg=None):
        parts = self.format_receipt_parts(
            wallet_name, amount, sender, trans_id, date, time_str, needs_review, is_reprint=is_reprint, sender_name=sender_name, cfg=cfg
        )
        w = parts["width"]
        out = [parts["shop_name"].center(w), parts["divider"].center(w)]
        if parts["subtitle"]:
            out.append(parts["subtitle"].center(w))
        out.append("")
        if parts["is_reprint"]:
            out.append("*** REPRINT ***".center(w))
            out.append("")
        if parts["body_text"]:
            out.extend(parts["body_text"].splitlines())
            out.append("")
        for bline in parts["status_banner"].splitlines():
            out.append(bline.center(w))
        if parts["footer"]:
            out.append("")
            for fline in parts["footer"].splitlines():
                out.append(fline.center(w))
        return "\n".join(out)

    def _refresh_receipt_preview(self):
        box = getattr(self, "receipt_preview_box", None)
        if box is None:
            return
        cfg = self._current_receipt_cfg()
        is_rev = bool(self.preview_review_toggle.get()) if hasattr(self, "preview_review_toggle") else False
        preview = self.render_receipt_preview_text(
            wallet_name="VF-CASH",
            amount="500.00",
            sender="01220146998",
            trans_id="VF-CASH_026608897651",
            date=datetime.now().strftime("%Y-%m-%d"),
            time_str="16:35:00",
            needs_review=is_rev,
            is_reprint=False,
            sender_name="SAYED RAMDAN MAHMOUD",
            cfg=cfg,
        )
        box.configure(state="normal")
        box.delete("1.0", tk.END)
        box.insert("1.0", preview)
        box.configure(state="disabled")

    def test_print_sample(self):
        self.save_settings(silent=True)
        is_rev = bool(self.preview_review_toggle.get()) if hasattr(self, "preview_review_toggle") else False
        self.print_receipt(
            "VF-CASH",
            500.0,
            "01220146998",
            "VF-CASH_026608897651",
            datetime.now().strftime("%Y-%m-%d"),
            datetime.now().strftime("%H:%M:%S"),
            is_rev,
            is_reprint=True,
            sender_name="SAYED RAMDAN MAHMOUD",
        )

    # ==========================================
    # 6. Tab 3: Granular Settings & Easy Controls
    # ==========================================
    def _bind_mousewheel(self, canvas):
        def _on_wheel(event):
            try:
                canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")
            except Exception:
                pass
        canvas.bind("<Enter>", lambda e: canvas.bind_all("<MouseWheel>", _on_wheel))
        canvas.bind("<Leave>", lambda e: canvas.unbind_all("<MouseWheel>"))

    def build_settings(self):
        outer = ttk.Frame(self.tab_settings, style="App.TFrame")
        outer.pack(fill="both", expand=True, padx=16, pady=16)

        card_wrap = tk.Frame(outer, bg=THEME["bg_card"], highlightthickness=1, highlightbackground=THEME["border"])
        card_wrap.pack(fill="both", expand=True, pady=(0, 10))

        canvas = tk.Canvas(card_wrap, bg=THEME["bg_card"], highlightthickness=0)
        scrollbar = ttk.Scrollbar(card_wrap, orient="vertical", command=canvas.yview)
        scrollable_frame = tk.Frame(canvas, bg=THEME["bg_card"], padx=20, pady=16)

        scrollable_frame.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        c_win = canvas.create_window((0, 0), window=scrollable_frame, anchor="nw")
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(c_win, width=e.width))
        canvas.configure(yscrollcommand=scrollbar.set)
        self._bind_mousewheel(canvas)

        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        tk.Label(scrollable_frame, text="System Settings & Fraud Controls", font=("Segoe UI", 14, "bold"), bg=THEME["bg_card"], fg=THEME["fg_primary"]).pack(anchor="w")
        tk.Label(
            scrollable_frame,
            text="Configure your SMS receiver hardware, wallet rules, security thresholds, printer USB IDs, and cloud sync.",
            font=("Segoe UI", 9),
            bg=THEME["bg_card"],
            fg=THEME["fg_secondary"],
        ).pack(anchor="w", pady=(2, 14))

        # --- Card 1: Receiver Mode & Connection ---
        conn_frame = ttk.LabelFrame(scrollable_frame, text=" 1. SMS Receiver Mode & Connection ", padding=14)
        conn_frame.pack(fill="x", pady=(0, 12))

        self.mode_var = tk.StringVar(value=self.settings.get("mode", "serial"))
        ttk.Radiobutton(
            conn_frame,
            text="USB GSM Modem / Nokia Phone (Recommended - Offline Serial AT Mode)",
            variable=self.mode_var,
            value="serial",
            command=self._sync_mode_ui_state,
        ).grid(row=0, column=0, columnspan=4, sticky="w", pady=3)
        ttk.Radiobutton(
            conn_frame,
            text="Android Companion App (Local Wi-Fi Bridge — Offline Queue & Auto-Sync)",
            variable=self.mode_var,
            value="android",
            command=self._sync_mode_ui_state,
        ).grid(row=1, column=0, columnspan=4, sticky="w", pady=(3, 10))

        # Serial row
        tk.Label(conn_frame, text="COM Port:", bg=THEME["bg_card"], font=("Segoe UI", 10, "bold")).grid(row=2, column=0, sticky="w", pady=4)
        serial_row = tk.Frame(conn_frame, bg=THEME["bg_card"])
        serial_row.grid(row=2, column=1, columnspan=3, sticky="w", pady=4)
        self.com_entry = ttk.Combobox(serial_row, width=14, values=["AUTO", "COM1", "COM2", "COM3", "COM4", "COM5", "COM6"])
        self.com_entry.set(self.settings.get("com_port", "AUTO"))
        self.com_entry.pack(side="left", padx=(0, 8))
        ttk.Button(serial_row, text="🔄 Scan Ports", command=self.scan_com_ports).pack(side="left", padx=(0, 8))
        ttk.Button(serial_row, text="🔍 Test phone", command=self.test_phone).pack(side="left", padx=(0, 16))

        tk.Label(serial_row, text="Baud:", bg=THEME["bg_card"]).pack(side="left", padx=(0, 4))
        self.baud_var = tk.StringVar(value=str(self.settings.get("serial_baud", "9600")))
        ttk.Combobox(serial_row, textvariable=self.baud_var, values=["9600", "19200", "38400", "115200"], state="readonly", width=8).pack(side="left", padx=(0, 16))

        tk.Label(serial_row, text="Poll (sec):", bg=THEME["bg_card"]).pack(side="left", padx=(0, 4))
        self.poll_entry = ttk.Entry(serial_row, width=5)
        self.poll_entry.insert(0, str(self.settings.get("serial_poll_sec", "3")))
        self.poll_entry.pack(side="left")

        drv_frame = tk.Frame(conn_frame, bg=THEME["bg_card"])
        drv_frame.grid(row=3, column=0, columnspan=4, sticky="w")
        tk.Label(drv_frame, text="Quick start: plug the phone in, keep COM Port = AUTO, press Test phone. Use the Gammu driver only if the AT driver fails.",
                 bg=THEME["bg_card"], fg=THEME["fg_secondary"], font=("Segoe UI", 8)).pack(anchor="w")
        drv_row = tk.Frame(drv_frame, bg=THEME["bg_card"])
        drv_row.pack(anchor="w", pady=(2, 4))
        tk.Label(drv_row, text="Modem driver:", bg=THEME["bg_card"]).pack(side="left", padx=(0, 4))
        self.modem_driver_var = tk.StringVar(value="Gammu" if str(self.settings.get("modem_driver", "AT")).upper() == "GAMMU" else "AT")
        ttk.Combobox(drv_row, textvariable=self.modem_driver_var, values=["AT", "Gammu"], state="readonly", width=8).pack(side="left", padx=(0, 12))
        tk.Label(drv_row, text="gammu.exe:", bg=THEME["bg_card"]).pack(side="left", padx=(0, 4))
        self.gammu_path_entry = ttk.Entry(drv_row, width=28)
        self.gammu_path_entry.insert(0, str(self.settings.get("gammu_path", "gammu")))
        self.gammu_path_entry.pack(side="left", padx=(0, 12))
        tk.Label(drv_row, text="Connection:", bg=THEME["bg_card"]).pack(side="left", padx=(0, 4))
        self.gammu_conn_entry = ttk.Entry(drv_row, width=8)
        self.gammu_conn_entry.insert(0, str(self.settings.get("gammu_connection", "at")))
        self.gammu_conn_entry.pack(side="left")

        self.delete_sim_var = tk.BooleanVar(value=bool(self.settings.get("delete_sim_sms", True)))
        ttk.Checkbutton(
            drv_frame,
            text="Auto-delete processed SMS from SIM card (AT driver only; prevents SIM memory filling up after ~40 messages)",
            variable=self.delete_sim_var,
        ).pack(anchor="w", pady=(2, 10))

        ttk.Separator(conn_frame, orient="horizontal").grid(row=4, column=0, columnspan=4, sticky="ew", pady=6)

        # Android Webhook row
        tk.Label(conn_frame, text="Wi-Fi Port:", bg=THEME["bg_card"], font=("Segoe UI", 10, "bold")).grid(row=5, column=0, sticky="w", pady=4)
        wifi_row = tk.Frame(conn_frame, bg=THEME["bg_card"])
        wifi_row.grid(row=5, column=1, columnspan=3, sticky="w", pady=4)
        self.port_entry = ttk.Entry(wifi_row, width=10)
        self.port_entry.insert(0, str(self.settings.get("flask_port", "5000")))
        self.port_entry.pack(side="left", padx=(0, 12))
        self.port_entry.bind("<KeyRelease>", lambda e: self._update_webhook_url_preview())

        self.webhook_url_label = tk.Label(wifi_row, text="", font=("Consolas", 9), bg="#EFF6FF", fg=THEME["primary"], padx=8, pady=3)
        self.webhook_url_label.pack(side="left", padx=(0, 8))
        ttk.Button(wifi_row, text="Copy URL", command=self.copy_webhook_url).pack(side="left", padx=(0, 6))
        ttk.Button(wifi_row, text="📱 Pair Phone (QR)", style="Primary.TButton", command=self.show_pairing_qr).pack(side="left", padx=(0, 6))
        ttk.Button(wifi_row, text="Copy Pairing Code", command=self.copy_android_pairing_code).pack(side="left")

        tk.Label(conn_frame, text="Webhook Key:", bg=THEME["bg_card"], font=("Segoe UI", 10, "bold")).grid(row=6, column=0, sticky="w", pady=4)
        key_frame = tk.Frame(conn_frame, bg=THEME["bg_card"])
        key_frame.grid(row=6, column=1, columnspan=3, sticky="w", pady=4)
        self._key_visible = False
        self.api_key_entry = ttk.Entry(key_frame, width=34, show="•")
        self.api_key_entry.insert(0, self.settings.get("api_key", ""))
        self.api_key_entry.pack(side="left", padx=(0, 6))
        self.toggle_key_btn = ttk.Button(key_frame, text="Show", command=self._toggle_api_key_visibility)
        self.toggle_key_btn.pack(side="left", padx=(0, 6))
        ttk.Button(key_frame, text="Copy Key", command=self.copy_api_key).pack(side="left", padx=(0, 6))
        ttk.Button(key_frame, text="Generate New", command=self.generate_new_key).pack(side="left")

        tk.Label(conn_frame, text="Brute-Force Ban:", bg=THEME["bg_card"]).grid(row=7, column=0, sticky="w", pady=4)
        ban_row = tk.Frame(conn_frame, bg=THEME["bg_card"])
        ban_row.grid(row=7, column=1, columnspan=3, sticky="w", pady=4)
        tk.Label(ban_row, text="Ban IP after", bg=THEME["bg_card"]).pack(side="left")
        self.max_attempts_entry = ttk.Entry(ban_row, width=5)
        self.max_attempts_entry.insert(0, str(self.settings.get("webhook_max_attempts", "5")))
        self.max_attempts_entry.pack(side="left", padx=4)
        tk.Label(ban_row, text="bad keys for", bg=THEME["bg_card"]).pack(side="left")
        self.ban_minutes_entry = ttk.Entry(ban_row, width=5)
        self.ban_minutes_entry.insert(0, str(self.settings.get("webhook_ban_minutes", "5")))
        self.ban_minutes_entry.pack(side="left", padx=4)
        tk.Label(ban_row, text="minutes", bg=THEME["bg_card"]).pack(side="left")

        self._update_webhook_url_preview()

        # --- Card 2: Wallets, Limits & Fraud Protection ---
        sec_fraud = ttk.LabelFrame(scrollable_frame, text=" 2. Accepted Wallets, Amount Limits & Fraud Controls ", padding=14)
        sec_fraud.pack(fill="x", pady=(0, 12))

        enabled_set = set(self.settings.get("enabled_wallets", list(CANONICAL_WALLETS)))
        self.wallet_vars = {}
        w_row = tk.Frame(sec_fraud, bg=THEME["bg_card"])
        w_row.grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 6))
        tk.Label(w_row, text="Active Wallets:", font=("Segoe UI", 10, "bold"), bg=THEME["bg_card"]).pack(side="left", padx=(0, 10))
        for w_name in CANONICAL_WALLETS:
            v = tk.BooleanVar(value=(w_name in enabled_set))
            self.wallet_vars[w_name] = v
            ttk.Checkbutton(w_row, text=w_name, variable=v).pack(side="left", padx=6)

        tk.Label(sec_fraud, text="Extra Sender IDs:", bg=THEME["bg_card"]).grid(row=1, column=0, sticky="w", pady=4)
        self.extra_senders_entry = ttk.Entry(sec_fraud, width=32)
        self.extra_senders_entry.insert(0, str(self.settings.get("extra_senders", "")))
        self.extra_senders_entry.grid(row=1, column=1, sticky="w", pady=4, padx=6)
        tk.Label(sec_fraud, text="(Optional comma-separated carrier sender names; phone numbers are always blocked)", bg=THEME["bg_card"], fg=THEME["fg_secondary"], font=("Segoe UI", 8)).grid(row=1, column=2, columnspan=2, sticky="w")

        tk.Label(sec_fraud, text="Amount Range (EGP):", bg=THEME["bg_card"], font=("Segoe UI", 10, "bold")).grid(row=2, column=0, sticky="w", pady=6)
        amt_row = tk.Frame(sec_fraud, bg=THEME["bg_card"])
        amt_row.grid(row=2, column=1, columnspan=3, sticky="w", pady=6)
        tk.Label(amt_row, text="Min:", bg=THEME["bg_card"]).pack(side="left")
        self.min_amount_entry = ttk.Entry(amt_row, width=10)
        self.min_amount_entry.insert(0, str(self.settings.get("min_amount", "0.01")))
        self.min_amount_entry.pack(side="left", padx=(4, 14))
        tk.Label(amt_row, text="Max:", bg=THEME["bg_card"]).pack(side="left")
        self.max_amount_entry = ttk.Entry(amt_row, width=12)
        self.max_amount_entry.insert(0, str(self.settings.get("max_amount", "200000")))
        self.max_amount_entry.pack(side="left", padx=(4, 14))
        tk.Label(amt_row, text="Balance tolerance (EGP):", bg=THEME["bg_card"]).pack(side="left")
        self.tolerance_entry = ttk.Entry(amt_row, width=7)
        self.tolerance_entry.insert(0, str(self.settings.get("balance_tolerance", "0.10")))
        self.tolerance_entry.pack(side="left", padx=4)

        self.allow_deposits_var = tk.BooleanVar(value=bool(self.settings.get("allow_non_phone_deposits", True)))
        ttk.Checkbutton(
            sec_fraud,
            text="Accept ATM / Fawry / InstaPay deposit SMS messages that do not contain an 11-digit mobile number",
            variable=self.allow_deposits_var,
        ).grid(row=3, column=0, columnspan=4, sticky="w", pady=3)

        self.require_balance_var = tk.BooleanVar(value=bool(self.settings.get("require_balance", True)))
        ttk.Checkbutton(
            sec_fraud,
            text="Require wallet balance in every SMS (missing balance is marked REVIEW - strongly recommended)",
            variable=self.require_balance_var,
        ).grid(row=4, column=0, columnspan=4, sticky="w", pady=3)

        self.auto_enabled_var = tk.BooleanVar(value=bool(self.settings.get("auto_approve_enabled", True)))
        auto_row = tk.Frame(sec_fraud, bg=THEME["bg_card"])
        auto_row.grid(row=5, column=0, columnspan=4, sticky="w", pady=4)
        ttk.Checkbutton(
            auto_row,
            text="Smart chained auto-approval after cashier approval, up to (EGP):",
            variable=self.auto_enabled_var,
        ).pack(side="left")
        self.auto_max_entry = ttk.Entry(auto_row, width=10)
        self.auto_max_entry.insert(0, str(self.settings.get("auto_approve_max", "1000")))
        self.auto_max_entry.pack(side="left", padx=6)

        self.verify_enabled_var = tk.BooleanVar(value=bool(self.settings.get("balance_verify_enabled", True)))
        ttk.Checkbutton(
            sec_fraud,
            text="Confirm pending REVIEW payments automatically when an official wallet balance-inquiry SMS matches",
            variable=self.verify_enabled_var,
        ).grid(row=6, column=0, columnspan=4, sticky="w", pady=3)

        arm_row = tk.Frame(sec_fraud, bg=THEME["bg_card"])
        arm_row.grid(row=7, column=0, columnspan=4, sticky="w", pady=3)
        self.verify_arm_var = tk.BooleanVar(value=bool(self.settings.get("verify_require_arm", False)))
        ttk.Checkbutton(
            arm_row,
            text="Only accept balance-inquiry SMS after pressing 'Expect Balance Check' for (sec):",
            variable=self.verify_arm_var,
        ).pack(side="left")
        self.arm_duration_entry = ttk.Entry(arm_row, width=7)
        self.arm_duration_entry.insert(0, str(self.settings.get("arm_duration_sec", "180")))
        self.arm_duration_entry.pack(side="left", padx=6)

        sms_row = tk.Frame(sec_fraud, bg=THEME["bg_card"])
        sms_row.grid(row=10, column=0, columnspan=4, sticky="w", pady=3)
        self.approval_sms_var = tk.BooleanVar(value=bool(self.settings.get("approval_sms_enabled", False)))
        ttk.Checkbutton(
            sms_row,
            text="Approving a REVIEW payment needs a code SMS-ed to the owner's phone (only while the USB phone is connected). Owner number:",
            variable=self.approval_sms_var,
        ).pack(side="left")
        self.owner_phone_entry = ttk.Entry(sms_row, width=16)
        self.owner_phone_entry.insert(0, str(self.settings.get("approval_owner_phone", "")))
        self.owner_phone_entry.pack(side="left", padx=6)

        self.track_ledger_var = tk.BooleanVar(value=bool(self.settings.get("track_ledger_balance", True)))
        ttk.Checkbutton(
            sec_fraud,
            text="Follow transfers, withdrawals, top-ups and refunds to keep the balance baseline in sync (only when the balance chain matches)",
            variable=self.track_ledger_var,
        ).grid(row=8, column=0, columnspan=4, sticky="w", pady=3)

        base_row = tk.Frame(sec_fraud, bg=THEME["bg_card"])
        base_row.grid(row=9, column=0, columnspan=4, sticky="w", pady=(8, 2))
        ttk.Button(base_row, text="↺ Reset Tracked Wallet Baselines", command=self.reset_wallet_baselines).pack(side="left")
        tk.Label(
            base_row,
            text="  Use after an ATM withdrawal / cash-out so the next verified payment starts a fresh balance baseline.",
            bg=THEME["bg_card"],
            fg=THEME["fg_secondary"],
            font=("Segoe UI", 8),
        ).pack(side="left")

        # --- Card 3: Printer & Desktop Notifications ---
        hw_frame = ttk.LabelFrame(scrollable_frame, text=" 3. Receipt Printer (Windows Auto-Detect) & Desktop Alerts ", padding=14)
        hw_frame.pack(fill="x", pady=(0, 12))

        self._win_printer_map = {}
        self._usb_device_map = {}
        self._last_printer_sig = None

        pmode_row = tk.Frame(hw_frame, bg=THEME["bg_card"])
        pmode_row.pack(fill="x", pady=(0, 6))
        tk.Label(pmode_row, text="Printer Mode:", font=("Segoe UI", 10, "bold"), bg=THEME["bg_card"]).pack(side="left", padx=(0, 10))
        self.printer_mode_var = tk.StringVar(value=str(self.settings.get("printer_mode", "auto")))
        ttk.Radiobutton(
            pmode_row,
            text="Auto-Detect Connected Printer (Recommended)",
            variable=self.printer_mode_var,
            value="auto",
            command=self._sync_printer_ui_state,
        ).pack(side="left", padx=(0, 12))
        ttk.Radiobutton(
            pmode_row,
            text="Specific Windows Printer",
            variable=self.printer_mode_var,
            value="windows",
            command=self._sync_printer_ui_state,
        ).pack(side="left", padx=(0, 12))
        ttk.Radiobutton(
            pmode_row,
            text="Direct USB ESC/POS (VID/PID)",
            variable=self.printer_mode_var,
            value="usb",
            command=self._sync_printer_ui_state,
        ).pack(side="left")

        status_row = tk.Frame(hw_frame, bg=THEME["bg_card"])
        status_row.pack(fill="x", pady=(0, 8))
        self.printer_status_lbl = tk.Label(
            status_row,
            text="Scanning Windows printers...",
            font=("Segoe UI", 9, "bold"),
            bg="#F1F5F9",
            fg=THEME["fg_secondary"],
            padx=10,
            pady=4,
            anchor="w",
        )
        self.printer_status_lbl.pack(side="left", fill="x", expand=True, padx=(0, 8))
        ttk.Button(status_row, text="🔍 Scan Printers", command=self.refresh_detected_printers).pack(side="left", padx=(0, 6))
        ttk.Button(status_row, text="🖨 Test Printer", command=self.test_print_sample).pack(side="left")

        win_p_row = tk.Frame(hw_frame, bg=THEME["bg_card"])
        win_p_row.pack(fill="x", pady=4)
        tk.Label(win_p_row, text="Windows Printer:", bg=THEME["bg_card"]).pack(side="left")
        self.win_printer_var = tk.StringVar(value="")
        self.win_printer_combo = ttk.Combobox(win_p_row, textvariable=self.win_printer_var, state="readonly", width=44)
        self.win_printer_combo.pack(side="left", padx=(6, 14))

        tk.Label(win_p_row, text="Print Format:", bg=THEME["bg_card"]).pack(side="left")
        self._win_datatype_labels = {
            "gdi": "Windows Driver (Unicode / Arabic)",
            "raw": "ESC/POS RAW (Thermal Cutter)",
        }
        cur_dt = str(self.settings.get("printer_win_datatype", "gdi")).lower()
        self.win_datatype_var = tk.StringVar(value=self._win_datatype_labels.get(cur_dt, self._win_datatype_labels["gdi"]))
        self.win_datatype_combo = ttk.Combobox(
            win_p_row,
            textvariable=self.win_datatype_var,
            values=list(self._win_datatype_labels.values()),
            state="readonly",
            width=30,
        )
        self.win_datatype_combo.pack(side="left", padx=(6, 0))

        p_row = tk.Frame(hw_frame, bg=THEME["bg_card"])
        p_row.pack(fill="x", pady=4)
        tk.Label(p_row, text="Direct USB VID (Hex):", bg=THEME["bg_card"]).pack(side="left")
        self.printer_vid_entry = ttk.Entry(p_row, width=8)
        self.printer_vid_entry.insert(0, self.settings.get("printer_vid", "04b8"))
        self.printer_vid_entry.pack(side="left", padx=(6, 12))

        tk.Label(p_row, text="PID (Hex):", bg=THEME["bg_card"]).pack(side="left")
        self.printer_pid_entry = ttk.Entry(p_row, width=8)
        self.printer_pid_entry.insert(0, self.settings.get("printer_pid", "0202"))
        self.printer_pid_entry.pack(side="left", padx=(6, 12))

        tk.Label(p_row, text="Detected USB:", bg=THEME["bg_card"]).pack(side="left")
        self.usb_device_var = tk.StringVar(value="")
        self.usb_device_combo = ttk.Combobox(p_row, textvariable=self.usb_device_var, state="readonly", width=28)
        self.usb_device_combo.pack(side="left", padx=(6, 6))
        self.usb_apply_btn = ttk.Button(p_row, text="Apply VID/PID", command=self._apply_selected_usb_device)
        self.usb_apply_btn.pack(side="left")

        self.notifications_var = tk.BooleanVar(value=bool(self.settings.get("notifications_enabled", True)))
        ttk.Checkbutton(hw_frame, text="Show Windows desktop toast notifications on incoming payments", variable=self.notifications_var).pack(anchor="w", pady=(8, 0))

        self.refresh_detected_printers(initial=True)
        self._sync_printer_ui_state()

        # --- Card 4: Google Sheets Cloud Backup ---
        sheets_frame = ttk.LabelFrame(scrollable_frame, text=" 4. Google Sheets Cloud Sync & Local Data ", padding=14)
        sheets_frame.pack(fill="x", pady=(0, 6))

        self.sheets_enabled_var = tk.BooleanVar(value=bool(self.settings.get("sheets_enabled", False)))
        ttk.Checkbutton(sheets_frame, text="Enable Google Sheets background sync (with offline retry queue)", variable=self.sheets_enabled_var).grid(row=0, column=0, columnspan=3, sticky="w", pady=4)

        tk.Label(sheets_frame, text="Spreadsheet Name:", bg=THEME["bg_card"]).grid(row=1, column=0, sticky="w", pady=4)
        self.sheet_name_entry = ttk.Entry(sheets_frame, width=28)
        self.sheet_name_entry.insert(0, self.settings.get("sheet_name", "VFCash_Log"))
        self.sheet_name_entry.grid(row=1, column=1, sticky="w", pady=4, padx=8)

        creds_ok = os.path.exists("credentials.json")
        creds_txt = "✓ credentials.json found" if creds_ok else "✗ credentials.json not found in app folder"
        self.creds_status_lbl = tk.Label(
            sheets_frame,
            text=creds_txt,
            bg=THEME["success_bg"] if creds_ok else "#F1F5F9",
            fg=THEME["success_fg"] if creds_ok else THEME["fg_secondary"],
            font=("Segoe UI", 9, "bold"),
            padx=8,
            pady=3,
        )
        self.creds_status_lbl.grid(row=1, column=2, sticky="w", padx=6)

        # Sticky Save Bar
        save_bar = tk.Frame(outer, bg=THEME["bg_card"], highlightthickness=1, highlightbackground=THEME["border"], padx=16, pady=10)
        save_bar.pack(fill="x")
        self.settings_feedback_lbl = tk.Label(save_bar, text="All settings loaded.", font=("Segoe UI", 9), bg=THEME["bg_card"], fg=THEME["fg_secondary"])
        self.settings_feedback_lbl.pack(side="left")

        ttk.Button(save_bar, text="💾 Save All Settings", style="Primary.TButton", command=self.save_settings).pack(side="right")
        ttk.Button(save_bar, text="↺ Restore Safe Defaults", command=self.restore_default_settings).pack(side="right", padx=8)

        self._sync_mode_ui_state()

    def _sync_mode_ui_state(self):
        if not hasattr(self, "mode_var"):
            return
        is_serial = self.mode_var.get() == "serial"
        try:
            self.com_entry.configure(state="normal" if is_serial else "disabled")
            self.port_entry.configure(state="disabled" if is_serial else "normal")
        except Exception:
            pass

    def _on_notebook_tab_changed(self, event=None):
        try:
            if hasattr(self, "tab_settings") and self.notebook.select() == str(self.tab_settings):
                self.refresh_detected_printers(quiet=True)
        except Exception:
            pass

    def _printer_hotplug_tick(self):
        try:
            if hasattr(self, "notebook") and hasattr(self, "tab_settings"):
                if self.notebook.select() == str(self.tab_settings):
                    self.refresh_detected_printers(quiet=True)
        except Exception:
            pass
        try:
            self.root.after(4000, self._printer_hotplug_tick)
        except Exception:
            pass

    def _sync_printer_ui_state(self):
        if not hasattr(self, "printer_mode_var"):
            return
        pmode = self.printer_mode_var.get()
        try:
            self.win_printer_combo.configure(state="readonly" if pmode == "windows" else "disabled")
            self.win_datatype_combo.configure(state="readonly" if pmode in ("auto", "windows") else "disabled")
            usb_state = "normal" if pmode == "usb" else "disabled"
            self.printer_vid_entry.configure(state=usb_state)
            self.printer_pid_entry.configure(state=usb_state)
            self.usb_device_combo.configure(state="readonly" if pmode == "usb" else "disabled")
            self.usb_apply_btn.configure(state="normal" if pmode == "usb" else "disabled")
        except Exception:
            pass

    def _apply_selected_usb_device(self):
        sel = self.usb_device_var.get() if hasattr(self, "usb_device_var") else ""
        dev = getattr(self, "_usb_device_map", {}).get(sel)
        if not dev:
            return
        self.printer_vid_entry.delete(0, tk.END)
        self.printer_vid_entry.insert(0, dev["vid"])
        self.printer_pid_entry.delete(0, tk.END)
        self.printer_pid_entry.insert(0, dev["pid"])
        if hasattr(self, "settings_feedback_lbl"):
            self.settings_feedback_lbl.config(
                text=f"✓ Applied USB printer VID={dev['vid']} PID={dev['pid']} ({dev['name']}). Click 'Save All Settings'.",
                fg=THEME["success_fg"],
            )

    def refresh_detected_printers(self, initial=False, quiet=False):
        """Scans Windows installed printers & live plugged-in USB printers and updates the Settings UI."""
        pnp = scan_live_pnp_printers()
        win_printers = detect_windows_printers(pnp)
        usb_devices = pnp[1]

        sig = (
            tuple((p["name"], p["is_connected"], p["is_offline"], p["is_default"]) for p in win_printers),
            tuple((d["vid"], d["pid"], d["service"]) for d in usb_devices),
        )
        if quiet and not initial and sig == getattr(self, "_last_printer_sig", None):
            return
        self._last_printer_sig = sig

        # Populate Windows printer dropdown
        self._win_printer_map = {}
        labels = []
        saved_name = str(self.settings.get("printer_name", "")).strip()
        cur_sel_name = self._win_printer_map.get(self.win_printer_var.get(), "") if hasattr(self, "win_printer_var") else ""
        target_name = cur_sel_name or saved_name

        matched_label = ""
        for p in win_printers:
            if p["is_connected"]:
                icon = "●"
                st = "Connected · Default" if p["is_default"] else "Connected"
            elif p["is_virtual"]:
                icon = "◇"
                st = "Virtual"
            else:
                icon = "○"
                st = "Offline"
            port_part = f" ({p['port']})" if p.get("port") else ""
            lbl = f"{icon} {p['name']}{port_part} [{st}]"
            self._win_printer_map[lbl] = p["name"]
            labels.append(lbl)
            if target_name and p["name"].lower() == target_name.lower():
                matched_label = lbl

        if hasattr(self, "win_printer_combo"):
            self.win_printer_combo["values"] = labels
            if matched_label:
                self.win_printer_var.set(matched_label)
            elif labels and not self.win_printer_var.get():
                self.win_printer_var.set(labels[0])

        # Populate live USB POS hardware dropdown
        self._usb_device_map = {}
        usb_labels = []
        for d in usb_devices:
            lbl = f"{d['name']} ({d['vid']}:{d['pid']})"
            self._usb_device_map[lbl] = d
            usb_labels.append(lbl)
        if hasattr(self, "usb_device_combo"):
            self.usb_device_combo["values"] = usb_labels
            if usb_labels:
                self.usb_device_var.set(usb_labels[0])
            else:
                self.usb_device_var.set("No direct USB printer detected")

        # Update live auto-detect status banner
        best = choose_best_printer(
            win_printers,
            usb_devices,
            fallback_vid=self.settings.get("printer_vid", "04b8"),
            fallback_pid=self.settings.get("printer_pid", "0202"),
            usb_backend_available=(Usb is not None),
        )
        connected_count = sum(1 for p in win_printers if p["is_connected"])
        if hasattr(self, "printer_status_lbl"):
            if best and best["backend"] == "windows":
                p_info = best.get("printer", {})
                port_txt = f" on {p_info['port']}" if p_info.get("port") else ""
                self.printer_status_lbl.config(
                    text=f"✓ Auto-Detected: {best['printer_name']}{port_txt} ({best['reason']})",
                    bg=THEME["success_bg"],
                    fg=THEME["success_fg"],
                )
            elif best and best["backend"] == "usb":
                self.printer_status_lbl.config(
                    text=f"✓ Auto-Detected USB: {best['name']} (VID {best['vid']} / PID {best['pid']})",
                    bg=THEME["success_bg"],
                    fg=THEME["success_fg"],
                )
            else:
                self.printer_status_lbl.config(
                    text=f"⚠ No connected physical printer detected ({len(win_printers)} installed in Windows, {connected_count} online). Plug in a printer or pick one below.",
                    bg=THEME["warning_bg"],
                    fg=THEME["warning_fg"],
                )

        if not initial and not quiet and hasattr(self, "settings_feedback_lbl"):
            self.settings_feedback_lbl.config(
                text=f"Printer scan complete: {connected_count} connected physical printer(s), {len(win_printers)} total in Windows.",
                fg=THEME["primary"],
            )

    def _toggle_api_key_visibility(self):
        self._key_visible = not getattr(self, "_key_visible", False)
        self.api_key_entry.configure(show="" if self._key_visible else "•")
        self.toggle_key_btn.configure(text="Hide" if self._key_visible else "Show")

    def _update_webhook_url_preview(self):
        lbl = getattr(self, "webhook_url_label", None)
        if lbl is None:
            return
        port = self.port_entry.get().strip() or "5000"
        ip = detect_lan_ip()
        lbl.config(text=f"POST http://{ip}:{port}/vfcash")

    def copy_webhook_url(self):
        port = self.port_entry.get().strip() or "5000"
        url = f"http://{detect_lan_ip()}:{port}/vfcash"
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(url)
            self.settings_feedback_lbl.config(text=f"Copied webhook URL: {url}", fg=THEME["primary"])
        except Exception:
            pass

    def build_pairing_uri(self):
        port = self.port_entry.get().strip() if hasattr(self, "port_entry") else str(self.settings.get("flask_port", "5000"))
        port = port or "5000"
        key = self.api_key_entry.get().strip() if hasattr(self, "api_key_entry") else str(self.settings.get("api_key", ""))
        url = f"http://{detect_lan_ip()}:{port}/vfcash"
        return f"ewpos://pair?url={url_quote(url, safe='')}&key={url_quote(key, safe='')}"

    def show_pairing_qr(self):
        uri = self.build_pairing_uri()
        matrix = build_qr_matrix(uri)
        if not matrix:
            self.copy_android_pairing_code()
            messagebox.showwarning(
                "QR Library Unavailable",
                "QR code generator (qrcode) is not installed in this Python environment.\n\n"
                "The pairing code has been copied to your clipboard instead — send it to your phone and tap 'Paste Code' in the Companion App.",
            )
            return

        ip = detect_lan_ip()
        port = self.port_entry.get().strip() if hasattr(self, "port_entry") else str(self.settings.get("flask_port", "5000"))
        port = port or "5000"
        url_display = f"http://{ip}:{port}/vfcash"

        win = tk.Toplevel(self.root)
        win.title("Pair Android Phone")
        win.configure(bg=THEME["bg_card"])
        win.resizable(False, False)
        try:
            win.transient(self.root)
        except Exception:
            pass

        body = tk.Frame(win, bg=THEME["bg_card"], padx=20, pady=16)
        body.pack(fill="both", expand=True)

        tk.Label(
            body,
            text="Scan QR Code with Android Companion",
            font=("Segoe UI", 13, "bold"),
            bg=THEME["bg_card"],
            fg=THEME["fg_primary"],
        ).pack(pady=(0, 10))

        n = len(matrix)
        scale = max(4, 360 // max(n, 1))
        size = n * scale
        canvas = tk.Canvas(body, width=size, height=size, bg="#FFFFFF", highlightthickness=1, highlightbackground=THEME["border"])
        canvas.pack(pady=(0, 12))
        for r_idx, row in enumerate(matrix):
            y0 = r_idx * scale
            y1 = y0 + scale
            for c_idx, cell in enumerate(row):
                if cell:
                    x0 = c_idx * scale
                    canvas.create_rectangle(x0, y0, x0 + scale, y1, fill="#000000", outline="")

        tk.Label(
            body,
            text=(
                "1. Open E-Wallets Companion on the phone\n"
                "2. Tap 'Scan QR from PC' (or point the phone camera at the code)\n"
                "3. Keep the phone on the same Wi-Fi"
            ),
            font=("Segoe UI", 10),
            bg=THEME["bg_card"],
            fg=THEME["fg_primary"],
            justify="left",
        ).pack(anchor="w", pady=(0, 8))

        tk.Label(
            body,
            text=f"Endpoint: {url_display}",
            font=("Consolas", 9, "bold"),
            bg="#EFF6FF",
            fg=THEME["primary"],
            padx=8,
            pady=4,
        ).pack(fill="x", pady=(0, 6))

        if ip.startswith("127."):
            tk.Label(
                body,
                text="⚠ This PC is not on a Wi-Fi/LAN network (detected 127.x.x.x). Connect to your shop Wi-Fi first.",
                font=("Segoe UI", 9, "bold"),
                bg=THEME["danger_bg"],
                fg=THEME["danger_fg"],
                padx=8,
                pady=4,
                wraplength=360,
                justify="left",
            ).pack(fill="x", pady=(0, 6))

        tk.Label(
            body,
            text="Note: Save settings first if you changed the port or key.",
            font=("Segoe UI", 8),
            bg=THEME["bg_card"],
            fg=THEME["fg_secondary"],
        ).pack(anchor="w", pady=(0, 10))

        btn_row = tk.Frame(body, bg=THEME["bg_card"])
        btn_row.pack(fill="x")
        ttk.Button(btn_row, text="Copy Code Instead", command=self.copy_android_pairing_code).pack(side="left")
        ttk.Button(btn_row, text="Close", style="Primary.TButton", command=win.destroy).pack(side="right")

    def copy_android_pairing_code(self):
        uri = self.build_pairing_uri()
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(uri)
            if hasattr(self, "settings_feedback_lbl"):
                self.settings_feedback_lbl.config(
                    text="✓ Copied Android Pairing Code! Send it to your phone and tap 'Paste Pairing Code' in the Companion App.",
                    fg=THEME["success_fg"],
                )
        except Exception:
            pass

    def copy_api_key(self):
        key = self.api_key_entry.get().strip()
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(key)
            self.settings_feedback_lbl.config(text="Copied API key to clipboard.", fg=THEME["primary"])
        except Exception:
            pass

    def test_phone(self):
        if self.is_running:
            messagebox.showinfo("Test phone", "Press Stop first: the running system is using the phone.")
            return
        cfg = {"com_port": self.com_entry.get().strip().upper() or "AUTO", "serial_baud": self.baud_var.get().strip() or "9600",
               "modem_driver": self.modem_driver_var.get(), "gammu_path": self.gammu_path_entry.get().strip() or "gammu",
               "gammu_connection": self.gammu_conn_entry.get().strip() or "at"}

        if hasattr(self, "settings_feedback_lbl"):
            self.settings_feedback_lbl.config(text="Testing the phone... this can take up to a minute.", fg=THEME["warning_fg"])

        def work():
            lines = run_phone_test(cfg)
            logger.info("Test phone: " + " | ".join(lines))
            found = re.search(r"Connection = (\w+)\.", "\n".join(lines))
            if found:
                self.root.after(0, lambda c=found.group(1): (self.gammu_conn_entry.delete(0, "end"), self.gammu_conn_entry.insert(0, c)))
            self.root.after(0, messagebox.showinfo, "Test phone", "\n".join(lines))
        threading.Thread(target=work, daemon=True).start()

    def scan_com_ports(self):
        ports = []
        try:
            from serial.tools import list_ports
            ports = [p.device for p in list_ports.comports()]
        except Exception:
            ports = []
        if ports:
            self.com_entry["values"] = ["AUTO"] + ports
            self.com_entry.set("AUTO")
            if hasattr(self, "settings_feedback_lbl"):
                self.settings_feedback_lbl.config(text=f"Detected COM ports: {', '.join(ports)}. AUTO picks the one that answers AT.", fg=THEME["success_fg"])
        else:
            self.com_entry["values"] = ["AUTO", "COM1", "COM2", "COM3", "COM4", "COM5", "COM6"]
            if hasattr(self, "settings_feedback_lbl"):
                self.settings_feedback_lbl.config(text="No active USB serial ports detected; showing COM1..COM6.", fg=THEME["warning_fg"])

    def reset_wallet_baselines(self):
        if not messagebox.askyesno(
            "Reset Wallet Baselines",
            "Clear stored balance baselines for all wallets?\n\n"
            "The next verified incoming SMS for each wallet will establish the new starting balance.",
        ):
            return
        with self.state_lock:
            self.security_db["balances"] = {}
            self.save_security_db()
        self.update_totals_display()
        if hasattr(self, "settings_feedback_lbl"):
            self.settings_feedback_lbl.config(text="✓ Wallet balance baselines reset.", fg=THEME["success_fg"])

    def restore_default_settings(self):
        if not messagebox.askyesno(
            "Restore Safe Defaults",
            "Restore all settings and receipt layout to safe defaults?\n(Your current API key and transaction history will be kept.)",
        ):
            return
        current_key = self.api_key_entry.get().strip() if hasattr(self, "api_key_entry") else self.settings.get("api_key")
        self.settings = self.default_settings_dict(api_key=current_key)
        atomic_write_json(CONFIG_FILE, self.settings)
        messagebox.showinfo("Defaults Restored", "Safe default settings saved. Restart or re-open tabs to refresh all fields.")

    def save_settings(self, silent=False):
        # Validate numeric & hex settings upfront before saving (Error Prevention UX)
        if hasattr(self, "mode_var"):
            port_val = self.port_entry.get().strip()
            try:
                p_num = int(port_val)
                if not (1 <= p_num <= 65535):
                    raise ValueError
            except ValueError:
                messagebox.showerror("Invalid Port", "Wi-Fi Port must be an integer between 1 and 65535.")
                return False

            try:
                min_a = float(self.min_amount_entry.get().strip())
                max_a = float(self.max_amount_entry.get().strip())
                if min_a < 0 or max_a <= 0 or min_a > max_a:
                    raise ValueError
            except ValueError:
                messagebox.showerror("Invalid Amount Limits", "Min and Max allowed amounts must be valid positive numbers (Min <= Max).")
                return False

            pmode = self.printer_mode_var.get() if hasattr(self, "printer_mode_var") else "auto"
            raw_vid = self.printer_vid_entry.get().strip() or "04b8"
            raw_pid = self.printer_pid_entry.get().strip() or "0202"
            if pmode == "usb":
                try:
                    int(raw_vid, 16)
                    int(raw_pid, 16)
                except ValueError:
                    messagebox.showerror("Invalid Printer IDs", "Printer Vendor ID (VID) and Product ID (PID) must be valid hexadecimal numbers (e.g. 04b8 and 0202).")
                    return False
            else:
                try:
                    int(raw_vid, 16)
                except ValueError:
                    raw_vid = "04b8"
                try:
                    int(raw_pid, 16)
                except ValueError:
                    raw_pid = "0202"

            if self.approval_sms_var.get() and not valid_sms(self.owner_phone_entry.get().strip(), "x"):
                messagebox.showerror("Owner phone", "Enter the owner's phone number with country code, digits only (example: +201012345678).")
                return False

            sel_printer_label = self.win_printer_var.get() if hasattr(self, "win_printer_var") else ""
            sel_printer_name = getattr(self, "_win_printer_map", {}).get(sel_printer_label, self.settings.get("printer_name", ""))
            if pmode == "windows" and not sel_printer_name:
                messagebox.showerror("No Printer Selected", "Select an installed Windows printer or switch to Auto-Detect Connected Printer.")
                return False

            dt_label = self.win_datatype_var.get() if hasattr(self, "win_datatype_var") else ""
            sel_datatype = "raw" if "RAW" in dt_label.upper() else "gdi"

            enabled_wallets = [w for w, var in self.wallet_vars.items() if var.get()]
            if not enabled_wallets:
                messagebox.showerror("No Wallets Selected", "Enable at least one wallet provider in Section 2.")
                return False

            rcpt_cfg = self._current_receipt_cfg()
            updated = dict(self.settings)
            updated.update({
                "mode": self.mode_var.get(),
                "com_port": self.com_entry.get().strip().upper() or "AUTO",
                "serial_baud": self.baud_var.get().strip() or "9600",
                "modem_driver": self.modem_driver_var.get() or "AT",
                "gammu_path": self.gammu_path_entry.get().strip() or "gammu",
                "gammu_connection": self.gammu_conn_entry.get().strip() or "at",
                "serial_poll_sec": self.poll_entry.get().strip() or "3",
                "delete_sim_sms": self.delete_sim_var.get(),
                "flask_port": port_val,
                "api_key": self.api_key_entry.get().strip() or secrets.token_hex(16),
                "webhook_max_attempts": self.max_attempts_entry.get().strip() or "5",
                "webhook_ban_minutes": self.ban_minutes_entry.get().strip() or "5",
                "enabled_wallets": enabled_wallets,
                "extra_senders": self.extra_senders_entry.get().strip(),
                "allow_non_phone_deposits": self.allow_deposits_var.get(),
                "track_ledger_balance": self.track_ledger_var.get(),
                "require_balance": self.require_balance_var.get(),
                "balance_tolerance": self.tolerance_entry.get().strip() or "0.10",
                "min_amount": self.min_amount_entry.get().strip(),
                "max_amount": self.max_amount_entry.get().strip(),
                "auto_approve_enabled": self.auto_enabled_var.get(),
                "auto_approve_max": self.auto_max_entry.get().strip() or "1000",
                "balance_verify_enabled": self.verify_enabled_var.get(),
                "verify_require_arm": self.verify_arm_var.get(),
                "approval_sms_enabled": self.approval_sms_var.get(),
                "approval_owner_phone": self.owner_phone_entry.get().strip(),
                "arm_duration_sec": self.arm_duration_entry.get().strip() or "180",
                "notifications_enabled": self.notifications_var.get(),
                "sheets_enabled": self.sheets_enabled_var.get(),
                "sheet_name": self.sheet_name_entry.get().strip() or "VFCash_Log",
                "printer_mode": pmode,
                "printer_name": sel_printer_name,
                "printer_win_datatype": sel_datatype,
                "printer_vid": raw_vid,
                "printer_pid": raw_pid,
                "auto_print_enabled": self.auto_print_var.get() if hasattr(self, "auto_print_var") else True,
                "print_on_review": self.print_review_var.get() if hasattr(self, "print_review_var") else True,
                "receipt_copies": self.receipt_copies_var.get() if hasattr(self, "receipt_copies_var") else "1",
                "receipt_cut": self.receipt_cut_var.get() if hasattr(self, "receipt_cut_var") else True,
            })
            updated.update(rcpt_cfg)
            self.settings = updated

        try:
            atomic_write_json(CONFIG_FILE, self.settings)
            self._cached_sheet = None  # force Sheets reconnect if sheet_name changed
            logger.info("Settings saved and secured.")
            if hasattr(self, "settings_feedback_lbl"):
                self.settings_feedback_lbl.config(
                    text=f"✓ Settings saved at {datetime.now().strftime('%H:%M:%S')}",
                    fg=THEME["success_fg"],
                )
            self._refresh_receipt_preview()
            if not silent:
                messagebox.showinfo("Done", "Settings saved successfully.")
            return True
        except Exception as e:
            logger.error(f"Error saving settings: {e}", exc_info=True)
            return False

    def generate_new_key(self):
        new_key = secrets.token_hex(16)
        self.api_key_entry.delete(0, tk.END)
        self.api_key_entry.insert(0, new_key)
        logger.info("New API key generated.")
        if hasattr(self, "settings_feedback_lbl"):
            self.settings_feedback_lbl.config(text="New random API key generated. Click 'Save All Settings' to apply.", fg=THEME["warning_fg"])

    # ==========================================
    # 7. Core Financial State Machine & SMS Processing
    # ==========================================
    def check_daily_reset(self):
        now_str = datetime.now().strftime("%Y-%m-%d")
        if self.current_date_str != now_str:
            logger.info("Date changed. Resetting daily totals.")
            self.current_date_str = now_str
            self.daily_totals = {}
            self.update_totals_display()

    def daily_tick(self):
        try:
            self.check_daily_reset()
        except Exception as e:
            logger.error(f"daily_tick: {e}")
        self.root.after(60000, self.daily_tick)

    def load_history_to_dashboard(self):
        if not os.path.exists(BACKUP_FILE):
            self._refresh_empty_state()
            return

        self.check_daily_reset()
        self.daily_totals = {}

        try:
            with open(BACKUP_FILE, "r", encoding="utf-8-sig") as f:
                reader = csv.reader(f)
                next(reader, None)
                for row in reader:
                    if len(row) >= 6:
                        status = row[6] if len(row) > 6 else "OK"
                        tag = "review" if self._needs_review(status) else "ok"

                        if self._row_matches_filters(row):
                            self._insert_row(row, tag)

                        if row[0] == self.current_date_str and tag == "ok":
                            try:
                                amt = float(row[4])
                                w_name = row[2]
                                self.daily_totals[w_name] = self.daily_totals.get(w_name, 0.0) + amt
                            except Exception:
                                pass
            self.update_totals_display()
        except Exception as e:
            logger.error(f"Error reading backup for dashboard: {e}", exc_info=True)

    def add_transaction_to_ui(self, date, time_str, wallet, txn_id, amount, sender, status, needs_review, sender_name=""):
        self.check_daily_reset()
        tag = "review" if needs_review else "ok"
        full_row = (date, time_str, wallet, txn_id, amount, sender, status, sender_name)

        if self._row_matches_filters(full_row):
            self._insert_row(full_row, tag)

        if not needs_review:
            self.daily_totals[wallet] = self.daily_totals.get(wallet, 0.0) + float(amount)
        self.update_totals_display()

    def _balance_tolerance(self):
        try:
            t = float(self.settings.get("balance_tolerance", 0.1))
            return max(0.0, min(10.0, t))
        except (TypeError, ValueError):
            return 0.1

    def _resolve_canonical_sender(self, sender_id):
        """Validates sender against strict alphanumeric wallet whitelist (never accepts phone numbers)."""
        raw = decode_ucs2_hex(sender_id).strip().upper()
        if not raw or re.fullmatch(r"[\+\d\s\-]+", raw):
            return None

        default_allowed = {
            "VF-CASH", "ORANGE CASH", "ORANGECASH",
            "ETISALAT CASH", "ETISALATCASH", "E-CASH", "E& MONEY", "E&MONEY",
            "WE PAY", "WEPAY",
        }
        extra_csv = str(self.settings.get("extra_senders", "")).strip()
        extra_set = set()
        if extra_csv:
            for item in extra_csv.split(","):
                cleaned = item.strip().upper()
                if cleaned and not re.fullmatch(r"[\+\d\s\-]+", cleaned):
                    extra_set.add(cleaned)

        if raw not in default_allowed and raw not in extra_set:
            return None

        canonical = WALLET_ALIASES.get(raw, raw)
        enabled = self.settings.get("enabled_wallets")
        if isinstance(enabled, list) and canonical in CANONICAL_WALLETS and canonical not in enabled:
            return None
        return canonical

    def arm_verify(self):
        try:
            dur = max(30, min(900, int(self.settings.get("arm_duration_sec", 180))))
        except (TypeError, ValueError):
            dur = 180
        self.verify_armed_until = time.time() + dur
        mins = max(1, round(dur / 60))
        self.verify_label.config(text=f"Waiting for balance reply ({mins} min)...", foreground=THEME["warning_fg"])
        self.root.after((dur + 1) * 1000, self._refresh_verify_label)

    def _refresh_verify_label(self):
        try:
            if time.time() > self.verify_armed_until and str(self.verify_label.cget("text")).startswith("Waiting"):
                self.verify_label.config(text="", foreground=THEME["fg_secondary"])
        except Exception:
            pass

    def _handle_balance_sms(self, wallet_raw, text):
        """Runs on the receiver thread. Validates the reply, then schedules the decision on the UI thread."""
        if not self.settings.get("balance_verify_enabled", True):
            return
        wallet = WALLET_ALIASES.get(wallet_raw, wallet_raw)
        norm_text = normalize_sms_text(text)
        m = None
        for rx in BALANCE_RES:
            m = rx.search(norm_text)
            if m:
                break
        if not m:
            return
        try:
            balance = float(m.group(1).replace(",", ""))
        except ValueError:
            return
        if not (0 <= balance <= 100000000):
            return
        now = time.time()
        if self.settings.get("verify_require_arm", False) and now > self.verify_armed_until:
            logger.info(f"Balance reply from {wallet} ignored: 'Expect balance check' was not pressed.")
            return
        raw_stamp, stamp = parse_balance_sms_timestamp(norm_text)
        if stamp is not None:
            age = (datetime.now() - stamp).total_seconds()
            if age > VERIFY_MAX_AGE_SEC or age < -300:
                logger.warning(f"Balance reply from {wallet} ignored: stale/odd timestamp ({raw_stamp}).")
                return
        tm = _TXN_ID_RE.search(norm_text)
        with self.state_lock:
            if tm:
                key = f"BAL_{wallet}_{tm.group(1)}"
                if self._has_seen_txn_durable(key):
                    return
                self._record_seen_txn_durable(key)
                self.save_security_db()
            self.recent_balance_msgs = [x for x in self.recent_balance_msgs if now - x[0] <= VERIFY_WINDOW_SEC] + [(now, wallet, balance)]
        logger.info(f"Balance reply accepted for {wallet}: {balance}")
        self.root.after(VERIFY_SETTLE_MS, self._apply_verified_balance, wallet, balance)

    def _apply_verified_balance(self, wallet, balance):
        """UI thread. The balance is trusted only if no different balance for the same wallet arrived meanwhile."""
        now = time.time()
        tol = self._balance_tolerance()
        if any(w == wallet and now - t <= VERIFY_WINDOW_SEC and abs(b - balance) > tol for t, w, b in self.recent_balance_msgs):
            logger.warning(f"CONFLICTING balance replies for {wallet}: nothing approved.")
            try:
                messagebox.showwarning(
                    "Balance conflict",
                    f"Two different balance messages arrived for {wallet}.\nNothing was approved - check the wallet yourself.",
                )
            except Exception:
                pass
            return
        try:
            cap = float(self.settings.get("auto_approve_max", 1000))
        except (TypeError, ValueError):
            cap = 0.0
        approved, note = [], ""
        with self.state_lock:
            db = self.security_db
            pend = db["pending_balances"]
            base_seq = db["balance_seq"].get(wallet, -1)
            target = None
            for tid, rec in sorted(pend.items(), key=lambda kv: kv[1].get("seq", 0), reverse=True):
                if (
                    rec.get("wallet") == wallet
                    and "amount" in rec
                    and "prev" in rec
                    and rec.get("seq", 0) > base_seq
                    and abs(rec["balance"] - balance) <= tol
                ):
                    target = (tid, rec)
                    break
            if target is not None:
                chain, cur = [target], target[1]
                while True:
                    nxt = None
                    for tid, rec in pend.items():
                        if (
                            rec.get("wallet") == wallet
                            and "amount" in rec
                            and "prev" in rec
                            and rec.get("seq", 0) < cur.get("seq", 0)
                            and rec.get("seq", 0) > base_seq
                            and abs(rec["balance"] - cur["prev"]) <= tol
                            and all(tid != c[0] for c in chain)
                        ):
                            nxt = (tid, rec)
                    if nxt is None:
                        break
                    chain.insert(0, nxt)
                    cur = nxt[1]
                if cap <= 0 or any(rec["amount"] > cap for _, rec in chain):
                    note = "balance matches, but an amount is above the auto-approve limit - approve it by hand"
                else:
                    for tid, rec in chain:
                        if not self.update_csv_status(tid, "OK (Verified by balance)"):
                            note = "could not write the CSV (open in Excel?) - the rest stays for approval"
                            break
                        pend.pop(tid, None)
                        db["balances"][wallet] = rec["balance"]
                        db["balance_seq"][wallet] = rec["seq"]
                        if self.settings.get("sheets_enabled", False):
                            self.sheets_queue.append([
                                rec.get("date", ""), rec.get("time", ""), wallet, tid,
                                rec["amount"], rec.get("sender", ""), "VERIFIED BY BALANCE",
                            ])
                        approved.append((tid, rec))
                        logger.info(f"Verified by real balance {balance}: approved {tid} ({rec['amount']} EGP)")
            else:
                base = db["balances"].get(wallet)
                if base is None or abs(base - balance) > tol:
                    db["seq"] += 1
                    db["balances"][wallet] = balance
                    db["balance_seq"][wallet] = db["seq"]
                    note = "balance baseline refreshed"
                    logger.info(f"Baseline of {wallet} refreshed to {balance} from a balance reply.")
                else:
                    note = "balance matches"
            self.save_security_db()

        ids = {tid for tid, _ in approved}
        for i, r in list(self.rows_by_iid.items()):
            if len(r) > 3 and r[3] in ids:
                nr = tuple(list(r[:6]) + ["OK (Verified by balance)"] + list(r[7:]))
                self.tree.item(i, values=nr, tags=("ok",))
                self.rows_by_iid[i] = nr
        self.check_daily_reset()
        for tid, rec in approved:
            if rec.get("date") == self.current_date_str:
                self.daily_totals[wallet] = self.daily_totals.get(wallet, 0.0) + float(rec["amount"])
        self.update_totals_display()
        self.verify_armed_until = 0.0
        summary = f"{wallet}: {balance} EGP - " + (f"{len(approved)} transaction(s) verified" if approved else note or "ok")
        self.verify_label.config(text="Verified: " + summary, foreground=THEME["success_fg"] if approved else THEME["fg_secondary"])
        if self.settings.get("notifications_enabled", True):
            try:
                notification.notify(title="Balance verified", message=summary, app_name="E-Wallets POS", timeout=8)
            except Exception:
                pass

    def _auto_approve_chain(self, wallet):
        """After a cashier approval moved the baseline, approve pending payments chained directly to it."""
        if not self.settings.get("auto_approve_enabled", True):
            return []
        try:
            cap = float(self.settings.get("auto_approve_max", 1000))
        except (TypeError, ValueError):
            cap = 0.0
        if cap <= 0:
            return []
        tol = self._balance_tolerance()
        db, done = self.security_db, []
        while True:
            base = db["balances"].get(wallet)
            base_seq = db["balance_seq"].get(wallet, -1)
            if base is None:
                break
            cand = None
            for tid, rec in sorted(db["pending_balances"].items(), key=lambda kv: kv[1].get("seq", 0)):
                if rec.get("wallet") != wallet or rec.get("seq", 0) <= base_seq:
                    continue
                if "prev" not in rec or "amount" not in rec:
                    continue
                if abs(rec["prev"] - base) <= tol and rec["amount"] <= cap:
                    cand = (tid, rec)
                    break
            if cand is None:
                break
            tid, rec = cand
            if not self.update_csv_status(tid, "OK (Auto-approved)"):
                break
            db["pending_balances"].pop(tid, None)
            db["balances"][wallet] = rec["balance"]
            db["balance_seq"][wallet] = rec["seq"]
            if self.settings.get("sheets_enabled", False):
                self.sheets_queue.append([
                    rec.get("date", ""), rec.get("time", ""), wallet, tid,
                    rec["amount"], rec.get("sender", ""), "AUTO-APPROVED (chained)",
                ])
            logger.info(f"Auto-approved {tid} ({rec['amount']} EGP): chained to the approved balance of {wallet}.")
            done.append((tid, rec))
        return done

    def _approval_sms_active(self):
        """SMS code is required only when enabled, the owner number is valid and the phone is connected right now."""
        if not self.settings.get("approval_sms_enabled", False):
            return False
        if not valid_sms(self.settings.get("approval_owner_phone", ""), "x"):
            return False
        if not self.modem_ready:
            logger.warning("Approval SMS is enabled but the phone is not connected: using the normal confirmation.")
            return False
        return True

    def _confirm_approval_code(self, wallet, amount, txn_id):
        """Second factor: a one-time code goes by SMS to the owner's phone and the cashier must type it.
        The code lives in memory only, is bound to this transaction, expires and allows a few tries."""
        now = time.time()
        with self.state_lock:
            rec = self.approval_codes.get(txn_id)
            if rec is None or rec["exp"] < now:
                self.approval_sms_times = [t for t in self.approval_sms_times if now - t < 3600]
                if len(self.approval_sms_times) >= MAX_APPROVAL_SMS_PER_HOUR:
                    rec = None
                else:
                    code = f"{secrets.randbelow(10 ** 6):06d}"
                    rec = self.approval_codes[txn_id] = {"code": code, "exp": now + APPROVAL_CODE_TTL_SEC, "tries": 0}
                    self.approval_sms_times.append(now)
                    text = re.sub(r"[^ -~]", "?", f"POS approve {code}: {amount} EGP {wallet} txn ..{str(txn_id)[-4:]}")[:160]
                    self.sms_outbox.append((str(self.settings["approval_owner_phone"]), text))
                    logger.info(f"Approval code SMS queued for {txn_id}.")
        if rec is None:
            messagebox.showerror("Too many codes", "Too many approval codes were requested this hour. Try again later.")
            return False
        entered = simpledialog.askstring(
            "Owner approval code",
            f"A code was sent by SMS to the owner's phone.\nEnter it to approve {amount} EGP ({wallet}):",
            parent=self.root,
        )
        if entered is None:
            return False
        with self.state_lock:
            rec = self.approval_codes.get(txn_id)
            if rec and rec["exp"] >= time.time() and hmac.compare_digest(entered.strip().encode("utf-8"), rec["code"].encode("ascii")):
                del self.approval_codes[txn_id]
                return True
            if rec:
                rec["tries"] += 1
                if rec["tries"] >= APPROVAL_CODE_TRIES:
                    del self.approval_codes[txn_id]
        messagebox.showerror("Wrong code", "The code is wrong or expired. Nothing was approved.")
        return False

    def _run_modem_jobs(self, ser):
        with self.state_lock:
            jobs, self.modem_jobs = self.modem_jobs, []
        for job in jobs:
            try:
                job(ser)
            except Exception as e:
                logger.error(f"Modem job error: {e}")

    def check_balance_ussd(self):
        """Button: real Vodafone Cash balance through the phone. The PIN is typed each time, sent once, never stored."""
        if not (self.is_running and self.modem_ready) or str(self.settings.get("modem_driver", "AT")).upper() == "GAMMU":
            messagebox.showinfo("Check Balance", "Start the system with the USB phone connected first (AT driver only).")
            return
        pin = simpledialog.askstring("Wallet PIN", "Enter the Vodafone Cash PIN (digits only).\nIt is sent once to the phone and never saved.",
                                     show="*", parent=self.root)
        if not pin:
            return
        pin = pin.strip()
        if not re.fullmatch(r"\d{4,8}", pin):
            messagebox.showerror("Wallet PIN", "The PIN must be 4 to 8 digits (English numbers).")
            return
        box = [pin]

        def job(ser):
            p, box[0] = box[0], None                          # the PIN lives only until this job runs
            try:
                balance = ussd_balance(ser, p, self.stop_event)
            except Exception as e:
                self.root.after(0, messagebox.showerror, "Check Balance failed", str(e))
                return
            self.root.after(0, self._ussd_balance_done, balance)
        with self.state_lock:
            self.modem_jobs.append(job)
        logger.info("Balance check by USSD queued.")

    def _ussd_balance_done(self, balance):
        """UI thread. The carrier's own answer: recorded like a balance reply, so a conflicting forged SMS blocks approval."""
        now = time.time()
        with self.state_lock:
            self.recent_balance_msgs = [x for x in self.recent_balance_msgs if now - x[0] <= VERIFY_WINDOW_SEC] + [(now, "VF-CASH", balance)]
        logger.info(f"USSD balance for VF-CASH: {balance}")
        messagebox.showinfo("Vodafone Cash balance", f"{balance:.2f} EGP")
        self._apply_verified_balance("VF-CASH", balance)

    def _refresh_phone_status(self):
        if str(self.settings.get("mode", "serial")) != "serial":
            text = "📱 Android Wi-Fi mode"
        elif self.is_running and self.modem_ready:
            text = "📱 Phone connected - reading SMS"
        else:
            found, msg = describe_phone_state()
            text = ("📱 " if found else "⚠ ") + msg
        try:
            self.phone_label.config(text=text[:150])
            self.root.after(5000, self._refresh_phone_status)
        except Exception:
            pass

    def _drain_outbox(self, send):
        """Called by the listener thread (which owns the phone): send every queued SMS with send(number, text)."""
        with self.state_lock:
            batch, self.sms_outbox = self.sms_outbox, []
        for number, text in batch:
            try:
                ok = send(number, text)
            except Exception as e:
                ok = False
                logger.error(f"SMS send error: {e}")
            logger.info("Approval SMS sent." if ok else f"Approval SMS to {mask_phone(number)} FAILED.")   # the code itself is never logged

    def approve_selected(self):
        selected_item = self.tree.selection()
        if not selected_item:
            messagebox.showwarning("Warning", "Select a transaction from the list first.")
            return
        iid = selected_item[0]
        row = self.rows_by_iid.get(iid)
        if not row:
            messagebox.showwarning("Warning", "Could not read the selected row.")
            return
        padded = list(row)
        while len(padded) < 8:
            padded.append("OK" if len(padded) == 6 else "")
        date, time_str, wallet, txn_id, amount, sender, status, s_name = padded[:8]

        if not self._needs_review(status):
            messagebox.showinfo("Info", "This transaction does not need review or is already approved.")
            return
        prompt = (
            "هل قمت فعلاً بمراجعة الرصيد الحقيقي من تطبيق المحفظة؟\n"
            "Did you check the REAL balance in the wallet app?\n\n"
            f"{wallet}  {amount} EGP\nTxn: {txn_id}"
        )
        if self.settings.get("auto_approve_enabled", True):
            prompt += "\n\n(Following chained transactions within the auto-approve limit will be approved automatically.)"
        if not messagebox.askyesno("Approve", prompt):
            return
        if self._approval_sms_active() and not self._confirm_approval_code(wallet, amount, txn_id):
            return

        new_status = "OK (Approved)"
        with self.state_lock:
            if not self.update_csv_status(txn_id, new_status):
                messagebox.showerror("Error", "Could not update the backup CSV (is it open in another program?). Nothing was changed.")
                return

            pend = self.security_db["pending_balances"].pop(txn_id, None)
            if pend is not None:
                if not isinstance(pend, dict):
                    pend = {"balance": float(pend), "seq": 0}
                if pend.get("seq", 0) > self.security_db["balance_seq"].get(wallet, -1):
                    self.security_db["balances"][wallet] = pend["balance"]
                    self.security_db["balance_seq"][wallet] = pend.get("seq", 0)
                    logger.info(f"Balance baseline of {wallet} set from approved txn {txn_id}.")

            if self.settings.get("sheets_enabled", False):
                self.sheets_queue.append([date, time_str, wallet, txn_id, amount, sender, "APPROVED BY CASHIER"])
            auto_done = self._auto_approve_chain(wallet)
            self.save_security_db()

        new_row = (date, time_str, wallet, txn_id, amount, sender, new_status, s_name)
        self.tree.item(iid, values=new_row, tags=("ok",))
        self.rows_by_iid[iid] = tuple(str(v) for v in new_row)

        self.check_daily_reset()
        if date == self.current_date_str:
            self.daily_totals[wallet] = self.daily_totals.get(wallet, 0.0) + float(amount)

        auto_ids = {tid: rec for tid, rec in auto_done}
        for i, r in list(self.rows_by_iid.items()):
            if len(r) > 3 and r[3] in auto_ids:
                nr = tuple(list(r[:6]) + ["OK (Auto-approved)"] + list(r[7:]))
                self.tree.item(i, values=nr, tags=("ok",))
                self.rows_by_iid[i] = nr
        for tid, rec in auto_done:
            if rec.get("date") == self.current_date_str:
                self.daily_totals[wallet] = self.daily_totals.get(wallet, 0.0) + float(rec["amount"])
        self.update_totals_display()
        self._on_tree_select()

        # If shop chose not to print REVIEW receipts until approved, print the approved receipt now
        if self.settings.get("auto_print_enabled", True) and not self.settings.get("print_on_review", True):
            self.print_receipt(wallet, amount, sender, txn_id, date, time_str, False, is_reprint=False, sender_name=s_name)

        logger.info(f"Transaction {txn_id} approved by cashier (+{len(auto_done)} auto-approved).")
        extra = f"\n+ {len(auto_done)} chained transaction(s) auto-approved." if auto_done else ""
        messagebox.showinfo("Done", f"Transaction {txn_id} approved.{extra}")

    def reprint_selected(self):
        selected_item = self.tree.selection()
        if not selected_item:
            messagebox.showwarning("Warning", "Select a transaction from the list first.")
            return

        row = self.rows_by_iid.get(selected_item[0])
        if not row:
            messagebox.showwarning("Warning", "Could not read the selected row.")
            return
        padded = list(row)
        while len(padded) < 8:
            padded.append("OK" if len(padded) == 6 else "")
        date, time_str, wallet, txn_id, amount, sender, status, s_name = padded[:8]
        needs_review = self._needs_review(status)

        logger.info(f"Manual reprint triggered for txn: {txn_id}")
        self.print_receipt(wallet, amount, sender, txn_id, date, time_str, needs_review, is_reprint=True, sender_name=s_name)

    def _handle_ledger_sms(self, wallet, text, kind):
        """Updates tracked wallet balance baseline after verified non-sale credits/debits
        (transfers out, withdrawals, recharges, refunds, cash-in) ONLY when the balance chain matches."""
        if not self.settings.get("track_ledger_balance", True):
            return
        info = parse_wallet_ledger_sms(text)
        if not info or info.get("balance") is None:
            return
        bal = info["balance"]
        amount = info["amount"]
        fee = info["fee"]
        raw_txn = info.get("raw_txn")
        tol = self._balance_tolerance()

        with self.state_lock:
            key = f"LEDGER_{wallet}_{raw_txn}" if raw_txn else None
            if key and self._has_seen_txn_durable(key):
                return
            prev = self.security_db["balances"].get(wallet)
            if prev is None:
                logger.info(f"Ledger {kind} SMS from {wallet} ignored: no existing baseline to sync.")
                return
            if any(rec.get("wallet") == wallet for rec in self.security_db["pending_balances"].values()):
                logger.info(f"Ledger {kind} SMS from {wallet} ignored: pending REVIEW exists, baseline unchanged.")
                return

            ok = False
            if kind == "debit":
                d = round(prev - bal, 2)
                ok = (amount - tol) <= d <= (amount + fee + max(tol, 1.0))
            elif kind == "credit":
                ok = abs(round(bal - prev, 2) - amount) <= tol

            if ok:
                self.security_db["balances"][wallet] = bal
                self.security_db["balance_seq"][wallet] = self.security_db["seq"]
                if key:
                    self._record_seen_txn_durable(key)
                self.save_security_db()
                logger.info(f"Baseline synced for {wallet} via {kind} SMS: {prev} -> {bal} (amt={amount}, fee={fee})")
            else:
                logger.warning(
                    f"Ledger {kind} SMS from {wallet} inconsistent with tracked balance; baseline unchanged "
                    f"(tracked={prev}, sms_bal={bal}, amt={amount}, fee={fee})."
                )

    def process_sms(self, sender_id, sms_text):
        if not isinstance(sender_id, str) or not isinstance(sms_text, str):
            return
        canonical_wallet = self._resolve_canonical_sender(sender_id)
        if not canonical_wallet:
            return

        decoded_sms = decode_ucs2_hex(sms_text)
        kind = classify_wallet_sms(decoded_sms)
        if kind == "otp":
            logger.info(f"Ignored OTP/PIN SMS from {canonical_wallet}")
            return
        if kind in ("credit", "debit"):
            self._handle_ledger_sms(canonical_wallet, decoded_sms, kind)
            return
        if kind == "balance":
            self._handle_balance_sms(canonical_wallet, decoded_sms)
            return
        if kind != "incoming":
            logger.info(f"Ignored informational SMS from {canonical_wallet}")
            return

        allow_deposits = bool(self.settings.get("allow_non_phone_deposits", True))
        parsed = parse_payment_sms(decoded_sms, allow_non_phone_deposits=allow_deposits)
        if not parsed:
            logger.warning(f"Ignored SMS, missing fields from {canonical_wallet}")
            return

        try:
            added_amount = float(parsed["amount_str"])
            new_balance = float(parsed["balance_str"]) if parsed["has_balance"] else 0.0
        except ValueError as ve:
            logger.error(f"Blocked malformed values: {ve}")
            return

        try:
            min_amt = float(self.settings.get("min_amount", 0.0))
        except Exception:
            min_amt = 0.0
        try:
            max_amt = float(self.settings.get("max_amount", 200000))
        except Exception:
            max_amt = 200000.0

        if added_amount <= 0 or added_amount < min_amt or added_amount > max_amt:
            logger.warning(f"Amount out of bounds: {added_amount} (Allowed: {min_amt}..{max_amt})")
            return

        sender_phone = parsed["sender_phone"]
        sender_name = parsed["sender_name"]
        raw_txn = parsed["raw_txn"]
        unique_txn_id = f"{canonical_wallet}_{raw_txn}"
        tol = self._balance_tolerance()
        req_balance = bool(self.settings.get("require_balance", REQUIRE_BALANCE)) and REQUIRE_BALANCE

        with self.state_lock:
            if self._has_seen_txn_durable(unique_txn_id):
                logger.warning(f"Blocked replay txn: {unique_txn_id}")
                return

            status_msg = "OK"
            needs_review = False

            prev_balance = self.security_db["balances"].get(canonical_wallet)
            if parsed["has_balance"] and new_balance > 0:
                if prev_balance is not None:
                    expected = round(new_balance - added_amount, 2)
                    if abs(prev_balance - expected) > tol:
                        status_msg = "REVIEW (Balance mismatch)"
                        needs_review = True
                        for rec in self.security_db["pending_balances"].values():
                            if rec.get("wallet") == canonical_wallet and abs(rec.get("balance", 0) - expected) <= tol:
                                status_msg = "REVIEW (Chained - approve oldest first)"
                                break
                        logger.warning(
                            f"Balance mismatch on {canonical_wallet}! Expected prev: {expected}, Tracked: {prev_balance}, Got new: {new_balance}. Txn: {unique_txn_id}"
                        )
            elif req_balance:
                status_msg = "REVIEW (No balance in SMS)"
                needs_review = True
                logger.warning(f"No balance in SMS from {canonical_wallet}. Txn: {unique_txn_id}")

            current_date = datetime.now().strftime("%Y-%m-%d")
            current_time = datetime.now().strftime("%H:%M:%S")
            self._record_seen_txn_durable(unique_txn_id)
            self.security_db["seq"] += 1
            seq = self.security_db["seq"]
            if parsed["has_balance"] and new_balance > 0:
                if needs_review:
                    pend = self.security_db["pending_balances"]
                    pend[unique_txn_id] = {
                        "wallet": canonical_wallet,
                        "balance": new_balance,
                        "seq": seq,
                        "amount": added_amount,
                        "prev": round(new_balance - added_amount, 2),
                        "date": current_date,
                        "time": current_time,
                        "sender": sender_phone,
                        "sender_name": sender_name,
                    }
                    for k in list(pend)[:-200]:
                        del pend[k]
                else:
                    self.security_db["balances"][canonical_wallet] = new_balance
                    self.security_db["balance_seq"][canonical_wallet] = seq

            row_data = [current_date, current_time, canonical_wallet, unique_txn_id, added_amount, sender_phone, status_msg, sender_name]

            if self.settings.get("sheets_enabled", False):
                self.sheets_queue.append(row_data[:7])
            self.save_security_db()

        if self.settings.get("notifications_enabled", True):
            try:
                noti_title = f"REVIEW: {added_amount} EGP" if needs_review else f"{canonical_wallet}: {added_amount} EGP"
                name_line = f"\nName: {sender_name}" if sender_name else ""
                notification.notify(
                    title=noti_title,
                    message=f"Sender: {mask_phone(sender_phone)}{name_line}\nTxn: {raw_txn}\n{status_msg}",
                    app_name="E-Wallets POS",
                    timeout=10,
                )
            except Exception as e:
                logger.error(f"Notification error: {e}")

        should_print = bool(self.settings.get("auto_print_enabled", True)) and (
            not needs_review or bool(self.settings.get("print_on_review", True))
        )
        if should_print:
            self.print_receipt(
                canonical_wallet,
                added_amount,
                sender_phone,
                unique_txn_id,
                current_date,
                current_time,
                needs_review,
                sender_name=sender_name,
            )
        self.save_offline_backup(row_data)

        self.root.after(
            0,
            self.add_transaction_to_ui,
            current_date,
            current_time,
            canonical_wallet,
            unique_txn_id,
            added_amount,
            sender_phone,
            status_msg,
            needs_review,
            sender_name,
        )

    def print_receipt(self, wallet_name, amount, sender, trans_id, date, time_str, needs_review, is_reprint=False, sender_name=""):
        parts = self.format_receipt_parts(
            wallet_name, amount, sender, trans_id, date, time_str, needs_review, is_reprint=is_reprint, sender_name=sender_name
        )
        try:
            copies = max(1, min(3, int(self.settings.get("receipt_copies", 1))))
        except (TypeError, ValueError):
            copies = 1
        try:
            width_cols = max(24, min(64, int(self.settings.get("receipt_width", 32))))
        except (TypeError, ValueError):
            width_cols = 32
        do_cut = bool(self.settings.get("receipt_cut", True))
        pmode = str(self.settings.get("printer_mode", "auto")).lower()
        win_datatype = str(self.settings.get("printer_win_datatype", "gdi")).lower()

        try:
            target = None
            if pmode == "auto":
                pnp = scan_live_pnp_printers()
                win_printers = detect_windows_printers(pnp)
                target = choose_best_printer(
                    win_printers,
                    pnp[1],
                    fallback_vid=self.settings.get("printer_vid", "04b8"),
                    fallback_pid=self.settings.get("printer_pid", "0202"),
                    usb_backend_available=(Usb is not None),
                )
                if target is None:
                    raise RuntimeError(
                        "No connected physical printer detected in Windows. "
                        "Plug in and turn on your printer, or choose a specific printer in Settings."
                    )
            elif pmode == "windows":
                p_name = str(self.settings.get("printer_name", "")).strip()
                if not p_name:
                    raise RuntimeError("No Windows printer selected in Settings.")
                target = {"backend": "windows", "printer_name": p_name, "reason": "Selected Windows printer"}
            else:
                target = {
                    "backend": "usb",
                    "vid": str(self.settings.get("printer_vid", "04b8")).strip(),
                    "pid": str(self.settings.get("printer_pid", "0202")).strip(),
                    "reason": "Direct USB ESC/POS",
                }

            if target["backend"] == "windows":
                p_name = target["printer_name"]
                if win_datatype == "raw":
                    raw_bytes = build_escpos_raw_bytes(parts, copies=copies, is_reprint=is_reprint, do_cut=do_cut)
                    print_windows_raw(p_name, raw_bytes, doc_name=f"POS Receipt {trans_id}")
                else:
                    print_windows_gdi(
                        p_name,
                        parts,
                        width_cols=width_cols,
                        copies=copies,
                        is_reprint=is_reprint,
                        doc_name=f"POS Receipt {trans_id}",
                    )
                logger.info(
                    f"Printed receipt for {trans_id} via Windows printer '{p_name}' ({win_datatype}, {target['reason']})"
                )
                return

            if Usb is None:
                raise RuntimeError(f"python-escpos unavailable: {_ESCPOS_IMPORT_ERROR}")
            vid = int(target["vid"], 16)
            pid = int(target["pid"], 16)

            p = Usb(vid, pid)
            for _ in range(1 if is_reprint else copies):
                p.set(align="center", bold=True, double_width=True, double_height=True)
                p.text(parts["shop_name"] + "\n")
                p.set(align="center", bold=True, double_width=False, double_height=False)
                p.text(parts["divider"] + "\n")
                if parts["subtitle"]:
                    p.set(align="center", bold=False)
                    p.text(parts["subtitle"] + "\n")
                p.text("\n")

                if is_reprint:
                    p.set(align="center", bold=True)
                    p.text("*** REPRINT ***\n\n")

                if parts["body_text"]:
                    p.set(align="left", bold=False, double_width=False, double_height=False)
                    p.text(parts["body_text"] + "\n\n")

                p.set(align="center", bold=True)
                p.text(parts["status_banner"] + "\n")

                if parts["footer"]:
                    p.set(align="center", bold=False)
                    p.text("\n" + parts["footer"] + "\n")

                if do_cut:
                    p.cut()
            p.close()
            logger.info(f"Printed receipt for {trans_id} via USB {target['vid']}:{target['pid']} (Review: {needs_review}, Reprint: {is_reprint})")
        except Exception as e:
            logger.error(f"Printer failed on txn {trans_id}: {e}", exc_info=True)
            self.root.after(
                0,
                messagebox.showwarning,
                "Printer Error",
                f"Failed to print receipt for {trans_id}!\n{e}\n\nCheck your connected printer in Settings → Receipt Printer.",
            )

    # ==========================================
    # 8. Background Workers (Sheets, Flask Webhook, Serial AT Modem)
    # ==========================================
    def start_sheets_worker(self):
        self.sheets_worker_running = True
        threading.Thread(target=self.sheets_worker_loop, daemon=True, name="SheetsWorker").start()

    def _get_authorized_sheet(self, sheet_name):
        if self._cached_sheet is not None and self._cached_sheet_name == sheet_name:
            return self._cached_sheet
        if hasattr(gspread, "service_account"):
            try:
                client = gspread.service_account(filename="credentials.json")
                self._cached_sheet = client.open(sheet_name).sheet1
                self._cached_sheet_name = sheet_name
                return self._cached_sheet
            except Exception:
                pass
        scope = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]
        creds = ServiceAccountCredentials.from_json_keyfile_name("credentials.json", scope)
        client = gspread.authorize(creds)
        self._cached_sheet = client.open(sheet_name).sheet1
        self._cached_sheet_name = sheet_name
        return self._cached_sheet

    def sheets_worker_loop(self):
        logger.info("Sheets background worker started.")
        while self.sheets_worker_running:
            if not self.settings.get("sheets_enabled", False) or not self.sheets_queue:
                time.sleep(5)
                continue

            with self.state_lock:
                row_data = self.sheets_queue[0] if self.sheets_queue else None
            if row_data is None:
                time.sleep(1)
                continue
            try:
                sheet_name = self.settings.get("sheet_name", "VFCash_Log")
                sheet = self._get_authorized_sheet(sheet_name)
                safe_row = [sanitize_csv_cell(x) for x in row_data]
                sheet.append_row(safe_row)

                logger.info(f"Successfully uploaded to Sheets: {row_data[3]}")
                with self.state_lock:
                    if self.sheets_queue and self.sheets_queue[0] is row_data:
                        self.sheets_queue.pop(0)
                    self.save_security_db()
            except Exception as e:
                self._cached_sheet = None
                logger.error(f"Sheets upload failed for {row_data[3]}, will retry later. Error: {e}")
                time.sleep(15)

            time.sleep(1)

    def _authenticate_webhook_json(self):
        """Shared constant-time auth & IP brute-force limiter for /vfcash and /vfcash/ping.
        Returns (data_dict, None) on success, or (None, (body, status_code)) on failure."""
        if not self.is_running:
            return None, ("Service Unavailable", 503)
        client_ip = request.remote_addr or "unknown"
        now = time.time()

        try:
            max_attempts = max(1, int(self.settings.get("webhook_max_attempts", 5)))
        except (TypeError, ValueError):
            max_attempts = 5
        try:
            ban_sec = max(30, int(float(self.settings.get("webhook_ban_minutes", 5)) * 60))
        except (TypeError, ValueError):
            ban_sec = 300

        with self.state_lock:
            for ip_k, until_t in list(self.ip_bans.items()):
                if now >= until_t:
                    del self.ip_bans[ip_k]
            for ip_k, (_, rst_t) in list(self.ip_attempts.items()):
                if now > rst_t:
                    del self.ip_attempts[ip_k]

            if client_ip in self.ip_bans and now < self.ip_bans[client_ip]:
                abort(429)

        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            logger.warning(f"Invalid webhook payload from {client_ip}")
            return None, ("Bad Request", 400)

        expected_key = str(self.settings.get("api_key", "")).encode("utf-8")
        provided_key = str(data.get("key", "")).encode("utf-8")

        if not expected_key or not hmac.compare_digest(expected_key, provided_key):
            with self.state_lock:
                attempts, reset_time = self.ip_attempts.get(client_ip, (0, now + ban_sec))
                if now > reset_time:
                    attempts, reset_time = 0, now + ban_sec
                attempts += 1
                if attempts >= max_attempts:
                    self.ip_bans[client_ip] = now + ban_sec
                self.ip_attempts[client_ip] = (attempts, reset_time)
            logger.warning(f"Auth failed from {client_ip}")
            return None, ("Unauthorized", 401)

        with self.state_lock:
            self.ip_attempts.pop(client_ip, None)

        return data, None

    def setup_flask_routes(self):
        @self.flask_app.route("/vfcash", methods=["POST"])
        def webhook():
            data, err = self._authenticate_webhook_json()
            if err is not None:
                return err

            sender = data.get("sender")
            msg = data.get("message")
            if not isinstance(sender, str) or not isinstance(msg, str):
                return "Bad Request", 400

            self.process_sms(sender, msg)
            return "Success", 200

        @self.flask_app.route("/vfcash/ping", methods=["POST"])
        def webhook_ping():
            data, err = self._authenticate_webhook_json()
            if err is not None:
                return err
            device_name = str(data.get("device", "Android Companion"))[:64]
            logger.info(f"Companion app ping OK from {request.remote_addr} ({device_name})")
            enabled = self.settings.get("enabled_wallets", list(CANONICAL_WALLETS))
            return self.flask_app.response_class(
                response=json.dumps({"ok": True, "app": "E-Wallets Unified POS", "enabled_wallets": enabled}),
                status=200,
                mimetype="application/json",
            )

    def start_android_listener(self, stop_event):
        try:
            port = int(self.settings.get("flask_port", 5000))
            self.http_server = make_server("0.0.0.0", port, self.flask_app, threaded=True)
        except Exception as e:
            logger.error(f"Failed to start Flask: {e}", exc_info=True)
            self.root.after(0, messagebox.showerror, "Error", f"Could not start the server (port in use?):\n{e}")
            self.root.after(0, self.stop_system_ui)
            return
        logger.info(f"Android server listening on port {port}")
        try:
            self.http_server.serve_forever()
        finally:
            try:
                self.http_server.server_close()
            except Exception:
                pass
            logger.info("Android server stopped.")

    def start_gammu_listener(self, stop_event):
        """Modem driver "Gammu": poll `gammu getallsms`, process each UnRead message once.
        Deliberately never deletes messages from the phone (output format not verified on real hardware)."""
        exe = str(self.settings.get("gammu_path", "") or "gammu").strip()
        connection = str(self.settings.get("gammu_connection", "") or "at").strip()
        try:
            baud = int(self.settings.get("serial_baud", 9600))
        except (TypeError, ValueError):
            baud = 9600
        try:
            poll_sec = max(1, int(float(self.settings.get("serial_poll_sec", 3))))
        except (TypeError, ValueError):
            poll_sec = 3
        logger.info(f"Starting Gammu listener ({exe}, connection '{connection}')...")
        retry_delay = 5
        seen = set()

        while self.is_running and not stop_event.is_set():
            cfg_path = None
            try:
                port = str(self.settings["com_port"]).strip()
                if connection.lower().startswith("dku"):
                    port = "usb"                                    # shortcut: dku2/dku5 find the phone via the Nokia driver, port ignored
                elif port.upper() in ("", "AUTO"):
                    port = find_modem_port(baud)
                    if not port:
                        raise RuntimeError("AUTO: no COM port answered AT with OK - is the phone plugged in and in modem mode?")
                    logger.info(f"AUTO detected the modem on {port}.")
                cfg_path = write_gammurc(port, connection)
                retry_delay = 5

                while self.is_running and not stop_event.is_set():
                    rc, output = _run_gammu(exe, cfg_path, ["getallsms"])
                    if rc != 0:
                        raise RuntimeError(f"gammu exited with code {rc}: {output.strip()[:300]}")
                    self.modem_ready = True
                    self._drain_outbox(lambda n, t: valid_sms(n, t) and _run_gammu(exe, cfg_path, ["sendsms", "TEXT", n, "-text", t])[0] == 0)
                    messages = parse_gammu_sms(output)
                    if not messages and output.strip():
                        logger.warning("Gammu output not recognised (empty inbox or unknown layout): %r", output[:500])
                    for msg in messages:
                        if msg["status"].lower() != "unread":
                            continue
                        key = (tuple(msg["locations"]), msg["folder"], msg["sender"], msg["body"])
                        if key in seen:
                            continue
                        if len(seen) > 5000:
                            seen.clear()                      # replay protection in process_sms still guards duplicates
                        seen.add(key)
                        self.process_sms(msg["sender"], msg["body"])
                    if stop_event.wait(poll_sec):
                        break
            except Exception as e:
                if self.is_running and not stop_event.is_set():
                    logger.error(f"Gammu error: {e}", exc_info=True)
                    logger.info(f"Retrying in {retry_delay} seconds...")
                    stop_event.wait(retry_delay)
                    retry_delay = min(retry_delay * 2, 60)
            finally:
                self.modem_ready = False
                if cfg_path:
                    try:
                        os.remove(cfg_path)
                    except OSError:
                        pass
        logger.info("Gammu listener stopped.")

    def start_serial_listener(self, stop_event):
        if str(self.settings.get("modem_driver", "AT")).strip().upper() == "GAMMU":
            return self.start_gammu_listener(stop_event)
        logger.info(f"Starting Serial listener on {self.settings['com_port']}...")
        retry_delay = 5

        try:
            baud = int(self.settings.get("serial_baud", 9600))
        except (TypeError, ValueError):
            baud = 9600
        try:
            poll_sec = max(1, int(float(self.settings.get("serial_poll_sec", 3))))
        except (TypeError, ValueError):
            poll_sec = 3

        while self.is_running and not stop_event.is_set():
            ser = None
            try:
                port = str(self.settings["com_port"]).strip()
                if port.upper() in ("", "AUTO"):
                    port = find_modem_port(baud)
                    if not port:
                        raise RuntimeError("AUTO: no COM port answered AT with OK - is the phone plugged in and in modem mode?")
                    logger.info(f"AUTO detected the modem on {port}.")
                ser = serial.Serial(port, baud, timeout=2)
                try:
                    ser.read_all()
                except Exception:
                    pass
                storage_cmds = select_modem_storages(ser, stop_event)
                logger.info(f"Serial connection established. Message storages: {storage_cmds or 'modem default'}")
                retry_delay = 5
                poll_no = 0
                self.modem_ready = True

                while self.is_running and not stop_event.is_set():
                    self._drain_outbox(lambda n, t: send_sms_at(ser, n, t, stop_event))
                    self._run_modem_jobs(ser)
                    if storage_cmds:
                        # one storage per poll, alternating SIM / phone memory
                        at_exchange(ser, storage_cmds[poll_no % len(storage_cmds)], stop_event, 1.5)
                        poll_no += 1
                    ser.write(b'AT+CMGL="REC UNREAD"\r')
                    if stop_event.wait(2):
                        break
                    raw_bytes = ser.read_all()
                    response = raw_bytes.decode("utf-8", errors="ignore") if isinstance(raw_bytes, (bytes, bytearray)) else str(raw_bytes)

                    lines = response.split("\n")
                    current_sender, current_sms, current_idx = "", "", None
                    processed_indices = []
                    saw_final_ok = False

                    for raw_line in lines:
                        line = raw_line.strip()
                        if line.startswith("+CMGL:") or line == "OK":
                            if current_sender and current_sms:
                                self.process_sms(
                                    decode_ucs2_hex(current_sender),
                                    decode_ucs2_hex(current_sms.strip()),
                                )
                                if current_idx is not None:
                                    processed_indices.append(current_idx)
                                current_sms = ""
                                current_idx = None
                                if line == "OK":
                                    current_sender = ""
                                    saw_final_ok = True

                            if line.startswith("+CMGL:"):
                                parts = line.split(",")
                                idx_match = re.match(r"^\+CMGL:\s*(\d+)", parts[0])
                                current_idx = int(idx_match.group(1)) if idx_match else None
                                if len(parts) >= 3:
                                    current_sender = parts[2].replace('"', "").strip()
                                else:
                                    current_sender = ""
                            elif line == "OK":
                                saw_final_ok = True
                        elif line and current_sender:
                            # Decode UCS-2 hex per line so concatenated hex lines or plain lines both work cleanly
                            current_sms += decode_ucs2_hex(line) + " "

                    # Reply cut off before final OK: message is already marked read on SIM, process it without deleting slot yet
                    if current_sender and current_sms:
                        self.process_sms(
                            decode_ucs2_hex(current_sender),
                            decode_ucs2_hex(current_sms.strip()),
                        )

                    # Prevent SIM 30-50 SMS memory full: delete processed slots once confirmed by modem OK
                    if saw_final_ok and processed_indices and self.settings.get("delete_sim_sms", True):
                        for msg_idx in processed_indices:
                            cmd = f"AT+CMGD={msg_idx}\r".encode("ascii")
                            ser.write(cmd)
                            if stop_event.wait(0.15):
                                break
                        try:
                            ser.read_all()
                        except Exception:
                            pass

                    if stop_event.wait(poll_sec):
                        break

            except Exception as e:
                if self.is_running and not stop_event.is_set():
                    logger.error(f"Serial port disconnected/error: {e}", exc_info=True)
                    logger.info(f"Retrying connection in {retry_delay} seconds...")
                    stop_event.wait(retry_delay)
                    retry_delay = min(retry_delay * 2, 60)
            finally:
                self.modem_ready = False
                if ser is not None:
                    try:
                        ser.close()
                    except Exception:
                        pass
        logger.info("Serial listener stopped.")

    def _set_status_badge(self, text, bg, fg):
        try:
            self.status_label.config(text=text, bg=bg, fg=fg)
        except Exception:
            try:
                self.status_label.config(text=text, foreground=fg)
            except Exception:
                pass

    def stop_system_ui(self):
        self.is_running = False
        self.stop_event.set()
        srv, self.http_server = self.http_server, None
        if srv is not None:
            threading.Thread(target=srv.shutdown, daemon=True).start()
        self._set_status_badge("● STOPPING...", THEME["warning_bg"], THEME["warning_fg"])
        self.stop_btn.config(state="disabled")
        logger.info("Stop requested.")
        self._finish_stop()

    def _finish_stop(self):
        if self.worker is not None and self.worker.is_alive():
            self.root.after(200, self._finish_stop)
            return
        self._set_status_badge("● STOPPED", THEME["danger_bg"], THEME["danger_fg"])
        self.start_btn.config(state="normal", text="▶ Start System (F5)")
        self.stop_btn.config(state="disabled")
        logger.info("System stopped.")

    def start_system(self):
        if not self.save_settings(silent=True):
            return
        if self.settings["mode"] == "android":
            try:
                if not (1 <= int(self.settings["flask_port"]) <= 65535):
                    raise ValueError
            except ValueError:
                messagebox.showerror("Error", "Wi-Fi Port must be a number between 1 and 65535.")
                return
        self.is_running = True
        self.stop_event = threading.Event()
        if self.settings["mode"] == "serial":
            mode_badge = f"● RUNNING — USB MODEM ({self.settings['com_port']})"
        else:
            mode_badge = f"● RUNNING — WI-FI ({detect_lan_ip()}:{self.settings['flask_port']})"
        self._set_status_badge(mode_badge, THEME["success_bg"], THEME["success_fg"])
        self.start_btn.config(state="disabled", text="Running...")
        self.stop_btn.config(state="normal")

        logger.info(f"Starting system in {self.settings['mode']} mode...")

        if self.settings["mode"] == "serial":
            self.worker = threading.Thread(target=self.start_serial_listener, args=(self.stop_event,), daemon=True, name="SerialThread")
            self.worker.start()
        elif self.settings["mode"] == "android":
            self.worker = threading.Thread(target=self.start_android_listener, args=(self.stop_event,), daemon=True, name="FlaskThread")
            self.worker.start()


def run_selftest():
    """CI smoke test: `POS_App.exe --selftest` proves the packaged exe starts, has its libraries and can
    build a receipt. Exit code 0 = fine."""
    try:
        tk.Tcl().eval("info patchlevel")
        from escpos.printer import Dummy
        Dummy().text("selftest\n")
        Flask(__name__)
        if os.name == "nt":
            import plyer.platforms.win.notification  # noqa: F401
        return 0
    except Exception as e:
        with open("selftest_error.txt", "w", encoding="utf-8") as f:
            f.write(f"{type(e).__name__}: {e}")
        return 2


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(run_selftest())
    if not get_single_instance_lock():
        import tkinter.messagebox as mb
        temp_root = tk.Tk()
        temp_root.withdraw()
        mb.showerror("Error", "Program is already running!")
        sys.exit()

    root = tk.Tk()
    app = EWalletsPOSApp(root)
    root.mainloop()
