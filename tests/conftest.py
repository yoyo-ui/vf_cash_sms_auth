"""Test harness: loads pos_app.py with every GUI / hardware / cloud module stubbed,
so the business logic can be tested on any OS (CI runs it on Windows + Python 3.8)."""
import importlib.util
import logging
import os
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).resolve().parent.parent
STUBS = ["tkinter", "tkinter.ttk", "tkinter.messagebox", "serial", "plyer", "escpos",
         "escpos.printer", "gspread", "oauth2client", "oauth2client.service_account"]


@pytest.fixture
def pos(tmp_path, monkeypatch):
    """The pos_app module, loaded fresh in an empty working directory."""
    monkeypatch.chdir(tmp_path)
    for name in STUBS:
        monkeypatch.setitem(sys.modules, name, MagicMock())
    spec = importlib.util.spec_from_file_location("pos_app_under_test", ROOT / "pos_app.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.messagebox = MagicMock()
    module.messagebox.askyesno.return_value = True
    yield module
    logger = logging.getLogger("POS_System")
    for h in list(logger.handlers):
        h.close()
        logger.removeHandler(h)


@pytest.fixture
def make_app(pos):
    """Factory for an EWalletsPOSApp without a real Tk window."""
    def factory(**settings):
        app = object.__new__(pos.EWalletsPOSApp)
        app.is_running = True
        app.state_lock = threading.RLock()
        app.stop_event = threading.Event()
        app.http_server = None
        app.worker = None
        app.sheets_queue = []
        app.security_db = {"processed_ids": [], "balances": {}, "pending_balances": {},
                           "balance_seq": {}, "seq": 0, "pending_sheets": app.sheets_queue}
        app.settings = {"api_key": "k" * 16, "flask_port": "5099", "mode": "serial", "com_port": "COM9",
                        "sheets_enabled": False, "max_amount": "200000",
                        "auto_approve_enabled": True, "auto_approve_max": "1000",
                        "balance_verify_enabled": True, "verify_require_arm": False}
        app.settings.update(settings)
        app.ip_bans, app.ip_attempts = {}, {}
        app.rows_by_iid, app.daily_totals = {}, {}
        app.current_date_str = time.strftime("%Y-%m-%d")
        app.recent_balance_msgs, app.verify_armed_until = [], 0.0
        app.sms_outbox, app.modem_ready, app.approval_codes, app.approval_sms_times = [], False, {}, []
        app.modem_jobs = []
        app.root = MagicMock()
        app.root.after = lambda ms, fn, *a: fn(*a)          # run "later" calls immediately
        app.printed = []
        app.print_receipt = lambda *a, **k: app.printed.append(a)
        app.tree = MagicMock()
        counter = [0]

        def insert(*a, **k):
            counter[0] += 1
            return f"I{counter[0]}"
        app.tree.insert.side_effect = insert
        app.update_totals_display = lambda: None
        app.filter_var = MagicMock()
        app.filter_var.get.return_value = "All"
        app.verify_label = MagicMock()
        app.iid = {}
        original = app.add_transaction_to_ui

        def add_and_remember(*a):
            original(*a)
            app.iid[a[3]] = f"I{counter[0]}"
        app.add_transaction_to_ui = add_and_remember
        app.flask_app = pos.Flask("test")
        app.setup_flask_routes()
        return app
    return factory


def payment(amount, balance, txn, phone="01000000001"):
    return f"received Amount {amount} from {phone} Txn {txn} Balance {balance}"


def balance_reply(balance, trx_id, when=None):
    from datetime import datetime
    stamp = (when or datetime.now()).strftime("%d-%m-%y %H:%M")
    return (f"Your current Vodafone Cash balance is {balance} LE.\nTrx date: {stamp}\nTrx ID: {trx_id}.\n"
            "You can now easily track your remaining daily and monthly wallet limits through:\n"
            "http://vf.eg/vfcash?id=WalletLimits")


def statuses(app):
    """{last digit of txn id: status} for every row in the table."""
    return {r[3][-1]: r[6] for r in app.rows_by_iid.values()}


def approve(app, txn_suffix, wallet="VF-CASH"):
    app.tree.selection.return_value = (app.iid[f"{wallet}_{txn_suffix}"],)
    app.approve_selected()
