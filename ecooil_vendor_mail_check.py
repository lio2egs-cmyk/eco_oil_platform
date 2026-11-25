# -*- coding: utf-8 -*-
"""
Eco-Oil — weekly check of the system mail from Railway / Backblaze / Resend (25/11/2026).

Since 25/11 Gmail filters in office@ move these vendors' system mail straight into
the labels "Railway", "Backblaze", "Resend" (promotional mail goes to trash), so it
no longer shows in the inbox. Limor wants a fixed weekly look at them so nothing that
needs action is missed.

This script only COLLECTS: it reads the three labels read-only over IMAP (same app
password as the subscription-invoice script, SUBS_OFFICE_APP_PASSWORD in .env),
takes every message newer than the last check, and writes sender / date / subject /
plain-text body to one UTF-8 file for the Sunday scheduled Claude run to read and
summarize for Limor. Nothing is marked read, moved or deleted.

Usage:
    ecooil_vendor_mail_check.py               new mail since the last run, then remember it
    ecooil_vendor_mail_check.py --no-advance  same, but don't move the "last checked" mark
    ecooil_vendor_mail_check.py --days 30     ignore the mark, list the last 30 days
"""
import argparse
import email
import html
import imaplib
import json
import os
import re
import sys
from datetime import date, datetime, timedelta
from email.header import decode_header, make_header
from email.utils import parsedate_to_datetime

ENV_FILE = r"C:\eco_oil_platform_git\.env"
WORK_DIR = r"C:\eco_oil_portal\vendor_mail"
STATE = os.path.join(WORK_DIR, "state.json")
OUT = os.path.join(WORK_DIR, "latest.txt")
LOG_FILE = os.path.join(WORK_DIR, "log.txt")

IMAP_HOST = "imap.gmail.com"
USER = "office@eco-oil.co.il"
LABELS = ["Railway", "Backblaze", "Resend"]
FIRST_RUN_DAYS = 30
BODY_CHARS = 2500
IMAP_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def log(msg):
    os.makedirs(WORK_DIR, exist_ok=True)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n")


def load_env():
    env = {}
    with open(ENV_FILE, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def load_state():
    if os.path.exists(STATE):
        with open(STATE, encoding="utf-8") as f:
            return json.load(f)
    return {"labels": {}}


def save_state(state):
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE)


def hdr(msg, k):
    try:
        return str(make_header(decode_header(msg.get(k, ""))))
    except Exception:
        return msg.get(k, "")


def body_text(msg):
    """Plain-text part if there is one, else the HTML part stripped to text."""
    plain, htm = None, None
    for part in msg.walk():
        if part.get_content_maintype() == "multipart" or part.get_filename():
            continue
        try:
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        except Exception:
            continue
        if part.get_content_type() == "text/plain" and plain is None:
            plain = text
        elif part.get_content_type() == "text/html" and htm is None:
            htm = text
    if not plain and htm:
        t = re.sub(r"(?is)<(script|style).*?</\1>", " ", htm)
        t = re.sub(r"(?i)<br\s*/?>|</p>|</tr>|</div>", "\n", t)
        plain = html.unescape(re.sub(r"<[^>]+>", " ", t))
    plain = re.sub(r"[\u200b-\u200f\u034f\u00ad]", "", plain or "")
    plain = re.sub(r"[?&]utm_[^\s)\]]*", "", plain)   # tracking tails make the links unreadable
    plain = re.sub(r"[ \t]+", " ", plain)
    plain = re.sub(r"\n\s*\n+", "\n", plain).strip()
    return plain[:BODY_CHARS] + (" …[קוצר]" if len(plain) > BODY_CHARS else "")


def attachments(msg):
    return [hdr_name for hdr_name in (p.get_filename() for p in msg.walk()) if hdr_name]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-advance", action="store_true")
    ap.add_argument("--days", type=int)
    args = ap.parse_args()

    os.makedirs(WORK_DIR, exist_ok=True)
    state = load_state()
    pw = load_env().get("SUBS_OFFICE_APP_PASSWORD")
    if not pw:
        raise SystemExit("SUBS_OFFICE_APP_PASSWORD missing in .env")

    m = imaplib.IMAP4_SSL(IMAP_HOST, 993, timeout=60)
    m.login(USER, pw)
    found, lines = [], []
    try:
        for label in LABELS:
            typ, _ = m.select(f'"{label}"', readonly=True)
            if typ != "OK":
                lines.append(f"!! התווית {label} לא נמצאה בתיבה")
                continue
            uidvalidity = m.response("UIDVALIDITY")[1][0].decode()
            st = state["labels"].get(label, {})
            last_uid = st.get("last_uid", 0) if st.get("uidvalidity") == uidvalidity else 0
            if args.days or not last_uid:
                since = date.today() - timedelta(days=args.days or FIRST_RUN_DAYS)
                crit = f"SINCE {since.day:02d}-{IMAP_MONTHS[since.month - 1]}-{since.year}"
            else:
                crit = f"UID {last_uid + 1}:*"
            typ, data = m.uid("search", None, crit)
            uids = [int(u) for u in data[0].split()] if data and data[0] else []
            if crit.startswith("UID"):
                uids = [u for u in uids if u > last_uid]   # "N:*" always returns the newest one
            max_uid = max(uids + [last_uid])
            if not last_uid:
                # first run: older mail outside the window counts as already seen
                typ, alld = m.uid("search", None, "ALL")
                max_uid = max([int(u) for u in alld[0].split()] + [max_uid]) if alld and alld[0] else max_uid
            for uid in uids:
                typ, msgdata = m.uid("fetch", str(uid), "(BODY.PEEK[])")
                raw = next((p[1] for p in msgdata if isinstance(p, tuple)), None)
                if not raw:
                    continue
                msg = email.message_from_bytes(raw)
                try:
                    when = parsedate_to_datetime(msg.get("Date")).astimezone()
                except Exception:
                    when = None
                found.append((when or datetime.min.astimezone(), label, msg))
            if not args.no_advance and not args.days:
                state["labels"][label] = {"uidvalidity": uidvalidity, "last_uid": max_uid}
    finally:
        try:
            m.logout()
        except Exception:
            pass

    found.sort(key=lambda x: x[0])
    prev = state.get("last_run")
    head = [f"בדיקת מיילי מערכת — Railway / Backblaze / Resend — {datetime.now():%d/%m/%Y %H:%M}",
            f"בדיקה קודמת: {prev or 'אין (ריצה ראשונה: 30 הימים האחרונים)'}",
            f"נמצאו {len(found)} מיילים חדשים", "=" * 60]
    for when, label, msg in found:
        lines += [f"[{label}] {when:%d/%m/%Y %H:%M}",
                  f"מאת: {hdr(msg, 'From')}",
                  f"נושא: {hdr(msg, 'Subject')}"]
        att = attachments(msg)
        if att:
            lines.append("קבצים מצורפים: " + ", ".join(att))
        lines += ["תוכן:", body_text(msg), "-" * 60]
    with open(OUT, "w", encoding="utf-8") as f:
        f.write("\n".join(head + lines) + "\n")

    if not args.no_advance and not args.days:
        state["last_run"] = f"{datetime.now():%d/%m/%Y %H:%M}"
        save_state(state)
    log(f"ok: {len(found)} new; advance={not args.no_advance and not args.days}")
    print(f"{len(found)} new -> {OUT}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"FAILED: {e!r}")
        raise
