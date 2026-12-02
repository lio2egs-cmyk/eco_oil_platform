# -*- coding: utf-8 -*-
"""
סגירת חודש בריכוז האויל מול שינויים במסד (לימור 02/12/2026).

הבעיה: בגיליון חודש, חברת ההובלה (E), הכתובת (G) והחיוב (H) הן נוסחאות ששואלות את המסד
מחדש בכל רענון. לקוח שעבר מוביל בפברואר, או שם שתוקן במסד, משנה/מרוקן את ינואר.
הפתרון שלימור בחרה: ב-5 לחודש שאחרי, השורות של החודש שנגמר "ננעלות" — רק העמודות
A (מס' תעודה), B (קוד, מודפס על התעודה), E, G, H הופכות לערך קבוע. הגיליון לא מוגן,
אפשר להמשיך לערוך כל תא; משקלים (L, M) נשארים חיים; שורות השלד הריקות שומרות על
הנוסחאות, ולכן פריקה שנוספת בדיעבד מקבלת נתונים מהמסד ונסגרת בריצה הבאה.

ריצה: משימה מתוזמנת כל בוקר 06:30 במחשב של לימור (run.bat ב-C:\\eco_oil_portal\\rikuz_close).
  * חודש "מגיע לסגירה" מה-5 בחודש שאחריו, החל מ-START (דצמבר 2026).
  * אין שורה פתוחה בחודש שהגיע זמנו → יוצא בשקט (בלי אקסל, בלי מייל).
  * יש → בדיקת נעילה; הקובץ פתוח → מייל ל-office@ (פעם ביום) ונסיון שוב מחר.
  * אחרת: גיבוי ל-C: → אקסל נפרד (DispatchEx) → ערך = ערך בתאים האלה בלבד → שמירה →
    אימות מהדיסק: כל הערכים בגיליונות זהים לגיבוי, ואין יותר נוסחה בשורות שנסגרו → מייל קצר.
  * 2026 ינואר-נובמבר: רק בהרצה ידנית (--months), אחרי שלימור בודקת את השורות הריקות.

  py ecooil_rikuz_month_close.py                 ריצה רגילה (מה שהגיע זמנו)
  py ecooil_rikuz_month_close.py --dry-run       רק דוח, בלי לגעת
  py ecooil_rikuz_month_close.py --months 2026-01,2026-02   חודשים מסוימים (ידני)
  --file <path>  עבודה על עותק (בדיקות) · --no-mail
COM דרך py (פייתון הגלובלי), לא ה-venv.
"""
import argparse, datetime as dt, io, json, os, shutil, smtplib, sys, tempfile, threading, time
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr

sys.stdout.reconfigure(encoding="utf-8")

RIKUZ_BASE = r"Z:\Eco_General\ריכוז חודשי"
WORK = r"C:\eco_oil_portal\rikuz_close"
BACKUPS = os.path.join(WORK, "backups")
LOG = os.path.join(WORK, "close.log")
STATE = os.path.join(WORK, "_state.json")
ENV_FILE = r"C:\eco_oil_platform_git\.env"
OFFICE = "office@eco-oil.co.il"
HEB = ["ינואר", "פברואר", "מארס", "אפריל", "מאי", "יוני", "יולי", "אוגוסט", "ספטמבר", "אוקטובר", "נובמבר", "דצמבר"]
START = (2026, 12)          # החודש הראשון שנסגר אוטומטית
CLOSE_DAY = 5
FREEZE_COLS = "ABEGH"       # מס' תעודה, קוד, חברת ההובלה, כתובת, חיוב
DATA_COLS = "CDFI"          # שורה עם נתונים = תאריך / רכב / לקוח / סיווג
GUARD_SEC = 900

os.makedirs(BACKUPS, exist_ok=True)
_log = open(LOG, "a", encoding="utf-8")
def log(msg):
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    print(line, flush=True); _log.write(line + "\n"); _log.flush()


def rikuz_path(year):
    return os.path.join(RIKUZ_BASE, str(year), f"ריכוז{year}_pivot.xlsx")

