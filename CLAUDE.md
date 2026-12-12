# Working rules for AI assistants (and humans) on this repo

Based on the four principles in [andrej-karpathy-skills](https://github.com/multica-ai/andrej-karpathy-skills)
(MIT), plus rules specific to this project. This code handles real money, so caution beats speed.

## 1. Think before coding
- Don't assume. If a request has two readings, say so and ask, or state the assumption you took.
- Say what a change could break before making it.

## 2. Simplicity first
- Minimum code that solves the request. No extra features, settings or abstractions "for later".

## 3. Surgical changes
- Touch only what the request needs. Match the existing style. Don't rewrite or reformat the rest.
- Mention unrelated problems you notice; don't fix them silently.
- **Start from the current `pos_app.py` in this repo.** Earlier hand-offs of this project kept losing fixes
  because each new version was built from an older copy.

## 4. Goal-driven execution
- Turn the task into a check you can run, then run it. For a bug: write the failing test first.
- `python -m pytest -q` must pass before you say a change is done (CI runs it on Python 3.8).

## Project rules
- **Target is Windows 7 -> Python 3.8.** No syntax newer than 3.8: no `match`, no `X | Y` types, no
  `str.removeprefix`, no backslash or nested same-quote inside an f-string `{...}`. Python 3.12+ accepts that
  last one, which hides the error locally and breaks the real build. Check with `python3.11 -m py_compile`.
- **Security rules are not optional.** Don't remove or weaken: the sender whitelist, replay protection, the
  per-wallet balance check, `REQUIRE_BALANCE`, the REVIEW flow, constant-time key comparison, the IP ban, the
  amount limit, or the file-permission lock-down. Any change in `process_sms`, approval or balance
  verification needs a test in `tests/test_core.py`.
- **One lock for shared state.** `security_db`, `sheets_queue` and the CSV are touched from several threads;
  use `self.state_lock`.
- **Never store the wallet PIN** anywhere (code, config, logs, UI). The only allowed use: the cashier types it in a masked prompt for one USSD balance check; it goes to the modem once, is wiped, and is never written to disk or logs (`ussd_balance`, `check_balance_ussd`).
- **Never commit secrets or runtime data** (`credentials.json`, `vfcash_config.json`, `security_db.json`,
  `*.csv`, `*.log`). `.gitignore` covers them; don't override it.
- No test of the real modem, printer or Windows 7 exists. Don't claim hardware behaviour was verified.
