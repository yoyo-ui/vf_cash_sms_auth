import tkinter as tk
from tkinter import ttk, messagebox
import threading
import serial
import time
import re
import os
import sys
import json
import csv
import stat
import hmac
import secrets
import subprocess
import socket
import logging
from logging.handlers import RotatingFileHandler
from plyer import notification
from datetime import datetime
from escpos.printer import Usb
import gspread
from oauth2client.service_account import ServiceAccountCredentials
from flask import Flask, request, abort
from werkzeug.serving import make_server

def mask_phone(phone):
    # Masks phone number for logs
    p = str(phone)
    return p if len(p) < 6 else p[:3] + "****" + p[-4:]

# ==========================================
# 1. Logging setup
# ==========================================
logger = logging.getLogger("POS_System")
logger.setLevel(logging.DEBUG)
class SecureRotatingFileHandler(RotatingFileHandler):
    # RotatingFileHandler that re-applies the Windows ACL after every rollover (the new active log
    # and the renamed backups are new files and would otherwise be readable by other users).
    def doRollover(self):
        super().doRollover()
        try:
            names = [self.baseFilename] + [f"{self.baseFilename}.{i}" for i in range(1, self.backupCount + 1)]
            for n in names:
                _secured_files.discard(n)
                secure_file(n)
        except Exception:
            pass

log_handler = SecureRotatingFileHandler("pos_system.log", maxBytes=5*1024*1024, backupCount=5, encoding='utf-8')
log_formatter = logging.Formatter('%(asctime)s - %(levelname)s - [%(threadName)s] - %(message)s')
log_handler.setFormatter(log_formatter)
logger.addHandler(log_handler)

werk_log = logging.getLogger('werkzeug')
werk_log.setLevel(logging.ERROR)

logger.info("=== System Started (Phase 2) ===")

# ==========================================
CONFIG_FILE = "vfcash_config.json"
BACKUP_FILE = "vfcash_offline_backup.csv"
SECURITY_DB_FILE = "security_db.json"
# True: an SMS with no balance figure is marked REVIEW (a forged message can't skip the balance check by omitting it).
# Set to False only if one of your wallets really sends SMS without a balance.
REQUIRE_BALANCE = True
# Different SMS sender names that are really the same wallet
WALLET_ALIASES = {"ORANGECASH": "ORANGE CASH", "ETISALATCASH": "ETISALAT CASH", "E-CASH": "ETISALAT CASH", "WEPAY": "WE PAY"}
_secured_files = set()
# Balance-inquiry replies ("Your current Vodafone Cash balance is 77.04 LE ...")
BALANCE_RES = [
    re.compile(r"balance\s+is\s*:?\s*([\d,]+(?:\.\d+)?)", re.IGNORECASE),
    re.compile(r"(?:رصيدك|رصيد\s*محفظتك)(?:\s*الحالي)?[^\d]{0,40}([\d,]+(?:\.\d+)?)"),
]
VERIFY_SETTLE_MS = 10000      # wait this long after a balance reply before acting (a conflicting reply can still arrive)
VERIFY_WINDOW_SEC = 180       # two different balances inside this window = conflict, nothing is approved
VERIFY_MAX_AGE_SEC = 600      # ignore a balance reply whose own timestamp is older than this
# ==========================================

def get_single_instance_lock():
    global instance_lock
    instance_lock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        instance_lock.bind(('127.0.0.1', 47582))
        return True
    except socket.error:
        return False