def sheet_name(year, month):
    return f"{HEB[month - 1]}_{year % 100:02d}"

def close_date(year, month):
    y, m = (year + 1, 1) if month == 12 else (year, month + 1)
    return dt.date(y, m, CLOSE_DAY)

def due_months(today):
    out, y, m = [], START[0], START[1]
    while close_date(y, m) <= today:
        out.append((y, m))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def col_idx(c):
    return ord(c) - ord("A") + 1

def is_formula(v):
    return type(v).__name__ == "ArrayFormula" or (isinstance(v, str) and v.startswith("="))

def pending_rows(path, months):
    """{sheet: [rows with data whose A/B/E/G/H still hold a formula]} — קריאה בלבד (עותק זמני)."""
    import openpyxl
    tmp = os.path.join(tempfile.gettempdir(), f"rikuz_close_scan_{os.getpid()}.xlsx")
    shutil.copy2(path, tmp)
    try:
        wb = openpyxl.load_workbook(tmp, read_only=True)
        out = {}
        for (y, m) in months:
            sn = sheet_name(y, m)
            if sn not in wb.sheetnames:
                log(f"  {sn}: אין גיליון כזה בקובץ — מדלגים"); continue
            rows = []
            for r, row in enumerate(wb[sn].iter_rows(min_row=2, max_col=18, values_only=True), start=2):
                vals = {chr(ord("A") + i): v for i, v in enumerate(row)}
                if all(vals.get(c) in (None, "") for c in DATA_COLS):
                    continue
                if any(is_formula(vals.get(c)) for c in FREEZE_COLS):
                    rows.append(r)
            out[sn] = rows
        wb.close()
        return out
    finally:
        try: os.remove(tmp)
        except OSError: pass


def snapshot_values(path, sheets):
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    out = {}
    for sn in sheets:
        for r, row in enumerate(wb[sn].iter_rows(values_only=True), start=1):
            for c, v in enumerate(row, start=1):
                if v not in (None, ""):
                    out[(sn, r, c)] = v
    wb.close()
    return out


def locked(path):
    import ctypes
    from ctypes import wintypes
    GENERIC_READ, GENERIC_WRITE, FILE_SHARE_READ, OPEN_EXISTING = 0x80000000, 0x40000000, 1, 3
    h = ctypes.windll.kernel32.CreateFileW(path, GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ, None, OPEN_EXISTING, 0, None)
    if h == wintypes.HANDLE(-1).value or h == -1:
        return True
    ctypes.windll.kernel32.CloseHandle(h)
    return False


def com(fn, tries=60):
    import pywintypes
    for i in range(tries):
        try:
            return fn()
        except pywintypes.com_error as e:
            if e.args[0] in (-2147418111, -2147417846) and i < tries - 1:
                time.sleep(1); continue
            raise


def blocks(rows):
    """[2,3,4,7,8] → [(2,4),(7,8)]"""
    out = []
    for r in rows:
        if out and r == out[-1][1] + 1:
            out[-1] = (out[-1][0], r)
        else:
            out.append((r, r))
    return out


