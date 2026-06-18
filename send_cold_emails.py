#!/usr/bin/env python3
"""
Send cold emails from cold_emails/*.txt via Gmail/Workspace SMTP.

Each .txt file format:
    To: someone@example.com
    Subject: ...
    <blank line>
    <body...>

Safe-by-default: throttled, resumable, dedup'd. Reads the App Password from the
GMAIL_APP_PASSWORD environment variable (never hardcode it).

Usage:
    export GMAIL_APP_PASSWORD='xxxxxxxxxxxxxxxx'
    # 1) See what WOULD be sent, no SMTP connection:
    python3 send_cold_emails.py --dry-run
    # 2) Send a small test batch first:
    python3 send_cold_emails.py --limit 3
    # 3) Daily batch:
    python3 send_cold_emails.py --limit 40
"""

import argparse
import csv
import os
import random
import smtplib
import ssl
import sys
import time
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path

# ---- Identity / server -------------------------------------------------------
FROM_NAME = "Volkan Uludağ"
FROM_ADDR = "support@rankpilotai.com"
REPLY_TO = "support@rankpilotai.com"
SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 587

# ---- CAN-SPAM footer ---------------------------------------------------------
# Required for US commercial email: a physical postal address + an opt-out.
# Set ADD_FOOTER = False to send bodies exactly as written. Fill POSTAL_ADDRESS.
ADD_FOOTER = True
# Optional. Leave as "" to ship with the opt-out line only (no street address).
POSTAL_ADDRESS = ""
FOOTER_TEMPLATE = (
    "\n\n---\n"
    "{address}"
    "You received this because you're listed as a contact for your "
    "organization's website. To stop receiving these, reply with \"unsubscribe\" "
    "and we'll remove you immediately.\n"
)

# ---- Paths -------------------------------------------------------------------
# DATA_DIR holds cold_emails/, sent_log.csv and (locally) .smtp_pass. In CI the
# data lives in a separate private repo checkout, pointed at via the DATA_DIR env.
ROOT = Path(os.environ.get("DATA_DIR") or Path(__file__).resolve().parent).resolve()
EMAIL_DIR = ROOT / "cold_emails"
SENT_LOG = ROOT / "sent_log.csv"


def parse_email_file(path: Path):
    """Return (to, subject, body) from a .txt file, or None if malformed."""
    raw = path.read_text(encoding="utf-8")
    lines = raw.splitlines()
    to = subject = None
    body_start = 0
    for i, line in enumerate(lines):
        low = line.lower()
        if low.startswith("to:"):
            to = line.split(":", 1)[1].strip()
        elif low.startswith("subject:"):
            subject = line.split(":", 1)[1].strip()
        elif line.strip() == "" and to and subject:
            body_start = i + 1
            break
    if not to or not subject:
        return None
    body = "\n".join(lines[body_start:]).strip("\n")
    return to, subject, body


def load_sent():
    """Set of recipient emails already sent (status==sent)."""
    sent = set()
    if SENT_LOG.exists():
        with SENT_LOG.open(newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                if row.get("status") == "sent":
                    sent.add(row["email"].strip().lower())
    return sent


def log_result(file, email, subject, status, detail=""):
    new = not SENT_LOG.exists()
    with SENT_LOG.open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["timestamp", "file", "email", "subject", "status", "detail"])
        w.writerow([
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
            file, email, subject, status, detail,
        ])


def build_message(to, subject, body):
    if ADD_FOOTER:
        addr = (POSTAL_ADDRESS.strip() + "\n") if POSTAL_ADDRESS.strip() else ""
        body = body + FOOTER_TEMPLATE.format(address=addr)
    msg = EmailMessage()
    msg["From"] = f"{FROM_NAME} <{FROM_ADDR}>"
    msg["To"] = to
    msg["Reply-To"] = REPLY_TO
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain="rankpilotai.com")
    msg.set_content(body)
    return msg


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="Parse + preview, no send.")
    ap.add_argument("--limit", type=int, default=40, help="Max emails this run.")
    ap.add_argument("--delay-min", type=int, default=60, help="Min seconds between sends.")
    ap.add_argument("--delay-max", type=int, default=180, help="Max seconds between sends.")
    args = ap.parse_args()

    files = sorted(EMAIL_DIR.glob("*.txt"))
    if not files:
        sys.exit(f"No .txt files in {EMAIL_DIR}")

    sent = load_sent()

    password = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    pass_file = ROOT / ".smtp_pass"
    if not password and pass_file.exists():
        password = pass_file.read_text(encoding="utf-8").strip()
    password = password.replace(" ", "")
    if not args.dry_run and not password:
        sys.exit(f"No password. Put the 16-char App Password in {pass_file} "
                 "or set GMAIL_APP_PASSWORD.")

    # Build the work list (skip malformed + already-sent).
    queue = []
    skipped = 0
    for path in files:
        parsed = parse_email_file(path)
        if not parsed:
            print(f"  ! malformed, skipping: {path.name}")
            continue
        to, subject, body = parsed
        if to.lower() in sent:
            skipped += 1
            continue
        queue.append((path, to, subject, body))

    print(f"{len(files)} files | already sent: {skipped} | remaining: {len(queue)}")
    queue = queue[: args.limit]
    print(f"This run: {len(queue)} (limit {args.limit})\n")

    if args.dry_run:
        for path, to, subject, body in queue:
            print(f"[DRY] -> {to} | {subject} | {path.name}")
        print(f"\nDry run only. {len(queue)} would be sent.")
        return

    try:
        import certifi
        ctx = ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        ctx = ssl.create_default_context()
    server = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30)
    server.starttls(context=ctx)
    server.login(FROM_ADDR, password)
    print(f"Connected as {FROM_ADDR}\n")

    sent_count = 0
    try:
        for idx, (path, to, subject, body) in enumerate(queue):
            try:
                server.send_message(build_message(to, subject, body))
                log_result(path.name, to, subject, "sent")
                sent_count += 1
                print(f"  [{sent_count}/{len(queue)}] sent -> {to}")
            except Exception as e:
                log_result(path.name, to, subject, "error", str(e))
                print(f"  ! error -> {to}: {e}")
            if idx < len(queue) - 1:
                d = random.randint(args.delay_min, args.delay_max)
                print(f"      waiting {d}s...")
                time.sleep(d)
    finally:
        server.quit()

    print(f"\nDone. Sent {sent_count} this run. Log: {SENT_LOG}")


if __name__ == "__main__":
    main()
