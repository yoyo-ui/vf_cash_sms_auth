# Security notes

## What this program can and cannot prove
It reads an SMS and decides that a payment happened. **Nothing proves the SMS came from the wallet company
or that money arrived.** The checks below make forging harder; they do not make it impossible.

## Protections
- Only messages from a fixed list of sender names are read (`VF-CASH`, `ORANGE CASH`, ...). A normal phone
  number is ignored.
- A transaction ID is accepted once. Parallel duplicate requests are blocked by a lock.
- The balance in each payment SMS must continue the last known balance of *that wallet*; otherwise the payment
  is marked `REVIEW`, printed as "NEEDS REVIEW" and **not counted**. An SMS without a balance is also `REVIEW`
  (`REQUIRE_BALANCE`).
- A suspicious balance never becomes the new baseline until the cashier approves it.
- Webhook mode (Android): constant-time key comparison, random key per install, IP ban after 5 bad keys,
  amount limit, rejects non-JSON-object bodies. Prefer the USB modem mode: it has no network service.
- Sensitive files are restricted to the current Windows user (`icacls`); the CSV is rewritten atomically.

## Known residual risks
1. **Spoofed sender name.** A bulk-SMS service can send a message that shows as "VF-Cash". If the forger also
   knows the wallet's real balance, the fake payment looks consistent.
2. **Balance-reply confirmation.** A forged "your balance is X" reply can approve a forged payment. Turn on
   *"only after I press 'Expect balance check'"* and keep the auto-approve limit low. Two conflicting
   balance replies inside 3 minutes approve nothing.
3. **Cashier approval is a human decision.** Pressing Approve without checking the wallet defeats the control.
4. **Admin access to the PC** can read the config, `credentials.json` and the database.
5. The webhook, if used, is plain HTTP: use a private WPA2 network and never expose the port to the internet.

## Operating rules
- For large amounts, check the balance from the wallet itself (USSD or the official app) before handing over
  goods. Reconcile the CSV with the wallet statement every day.
- Keep `credentials.json` outside the repo and out of shared folders.

## Reporting a vulnerability
Open a private security advisory on the repository, or contact the maintainer directly. Please don't post
working forgery recipes in public issues.