def freeze(path, todo):
    import win32com.client as win32, win32process, win32api, win32con
    xl = win32.DispatchEx("Excel.Application")
    xl.Visible = False; xl.DisplayAlerts = False; xl.AskToUpdateLinks = False
    _, pid = win32process.GetWindowThreadProcessId(xl.Hwnd)
    done = {"ok": False}
    def guard():
        t0 = time.time()
        while time.time() - t0 < GUARD_SEC:
            if done["ok"]: return
            time.sleep(1)
        log(f"GUARD: {GUARD_SEC}s — סוגרים את האקסל שלי (pid={pid}) בלי שמירה")
        try:
            h = win32api.OpenProcess(win32con.PROCESS_TERMINATE, False, pid); win32api.TerminateProcess(h, 1)
        except Exception as e:
            log(f"GUARD kill failed: {e}")
        os._exit(3)
    threading.Thread(target=guard, daemon=True).start()
    try:
        com(lambda: xl.Workbooks.Open(path, UpdateLinks=0, ReadOnly=False))
        wb = com(lambda: xl.ActiveWorkbook)
        if com(lambda: wb.ReadOnly):
            com(lambda: wb.Close(False)); raise RuntimeError("הקובץ נפתח לקריאה בלבד")
        for sn, rows in todo.items():
            ws = com(lambda: wb.Worksheets(sn))
            for c in FREEZE_COLS:
                for r1, r2 in blocks(rows):
                    rng = com(lambda: ws.Range(f"{c}{r1}:{c}{r2}"))
                    vals = com(lambda: rng.Value2)
                    com(lambda: setattr(rng, "Value2", vals))
            log(f"  {sn}: {len(rows)} שורות ננעלו")
        t = time.time(); com(lambda: wb.Save()); log(f"  saved in {time.time()-t:.0f}s")
        done["ok"] = True
        try:   # הקובץ כבר שמור; Close דרך dynamic dispatch נכשל לפעמים ('bool' not callable) — Quit סוגר בלי לשמור
            com(lambda: wb.Close(False))
        except Exception as e:
            log(f"  close note: {e} (נסגר ב-Quit)")
    finally:
        try: xl.Quit()
        except Exception: pass


# ------------------------------------------------------------------ mail ---
def load_env():
    env = {}
    if os.path.exists(ENV_FILE):
        for line in open(ENV_FILE, encoding="utf-8", errors="replace"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1); env[k.strip()] = v.strip().strip('"').strip("'")
    return env

def send_mail(subject, body):
    env = load_env()
    host, user, pw = env.get("MAIL_HOST"), env.get("MAIL_USERNAME"), env.get("MAIL_PASSWORD")
    from_addr = env.get("MAIL_FROM_ADDRESS") or user
    from_name = env.get("MAIL_FROM_NAME", "")
    if not (host and user and pw and from_addr):
        raise RuntimeError("mail channel not configured (MAIL_* in .env)")
    msg = MIMEText(body, "plain", "utf-8")
    msg["From"] = formataddr((str(Header(from_name, "utf-8")), from_addr)) if from_name else from_addr
    msg["To"] = OFFICE
    msg["Subject"] = Header(subject, "utf-8")
    with smtplib.SMTP(host, int(env.get("MAIL_PORT", "587")), timeout=30) as s:
        s.ehlo(); s.starttls(); s.ehlo(); s.login(user, pw)
        s.sendmail(from_addr, [OFFICE], msg.as_string())

def notify(subject, body, args, once_key=None):
    if args.no_mail or args.dry_run:
        log(f"  (בלי מייל) {subject}"); return
    state = {}
    if once_key:
        try: state = json.load(open(STATE, encoding="utf-8"))
        except Exception: state = {}
        if state.get(once_key) == str(dt.date.today()):
            log(f"  מייל '{once_key}' כבר נשלח היום"); return
    try:
        send_mail(subject, body); log(f"  mail sent: {subject}")
        if once_key:
            state[once_key] = str(dt.date.today()); json.dump(state, open(STATE, "w", encoding="utf-8"))
    except Exception as e:
        log(f"  MAIL FAILED: {e}")


