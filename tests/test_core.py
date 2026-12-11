import ast
import csv
import os
import threading
import time
from datetime import datetime
from pathlib import Path

import pytest

from conftest import approve, balance_reply, payment, statuses


# ---------------------------------------------------------------- Real verbatim Egyptian carrier fixtures
VF_REAL_SMS_1 = (
    "تم استلام مبلغ 500.00 جنيه من 01220146998؛\n"
    "المسجل بإسم SAYED RAMDAN MAHMOUD ABDELGELIL\n"
    "على رقم محفظتك 01055431933 بتاريخ 16:35 26-12-07.\n"
    "رصيدك الحالي: 594.04 جنيه\n"
    "رقم العملية: 026608897651\n"
    " تقدر تتابع كل مصروفاتك من تاريخ المعاملات على أبلكيشن أنا فودافون http://vf.eg/vfcash"
)

VF_REAL_SMS_2 = (
    "تم استلام مبلغ 110 جنيه من رقم 01039388108 المسجل بإسم Hamada M Eissa Ali على رقم محفظتك  01055431933.\n"
    "رصيدك الحالي: 248.04 جنيه\n"
    "تاريخ العملية: 19:48 26-11-27\n"
    "رقم العملية: 026246784232\n"
    "تابع كل مصروفاتك من تاريخ المعاملات على أبلكيشن أنا فودافون http://vf.eg/vfcash"
)

VF_REAL_SMS_3 = (
    "تم استلام مبلغ 24 جنيه من رقم 01018958563 المسجل بإسم Hani S Hamid على رقم محفظتك  01055431933.\n"
    "رصيدك الحالي: 138.04 جنيه\n"
    "تاريخ العملية: 23:05 26-11-26\n"
    "رقم العملية: 026220926318\n"
    "تابع كل مصروفاتك من تاريخ المعاملات على أبلكيشن أنا فودافون http://vf.eg/vfcash"
)

VF_REAL_BALANCE_REPLY = (
    "Your current Vodafone Cash balance is 594.04 LE.\n"
    "Trx date: {stamp}\n"
    "Trx ID: 026608947776.\n"
    "You can now easily track your remaining daily and monthly wallet limits through:\n"
    "http://vf.eg/vfcash?id=WalletLimits"
)


# ---------------------------------------------------------------- SMS parsing / filtering
def test_unknown_sender_is_ignored(make_app):
    app = make_app()
    app.process_sms("+201000000000", payment(100, 1100, 111111111))
    app.process_sms("SOMEONE", payment(100, 1100, 111111112))
    assert app.rows_by_iid == {} and app.printed == []


def test_valid_payment_is_recorded_and_printed(make_app):
    app = make_app()
    app.process_sms("VF-CASH", payment(100, 1100, 111111111))
    assert statuses(app) == {"1": "OK"} and len(app.printed) == 1
    assert app.daily_totals == {"VF-CASH": 100.0}


def test_malformed_numbers_do_not_crash(make_app):
    app = make_app()
    app.process_sms("VF-CASH", "received Amount . from 01000000001 Txn 111111111 Balance 5")
    app.process_sms("VF-CASH", "received Amount 1.2.3 from 01000000001 Txn 111111112 Balance 5")
    app.process_sms("VF-CASH", "received Amount 10 from 01000000001 Txn 111111113 Balance 1.2.3")
    app.process_sms("VF-CASH", None)          # type safety
    assert "3" in statuses(app) or statuses(app) == {}   # last one may pass without balance -> review; never raises


def test_amount_limits(make_app):
    app = make_app(max_amount="500")
    app.process_sms("VF-CASH", payment(501, 1000, 111111111))
    app.process_sms("VF-CASH", payment(0, 1000, 111111112))
    assert app.rows_by_iid == {}


def test_alias_names_are_one_wallet(make_app):
    app = make_app()
    app.process_sms("ORANGECASH", payment(70, 5070, 222222221))
    app.process_sms("ORANGE CASH", payment(30, 5100, 222222222))
    assert set(statuses(app).values()) == {"OK"} and list(app.daily_totals) == ["ORANGE CASH"]


# ---------------------------------------------------------------- Real Egyptian SMS formats & edge cases
def test_real_vodafone_cash_arabic_examples_and_balance_chain(make_app):
    app = make_app()
    # Example 3 (Nov 26): +24 EGP -> balance 138.04
    app.process_sms("VF-Cash", VF_REAL_SMS_3)
    # Example 2 (Nov 27): +110 EGP -> 138.04 + 110 = 248.04 (exact balance continuity!)
    app.process_sms("VF-Cash", VF_REAL_SMS_2)
    # Example 1 (Dec 07): +500.00 EGP -> balance 594.04 (after outside activity, enters REVIEW)
    app.process_sms("VF-Cash", VF_REAL_SMS_1)

    rows = {r[3]: r for r in app.rows_by_iid.values()}
    r3 = rows["VF-CASH_026220926318"]
    r2 = rows["VF-CASH_026246784232"]
    r1 = rows["VF-CASH_026608897651"]

    # Sender phone is customer's number, NEVER recipient's own wallet 01055431933
    assert r3[5] == "01018958563" and r3[7] == "Hani S Hamid" and r3[6] == "OK"
    assert r2[5] == "01039388108" and r2[7] == "Hamada M Eissa Ali" and r2[6] == "OK"
    assert r1[5] == "01220146998" and r1[7] == "SAYED RAMDAN MAHMOUD ABDELGELIL"
    assert r1[6].startswith("REVIEW")

    # Example 4: balance inquiry reply (594.04 LE) verifies Example 1 automatically
    fresh_stamp = datetime.now().strftime("%d-%m-%y %H:%M")
    app.process_sms("VF-Cash", VF_REAL_BALANCE_REPLY.format(stamp=fresh_stamp))
    assert app.rows_by_iid[app.iid["VF-CASH_026608897651"]][6] == "OK (Verified by balance)"
    assert app.security_db["balances"]["VF-CASH"] == 594.04
    assert app.daily_totals["VF-CASH"] == 634.0


def test_thousands_commas_arabic_digits_intl_phone_and_english_template(make_app):
    app = make_app()
    # Arabic-Indic digits + thousands comma in balance
    sms_ar_digits = (
        "تم استلام مبلغ ١,٥٠٠.٥٠ جنيه من +201012345678؛ "
        "المسجل باسم Ahmed Ali على رقم محفظتك 01099999999. "
        "رصيدك الحالي: ١٢,٥٠٠.٥٠ جنيه رقم العملية: ٠٢٦٦٠٨٠٠٠٠٠١"
    )
    app.process_sms("VF-CASH", sms_ar_digits)
    # Real English template without literal word 'Amount' + comma balance continuity
    sms_en = (
        "You have received 1,000.00 EGP from 01122334455. "
        "Your current balance: 13,500.50 EGP. Transaction ID: 026608000002"
    )
    app.process_sms("VF-CASH", sms_en)

    rows = {r[3]: r for r in app.rows_by_iid.values()}
    assert rows["VF-CASH_026608000001"][4] == "1500.5"
    assert rows["VF-CASH_026608000001"][5] == "01012345678"
    assert rows["VF-CASH_026608000001"][6] == "OK"
    assert rows["VF-CASH_026608000002"][4] == "1000.0"
    assert rows["VF-CASH_026608000002"][6] == "OK"
    assert app.security_db["balances"]["VF-CASH"] == 13500.5