def secure_file(filepath):
    if not os.path.exists(filepath): return
    if filepath in _secured_files:   # icacls once per file per run
        return
    try:
        username = os.environ.get("USERNAME")
        if os.name == 'nt' and username:
            subprocess.run(
                ["icacls", filepath, "/inheritance:r", "/grant", f"{username}:F"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW
            )
            _secured_files.add(filepath)
    except Exception as e:
        logger.error(f"Failed to secure {filepath}: {e}")

# Lock down the sensitive files at start-up (Windows ACL)
secure_file("pos_system.log")
secure_file("credentials.json")

class EWalletsPOSApp:
    def __init__(self, root):
        self.root = root
        self.root.title("All-Wallets POS - Elite Edition (Win 7)")
        self.root.geometry("1000x700")
        
        style = ttk.Style()
        style.theme_use('clam')
        style.configure("Treeview.Heading", font=('Arial', 11, 'bold'), background="#d3d3d3")
        style.configure("Treeview", font=('Arial', 10), rowheight=30)
        style.configure("TButton", font=('Arial', 11, 'bold'), padding=6)
        style.configure("TLabel", font=('Arial', 10))
        style.configure("Header.TLabel", font=('Arial', 14, 'bold'), foreground="#2c3e50")

        self.is_running = False
        self.state_lock = threading.RLock()   # guards security_db / sheets_queue (webhook threads + sheets worker)
        self.stop_event = threading.Event()
        self.http_server = None
        self.worker = None
        self.rows_by_iid = {}
        self.recent_balance_msgs = []     # (timestamp, wallet, balance) of balance replies seen lately
        self.verify_armed_until = 0.0
        self.flask_app = Flask(__name__)
        
        self.ip_bans = {}
        self.ip_attempts = {}
        
        # New State variables for Phase 2
        self.daily_totals = {}
        self.current_date_str = datetime.now().strftime("%Y-%m-%d")
        self.sheets_queue = []
        self.sheets_worker_running = False

        self.setup_flask_routes()
        self.load_settings()
        self.load_security_db()
        
        self.notebook = ttk.Notebook(root)
        self.notebook.pack(fill='both', expand=True, padx=10, pady=10)

        self.tab_dashboard = ttk.Frame(self.notebook)
        self.tab_settings = ttk.Frame(self.notebook)

        self.notebook.add(self.tab_dashboard, text=' 📊 Dashboard ')
        self.notebook.add(self.tab_settings, text=' ⚙️ Settings ')

        self.build_dashboard()
        self.build_settings()
        self.load_history_to_dashboard()
        
        self.check_security_warnings()
        
        self.root.protocol("WM_DELETE_WINDOW", self.on_closing)
        
        # Start background Sheets Queue Worker
        self.start_sheets_worker()
        self.root.after(60000, self.daily_tick)

    def on_closing(self):
        logger.info("Closing system...")
        self.is_running = False
        self.sheets_worker_running = False
        self.root.destroy()

    def check_security_warnings(self):
        if self.settings.get("api_key") == "123456789":
            logger.warning("Default API key in use!")
            messagebox.showwarning("Security Warning", "You are using the default API key (123456789).\nGenerate a new one from Settings.")

    def load_settings(self):
        default_key = secrets.token_hex(16)
        default_settings = {
            "mode": "serial",
            "com_port": "COM3",
            "flask_port": "5000",
            "api_key": default_key,
            "sheets_enabled": False,
            "sheet_name": "VFCash_Log",
            "printer_vid": "04b8",
            "printer_pid": "0202",
            "max_amount": "200000",
            "auto_approve_enabled": True,
            "auto_approve_max": "1000",
            "balance_verify_enabled": True,
            "verify_require_arm": False
        }
        
        if os.path.exists(CONFIG_FILE):
            try:
                with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                    self.settings = {**default_settings, **loaded}
                logger.info("Settings loaded.")
            except Exception as e:
                logger.error(f"Error reading settings: {e}", exc_info=True)
                self.settings = default_settings
        else:
            self.settings = default_settings

    def save_settings(self):
        self.settings = {
            "mode": self.mode_var.get(),
            "com_port": self.com_entry.get().strip().upper(),
            "flask_port": self.port_entry.get().strip(),
            "api_key": self.api_key_entry.get().strip(),
            "sheets_enabled": self.sheets_enabled_var.get(),
            "sheet_name": self.sheet_name_entry.get().strip(),
            "printer_vid": self.printer_vid_entry.get().strip(),
            "printer_pid": self.printer_pid_entry.get().strip(),
            "max_amount": self.max_amount_entry.get().strip(),
            "auto_approve_enabled": self.auto_enabled_var.get(),
            "auto_approve_max": self.auto_max_entry.get().strip(),
            "balance_verify_enabled": self.verify_enabled_var.get(),
            "verify_require_arm": self.verify_arm_var.get()
        }
        try:
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(self.settings, f)
            secure_file(CONFIG_FILE)
            logger.info("Settings saved and secured.")
            messagebox.showinfo("Done", "Settings saved successfully.")
        except Exception as e:
            logger.error(f"Error saving settings: {e}", exc_info=True)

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
            self.security_db["balances"] = {}   # one balance per wallet
        if not isinstance(self.security_db.get("pending_balances"), dict):
            self.security_db["pending_balances"] = {}   # txn_id -> {"wallet","balance","seq"} waiting for cashier approval
        if not isinstance(self.security_db.get("balance_seq"), dict):
            self.security_db["balance_seq"] = {}        # wallet -> seq of the txn that set its current baseline
        if not isinstance(self.security_db.get("seq"), int):
            self.security_db["seq"] = 0
        self.security_db.pop("last_balance", None)
        self._migrate_db()
        if not isinstance(self.security_db.get("pending_sheets"), list):
            self.security_db["pending_sheets"] = []
        # Load pending sheets queue from DB
        self.sheets_queue = self.security_db["pending_sheets"]

    def _migrate_db(self):
        # Accept security_db.json written by older editions (float balances, or {'val','seq'} records).
        try:
            db = self.security_db
            bal, seqs = db["balances"], db["balance_seq"]
            for w, v in list(bal.items()):
                if isinstance(v, dict):
                    bal[w] = float(v.get("val", v.get("balance", 0)))
                    seqs[w] = int(v.get("seq", 0))
                else:
                    try: bal[w] = float(v)
                    except (TypeError, ValueError): del bal[w]
            pend = db["pending_balances"]
            for k, v in list(pend.items()):
                wallet = k.rsplit("_", 1)[0]
                if isinstance(v, dict):
                    val = v.get("balance", v.get("val"))
                    if val is None:
                        del pend[k]; continue
                    pend[k] = {"wallet": wallet, "balance": float(val), "seq": int(v.get("seq", 0))}
                else:
                    pend[k] = {"wallet": wallet, "balance": float(v), "seq": 0}
            if isinstance(db.get("txn_counter"), int):
                db["seq"] = max(db["seq"], db["txn_counter"])
        except Exception as e:
            logger.error(f"DB migration problem: {e}", exc_info=True)

    def save_security_db(self):
        with self.state_lock:
            self.security_db["processed_ids"] = self.security_db["processed_ids"][-1000:]
            self.security_db["pending_sheets"] = self.sheets_queue
            try:
                with open(SECURITY_DB_FILE, "w", encoding="utf-8") as f:
                    json.dump(self.security_db, f)
                secure_file(SECURITY_DB_FILE)
            except Exception as e:
                logger.error(f"Error saving DB: {e}", exc_info=True)

    def save_offline_backup(self, data_list):
        with self.state_lock:     # the approval rewrite of this file must not interleave with an append
            file_exists = os.path.isfile(BACKUP_FILE)
            try:
                with open(BACKUP_FILE, "a", encoding="utf-8-sig", newline='') as f:
                    writer = csv.writer(f)
                    if not file_exists:
                        writer.writerow(["Date", "Time", "Wallet", "Txn", "Amount", "Sender", "Status"])
                    writer.writerow(data_list)
                secure_file(BACKUP_FILE)
                logger.info(f"Saved local backup: {data_list[3]}")
            except Exception as e:
                logger.error(f"Failed local backup: {e}", exc_info=True)

    @staticmethod
    def _needs_review(status):
        s = str(status).upper()
        return "REVIEW" in s and "APPROVED" not in s

    def update_csv_status(self, txn_id, new_status):
        # Rewrite the status of one row atomically. Returns True only if the file really changed.
        with self.state_lock:
            if not os.path.exists(BACKUP_FILE): return False
            tmp = BACKUP_FILE + ".tmp"
            try:
                rows, found = [], False
                with open(BACKUP_FILE, "r", encoding="utf-8-sig", newline='') as f:
                    for row in csv.reader(f):
                        if len(row) >= 6 and row[3] == txn_id:
                            if len(row) > 6: row[6] = new_status
                            else: row.append(new_status)
                            found = True
                        rows.append(row)
                if not found: return False
                with open(tmp, "w", encoding="utf-8-sig", newline='') as f:
                    csv.writer(f).writerows(rows)
                os.replace(tmp, BACKUP_FILE)
                _secured_files.discard(BACKUP_FILE)   # the replaced file has a fresh ACL
                secure_file(BACKUP_FILE)
                return True
            except Exception as e:
                logger.error(f"Failed to update CSV status for {txn_id}: {e}", exc_info=True)
                try: os.remove(tmp)
                except Exception: pass
                return False

    def build_dashboard(self):
        top_frame = ttk.Frame(self.tab_dashboard)
        top_frame.pack(fill='x', pady=10, padx=10)

        self.status_label = ttk.Label(top_frame, text="STOPPED", font=('Arial', 14, 'bold'), foreground="red")
        self.status_label.pack(side='left')

        # Totals Frame
        self.totals_frame = ttk.Frame(top_frame)
        self.totals_frame.pack(side='right')
        
        self.update_totals_display()

        # Added filter bar
        filter_frame = ttk.Frame(self.tab_dashboard)
        filter_frame.pack(fill='x', padx=10, pady=5)
        ttk.Label(filter_frame, text="Filter by Wallet:").pack(side='left', padx=5)
        self.filter_var = tk.StringVar(value="All")
        wallets = ["All", "VF-CASH", "ORANGE CASH", "ETISALAT CASH", "WE PAY"]
        filter_combo = ttk.Combobox(filter_frame, textvariable=self.filter_var, values=wallets, state="readonly", width=15)
        filter_combo.pack(side='left', padx=5)
        filter_combo.bind("<<ComboboxSelected>>", self.apply_filter)
        self.verify_label = ttk.Label(filter_frame, text="", foreground="gray")
        self.verify_label.pack(side='right', padx=5)

        columns = ("date", "time", "wallet", "txn_id", "amount", "sender", "status")
        self.tree = ttk.Treeview(self.tab_dashboard, columns=columns, show='headings', height=12)
        
        self.tree.heading("date", text="Date")
        self.tree.heading("time", text="Time")
        self.tree.heading("wallet", text="Wallet")
        self.tree.heading("txn_id", text="Txn ID")
        self.tree.heading("amount", text="Amount")
        self.tree.heading("sender", text="Sender")
        self.tree.heading("status", text="Status")

        self.tree.column("date", width=90, anchor='center')
        self.tree.column("time", width=90, anchor='center')
        self.tree.column("wallet", width=100, anchor='center')
        self.tree.column("txn_id", width=140, anchor='center')
        self.tree.column("amount", width=90, anchor='center')
        self.tree.column("sender", width=120, anchor='center')
        self.tree.column("status", width=120, anchor='center')
        
        self.tree.tag_configure('ok', background='#e8f5e9')
        self.tree.tag_configure('review', background='#ffebee')

        self.tree.pack(fill='both', expand=True, padx=10, pady=5)

        btn_frame = ttk.Frame(self.tab_dashboard)
        btn_frame.pack(pady=15)
        
        self.start_btn = ttk.Button(btn_frame, text="Start System", command=self.start_system)
        self.start_btn.pack(side='left', padx=10, ipadx=10, ipady=10)

        self.stop_btn = ttk.Button(btn_frame, text="Stop", command=self.stop_system_ui, state="disabled")
        self.stop_btn.pack(side='left', padx=10, ipadx=10, ipady=10)
        
        self.approve_btn = ttk.Button(btn_frame, text="Approve Selected", command=self.approve_selected)
        self.approve_btn.pack(side='left', padx=10, ipadx=10, ipady=10)
        
        self.reprint_btn = ttk.Button(btn_frame, text="Reprint Selected", command=self.reprint_selected)
        self.reprint_btn.pack(side='left', padx=10, ipadx=10, ipady=10)
        
        self.arm_btn = ttk.Button(btn_frame, text="Expect balance check (3 min)", command=self.arm_verify)
        self.arm_btn.pack(side='left', padx=10, ipadx=10, ipady=10)

    def _insert_row(self, values, tag):
        iid = self.tree.insert("", 0, values=values, tags=(tag,))
        # Treeview hands numbers back as ints (sender 0100... loses its leading zero), so keep the real strings
        self.rows_by_iid[iid] = tuple(str(v) for v in values)

    def apply_filter(self, event=None):
        selected_wallet = self.filter_var.get().upper()
        # Clear tree
        for item in self.tree.get_children():
            self.tree.delete(item)
        self.rows_by_iid.clear()
            
        # Reload from file (simple approach for UI)
        if not os.path.exists(BACKUP_FILE): return
        try:
            with open(BACKUP_FILE, "r", encoding="utf-8-sig") as f:
                reader = csv.reader(f)
                next(reader, None)
                for row in reader:
                    if len(row) >= 6:
                        wallet = row[2].upper()
                        if selected_wallet == "ALL" or selected_wallet in wallet:
                            status = row[6] if len(row) > 6 else "OK"
                            tag = 'review' if self._needs_review(status) else 'ok'
                            self._insert_row(row, tag)
        except Exception as e:
            logger.error(f"Filter error: {e}")

    def update_totals_display(self):
        for widget in self.totals_frame.winfo_children():
            widget.destroy()
            
        ttk.Label(self.totals_frame, text=f"Total: {sum(self.daily_totals.values())} EGP", font=('Arial', 12, 'bold'), foreground="green").pack(side='top', anchor='e')
        
        details = " | ".join([f"{k}: {v}" for k, v in self.daily_totals.items() if v > 0])
        if details:
            ttk.Label(self.totals_frame, text=details, font=('Arial', 9), foreground="gray").pack(side='top', anchor='e')

    def build_settings(self):
        content = ttk.Frame(self.tab_settings, padding=20)
        content.pack(fill='both', expand=True)
        
        # Use canvas/scrollbar for settings if it gets too long
        canvas = tk.Canvas(content)
        scrollbar = ttk.Scrollbar(content, orient="vertical", command=canvas.yview)
        scrollable_frame = ttk.Frame(canvas)
        
        scrollable_frame.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=scrollable_frame, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        ttk.Label(scrollable_frame, text="System Configuration", style="Header.TLabel").pack(anchor='center', pady=(0, 20))

        self.mode_var = tk.StringVar(value=self.settings.get("mode", "serial"))
        
        # 1. Device Frame
        device_frame = ttk.LabelFrame(scrollable_frame, text=" 1. Receiver Device ", padding=15)
        device_frame.pack(fill='x', pady=5)
        ttk.Radiobutton(device_frame, text="USB Modem (Serial)", variable=self.mode_var, value="serial").pack(anchor='w', pady=5)
        ttk.Radiobutton(device_frame, text="Android App (Wi-Fi)", variable=self.mode_var, value="android").pack(anchor='w', pady=5)

        # 2. Connection Frame
        conn_frame = ttk.LabelFrame(scrollable_frame, text=" 2. Connection & Security ", padding=15)
        conn_frame.pack(fill='x', pady=5)
        
        ttk.Label(conn_frame, text="COM Port:").grid(row=0, column=0, sticky='w', pady=5, padx=5)
        self.com_entry = ttk.Entry(conn_frame, width=20)
        self.com_entry.insert(0, self.settings.get("com_port", "COM3"))
        self.com_entry.grid(row=0, column=1, pady=5, padx=5, sticky='w')

        ttk.Label(conn_frame, text="Wi-Fi Port:").grid(row=1, column=0, sticky='w', pady=5, padx=5)
        self.port_entry = ttk.Entry(conn_frame, width=20)
        self.port_entry.insert(0, self.settings.get("flask_port", "5000"))
        self.port_entry.grid(row=1, column=1, pady=5, padx=5, sticky='w')

        ttk.Label(conn_frame, text="API Key:").grid(row=2, column=0, sticky='w', pady=5, padx=5)
        key_frame = ttk.Frame(conn_frame)
        key_frame.grid(row=2, column=1, pady=5, padx=5, sticky='w')
        self.api_key_entry = ttk.Entry(key_frame, width=32)
        self.api_key_entry.insert(0, self.settings.get("api_key", ""))
        self.api_key_entry.pack(side='left', padx=(0, 10))
        ttk.Button(key_frame, text="Generate New", command=self.generate_new_key).pack(side='left')

        # 3. Google Sheets Frame
        sheets_frame = ttk.LabelFrame(scrollable_frame, text=" 3. Google Sheets Cloud Backup ", padding=15)
        sheets_frame.pack(fill='x', pady=5)
        
        self.sheets_enabled_var = tk.BooleanVar(value=self.settings.get("sheets_enabled", False))
        ttk.Checkbutton(sheets_frame, text="Enable Google Sheets Upload", variable=self.sheets_enabled_var).grid(row=0, column=0, columnspan=2, sticky='w', pady=5, padx=5)
        
        ttk.Label(sheets_frame, text="Sheet Name:").grid(row=1, column=0, sticky='w', pady=5, padx=5)
        self.sheet_name_entry = ttk.Entry(sheets_frame, width=30)
        self.sheet_name_entry.insert(0, self.settings.get("sheet_name", "VFCash_Log"))
        self.sheet_name_entry.grid(row=1, column=1, pady=5, padx=5, sticky='w')
        ttk.Label(sheets_frame, text="(Requires valid credentials.json in app folder)").grid(row=2, column=0, columnspan=2, sticky='w', padx=5)

        # 4. Advanced Limits & Hardware
        adv_frame = ttk.LabelFrame(scrollable_frame, text=" 4. Limits & Printer Hardware ", padding=15)
        adv_frame.pack(fill='x', pady=5)
        
        ttk.Label(adv_frame, text="Max Allowed Amount (EGP):").grid(row=0, column=0, sticky='w', pady=5, padx=5)
        self.max_amount_entry = ttk.Entry(adv_frame, width=20)
        self.max_amount_entry.insert(0, self.settings.get("max_amount", "200000"))
        self.max_amount_entry.grid(row=0, column=1, pady=5, padx=5, sticky='w')
        
        ttk.Label(adv_frame, text="Printer VID (Hex):").grid(row=1, column=0, sticky='w', pady=5, padx=5)
        self.printer_vid_entry = ttk.Entry(adv_frame, width=20)
        self.printer_vid_entry.insert(0, self.settings.get("printer_vid", "04b8"))
        self.printer_vid_entry.grid(row=1, column=1, pady=5, padx=5, sticky='w')
        
        ttk.Label(adv_frame, text="Printer PID (Hex):").grid(row=2, column=0, sticky='w', pady=5, padx=5)
        self.printer_pid_entry = ttk.Entry(adv_frame, width=20)
        self.printer_pid_entry.insert(0, self.settings.get("printer_pid", "0202"))
        self.printer_pid_entry.grid(row=2, column=1, pady=5, padx=5, sticky='w')
        
        self.auto_enabled_var = tk.BooleanVar(value=bool(self.settings.get("auto_approve_enabled", True)))
        ttk.Checkbutton(adv_frame, text="Smart auto-approval (chained transactions after a cashier approval)", variable=self.auto_enabled_var).grid(row=3, column=0, columnspan=2, sticky='w', pady=5, padx=5)
        ttk.Label(adv_frame, text="Auto-approve only up to (EGP):").grid(row=4, column=0, sticky='w', pady=5, padx=5)
        self.auto_max_entry = ttk.Entry(adv_frame, width=20)
        self.auto_max_entry.insert(0, str(self.settings.get("auto_approve_max", "1000")))
        self.auto_max_entry.grid(row=4, column=1, pady=5, padx=5, sticky='w')
        
        self.verify_enabled_var = tk.BooleanVar(value=bool(self.settings.get("balance_verify_enabled", True)))
        ttk.Checkbutton(adv_frame, text="Treat a wallet balance reply SMS as confirmation", variable=self.verify_enabled_var).grid(row=5, column=0, columnspan=2, sticky='w', pady=5, padx=5)
        self.verify_arm_var = tk.BooleanVar(value=bool(self.settings.get("verify_require_arm", False)))
        ttk.Checkbutton(adv_frame, text="...only after I press 'Expect balance check' (safer)", variable=self.verify_arm_var).grid(row=6, column=0, columnspan=2, sticky='w', pady=5, padx=5)

        ttk.Button(scrollable_frame, text="Save All Settings", command=self.save_settings).pack(pady=20, ipadx=20, ipady=5)

    def generate_new_key(self):
        new_key = secrets.token_hex(16)
        self.api_key_entry.delete(0, tk.END)
        self.api_key_entry.insert(0, new_key)
        logger.info("New API key generated.")

    def check_daily_reset(self):
        now_str = datetime.now().strftime("%Y-%m-%d")
        if self.current_date_str != now_str:
            logger.info("Date changed. Resetting daily totals.")
            self.current_date_str = now_str
            self.daily_totals = {}
            self.update_totals_display()

    def daily_tick(self):
        # midnight reset even when no transaction arrives and nobody restarts the program
        try: self.check_daily_reset()
        except Exception as e: logger.error(f"daily_tick: {e}")
        self.root.after(60000, self.daily_tick)

    def load_history_to_dashboard(self):
        if not os.path.exists(BACKUP_FILE): return
        
        self.check_daily_reset()
        self.daily_totals = {}
        
        try:
            with open(BACKUP_FILE, "r", encoding="utf-8-sig") as f:
                reader = csv.reader(f)
                next(reader, None)
                for row in reader:
                    if len(row) >= 6:
                        status = row[6] if len(row) > 6 else "OK"
                        tag = 'review' if self._needs_review(status) else 'ok'
                        
                        # Apply current filter
                        selected_wallet = self.filter_var.get().upper()
                        wallet = row[2].upper()
                        if selected_wallet == "ALL" or selected_wallet in wallet:
                            self._insert_row(row, tag)
                            
                        # Calculate totals for today
                        if row[0] == self.current_date_str and tag == 'ok':
                            try:
                                amt = float(row[4])
                                w_name = row[2]
                                self.daily_totals[w_name] = self.daily_totals.get(w_name, 0.0) + amt
                            except: pass
            self.update_totals_display()
        except Exception as e:
            logger.error(f"Error reading backup for dashboard: {e}", exc_info=True)

    def add_transaction_to_ui(self, date, time_str, wallet, txn_id, amount, sender, status, needs_review):
        self.check_daily_reset()
        
        tag = 'review' if needs_review else 'ok'
        
        # Insert only if matches filter
        selected_wallet = self.filter_var.get().upper()
        if selected_wallet == "ALL" or selected_wallet in wallet.upper():
            self._insert_row((date, time_str, wallet, txn_id, amount, sender, status), tag)
            
        if not needs_review:
            self.daily_totals[wallet] = self.daily_totals.get(wallet, 0.0) + float(amount)
            self.update_totals_display()

    # ==========================================
    # Balance-reply verification
    # ==========================================
    def arm_verify(self):
        self.verify_armed_until = time.time() + 180
        self.verify_label.config(text="Waiting for balance reply (3 min)...", foreground="orange")
        self.root.after(181000, self._refresh_verify_label)

    def _refresh_verify_label(self):
        if time.time() > self.verify_armed_until and self.verify_label.cget("text").startswith("Waiting"):
            self.verify_label.config(text="", foreground="gray")

    def _handle_balance_sms(self, wallet_raw, text):
        """Runs on the receiver thread. Validates the reply, then schedules the decision on the UI thread."""
        if not self.settings.get("balance_verify_enabled", True):
            return
        wallet = WALLET_ALIASES.get(wallet_raw, wallet_raw)
        m = None
        for rx in BALANCE_RES:
            m = rx.search(text)
            if m: break
        if not m:
            return
        try: balance = float(m.group(1).replace(",", ""))
        except ValueError: return
        if not (0 <= balance <= 100000000):
            return
        now = time.time()
        if self.settings.get("verify_require_arm", False) and now > self.verify_armed_until:
            logger.info(f"Balance reply from {wallet} ignored: 'Expect balance check' was not pressed.")
            return
        # freshness: the reply carries its own timestamp ("Trx date: 28-11-26 23:12")
        dm = re.search(r"Trx\s*date\s*[:：]?\s*(\d{1,2}-\d{1,2}-\d{2,4}\s+\d{1,2}:\d{2})", text, re.IGNORECASE)
        if dm:
            stamp = None
            for fmt in ("%d-%m-%y %H:%M", "%d-%m-%Y %H:%M"):
                try: stamp = datetime.strptime(dm.group(1), fmt); break
                except ValueError: pass
            if stamp is not None:
                age = (datetime.now() - stamp).total_seconds()
                if age > VERIFY_MAX_AGE_SEC or age < -300:
                    logger.warning(f"Balance reply from {wallet} ignored: stale/odd timestamp ({dm.group(1)}).")
                    return
        tm = re.search(r"Trx\s*ID\s*[:：]?\s*(\d{6,20})", text, re.IGNORECASE)
        with self.state_lock:
            if tm:
                key = f"BAL_{wallet}_{tm.group(1)}"
                if key in self.security_db["processed_ids"]:
                    return                                  # same reply twice
                self.security_db["processed_ids"].append(key)
                self.save_security_db()
            self.recent_balance_msgs = [x for x in self.recent_balance_msgs if now - x[0] <= VERIFY_WINDOW_SEC] + [(now, wallet, balance)]
        logger.info(f"Balance reply accepted for {wallet}: {balance}")
        self.root.after(VERIFY_SETTLE_MS, self._apply_verified_balance, wallet, balance)

    def _apply_verified_balance(self, wallet, balance):
        """UI thread. The balance is trusted only if no different balance for the same wallet arrived meanwhile."""
        now = time.time()
        if any(w == wallet and now - t <= VERIFY_WINDOW_SEC and abs(b - balance) > 0.1 for t, w, b in self.recent_balance_msgs):
            logger.warning(f"CONFLICTING balance replies for {wallet}: nothing approved.")
            try: messagebox.showwarning("Balance conflict", f"Two different balance messages arrived for {wallet}.\nNothing was approved - check the wallet yourself.")
            except Exception: pass
            return
        try: cap = float(self.settings.get("auto_approve_max", 1000))
        except (TypeError, ValueError): cap = 0.0
        approved, note = [], ""
        with self.state_lock:
            db = self.security_db
            pend = db["pending_balances"]
            base_seq = db["balance_seq"].get(wallet, -1)
            target = None
            for tid, rec in sorted(pend.items(), key=lambda kv: kv[1].get("seq", 0), reverse=True):
                if (rec.get("wallet") == wallet and "amount" in rec and "prev" in rec and rec.get("seq", 0) > base_seq
                        and abs(rec["balance"] - balance) <= 0.1):
                    target = (tid, rec)
                    break
            if target is not None:
                chain, cur = [target], target[1]
                while True:        # walk back through the payments that lead up to this balance
                    nxt = None
                    for tid, rec in pend.items():
                        if (rec.get("wallet") == wallet and "amount" in rec and "prev" in rec and rec.get("seq", 0) < cur.get("seq", 0)
                                and rec.get("seq", 0) > base_seq and abs(rec["balance"] - cur["prev"]) <= 0.1 and all(tid != c[0] for c in chain)):
                            nxt = (tid, rec)
                    if nxt is None: break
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
                            self.sheets_queue.append([rec.get("date", ""), rec.get("time", ""), wallet, tid, rec["amount"], rec.get("sender", ""), "VERIFIED BY BALANCE"])
                        approved.append((tid, rec))
                        logger.info(f"Verified by real balance {balance}: approved {tid} ({rec['amount']} EGP)")
            else:
                base = db["balances"].get(wallet)
                if base is None or abs(base - balance) > 0.1:
                    db["seq"] += 1
                    db["balances"][wallet] = balance          # trusted new starting point
                    db["balance_seq"][wallet] = db["seq"]
                    note = "balance baseline refreshed"
                    logger.info(f"Baseline of {wallet} refreshed to {balance} from a balance reply.")
                else:
                    note = "balance matches"
            self.save_security_db()
        
        ids = {tid for tid, _ in approved}
        for i, r in list(self.rows_by_iid.items()):
            if len(r) > 3 and r[3] in ids:
                nr = tuple(list(r[:6]) + ["OK (Verified by balance)"])
                self.tree.item(i, values=nr, tags=('ok',))
                self.rows_by_iid[i] = nr
        self.check_daily_reset()
        for tid, rec in approved:
            if rec.get("date") == self.current_date_str:
                self.daily_totals[wallet] = self.daily_totals.get(wallet, 0.0) + float(rec["amount"])
        if approved:
            self.update_totals_display()
        self.verify_armed_until = 0.0
        summary = f"{wallet}: {balance} EGP - " + (f"{len(approved)} transaction(s) verified" if approved else note or "ok")
        self.verify_label.config(text="Verified: " + summary, foreground="green" if approved else "gray")
        try: notification.notify(title="Balance verified", message=summary, app_name="E-Wallets POS", timeout=8)
        except Exception: pass

    def _auto_approve_chain(self, wallet):
        """After a cashier approval moved the baseline, approve the pending payments that follow it
        directly (their 'previous balance' equals the baseline), one after another, as long as each one
        is within the auto-approve limit. Must be called with state_lock held. Returns approved items."""
        if not self.settings.get("auto_approve_enabled", True):
            return []
        try: cap = float(self.settings.get("auto_approve_max", 1000))
        except (TypeError, ValueError): cap = 0.0
        if cap <= 0:
            return []
        db, done = self.security_db, []
        while True:
            base = db["balances"].get(wallet)
            base_seq = db["balance_seq"].get(wallet, -1)
            if base is None:
                break
            cand = None
            for tid, rec in sorted(db["pending_balances"].items(), key=lambda kv: kv[1].get("seq", 0)):
                if rec.get("wallet") != wallet or rec.get("seq", 0) <= base_seq: continue
                if "prev" not in rec or "amount" not in rec: continue      # old-format record: cashier only
                if abs(rec["prev"] - base) <= 0.1 and rec["amount"] <= cap:
                    cand = (tid, rec)
                    break
            if cand is None:
                break
            tid, rec = cand
            if not self.update_csv_status(tid, "OK (Auto-approved)"):
                break                                                       # leave it for the cashier
            db["pending_balances"].pop(tid, None)
            db["balances"][wallet] = rec["balance"]
            db["balance_seq"][wallet] = rec["seq"]
            if self.settings.get("sheets_enabled", False):
                self.sheets_queue.append([rec.get("date", ""), rec.get("time", ""), wallet, tid, rec["amount"], rec.get("sender", ""), "AUTO-APPROVED (chained)"])
            logger.info(f"Auto-approved {tid} ({rec['amount']} EGP): chained to the approved balance of {wallet}.")
            done.append((tid, rec))
        return done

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
        row = list(row) + ["OK"] * (7 - len(row))
        date, time_str, wallet, txn_id, amount, sender, status = row[:7]
        
        if not self._needs_review(status):
            messagebox.showinfo("Info", "This transaction does not need review or is already approved.")
            return
        if not messagebox.askyesno("Approve", f"هل قمت فعلاً بمراجعة الرصيد الحقيقي من تطبيق المحفظة؟\nDid you check the REAL balance in the wallet app?\n\n{wallet}  {amount} EGP\nTxn: {txn_id}" + ("\n\n(Following chained transactions within the auto-approve limit will be approved automatically.)" if self.settings.get("auto_approve_enabled", True) else "")):
            return
            
        new_status = "OK (Approved)"
        with self.state_lock:
            # file first: if it can't be written (e.g. open in Excel) nothing else changes
            if not self.update_csv_status(txn_id, new_status):
                messagebox.showerror("Error", "Could not update the backup CSV (is it open in another program?). Nothing was changed.")
                return
            
            pend = self.security_db["pending_balances"].pop(txn_id, None)
            if pend is not None:
                if not isinstance(pend, dict):
                    pend = {"balance": float(pend), "seq": 0}
                # never let an older approval roll the baseline back behind a newer one
                if pend.get("seq", 0) > self.security_db["balance_seq"].get(wallet, -1):
                    self.security_db["balances"][wallet] = pend["balance"]
                    self.security_db["balance_seq"][wallet] = pend.get("seq", 0)
                    logger.info(f"Balance baseline of {wallet} set from approved txn {txn_id}.")
            
            if self.settings.get("sheets_enabled", False):
                self.sheets_queue.append([date, time_str, wallet, txn_id, amount, sender, "APPROVED BY CASHIER"])
            auto_done = self._auto_approve_chain(wallet)
            self.save_security_db()
        
        new_row = (date, time_str, wallet, txn_id, amount, sender, new_status)
        self.tree.item(iid, values=new_row, tags=('ok',))
        self.rows_by_iid[iid] = tuple(str(v) for v in new_row)
        
        self.check_daily_reset()
        if date == self.current_date_str:
            self.daily_totals[wallet] = self.daily_totals.get(wallet, 0.0) + float(amount)
            self.update_totals_display()
        
        # reflect the auto-approved ones in the table and in today's totals
        auto_ids = {tid: rec for tid, rec in auto_done}
        for i, r in list(self.rows_by_iid.items()):
            if len(r) > 3 and r[3] in auto_ids:
                nr = tuple(list(r[:6]) + ["OK (Auto-approved)"])
                self.tree.item(i, values=nr, tags=('ok',))
                self.rows_by_iid[i] = nr
        for tid, rec in auto_done:
            if rec.get("date") == self.current_date_str:
                self.daily_totals[wallet] = self.daily_totals.get(wallet, 0.0) + float(rec["amount"])
        if auto_done:
            self.update_totals_display()
        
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
        row = list(row) + ["OK"] * (7 - len(row))
        date, time_str, wallet, txn_id, amount, sender, status = row[:7]
        needs_review = self._needs_review(status)
        
        logger.info(f"Manual reprint triggered for txn: {txn_id}")
        self.print_receipt(wallet, amount, sender, txn_id, date, time_str, needs_review, is_reprint=True)

    def process_sms(self, sender_id, sms_text):
        if not isinstance(sender_id, str) or not isinstance(sms_text, str): return
        sender_upper = sender_id.strip().upper()
        allowed_senders = ["VF-CASH", "ORANGE CASH", "ORANGECASH", "ETISALAT CASH", "ETISALATCASH", "E-CASH", "WE PAY", "WEPAY"]
        
        if sender_upper not in allowed_senders: return
        if not re.search(r"(استلام|استلمت|إيداع|received|added)", sms_text, re.IGNORECASE):
            self._handle_balance_sms(sender_upper, sms_text)    # not a payment: maybe the reply to a balance check
            return

        amount_match = re.search(r"(?:مبلغ|Amount)\s*[:=]?\s*([\d\.]+)", sms_text, re.IGNORECASE)
        balance_match = re.search(r"(?:رصيدك|رصيد|Balance)[^\d]*([\d\.]+)", sms_text, re.IGNORECASE)
        phone_match = re.search(r"(?:رقم|من|from)[^\d]*([0-9]{11})", sms_text, re.IGNORECASE)
        trans_match = re.search(r"(?:عملية|Transaction|Txn)[^\d]*(\d{6,20})", sms_text, re.IGNORECASE)
        
        if not (amount_match and phone_match and trans_match):
            logger.warning(f"Ignored SMS, missing fields from {sender_upper}")
            return
            
        try:
            added_amount = float(amount_match.group(1))
            new_balance = float(balance_match.group(1)) if balance_match else 0.0
        except ValueError as ve:
            logger.error(f"Blocked malformed values: {ve}")
            return
        
        # Max amount from settings
        try: max_amt = float(self.settings.get("max_amount", 200000))
        except: max_amt = 200000.0
            
        if not (0 < added_amount <= max_amt):
            logger.warning(f"Amount out of bounds: {added_amount} (Max: {max_amt})")
            return
            
        sender_phone = phone_match.group(1)
        raw_txn = trans_match.group(1)
        sender_upper = WALLET_ALIASES.get(sender_upper, sender_upper)   # canonical wallet name
        unique_txn_id = f"{sender_upper}_{raw_txn}"
        
        # check-and-record must be atomic, otherwise two parallel identical requests both pass the replay check
        with self.state_lock:
            if unique_txn_id in self.security_db["processed_ids"]:
                logger.warning(f"Blocked replay txn: {unique_txn_id}")
                return
                
            status_msg = "OK"
            needs_review = False
            
            prev_balance = self.security_db["balances"].get(sender_upper)
            if new_balance > 0:
                if prev_balance is not None:
                    expected = round(new_balance - added_amount, 2)
                    if abs(prev_balance - expected) > 0.1:
                        status_msg = "REVIEW (Balance mismatch)"
                        needs_review = True
                        # does it continue a still-pending transaction? then the cashier should approve that one first
                        for rec in self.security_db["pending_balances"].values():
                            if rec.get("wallet") == sender_upper and abs(rec.get("balance", 0) - expected) <= 0.1:
                                status_msg = "REVIEW (Chained - approve oldest first)"
                                break
                        logger.warning(f"Balance mismatch on {sender_upper}! Expected: {expected}, Got: {new_balance}. Txn: {unique_txn_id}")
            elif REQUIRE_BALANCE:
                status_msg = "REVIEW (No balance in SMS)"
                needs_review = True
                logger.warning(f"No balance in SMS from {sender_upper}. Txn: {unique_txn_id}")
                    
            current_date = datetime.now().strftime("%Y-%m-%d")
            current_time = datetime.now().strftime("%H:%M:%S")
            self.security_db["processed_ids"].append(unique_txn_id)
            self.security_db["seq"] += 1
            seq = self.security_db["seq"]
            if new_balance > 0:
                if needs_review:
                    # anti-poisoning: a suspicious balance does NOT become the baseline until the cashier approves it
                    pend = self.security_db["pending_balances"]
                    pend[unique_txn_id] = {
                        "wallet": sender_upper, "balance": new_balance, "seq": seq,
                        "amount": added_amount,
                        # balance the wallet must have had before this payment (used for chain auto-approval)
                        "prev": round(new_balance - added_amount, 2),
                        "date": current_date, "time": current_time, "sender": sender_phone}
                    for k in list(pend)[:-200]:
                        del pend[k]
                else:
                    self.security_db["balances"][sender_upper] = new_balance
                    self.security_db["balance_seq"][sender_upper] = seq
            
            row_data = [current_date, current_time, sender_upper, unique_txn_id, added_amount, sender_phone, status_msg]
            
            if self.settings.get("sheets_enabled", False):
                self.sheets_queue.append(row_data)
            self.save_security_db()
        
        try:
            noti_title = f"⚠️ REVIEW: {added_amount} EGP" if needs_review else f"💰 {sender_upper}: {added_amount} EGP"
            notification.notify(title=noti_title, message=f"Sender: {mask_phone(sender_phone)}\nTxn: {raw_txn}\n{status_msg}", app_name="E-Wallets POS", timeout=10)
        except Exception as e:
            logger.error(f"Notification error: {e}")

        self.print_receipt(sender_upper, added_amount, sender_phone, unique_txn_id, current_date, current_time, needs_review)
        self.save_offline_backup(row_data)
        
        self.root.after(0, self.add_transaction_to_ui, current_date, current_time, sender_upper, unique_txn_id, added_amount, sender_phone, status_msg, needs_review)

    def print_receipt(self, wallet_name, amount, sender, trans_id, date, time_str, needs_review, is_reprint=False):
        try:
            vid = int(self.settings.get("printer_vid", "04b8"), 16)
            pid = int(self.settings.get("printer_pid", "0202"), 16)
            
            p = Usb(vid, pid)
            p.set(align='center', bold=True, double_width=True, double_height=True)
            p.text("E-WALLET PAYMENT\n================\n\n")
            
            if is_reprint:
                p.set(align='center', bold=True, double_width=False, double_height=False)
                p.text("*** REPRINT ***\n\n")
                
            p.set(align='left', bold=False, double_width=False, double_height=False)
            p.text(f"Wallet  : {wallet_name}\nAmount  : {amount} EGP\nSender  : {sender}\nTrans ID: {trans_id}\nDate    : {date} {time_str}\n\n")
            
            p.set(align='center', bold=True)
            if needs_review:
                p.text("--- NEEDS REVIEW ---\n")
                p.text("CHECK APP BALANCE\n")
            else:
                p.text("--- PAID ---\n")
                
            p.cut()
            p.close()
            logger.info(f"Printed receipt for {trans_id} (Review: {needs_review}, Reprint: {is_reprint})")
        except Exception as e:
            logger.error(f"Printer failed on txn {trans_id}: {e}", exc_info=True)
            self.root.after(0, messagebox.showwarning, "Printer Error", f"Failed to print receipt for {trans_id}!\nPlease check printer connection (VID/PID).")

    # ==========================================
    # Phase 2: Robust Sheets Queue Worker
    # ==========================================
    def start_sheets_worker(self):
        self.sheets_worker_running = True
        threading.Thread(target=self.sheets_worker_loop, daemon=True, name="SheetsWorker").start()

    def sheets_worker_loop(self):
        logger.info("Sheets background worker started.")
        while self.sheets_worker_running:
            if not self.settings.get("sheets_enabled", False) or not self.sheets_queue:
                time.sleep(5)
                continue
                
            # Process one item
            with self.state_lock:
                row_data = self.sheets_queue[0] if self.sheets_queue else None
            if row_data is None:
                time.sleep(1)
                continue
            try:
                scope = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]
                creds = ServiceAccountCredentials.from_json_keyfile_name("credentials.json", scope)
                client = gspread.authorize(creds)
                sheet_name = self.settings.get("sheet_name", "VFCash_Log")
                sheet = client.open(sheet_name).sheet1
                sheet.append_row(row_data)
                
                logger.info(f"Successfully uploaded to Sheets: {row_data[3]}")
                # Remove from queue only on success
                with self.state_lock:
                    if self.sheets_queue and self.sheets_queue[0] is row_data:
                        self.sheets_queue.pop(0)
                    self.save_security_db() # Persist the smaller queue
                
            except Exception as e:
                logger.error(f"Sheets upload failed for {row_data[3]}, will retry later. Error: {e}")
                time.sleep(15) # Wait before retrying
                
            time.sleep(1) # Small delay between successful uploads

    def setup_flask_routes(self):
        @self.flask_app.route('/vfcash', methods=['POST'])
        def webhook():
            if not self.is_running:
                return "Service Unavailable", 503
            client_ip = request.remote_addr
            now = time.time()
            
            if client_ip in self.ip_bans and now < self.ip_bans[client_ip]:
                abort(429)
                
            attempts, reset_time = self.ip_attempts.get(client_ip, (0, now + 300))
            if now > reset_time:
                attempts, reset_time = 0, now + 300
                
            data = request.get_json(silent=True)
            
            if not isinstance(data, dict):
                logger.warning(f"Invalid webhook payload from {client_ip}")
                return "Bad Request", 400
                
            # encode: compare_digest raises TypeError on non-ASCII str (500 + attempt counter skipped)
            expected_key = str(self.settings.get("api_key", "")).encode("utf-8")
            provided_key = str(data.get("key", "")).encode("utf-8")
            
            if not expected_key or not hmac.compare_digest(expected_key, provided_key):
                attempts += 1
                if attempts >= 5:
                    self.ip_bans[client_ip] = now + 300
                self.ip_attempts[client_ip] = (attempts, reset_time)
                logger.warning(f"Auth failed from {client_ip}")
                return "Unauthorized", 401
                
            if client_ip in self.ip_attempts:
                del self.ip_attempts[client_ip]
                
            sender = data.get("sender")
            msg = data.get("message")
            
            if not isinstance(sender, str) or not isinstance(msg, str):
                return "Bad Request", 400
                
            self.process_sms(sender, msg)
            return "Success", 200

    def start_android_listener(self, stop_event):
        try:
            port = int(self.settings.get("flask_port", 5000))
            self.http_server = make_server('0.0.0.0', port, self.flask_app, threaded=True)
        except Exception as e:
            logger.error(f"Failed to start Flask: {e}", exc_info=True)
            self.root.after(0, messagebox.showerror, "Error", f"Could not start the server (port in use?):\n{e}")
            self.root.after(0, self.stop_system_ui)
            return
        logger.info(f"Android server listening on port {port}")
        try:
            self.http_server.serve_forever()
        finally:
            try: self.http_server.server_close()
            except Exception: pass
            logger.info("Android server stopped.")

    def start_serial_listener(self, stop_event):
        logger.info(f"Starting Serial listener on {self.settings['com_port']}...")
        retry_delay = 5
        
        while self.is_running and not stop_event.is_set():
            ser = None
            try:
                ser = serial.Serial(self.settings["com_port"], 9600, timeout=2)
                ser.write(b'AT+CMGF=1\r')
                logger.info("Serial connection established.")
                retry_delay = 5 # Reset delay on success
                
                while self.is_running and not stop_event.is_set():
                    ser.write(b'AT+CMGL="REC UNREAD"\r')
                    if stop_event.wait(2): break
                    response = ser.read_all().decode('utf-8', errors='ignore')
                    
                    lines = response.split('\n')
                    current_sender, current_sms = "", ""
                    
                    for line in lines:
                        line = line.strip()
                        if line.startswith("+CMGL:") or line == "OK":
                            if current_sender and current_sms:
                                self.process_sms(current_sender, current_sms)
                                current_sms = ""
                                if line == "OK":
                                    current_sender = ""
                                    
                            if line.startswith("+CMGL:"):
                                parts = line.split(',')
                                if len(parts) >= 3:
                                    current_sender = parts[2].replace('"', '').strip()
                                else:
                                    current_sender = ""
                        elif line and current_sender:
                            current_sms += line + " "
                    # reply cut off before the final OK: the message is already marked read, don't drop it
                    if current_sender and current_sms:
                        self.process_sms(current_sender, current_sms)
                    if stop_event.wait(3): break
                    
            except Exception as e:
                if self.is_running and not stop_event.is_set():
                    logger.error(f"Serial port disconnected/error: {e}", exc_info=True)
                    logger.info(f"Retrying connection in {retry_delay} seconds...")
                    stop_event.wait(retry_delay)      # interruptible by Stop
                    retry_delay = min(retry_delay * 2, 60) # Exponential backoff up to 60s
            finally:
                if ser is not None:       # (it used to be unbound when the port could not be opened -> NameError, no retry)
                    try: ser.close()
                    except Exception: pass
        logger.info("Serial listener stopped.")

    def stop_system_ui(self):
        self.is_running = False
        self.stop_event.set()
        srv, self.http_server = self.http_server, None
        if srv is not None:
            threading.Thread(target=srv.shutdown, daemon=True).start()
        self.status_label.config(text="STOPPING...", foreground="orange")
        self.stop_btn.config(state="disabled")
        logger.info("Stop requested.")
        self._finish_stop()

    def _finish_stop(self):
        # re-enable Start only after the worker has really released the port / COM device
        if self.worker is not None and self.worker.is_alive():
            self.root.after(200, self._finish_stop)
            return
        self.status_label.config(text="STOPPED", foreground="red")
        self.start_btn.config(state="normal", text="Start System")
        self.stop_btn.config(state="disabled")
        logger.info("System stopped.")

    def start_system(self):
        self.save_settings()
        if self.settings["mode"] == "android":
            try:
                if not (1 <= int(self.settings["flask_port"]) <= 65535): raise ValueError
            except ValueError:
                messagebox.showerror("Error", "Wi-Fi Port must be a number between 1 and 65535.")
                return
        self.is_running = True
        self.stop_event = threading.Event()
        self.status_label.config(text=f"RUNNING ({self.settings['mode']})", foreground="green")
        self.start_btn.config(state="disabled", text="Running...")
        self.stop_btn.config(state="normal")
        
        logger.info(f"Starting system in {self.settings['mode']} mode...")
        
        if self.settings["mode"] == "serial":
            self.worker = threading.Thread(target=self.start_serial_listener, args=(self.stop_event,), daemon=True, name="SerialThread")
            self.worker.start()
        elif self.settings["mode"] == "android":
            self.worker = threading.Thread(target=self.start_android_listener, args=(self.stop_event,), daemon=True, name="FlaskThread")
            self.worker.start()
            messagebox.showinfo("Info", "Android server started. Use Stop button to halt.")

def run_selftest():
    """CI smoke test: `POS_App.exe --selftest` proves the packaged exe starts, has its libraries and can
    build a receipt. Exit code 0 = fine. (The exe has no console, so a failure is written to a file.)"""
    try:
        tk.Tcl().eval("info patchlevel")                    # Tcl/Tk bundled
        from escpos.printer import Dummy
        Dummy().text("selftest\n")                          # escpos + its capabilities.json bundled
        Flask(__name__)
        if os.name == "nt":
            import plyer.platforms.win.notification        # noqa: F401  (plyer loads it dynamically)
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