# ------------------------------------------------------------------ main ---
def month_label(sn):
    h, yy = sn.split("_"); return f"{h} 20{yy}"

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-mail", action="store_true")
    ap.add_argument("--months", help="YYYY-MM,YYYY-MM (ידני)")
    ap.add_argument("--file", help="עבודה על עותק (בדיקות); כל החודשים חייבים להיות מאותה שנה")
    ap.add_argument("--today", help="YYYY-MM-DD (בדיקות)")
    args = ap.parse_args()
    today = dt.date.fromisoformat(args.today) if args.today else dt.date.today()

    if args.months:
        months = [tuple(int(x) for x in p.split("-")) for p in args.months.split(",")]
    else:
        months = due_months(today)
    log(f"=== run (today={today}, dry={args.dry_run}) months={[f'{y}-{m:02d}' for y, m in months]} ===")
    by_year = {}
    for y, m in months:
        by_year.setdefault(y, []).append((y, m))

    rc = 0
    for y, ms in sorted(by_year.items()):
        path = args.file or rikuz_path(y)
        if not os.path.exists(path):
            log(f"  {path}: הקובץ לא קיים"); rc = 1; continue
        pend = pending_rows(path, ms)
        todo = {sn: rows for sn, rows in pend.items() if rows}
        for sn, rows in pend.items():
            log(f"  {sn}: {len(rows)} שורות פתוחות")
        if not todo:
            continue
        if args.dry_run:
            continue
        if locked(path):
            log(f"  נעול: {path} פתוח אצל מישהו — מנסים שוב מחר")
            notify(f"סגירת חודש בריכוז נדחתה — הקובץ היה פתוח ({today:%d/%m})",
                   "שלום,\n\nבבוקר לא הצלחתי לנעול את " + ", ".join(month_label(s) for s in todo) +
                   f" בריכוז {y} מול שינויים במסד, כי הקובץ היה פתוח באקסל.\n"
                   "אין צורך לעשות כלום: הסגירה תנסה שוב מחר בבוקר. כדאי לסגור את הקובץ בסוף היום.\n",
                   args, once_key=f"locked-{y}")
            rc = 1; continue
        stamp = dt.datetime.now().strftime("%Y-%m-%d_%H%M%S")
        bak = os.path.join(BACKUPS, f"ריכוז{y}_BACKUP_pre_month_close_{stamp}.xlsx")
        shutil.copy2(path, bak); log(f"  backup: {bak}")
        sheets = list(pend.keys())
        before = snapshot_values(bak, sheets)
        mtime0 = os.path.getmtime(path)
        try:
            freeze(path, todo)
        except Exception as e:
            log(f"  FREEZE FAILED: {e}")
            notify(f"תקלה בסגירת חודש בריכוז {y}", f"הסגירה נכשלה: {e}\nהקובץ לא נשמר או נשמר חלקית; גיבוי: {bak}\n", args)
            rc = 2; continue
        # אימות מהדיסק
        problems = []
        if os.path.getmtime(path) == mtime0:
            problems.append("הקובץ בדיסק לא השתנה")
        after = snapshot_values(path, sheets)
        diff = [k for k in set(before) | set(after) if before.get(k) != after.get(k)]
        if diff:
            problems.append(f"{len(diff)} ערכים השתנו, למשל {sorted(diff)[:5]}")
        left = {sn: r for sn, r in pending_rows(path, [(y, HEB.index(sn.split('_')[0]) + 1) for sn in todo]).items() if r}
        if left:
            problems.append(f"נשארו נוסחאות בשורות שנסגרו: { {k: v[:5] for k, v in left.items()} }")
        if problems:
            log("  VERIFY FAILED: " + " | ".join(problems))
            notify(f"⚠ סגירת חודש בריכוז {y} — האימות נכשל",
                   "הסגירה רצה אבל הבדיקה שאחריה מצאה:\n- " + "\n- ".join(problems) +
                   f"\n\nגיבוי מלפני הסגירה: {bak}\n", args)
            rc = 2; continue
        n = sum(len(r) for r in todo.values())
        log(f"  VERIFY OK: {n} שורות, 0 ערכים שהשתנו")
        notify(f"ריכוז {y}: " + ", ".join(month_label(s) for s in todo) + " נסגר מול שינויים במסד",
               "שלום,\n\nהבוקר ננעלו מול שינויים במסד (חברת הובלה, כתובת, חיוב, מס' תעודה וקוד):\n" +
               "\n".join(f"- {month_label(s)}: {len(r)} שורות" for s, r in todo.items()) +
               "\n\nנבדק: אף ערך בגיליון לא השתנה. אפשר להמשיך לעבוד על הגיליונות כרגיל;"
               " שורה שתתווסף בדיעבד תינעל בבוקר שאחרי.\n"
               f"גיבוי מלפני הסגירה: {bak}\n", args)
    log(f"=== done rc={rc} ===")
    return rc


if __name__ == "__main__":
    sys.exit(main())