def test_instapay_or_atm_deposit_without_sender_phone(make_app):
    app = make_app(allow_non_phone_deposits=True)
    app.process_sms("VF-CASH", "تم إيداع مبلغ 300.00 جنيه عن طريق انستاباي. رصيدك الحالي: 300.00 جنيه رقم العملية: 777888999")
    row = next(iter(app.rows_by_iid.values()))
    assert row[5] == "INSTAPAY" and row[6] == "OK"

    app_strict = make_app(allow_non_phone_deposits=False)
    app_strict.process_sms("VF-CASH", "تم إيداع مبلغ 300.00 جنيه عن طريق انستاباي. رصيدك الحالي: 300.00 جنيه رقم العملية: 777888999")
    assert app_strict.rows_by_iid == {}


def test_wallet_provider_filter_and_min_amount_controls(make_app):
    app = make_app(enabled_wallets=["VF-CASH"], min_amount="20")
    app.process_sms("WE PAY", payment(50, 50, 123456781))         # disabled wallet -> ignored
    app.process_sms("VF-CASH", payment(15, 15, 123456782))        # below min_amount -> ignored
    app.process_sms("VF-CASH", payment(25, 25, 123456783))        # accepted
    assert list(app.rows_by_iid.values())[0][3] == "VF-CASH_123456783"


# ---------------------------------------------------------------- balance check
def test_balance_is_tracked_per_wallet(make_app):
    app = make_app()
    app.process_sms("VF-CASH", payment(100, 1100, 111111111))
    app.process_sms("ORANGE CASH", payment(70, 5070, 222222221))
    app.process_sms("VF-CASH", payment(50, 1150, 111111112))
    assert set(statuses(app).values()) == {"OK"}


def test_mismatch_and_missing_balance_need_review(make_app):
    app = make_app()
    app.process_sms("VF-CASH", payment(100, 1100, 111111111))
    app.process_sms("VF-CASH", payment(20, 9999, 111111113))
    app.process_sms("VF-CASH", "received Amount 20 from 01000000001 Txn 111111114")
    s = statuses(app)
    assert s["3"].startswith("REVIEW") and s["4"].startswith("REVIEW (No balance")
    assert app.daily_totals == {"VF-CASH": 100.0}
    assert app.security_db["balances"]["VF-CASH"] == 1100.0


def test_parallel_duplicates_are_accepted_once(make_app):
    app = make_app()
    threads = [threading.Thread(target=app.process_sms, args=("VF-CASH", payment(10, 9999, 333333333)))
               for _ in range(20)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(app.rows_by_iid) == 1


def test_sqlite_replay_ledger_blocks_evicted_json_ids(make_app):
    app = make_app()
    app._init_seen_sqlite()
    app.process_sms("VF-CASH", payment(100, 1100, 909090909))
    assert len(app.rows_by_iid) == 1
    # Simulate eviction from JSON in-memory processed_ids ring buffer
    app.security_db["processed_ids"].clear()
    app.process_sms("VF-CASH", payment(100, 1200, 909090909))
    assert len(app.rows_by_iid) == 1


# ---------------------------------------------------------------- approval
def _review_chain(app):
    app.process_sms("VF-CASH", payment(100, 1100, 111111111))   # OK
    app.process_sms("VF-CASH", payment(100, 1500, 111111112))   # REVIEW (outside withdrawal)
    app.process_sms("VF-CASH", payment(50, 1550, 111111113))    # chained


def test_approval_never_rolls_the_baseline_back(make_app):
    app = make_app(auto_approve_enabled=False)
    _review_chain(app)
    approve(app, "111111113")
    assert app.security_db["balances"]["VF-CASH"] == 1550.0
    approve(app, "111111112")
    assert app.security_db["balances"]["VF-CASH"] == 1550.0
    assert app.daily_totals["VF-CASH"] == 250.0


def test_chain_auto_approval_and_cap(make_app):
    app = make_app()
    app.process_sms("VF-CASH", payment(100, 1100, 111111111))
    app.process_sms("VF-CASH", payment(100, 1500, 111111112))
    app.process_sms("VF-CASH", payment(50, 1550, 111111113))
    app.process_sms("VF-CASH", payment(2000, 3550, 111111114))  # above the 1000 limit
    app.process_sms("VF-CASH", payment(10, 3560, 111111115))
    app.process_sms("VF-CASH", payment(30, 777, 111111116))     # unrelated
    approve(app, "111111112")
    s = statuses(app)
    assert s["2"] == "OK (Approved)" and s["3"] == "OK (Auto-approved)"
    assert s["4"].startswith("REVIEW") and s["5"].startswith("REVIEW") and s["6"].startswith("REVIEW")
    approve(app, "111111114")                                    # cashier approves the big one
    s = statuses(app)
    assert s["5"] == "OK (Auto-approved)" and s["6"].startswith("REVIEW")


def test_csv_failure_aborts_the_approval(make_app, pos, monkeypatch):
    app = make_app()
    _review_chain(app)
    real_replace = pos.os.replace

    def fail_csv_replace(src, dst):
        if str(dst).endswith(".csv"):
            raise PermissionError("open in Excel")
        return real_replace(src, dst)

    monkeypatch.setattr(pos.os, "replace", fail_csv_replace)
    before = dict(app.daily_totals)
    approve(app, "111111112")
    assert app.daily_totals == before and "VF-CASH_111111112" in app.security_db["pending_balances"]


def test_csv_appends_survive_concurrent_rewrites(make_app, pos):
    app = make_app()
    app.process_sms("VF-CASH", payment(100, 1100, 111111111))

    def appender():
        for i in range(40):
            app.process_sms("WE PAY", payment(1, i + 1, f"55{i:07d}"))

    def rewriter():
        for _ in range(30):
            app.update_csv_status("VF-CASH_111111111", "OK")
    threads = [threading.Thread(target=appender), threading.Thread(target=rewriter)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    with open(pos.BACKUP_FILE, encoding="utf-8-sig") as f:
        rows = list(csv.reader(f))[1:]
    assert sum(1 for r in rows if r[2] == "WE PAY") == 40


def test_csv_formula_injection_is_sanitized(pos):
    assert pos.sanitize_csv_cell("=CMD|' /C calc'!A0") == "'=CMD|' /C calc'!A0"
    assert pos.sanitize_csv_cell("@SUM(1,2)") == "'@SUM(1,2)"
    assert pos.sanitize_csv_cell("500.0") == "500.0"
    assert pos.sanitize_csv_cell("01220146998") == "01220146998"


# ---------------------------------------------------------------- balance replies
def _setup_pending(make_app, **kw):
    app = make_app(**kw)
    _review_chain(app)
    return app


def test_balance_reply_approves_the_matching_chain(make_app):
    app = _setup_pending(make_app)
    app.process_sms("VF-CASH", balance_reply("1550.00", "026289602506"))
    assert statuses(app) == {"1": "OK", "2": "OK (Verified by balance)", "3": "OK (Verified by balance)"}
    assert app.daily_totals["VF-CASH"] == 250.0 and app.security_db["balances"]["VF-CASH"] == 1550.0


def test_stale_reply_is_ignored(make_app):
    app = _setup_pending(make_app)
    app.process_sms("VF-CASH", balance_reply("77.04", "026289602505", datetime(2025, 11, 28, 23, 12)))
    app.process_sms("VF-CASH", balance_reply("1550.00", "026289602507", datetime(2020, 1, 1, 0, 0)))
    assert statuses(app)["2"].startswith("REVIEW")


def test_same_reply_twice_counts_once(make_app):
    app = _setup_pending(make_app)
    app.process_sms("VF-CASH", balance_reply("1550.00", "026289602506"))
    app.process_sms("VF-CASH", balance_reply("1550.00", "026289602506"))
    assert len(app.recent_balance_msgs) == 1


def test_reply_matching_nothing_refreshes_baseline_only(make_app):
    app = _setup_pending(make_app)
    app.process_sms("VF-CASH", balance_reply("1400.00", "026289602508"))
    assert statuses(app)["2"].startswith("REVIEW") and app.security_db["balances"]["VF-CASH"] == 1400.0


def test_conflicting_replies_approve_nothing(make_app):
    app = _setup_pending(make_app)
    later = []
    app.root.after = lambda ms, fn, *a: later.append((fn, a))   # the 10 s settle delay
    app.process_sms("VF-CASH", balance_reply("1550.00", "026289602509"))
    app.process_sms("VF-CASH", balance_reply("1400.00", "026289602510"))
    for fn, a in later:
        fn(*a)
    assert statuses(app)["2"].startswith("REVIEW") and statuses(app)["3"].startswith("REVIEW")


def test_reply_above_limit_is_left_for_the_cashier(make_app):
    app = make_app(auto_approve_max="40")
    app.process_sms("VF-CASH", payment(100, 1100, 111111111))
    app.process_sms("VF-CASH", payment(100, 1500, 111111112))
    app.process_sms("VF-CASH", balance_reply("1500", "026289602511"))
    assert statuses(app)["2"].startswith("REVIEW")


def test_arm_mode_and_switch(make_app):
    app = _setup_pending(make_app, verify_require_arm=True)
    app.process_sms("VF-CASH", balance_reply("1550", "026289602512"))
    assert statuses(app)["2"].startswith("REVIEW")
    app.verify_armed_until = time.time() + 100
    app.process_sms("VF-CASH", balance_reply("1550", "026289602513"))
    assert statuses(app)["2"] == "OK (Verified by balance)"
    off = _setup_pending(make_app, balance_verify_enabled=False)
    off.process_sms("VF-CASH", balance_reply("1550", "026289602514"))
    assert statuses(off)["2"].startswith("REVIEW")


# ---------------------------------------------------------------- storage / migration / editable receipts
def test_old_security_db_formats_are_migrated(make_app):
    app = make_app()
    app.security_db.update({"balances": {"VF-CASH": {"val": 1000.0, "seq": 5}, "WE PAY": 500.0},
                            "pending_balances": {"VF-CASH_999999991": {"val": 1200.0, "seq": 7},
                                                 "WE PAY_888888881": 520.0},
                            "txn_counter": 9})
    app._migrate_db()
    db = app.security_db
    assert db["balances"] == {"VF-CASH": 1000.0, "WE PAY": 500.0} and db["balance_seq"]["VF-CASH"] == 5
    assert db["pending_balances"]["VF-CASH_999999991"]["balance"] == 1200.0 and db["seq"] == 9
    app.process_sms("VF-CASH", payment(100, 1100, 111111111))     # must not raise
    assert statuses(app) == {"1": "OK"}


def test_reprint_keeps_the_leading_zero_of_the_sender(make_app):
    app = make_app()
    app.process_sms("VF-CASH", payment(100, 1100, 111111111, phone="01000000001"))
    app.tree.selection.return_value = (app.iid["VF-CASH_111111111"],)
    app.reprint_selected()
    assert app.printed[-1][2] == "01000000001"


def test_editable_receipt_customization_and_deferred_review_print(make_app):
    app = make_app(
        print_on_review=False,
        receipt_shop_name="WANEES STORE",
        receipt_subtitle="Cairo Branch",
        receipt_footer="Shukran!",
        receipt_mask_sender=True,
        receipt_use_custom_template=True,
        receipt_custom_template="Customer: {sender_name}\nPhone: {sender}\nPaid: {amount} EGP\nRef: {raw_txn}",
    )
    app.process_sms("VF-CASH", VF_REAL_SMS_3)  # OK -> prints immediately
    assert len(app.printed) == 1
    app.process_sms("VF-CASH", VF_REAL_SMS_1)  # REVIEW -> held when print_on_review=False
    assert len(app.printed) == 1
    approve(app, "026608897651")               # Cashier approves -> prints now!
    assert len(app.printed) == 2

    txt = app.render_receipt_preview_text(
        "VF-CASH", "500.00", "01220146998", "VF-CASH_026608897651",
        "2026-12-07", "16:35:00", False, sender_name="SAYED RAMDAN",
    )
    assert "WANEES STORE" in txt
    assert "Cairo Branch" in txt
    assert "Customer: SAYED RAMDAN" in txt
    assert "012****6998" in txt
    assert "Ref: 026608897651" in txt
    assert "Shukran!" in txt


# ---------------------------------------------------------------- webhook
def test_webhook_rules(make_app):
    app = make_app()
    client = app.flask_app.test_client()
    app.is_running = False
    assert client.post("/vfcash", json={}).status_code == 503
    app.is_running = True
    assert client.post("/vfcash", json=[1]).status_code == 400
    assert client.post("/vfcash", json={"key": "é", "sender": "x", "message": "y"}).status_code == 401
    assert client.post("/vfcash", json={"key": "k" * 16, "sender": 1, "message": "y"}).status_code == 400
    assert client.post("/vfcash", json={"key": "k" * 16, "sender": "VF-CASH",
                                        "message": payment(5, 5, 444444444)}).status_code == 200
    assert len(app.rows_by_iid) == 1


def test_webhook_bans_after_five_bad_keys(make_app):
    app = make_app()
    client = app.flask_app.test_client()
    codes = [client.post("/vfcash", json={"key": "bad"}).status_code for _ in range(6)]
    assert codes[:5] == [401] * 5 and codes[5] == 429


def test_android_companion_ping_and_pairing_uri(make_app):
    from urllib.parse import parse_qs, urlsplit
    app = make_app()
    uri = app.build_pairing_uri()
    qs = parse_qs(urlsplit(uri).query)
    assert uri.startswith("ewpos://pair?url=")
    assert qs["url"][0].startswith("http://") and qs["key"][0] == "k" * 16

    client = app.flask_app.test_client()
    app.is_running = False
    assert client.post("/vfcash/ping", json={"key": "k" * 16}).status_code == 503
    app.is_running = True
    assert client.post("/vfcash/ping", json={"key": "wrong"}).status_code == 401
    resp = client.post("/vfcash/ping", json={"key": "k" * 16, "device": "Samsung A15"})
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["ok"] is True and "VF-CASH" in body["enabled_wallets"]


# ---------------------------------------------------------------- serial listener & UCS-2 Arabic modem decoding
def test_serial_reads_every_message_and_reconnects(make_app, pos):
    app = make_app()
    got, opened = [], [0]
    app.process_sms = lambda s, m: got.append((s, m))

    class FakeSerial:
        def __init__(self, *a, **k):
            opened[0] += 1
            if opened[0] == 1:
                raise OSError("no device")          # the first open fails -> must retry, not die
            self.closed = False
        def write(self, b): self.last = b
        def close(self): self.closed = True
        def read_all(self):
            if not getattr(self, "last", b"").startswith(b"AT+CMGL"):
                return b"OK\r\n"
            return (b'+CMGL: 1,"REC UNREAD","VF-CASH",,"x"\nA 1\n'
                    b'+CMGL: 2,"REC UNREAD","VF-CASH",,"x"\nB 2\n'
                    b'+CMGL: 3,"REC UNREAD","VF-CASH",,"x"\nC 3\n')       # no OK: reply cut off
    pos.serial.Serial = FakeSerial

    class FastEvent(threading.Event):
        def wait(self, timeout=None):
            return super().wait(min(timeout or 0, 0.05))
    stop = FastEvent()
    t = threading.Thread(target=app.start_serial_listener, args=(stop,))
    t.start()
    time.sleep(0.5)
    stop.set()
    t.join(3)
    assert opened[0] >= 2 and not t.is_alive()
    assert [m.strip() for _, m in got[:3]] == ["A 1", "B 2", "C 3"]


def test_serial_decodes_ucs2_hex_arabic_and_deletes_sim_slots_on_ok(make_app, pos):
    app = make_app(delete_sim_sms=True)
    ucs2_sender = "VF-Cash".encode("utf-16-be").hex().upper()
    ucs2_body = VF_REAL_SMS_3.replace("\n", " ").encode("utf-16-be").hex().upper()
    written_cmds = []

    class Ucs2Modem:
        def __init__(self, *a, **k):
            self.calls = 0
            self.last = b""
        def write(self, b):
            written_cmds.append(b)
            self.last = b
        def close(self):
            pass
        def read_all(self):
            if not self.last.startswith(b"AT+CMGL"):
                return b"OK\r\n"
            self.calls += 1
            if self.calls == 1:
                return f'+CMGL: 7,"REC UNREAD","{ucs2_sender}",,"26/11/26,23:05:00+08"\r\n{ucs2_body}\r\nOK\r\n'.encode("ascii")
            return b"OK\r\n"

    pos.serial.Serial = Ucs2Modem

    class FastEvent(threading.Event):
        def wait(self, timeout=None):
            return super().wait(min(timeout or 0, 0.04))

    stop = FastEvent()
    t = threading.Thread(target=app.start_serial_listener, args=(stop,))
    t.start()
    time.sleep(0.35)
    stop.set()
    t.join(3)

    assert "VF-CASH_026220926318" in {r[3] for r in app.rows_by_iid.values()}
    assert b"AT+CMGD=7\r" in written_cmds
    # Ensure plain decimal transaction IDs are never misdecoded as UCS-2 hex
    assert pos.decode_ucs2_hex("026608897651") == "026608897651"


# ---------------------------------------------------------------- Nokia-style modems: CPMS storage + COM auto-detect
class FastEvent(threading.Event):
    def wait(self, timeout=None):
        return super().wait(min(timeout or 0, 0.04))


def _run_listener(app, seconds=0.6):
    stop = FastEvent()
    t = threading.Thread(target=app.start_serial_listener, args=(stop,))
    t.start()
    time.sleep(seconds)
    stop.set()
    t.join(3)
    assert not t.is_alive()


def _nokia_modem_class(log, answers_on, port_log=None):
    """A modem that answers ERROR to AT+CMGL until the right message storage was selected
    (like a Nokia that has no storage selected after power-up)."""
    body = VF_REAL_SMS_3.replace("\n", " ")
    msg = ('+CMGL: 4,"REC UNREAD","VF-CASH",,"26/12/11,12:00:00+08"\r\n' + body + "\r\nOK\r\n").encode("utf-8")

    class NokiaModem:
        def __init__(self, port="COM9", *a, **k):
            self.port, self.out, self.storage, self.sent = port, b"", None, False
            if port_log is not None:
                port_log.append(port)
        def write(self, b):
            cmd = b.decode("ascii").strip()
            log.append(cmd)
            if self.port not in answers_on:
                return                                  # a port that is not the phone: silence
            if cmd.startswith("AT+CPMS="):
                if cmd.startswith('AT+CPMS="ME"'):
                    self.storage = "ME"
                    self.out += b"\r\n+CPMS: 1,100,0,100,0,100\r\n\r\nOK\r\n"
                else:
                    self.out += b"\r\nERROR\r\n"
            elif cmd.startswith("AT+CMGL"):
                if self.storage != "ME":
                    self.out += b"\r\nERROR\r\n"
                elif not self.sent:
                    self.sent = True
                    self.out += msg
                else:
                    self.out += b"\r\nOK\r\n"
            else:
                self.out += b"\r\nOK\r\n"
        def read_all(self):
            o, self.out = self.out, b""
            return o
        def close(self): pass
    return NokiaModem


def test_serial_selects_message_storage_so_cmgl_does_not_error(make_app, pos):
    app = make_app()
    log = []
    pos.serial.Serial = _nokia_modem_class(log, {"COM9"})
    _run_listener(app)
    assert "VF-CASH_026220926318" in {r[3] for r in app.rows_by_iid.values()}
    first_cmgl = next(i for i, c in enumerate(log) if c.startswith("AT+CMGL"))
    assert 'AT+CPMS="ME"' in log[:first_cmgl]                  # storage is chosen BEFORE the first list


def test_serial_without_cpms_support_still_polls(make_app, pos):
    """A modem that rejects every AT+CPMS must still be polled (old behaviour)."""
    app = make_app()
    log = []

    class NoCpms:
        def __init__(self, *a, **k): self.out = b""
        def write(self, b):
            cmd = b.decode("ascii").strip(); log.append(cmd)
            self.out += b"\r\nERROR\r\n" if cmd.startswith("AT+CPMS") else b"\r\nOK\r\n"
        def read_all(self):
            o, self.out = self.out, b""
            return o
        def close(self): pass
    pos.serial.Serial = NoCpms
    _run_listener(app, 0.4)
    assert any(c.startswith("AT+CMGL") for c in log)


def _ports(*items):
    from types import SimpleNamespace
    return [SimpleNamespace(device=d, description=desc, hwid="") for d, desc in items]


def test_auto_port_finds_the_nokia_and_never_pokes_other_ports(make_app, pos):
    app = make_app(com_port="AUTO")
    pos._list_serial_ports = lambda: _ports(("COM1", "Communications Port (COM1)"),
                                            ("COM5", "Nokia 2690 USB Modem (COM5)"))
    opened, log = [], []
    pos.serial.Serial = _nokia_modem_class(log, {"COM5"}, opened)
    _run_listener(app)
    assert "VF-CASH_026220926318" in {r[3] for r in app.rows_by_iid.values()}
    assert "COM5" in opened and "COM1" not in opened           # a modem-like port exists -> only that one is probed


def test_auto_port_probes_plain_ports_when_none_looks_like_a_modem(make_app, pos):
    app = make_app(com_port="AUTO")
    pos._list_serial_ports = lambda: _ports(("COM1", "Communications Port"), ("COM7", "USB Serial Port"))
    opened, log = [], []
    pos.serial.Serial = _nokia_modem_class(log, {"COM7"}, opened)
    assert pos.find_modem_port("9600", probe_timeout=0.2) == "COM7"


def test_auto_port_returns_none_when_nothing_answers(make_app, pos):
    pos._list_serial_ports = lambda: _ports(("COM1", "Communications Port"))
    pos.serial.Serial = _nokia_modem_class([], set())
    assert pos.find_modem_port(9600, probe_timeout=0.2) is None


def test_explicit_com_port_is_not_auto_detected(make_app, pos):
    app = make_app(com_port="COM9")
    pos._list_serial_ports = lambda: (_ for _ in ()).throw(AssertionError("must not scan"))
    opened = []
    pos.serial.Serial = _nokia_modem_class([], {"COM9"}, opened)
    _run_listener(app, 0.3)
    assert opened and set(opened) == {"COM9"}


# ---------------------------------------------------------------- Gammu driver (second modem backend)
GAMMU_BODY = VF_REAL_SMS_3.replace("\n", " ")
GAMMU_OUT = (
    'Location 1, folder "Inbox", SIM memory, Inbox folder\r\n'
    "SMS message\r\n"
    'SMSC number          : "+201000000000"\r\n'
    "Sent                 : Thu 10 Dec 2026 10:15:30 AM +0200\r\n"
    "Coding               : Default GSM alphabet (no compression)\r\n"
    'Remote number        : "Someone"\r\n'
    "Status               : Read\r\n"
    "\r\n"
    "old message already read\r\n"
    "\r\n"
    'Location 2, folder "Inbox", SIM memory, Inbox folder\r\n'
    "SMS message\r\n"
    "Coding               : Unicode (UCS2, no compression)\r\n"
    'Remote number        : "VF-Cash"\r\n'
    "Status               : UnRead\r\n"
    "\r\n"
    + GAMMU_BODY + "\r\n"
    "\r\n"
    "2 SMS parts in 2 SMS sequences\r\n"
)


def test_parse_gammu_sms_reads_sender_status_and_body(pos):
    msgs = pos.parse_gammu_sms(GAMMU_OUT)
    assert [(m["sender"], m["status"]) for m in msgs] == [("Someone", "Read"), ("VF-Cash", "UnRead")]
    assert msgs[1]["body"] == GAMMU_BODY                      # summary line is not part of the body
    assert msgs[1]["locations"] == ["2"] and msgs[0]["body"] == "old message already read"


def test_parse_gammu_sms_garbage_returns_empty(pos):
    assert pos.parse_gammu_sms("") == []
    assert pos.parse_gammu_sms("Something went wrong\nNo phone\n") == []


def _run_gammu_listener(app, pos, outputs, seconds=0.5):
    calls = []

    def fake(exe, cfg, args, timeout=60):
        calls.append((exe, list(args), open(cfg, encoding="ascii").read() if os.path.exists(cfg) else ""))
        out = outputs[min(len(calls) - 1, len(outputs) - 1)]
        return out if isinstance(out, tuple) else (0, out)
    pos._run_gammu = fake
    _run_listener(app, seconds)
    return calls


def test_gammu_listener_processes_only_unread_once_and_never_deletes(make_app, pos):
    app = make_app(modem_driver="Gammu", gammu_path="gammu.exe", gammu_connection="at", com_port="COM5",
                   delete_sim_sms=True)
    got = []
    real = app.process_sms
    app.process_sms = lambda s, m: (got.append((s, m)), real(s, m))
    calls = _run_gammu_listener(app, pos, [GAMMU_OUT])
    assert len(calls) >= 2                                      # polled repeatedly...
    assert [(s, m) for s, m in got] == [("VF-Cash", GAMMU_BODY)]  # ...but the SMS was processed exactly once
    assert "VF-CASH_026220926318" in {r[3] for r in app.rows_by_iid.values()}
    assert all(c[1][:1] == ["getallsms"] for c in calls)        # no deletesms: unverified output must not drive deletes
    assert calls[0][0] == "gammu.exe" and "port = com5:" in calls[0][2] and "connection = at" in calls[0][2]


def test_gammu_listener_survives_errors_and_unparseable_output(make_app, pos):
    app = make_app(modem_driver="gammu", com_port="COM5")
    app.process_sms = lambda s, m: (_ for _ in ()).throw(AssertionError("nothing to process"))
    calls = _run_gammu_listener(app, pos, [(1, "Error opening device"), (0, "garbage\nlines\n")], seconds=0.5)
    assert len(calls) >= 2


def test_gammu_auto_port_uses_detected_modem(make_app, pos):
    app = make_app(modem_driver="gammu", com_port="AUTO")
    pos._list_serial_ports = lambda: _ports(("COM1", "Communications Port"), ("COM5", "Nokia 2690 USB Modem"))
    pos.serial.Serial = _nokia_modem_class([], {"COM5"})
    calls = _run_gammu_listener(app, pos, [GAMMU_OUT])
    assert calls and "port = com5:" in calls[0][2]


def test_server_can_be_stopped_and_restarted(make_app):
    import json
    import urllib.error
    import urllib.request
    app = make_app()
    for _ in range(2):
        t = threading.Thread(target=app.start_android_listener, args=(threading.Event(),), daemon=True)
        t.start()
        time.sleep(0.5)
        try:
            req = urllib.request.Request("http://127.0.0.1:5099/vfcash", data=json.dumps({"key": "bad"}).encode(),
                                         headers={"Content-Type": "application/json"})
            try:
                urllib.request.urlopen(req)
                assert False, "expected 401"
            except urllib.error.HTTPError as e:
                assert e.code == 401
        finally:
            server, app.http_server = app.http_server, None
            if server is not None:
                threading.Thread(target=server.shutdown, daemon=True).start()
            t.join(5)
        assert not t.is_alive()


# ---------------------------------------------------------------- real-corpus classification, ledger sync & QR pairing
def test_english_received_egp_sms_parses_with_0020_prefix(pos):
    sms = (
        "Jan 17, 2025 2:06:12 PM: Received EGP200 from 00201000000001 "
        "to Mobile Account Number 1234. Ref: 009949743282 Available Balance: 227.10"
    )
    assert pos.classify_wallet_sms(sms) == "incoming"
    parsed = pos.parse_payment_sms(sms)
    assert parsed is not None
    assert parsed["amount_str"] == "200"
    assert parsed["sender_phone"] == "01000000001"
    assert parsed["raw_txn"] == "009949743282"
    assert parsed["balance_str"] == "227.10"
    assert parsed["has_balance"] is True


@pytest.mark.parametrize("non_sale_sms", [
    "تم دفع مبلغ 50جنية لMYFAWRY_BP. رصيد محفظتك الحالي 200.00 جنيه. رقم العملية 011122233344 تاريخ العملية 10-05-25 12:00",
    "تم استرجاع العملية رقم 012242225047 واسترداد مبلغ 195.50 جنيه من MYFAWRY BP رصيد محفظتك الحالي: 252.69",
    "تم تحويل 100 جنيه لرقم 01000000002 مصاريف الخدمة 1 جنيه رصيد حسابك فى فودافون كاش الحالي 899.00 جنيه رقم العملية 011122233345",
    "100 L.E were successfully transferred to 01000000002 the transfer fee is 1 LE, your current Vodafone Cash balance is 899.00 LE",
    "You have successfully recharged 20 LE to the balance of 01000000003; your current Vodafone Cash balance is 870.00 LE",
    "تم شحن رصيد موبايلك ب 14ج بنجاح وخصم 20ج من محفظتك شاملة الضريبة; رصيد محفظتك الحالي 850.00 جنيه. رقم العملية 011122233346",
    "تم سحب مبلغ 50.00 جنيه من محفظة فودافون كاش؛ رصيد حسابك الحالي 800.00 جنيه. تاريخ العملية 17-01-25 14:00؛ رقم العملية 011122233347",
    "الرقم السري المتغير هو 482910 يرجي العلم أن الرقم السري صالح للاستخدام لمرة واحدة فقط لمدة ربع ساعة.",
    "تم إيداع مبلغ 50.00 جنيه من محفظة فودافون كاش؛ رصيد حسابك الحالي 52.10 جنيه. تاريخ العملية 13-01-25 19:51؛ رقم العملية 009895517237",
    "تم إيداع 1.0 جنيه. رصيدك الحالي 148.01 جنيه. تاريخ العملية 11-04-25 16:45. رقم العملية 011254201597.",
])
def test_parse_payment_sms_rejects_outgoing_refunds_otps_and_non_sale_credits(pos, non_sale_sms):
    assert pos.parse_payment_sms(non_sale_sms) is None


@pytest.mark.parametrize("sms,expected", [
    ("تم استلام مبلغ 100 جنيه من رقم 01000000001 رصيدك الحالي 500 رقم العملية 011122233340", "incoming"),
    ("Jan 17, 2025 2:06:12 PM: Received EGP200 from 00201000000001 to Mobile Account Number 1234. Ref: 009949743282 Available Balance: 227.10", "incoming"),
    ("تم دفع مبلغ 50جنية لMYFAWRY_BP. رصيد محفظتك الحالي 200.00 جنيه. رقم العملية 011122233344", "debit"),
    ("تم تحويل 100 جنيه لرقم 01000000002 مصاريف الخدمة 1 جنيه رصيد حسابك فى فودافون كاش الحالي 899.00", "debit"),
    ("100 L.E were successfully transferred to 01000000002 the transfer fee is 1 LE, your current Vodafone Cash balance is 899.00 LE", "debit"),
    ("You have successfully recharged 20 LE to the balance of 01000000003; your current Vodafone Cash balance is 870.00 LE", "debit"),
    ("تم شحن رصيد موبايلك ب 14ج بنجاح وخصم 20ج من محفظتك شاملة الضريبة; رصيد محفظتك الحالي 850.00 جنيه.", "debit"),
    ("تم سحب مبلغ 50.00 جنيه من محفظة فودافون كاش؛ رصيد حسابك الحالي 800.00 جنيه.", "debit"),
    ("تم استرجاع العملية رقم 012242225047 واسترداد مبلغ 195.50 جنيه من MYFAWRY BP رصيد محفظتك الحالي: 252.69", "credit"),
    ("تم إيداع مبلغ 50.00 جنيه من محفظة فودافون كاش؛ رصيد حسابك الحالي 52.10 جنيه. رقم العملية 009895517237", "credit"),
    ("تم إيداع 1.0 جنيه. رصيدك الحالي 148.01 جنيه. تاريخ العملية 11-04-25 16:45. رقم العملية 011254201597.", "credit"),
    ("الرقم السري المتغير هو 482910 يرجي العلم أن الرقم السري صالح للاستخدام لمرة واحدة فقط", "otp"),
    ("OTP for your transaction is 123456 Please note that your OTP may be used once", "otp"),
    ("Your current Vodafone Cash balance is 594.04 LE. Trx date: 07-12-26 16:36 Trx ID: 026608947776.", "balance"),
    ("رصيد محفظتك الحالي 594.04 جنيه؛ تاريخ العملية 07-12-26 16:36 رقم العملية 026608947776", "balance"),
    ("Transaction failed due to insufficient balance in your Vodafone Cash account; your current balance is 5.00 LE.", "info"),
    ("لا يمكن إتمام العملية لعدم وجود رصيد كافي في حساب فودافون كاش؛ رصيد حسابك فى فودافون كاش الحالي 5.00 جنيه.", "info"),
    ("لتأكيد دفع مبلغ 50 جنيه لـ MYFAWRY_BP اطلب *9*1#", "info"),
])
def test_classify_wallet_sms_table(pos, sms, expected):
    assert pos.classify_wallet_sms(sms) == expected


def test_parse_wallet_ledger_sms_variants(pos):
    xfer = "تم تحويل 100 جنيه لرقم 01000000002 مصاريف الخدمة 1 جنيه رصيد حسابك فى فودافون كاش الحالي 899.00 جنيه رقم العملية 011122233345"
    p_xfer = pos.parse_wallet_ledger_sms(xfer)
    assert p_xfer is not None
    assert p_xfer["kind"] == "debit"
    assert p_xfer["amount"] == 100.0
    assert p_xfer["fee"] == 1.0
    assert p_xfer["balance"] == 899.0
    assert p_xfer["raw_txn"] == "011122233345"

    rech = "تم شحن رصيد موبايلك ب 14ج بنجاح وخصم 20ج من محفظتك شاملة الضريبة; رصيد محفظتك الحالي 850.00 جنيه. رقم العملية 011122233346"
    p_rech = pos.parse_wallet_ledger_sms(rech)
    assert p_rech is not None
    assert p_rech["kind"] == "debit"
    assert p_rech["amount"] == 20.0
    assert p_rech["fee"] == 0.0
    assert p_rech["balance"] == 850.0

    refund = "تم استرجاع العملية رقم 012242225047 واسترداد مبلغ 195.50 جنيه من MYFAWRY BP رصيد محفظتك الحالي: 252.69"
    p_ref = pos.parse_wallet_ledger_sms(refund)
    assert p_ref is not None
    assert p_ref["kind"] == "credit"
    assert p_ref["amount"] == 195.5
    assert p_ref["balance"] == 252.69


def test_ledger_sync_updates_baseline_only_when_chain_matches(make_app):
    app = make_app(track_ledger_balance=True)
    # 1. No baseline yet -> ledger debit must NOT invent a baseline
    debit_sms = "تم تحويل 100 جنيه لرقم 01000000002 مصاريف الخدمة 1 جنيه رصيد حسابك فى فودافون كاش الحالي 899.00 جنيه رقم العملية 019999000001"
    app.process_sms("VF-CASH", debit_sms)
    assert "VF-CASH" not in app.security_db["balances"]

    # 2. Establish baseline = 1000.0 via valid incoming sale
    app.security_db["balances"]["VF-CASH"] = 1000.0
    app.security_db["balance_seq"]["VF-CASH"] = 1

    # 3. Forged debit with wrong balance (500 instead of 899) leaves baseline untouched
    forged_debit = "تم تحويل 100 جنيه لرقم 01000000002 مصاريف الخدمة 1 جنيه رصيد حسابك فى فودافون كاش الحالي 500.00 جنيه رقم العملية 019999000002"
    app.process_sms("VF-CASH", forged_debit)
    assert app.security_db["balances"]["VF-CASH"] == 1000.0

    # 4. Valid debit (100 + fee 1 -> 899) syncs baseline to 899.0
    app.process_sms("VF-CASH", debit_sms)
    assert app.security_db["balances"]["VF-CASH"] == 899.0

    # 5. Next incoming payment (+50 -> 949) is OK (not REVIEW)
    next_sale = (
        "تم استلام مبلغ 50.00 جنيه من رقم 01000000001 المسجل بإسم Test Customer "
        "على رقم محفظتك 01000000099. رصيدك الحالي: 949.00 جنيه رقم العملية: 019999000003"
    )
    app.process_sms("VF-CASH", next_sale)
    rows = [r for r in app.rows_by_iid.values() if r[3] == "VF-CASH_019999000003"]
    assert len(rows) == 1
    assert rows[0][6] == "OK"


def test_build_qr_matrix_returns_square_bool_grid(pos):
    pytest.importorskip("qrcode")
    mat = pos.build_qr_matrix("ewpos://pair?url=http%3A%2F%2F192.168.1.5%3A5000%2Fvfcash&key=abc%2B123")
    assert mat is not None and len(mat) >= 21
    assert all(len(row) == len(mat) for row in mat)
    assert all(isinstance(cell, bool) for row in mat for cell in row)


def test_pairing_uri_round_trips_special_characters(make_app):
    from urllib.parse import parse_qs, urlsplit
    app = make_app(flask_port="5055", api_key="Ab-_12+3/=")
    uri = app.build_pairing_uri()
    assert uri.startswith("ewpos://pair?")
    parsed = urlsplit(uri)
    qs = parse_qs(parsed.query)
    assert qs["url"][0].endswith(":5055/vfcash")
    assert qs["key"][0] == "Ab-_12+3/="


def test_local_real_sms_corpus_if_present(pos):
    import re
    import xml.etree.ElementTree as ET
    root_dir = Path(__file__).resolve().parent.parent
    xml_files = sorted(root_dir.glob("sms-*.xml"))
    if not xml_files:
        pytest.skip("No local sms-*.xml corpus present (CI)")

    outgoing_head = re.compile(
        r"^(?:تم\s*دفع|تم\s*تحويل|تم\s*سحب|تم\s*شحن|استرجاع|.*transferred\s+to|.*recharged)",
        re.IGNORECASE,
    )
    incoming_head = re.compile(
        r"^(?:تم\s*استلام\s*مبلغ|[A-Z][a-z]{2}\s+\d{1,2},\s+\d{4}\s+\d{1,2}:\d{2}:\d{2}\s+[AP]M:\s*Received\s+EGP)",
        re.IGNORECASE,
    )
    for xf in xml_files:
        tree = ET.parse(str(xf))
        for sms in tree.getroot().iter("sms"):
            body = sms.get("body", "")
            norm_b = pos.normalize_sms_text(body).strip()
            kind = pos.classify_wallet_sms(body)
            parsed = pos.parse_payment_sms(body)
            if outgoing_head.search(norm_b[:90]):
                assert parsed is None, f"Outgoing SMS falsely accepted: {norm_b[:80]}"
            if incoming_head.search(norm_b) and pos._TXN_ID_RE.search(norm_b):
                assert parsed is not None, f"Incoming P2P SMS rejected: {norm_b[:80]}"
            if kind == "balance":
                matched_bal = None
                for rx in pos.BALANCE_RES:
                    m = rx.search(norm_b)
                    if m:
                        matched_bal = float(m.group(1).replace(",", ""))
                        break
                assert matched_bal is not None, f"Balance SMS failed BALANCE_RES: {norm_b[:100]}"


# ---------------------------------------------------------------- Arabic balance-inquiry SMS & Windows printer auto-detection
def test_arabic_balance_check_sms_verifies_review_and_refreshes_baseline(make_app, pos):
    verbatim = (
        "رصيد حسابك في فودافون كاش الحالي 38.04 جنيه.\n"
        "تاريخ العملية: 18:20 26-12-10\n"
        "رقم العملية: 026721403786.\n"
        "دلوقتي تقدر تتابع المتبقي من الحد اليومي والشهري لمحفظتك بسهولة من خلال:\n"
        "http://vf.eg/vfcash?id=WalletLimits"
    )
    assert pos.classify_wallet_sms(verbatim) == "balance"
    assert pos.parse_payment_sms(verbatim) is None

    raw_ts, dt_obj = pos.parse_balance_sms_timestamp(pos.normalize_sms_text(verbatim))
    assert raw_ts == "18:20 26-12-10"
    assert dt_obj == datetime(2026, 12, 10, 18, 20)

    raw_en, dt_en = pos.parse_balance_sms_timestamp("Your current Vodafone Cash balance is 594.04 LE. Trx date: 07-12-26 16:36")
    assert raw_en == "07-12-26 16:36"
    assert dt_en == datetime(2026, 12, 7, 16, 36)

    # End-to-end: pending REVIEW transaction with post-payment balance 38.04 gets auto-verified by fresh Arabic balance SMS
    app = make_app()
    app.security_db["seq"] = 1
    app.security_db["balances"]["VF-CASH"] = 100.0
    app.security_db["balance_seq"]["VF-CASH"] = 1
    sale_review = (
        "تم استلام مبلغ 10.00 جنيه من رقم 01000000001 المسجل بإسم Test Customer "
        "على رقم محفظتك 01000000099. رصيدك الحالي: 38.04 جنيه رقم العملية: 026721400001"
    )
    app.process_sms("VF-CASH", sale_review)
    assert statuses(app)["1"].startswith("REVIEW")

    # Stale Arabic balance SMS must be ignored
    stale_ar = (
        "رصيد حسابك في فودافون كاش الحالي 38.04 جنيه.\n"
        "تاريخ العملية: 18:20 20-01-01\n"
        "رقم العملية: 026721403785."
    )
    app.process_sms("VF-CASH", stale_ar)
    assert statuses(app)["1"].startswith("REVIEW")

    # Fresh Arabic balance SMS confirms the pending REVIEW sale and records durable replay key
    fresh_stamp = datetime.now().strftime("%H:%M %y-%m-%d")
    fresh_ar = (
        "رصيد حسابك في فودافون كاش الحالي 38.04 جنيه.\n"
        f"تاريخ العملية: {fresh_stamp}\n"
        "رقم العملية: 026721403786.\n"
        "دلوقتي تقدر تتابع المتبقي من الحد اليومي والشهري لمحفظتك بسهولة من خلال:\n"
        "http://vf.eg/vfcash?id=WalletLimits"
    )
    app.process_sms("VF-CASH", fresh_ar)
    assert statuses(app)["1"] == "OK (Verified by balance)"
    assert app.security_db["balances"]["VF-CASH"] == 38.04
    assert app._has_seen_txn_durable("BAL_VF-CASH_026721403786")

    # Baseline refresh when no pending REVIEW exists (after conflict window expires, using فى spelling without space)
    app.recent_balance_msgs.clear()
    refresh_ar = (
        "رصيد حسابك فى فودافون كاش الحالي120.50 جنيه؛ "
        f"تاريخ العملية {fresh_stamp} رقم العملية  .026721403799"
    )
    app.process_sms("VF-CASH", refresh_ar)
    assert app.security_db["balances"]["VF-CASH"] == 120.50
    assert app._has_seen_txn_durable("BAL_VF-CASH_026721403799")


def test_choose_best_printer_priority_and_excludes_virtual_and_offline(pos):
    virtual_only = [
        {"name": "Microsoft Print to PDF", "port": "PORTPROMPT:", "is_default": True, "is_offline": False, "is_virtual": True, "is_thermal": False, "is_connected": False},
        {"name": "HP LaserJet M101-M106", "port": "USB001", "is_default": False, "is_offline": True, "is_virtual": False, "is_thermal": False, "is_connected": False},
    ]
    assert pos.choose_best_printer(virtual_only, []) is None

    # Falls back to plugged-in raw USB POS device when no Windows spooler printer is connected
    usb_devs = [{"vid": "04b8", "pid": "0202", "name": "Epson TM-T20", "service": "winusb"}]
    usb_pick = pos.choose_best_printer(virtual_only, usb_devs, fallback_vid="04b8", fallback_pid="0202", usb_backend_available=True)
    assert usb_pick is not None and usb_pick["backend"] == "usb" and usb_pick["vid"] == "04b8"

    # Connected thermal Windows printer beats connected generic default office printer
    mixed = virtual_only + [
        {"name": "HP LaserJet Office", "port": "USB001", "is_default": True, "is_offline": False, "is_virtual": False, "is_thermal": False, "is_connected": True},
        {"name": "XP-80C POS Receipt", "port": "USB002", "is_default": False, "is_offline": False, "is_virtual": False, "is_thermal": True, "is_connected": True},
    ]
    best = pos.choose_best_printer(mixed, usb_devs)
    assert best["backend"] == "windows" and best["printer_name"] == "XP-80C POS Receipt"

    # Without thermal printer, picks connected default physical printer
    office_only = [p for p in mixed if not p["is_thermal"]]
    best_office = pos.choose_best_printer(office_only, [])
    assert best_office["backend"] == "windows" and best_office["printer_name"] == "HP LaserJet Office"


def test_build_escpos_raw_bytes_includes_arabic_reprint_and_cut(pos):
    parts = {
        "shop_name": "MY SHOP",
        "divider": "--------------------------------",
        "subtitle": "Cairo",
        "body_text": "Amount: 500.00 EGP\nName: سيد رمضان",
        "status_banner": "--- PAID ---",
        "footer": "Thank you",
    }
    raw_cut = pos.build_escpos_raw_bytes(parts, copies=1, is_reprint=True, do_cut=True)
    assert raw_cut.startswith(b"\x1b@")
    assert b"MY SHOP" in raw_cut
    assert b"*** REPRINT ***" in raw_cut
    assert b"\x1dV\x42\x00" in raw_cut

    raw_no_cut = pos.build_escpos_raw_bytes(parts, copies=2, is_reprint=False, do_cut=False)
    assert raw_no_cut.count(b"MY SHOP") == 2
    assert b"\x1dV\x42\x00" not in raw_no_cut


def test_print_receipt_auto_windows_raw_and_usb_routing(make_app, pos, monkeypatch):
    calls = []
    monkeypatch.setattr(pos, "print_windows_gdi", lambda name, parts, **kw: calls.append(("gdi", name, kw.get("width_cols"))))
    monkeypatch.setattr(pos, "print_windows_raw", lambda name, raw, **kw: calls.append(("raw", name, len(raw))))
    monkeypatch.setattr(
        pos,
        "scan_live_pnp_printers",
        lambda: ({"xp-80c"}, []),
    )
    monkeypatch.setattr(
        pos,
        "detect_windows_printers",
        lambda pnp=None: [
            {"name": "XP-80C", "port": "USB002", "is_default": False, "is_offline": False, "is_virtual": False, "is_thermal": True, "is_connected": True}
        ],
    )

    app = make_app(printer_mode="auto", printer_win_datatype="gdi", receipt_width="42")
    real_print = pos.EWalletsPOSApp.print_receipt.__get__(app, pos.EWalletsPOSApp)
    real_print("VF-CASH", 100.0, "01000000001", "VF-CASH_111111111", "2026-12-10", "18:00:00", False)
    assert calls[-1] == ("gdi", "XP-80C", 42)

    # Explicit Windows printer in RAW ESC/POS mode
    app.settings["printer_mode"] = "windows"
    app.settings["printer_name"] = "POS-58"
    app.settings["printer_win_datatype"] = "raw"
    real_print("VF-CASH", 100.0, "01000000001", "VF-CASH_111111112", "2026-12-10", "18:01:00", False)
    assert calls[-1][0] == "raw" and calls[-1][1] == "POS-58" and calls[-1][2] > 20

    # Direct USB mode routes to escpos Usb(vid, pid)
    usb_calls = []
    class FakeUsb:
        def __init__(self, vid, pid): usb_calls.append((hex(vid), hex(pid)))
        def set(self, **kw): pass
        def text(self, s): pass
        def cut(self): pass
        def close(self): pass
    monkeypatch.setattr(pos, "Usb", FakeUsb)
    app.settings["printer_mode"] = "usb"
    app.settings["printer_vid"] = "04b8"
    app.settings["printer_pid"] = "0202"
    real_print("VF-CASH", 100.0, "01000000001", "VF-CASH_111111113", "2026-12-10", "18:02:00", False)
    assert usb_calls == [("0x4b8", "0x202")]

    # Auto mode with no connected physical printers warns cleanly without raising
    monkeypatch.setattr(pos, "scan_live_pnp_printers", lambda: (set(), []))
    monkeypatch.setattr(pos, "detect_windows_printers", lambda pnp=None: [])
    app.settings["printer_mode"] = "auto"
    pos.messagebox.showwarning.reset_mock()
    real_print("VF-CASH", 100.0, "01000000001", "VF-CASH_111111114", "2026-12-10", "18:03:00", False)
    assert pos.messagebox.showwarning.called


def test_detect_windows_printers_live_on_windows(pos):
    import os
    if os.name != "nt":
        pytest.skip("Windows-only live winspool/setupapi smoke test")
    printers = pos.detect_windows_printers()
    assert isinstance(printers, list)
    for p in printers:
        assert {"name", "port", "is_default", "is_offline", "is_virtual", "is_thermal", "is_connected"} <= set(p.keys())
        if "print to pdf" in p["name"].lower():
            assert p["is_virtual"] is True
            assert p["is_connected"] is False


# ---------------------------------------------------------------- packaging & Python 3.8 grammar check
def test_selftest_passes_with_libraries_present(pos, monkeypatch):
    import sys
    from unittest.mock import MagicMock
    monkeypatch.setitem(sys.modules, "plyer.platforms.win.notification", MagicMock())
    assert pos.run_selftest() == 0


def test_python38_syntax_compatibility():
    root_dir = Path(__file__).resolve().parent.parent
    for py_file in [root_dir / "pos_app.py", root_dir / "tests" / "conftest.py", root_dir / "tests" / "test_core.py"]:
        src = py_file.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(py_file), feature_version=(3, 8))
        # Python 3.12+ permits backslashes inside f-string expressions even with feature_version=(3, 8) on some builds;
        # explicitly forbid JoinedStr FormattedValue spans or newer AST nodes like Match.
        for node in ast.walk(tree):
            assert node.__class__.__name__ != "Match", f"Python 3.10 match/case forbidden in {py_file}"


def test_gammu_rejects_config_injection_in_settings(make_app, pos):
    app = make_app(modem_driver="gammu", com_port="COM5", gammu_connection="at\nport = evil")
    calls = _run_gammu_listener(app, pos, [GAMMU_OUT], seconds=0.3)
    assert calls == []                                          # gammu is never started with a tampered config
