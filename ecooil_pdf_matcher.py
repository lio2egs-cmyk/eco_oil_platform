# -*- coding: utf-8 -*-
"""
Eco-Oil PDF matcher — links every synced unload event (EcoOilUnloadEvent)
to its filed certificate PDF. Read-only on Z:; writes only pdf_path in the
local dev DB + a styled completion-list Excel for the leftovers.

Routing rule (Limor 2026-07-13): the PDF is filed under the BILLED party's
folder (direct customer → their לקוחות folder; transporter's own business →
the transporter's מובילים folder). We therefore score folder-owner matches
billed-first, then customer, then transporter.
"""
import os, io, re, unicodedata
from collections import defaultdict
from datetime import date

os.environ.pop("DATABASE_URL", None)

from src.app import create_app
from src.app.db import db, EcoOilUnloadEvent

YEARS = tuple(range(2024, date.today().year + 2))   # כולל השנה הבאה (02/12/2026: נוסף 2027)
TREES = [(r"Z:\Eco_General\מובילים", "transporter"),
         (r"Z:\Eco_General\לקוחות", "customer")]
OUT_XLSX = r"C:\eco_oil_portal\השלמת התאמות - אישורי פריקה.xlsx"

# קוד האישור בסוף שם הקובץ + מספור-יום אופציונלי: ..._AUG045801.pdf / ..._AUG045801_2.pdf
CODE_RE = re.compile(r"_([A-Z]{3}\d{6})(?:_(\d))?\.pdf$", re.I)
code_index = {}

FNAME_RE = re.compile(
    r"^(?:\d{1,3}_)?"                                  # optional leading serial
    r"(?P<stream>[^_]+)"
    r"(?:_(?!\d)[^_]+)?"                               # optional variant segment (e.g. 'שלוח אקו')
    r"_(?P<d>\d{1,2})\.(?P<m>\d{1,2})(?:\.(?P<y>\d{2,4}))?"
    r"(?:_(?P<name>.+))?"                              # customer part optional
    r"\.pdf$", re.I)

# ---------- name normalization ----------
STOP = {"בעמ", "בע", "מ", "חברה", "לישראל", "ישראל", "והשקעות", "בעימ"}

def norm(s):
    if not s:
        return ""
    s = str(s)
    s = s.replace('"', "").replace("'", "").replace("_", " ").replace("-", " ")
    s = re.sub(r"בע\s*מ", " ", s)
    s = re.sub(r"[^\w\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s

def tokens(s):
    return {t for t in norm(s).split() if t not in STOP}

def name_score(a, b):
    ta, tb = tokens(a), tokens(b)
    if not ta or not tb:
        return 0.0
    inter = ta & tb
    if inter:
        return len(inter) / min(len(ta), len(tb))
    na, nb = norm(a).replace(" ", ""), norm(b).replace(" ", "")
    if na and nb and (na in nb or nb in na):
        return 0.6
    return 0.0

# ---------- legacy billed-name aliases ----------
# Shared with the manifest matcher via ecooil_pdf_matcher_aliases.py — keep the
# module as the single source of truth; the inline dict below is superseded.
from ecooil_pdf_matcher_aliases import LEGACY_BILLED_ALIASES  # noqa: F811

_UNUSED_LEGACY = {
    'עידן שאיבות בע"מ': ['עידן שאיבות'],
    'ר.מ. שאיבות': ['ר.מ שאיבות בע"מ', 'ר.מ שאיבות'],
    'מיקוש שאיבות': ['מיקוש שאיבות בע"מ'],
    'א.מ. שאיבות': ['א.מ שאיבות בע"מ'],
    'ש.מ.ע שאיבות': ['ש.מ.ע שאיבות בע"מ'],
    'ורידיס בע"מ': ['ורידיס'],
    'מאסטר הצפון שירותי ביובית בע"מ': ['מאסטר הצפון-שירותי ביובית בע"מ'],
    'גרין סאן שירותי ביובית בע"מ': ['גרין סאן שירותי ביובית'],
    'טמבור בע"מ - עכו דרום': ['טמבור בע"מ, עכו דרום'],
    'טמבור בע"מ - אתר אסקר': ['טמבור בע"מ, אתר אסקר'],
    'אביר מחזור בע"מ': ['אביר מחזור'],
    'ביובית סאבו בע"מ': ['ביובית סאבו'],
    'אור ברקן בע"מ': ['אור ברקן'],
    'א.ש. תעשיות אקולוגיה בע"מ': ['א.ש תעשיות אקולוגיה בע"מ'],
    'מליסרון, קריון': ['מליסרון - קריון'],
    'עלה - גדות מסופים לכימיקלים בע"מ': ['עלה שירותי אקולוגיה בע"מ',
                                          'עלה שירותי אקולוגיה',
                                          'עלה שרותי אקולוגיה',
                                          'גדות מסופים לכימיקלים בע"מ (עלה)'],
    'לאור הנדסה ואחזקה תעשייתית בע"מ': ['לאור הנדסה בע"מ', 'לאור הנדסה'],
    'אורות פנינה - תחנת כח חגית מזרח': ['אורות פנינה-תחנת כח חגית מזרח'],
    'א.ע ביובית הצפון בע"מ': ['א.ע. ביובית הצפון בע"מ'],
    'ארדן שנאים (קבוצת ניסקו בע"מ)': ['ארדן שנאים, קבוצת ניסקו בע"מ'],
    'איטונג בע"מ, פרדס חנה': ['איטונג בע"מ - פרדס חנה'],
    'תעשיות בית-אל זכרון יעקב בע"מ, אתר שח"ק': ['תעשיות בית אל - שח"ק',
                                                 'תעשיות בית-אל - שח"ק'],
    'O.P.C אנרגיה בע"מ - תחנת כח': ['O.P.C חדרה בע"מ - תחנת כוח',
                                     'OPC חדרה-תחנת כוח'],
    'ישראל בנקר עיבוד שבבי מדוייק בע"מ': ['ישראל בנקר-עיבוד שבבי מדוייק בע"מ'],
    'מ. מסרי לעסקים בע"מ': ['מ.מסרי לעסקים בע"מ'],
    'נילית בע"מ': ['נילית  בע"מ'],
    'אל חי עיבוד שבבי בע"מ': ['אל-חי עיבוד שבבי בע"מ'],
    'אביר מחזור בע"מ (א.מ.י מערכות משולבות בע"מ)': [
        'אביר מחזור (א.מ.י מערכות משולבות בע"מ)',
        'אביר מחזור, א.מ.י מערכות משולבות בע"מ',
        'אביר מחזור, א.מ.י. מערכות משולבות בע"מ'],
    'לאור הנדסה ואחזקה תעשייתית בע"מ (סולבר מוצרי חלבון בע"מ)': [
        'לאור הנדסה בע"מ (סולבר מוצרי חלבון בע"מ)',
        'לאור הנדסה (סולבר מוצרי חלבון בע"מ)'],
    'אביר מחזור בע"מ (מכשירי ייצור בע"מ זינגפר)': [
        'אביר מחזור (מכשירי ייצור בע"מ זינגפר)',
        'אביר מחזור, מכשירי ייצור בע"מ זינגפר'],
    'אביר מחזור בע"מ (תלעד שבב בע"מ)': [
        'אביר מחזור (תלעד שבב בע"מ)'],
    'ש.צ.פ. מוצרי אריזה מתקדמים בע"מ': ['ש.צ.פ מוצרי אריזה מתקדמים בע"מ'],
    'צ. כץ קבלני שאיבה וקידוחים בע"מ': ['צ. כץ קבלני שאיבה בע"מ'],
    'גדות אחסון ושינוע שותפות מוגבלת בע"מ': ['גדות אחסון ושינוע'],
}

def billed_variants(billed):
    """Current billed name + its legacy spellings (for folder/filename scoring)."""
    if not billed:
        return []
    return [billed] + LEGACY_BILLED_ALIASES.get(billed, [])

BASE_STREAMS = ["מי שטיפה", "מינרלי", "אמולסיה", "מזוט", "חומצה", "בסיס",
                "צמחי", "סניטרי", "רכז שפכים"]
FIX = {"מנרלי": "מינרלי", "מנירלי": "מינרלי", "רכז": "רכז שפכים"}

def base_stream(s):
    if not s:
        return None
    n = norm(s)
    n = FIX.get(n, n)
    for b in BASE_STREAMS:
        if n.startswith(norm(b)) or norm(b) in n:
            return b
    return n or None

def month_num(folder):
    m = re.match(r"(\d{1,2})", folder.strip())
    return int(m.group(1)) if m else None

# ---------- 1. index every filed certificate PDF ----------
# Full walk per owner: certificates live in many layouts (year/month, אישורים/year,
# sub-entity folders per site, loose files under a year folder). Month+day come
# from the FILENAME; the year from the filename if present, else the nearest
# year folder on the path. Sub-folders on the way (e.g. a group's site name)
# join the owner for scoring.
# key: (year, month, day, base_stream) -> list of pdf records
index = defaultdict(list)
n_files = 0
YEAR_NAMES = {str(y) for y in YEARS}
SKIP_PARTS = {"אישורים", "ישן"}

def scan_owner(base, owner):
    global n_files
    for dirpath, dirnames, filenames in os.walk(base):
        rel = os.path.relpath(dirpath, base)
        parts = [] if rel == "." else rel.split(os.sep)
        if any("מלווה" in p for p in parts):
            continue
        # חוק לימור 06/08/2026: תיקיית "איציק" (אצל שמואל את שיטרית) חסומה
        # לעולמים — לא נסרקת, לא מותאמת, לא עולה לענן.
        if any(p.strip() == "איציק" for p in parts):
            continue
        year_on_path = next((int(p) for p in parts if p in YEAR_NAMES), None)
        # sub-entity names = path parts that are not year/month/bookkeeping folders
        subs = [p for p in parts
                if p not in YEAR_NAMES and p not in SKIP_PARTS
                and not re.fullmatch(r"\d{1,2}([\./]\d{2,4})?", p)]
        owner_full = " ".join([owner] + subs)
        for f in filenames:
            if not f.lower().endswith(".pdf"):
                continue
            if "מלווה" in f or "שקילה" in f:
                continue
            m = FNAME_RE.match(f)
            if not m:
                continue
            d, mo = int(m["d"]), int(m["m"])
            if not (1 <= d <= 31 and 1 <= mo <= 12):
                continue
            y = None
            if m["y"]:
                yy = int(m["y"])
                y = yy + 2000 if yy < 100 else yy
            if y is None:
                y = year_on_path
            if y is None or y not in YEARS:
                continue
            # חוק לימור 14/09/2026: קוד האישור (AUG045801) שבשם הקובץ הוא
            # הזיהוי המוחלט של השורה; הספרה אחריו (_2, _3) היא המספור שלה
            # לפינויים חוזרים באותו יום — אותה ספרה על הטופס המלווה המשויך.
            cm = CODE_RE.search(f)
            rec = {"path": os.path.join(dirpath, f), "owner": owner_full,
                   "name": m["name"], "stream": base_stream(m["stream"]),
                   "code": cm.group(1).upper() if cm else None,
                   "used": False}
            index[(y, mo, d, rec["stream"])].append(rec)
            if rec["code"]:
                # מפתח = (שנה, קוד): הקוד (חודש+יום+4 ספרות) חוזר בשנים שונות
                code_index.setdefault((y, rec["code"]), []).append(rec)
            n_files += 1

for tree, kind in TREES:
    for owner in os.listdir(tree):
        p = os.path.join(tree, owner)
        if os.path.isdir(p):
            scan_owner(p, owner)

# ---------- 2. match every event ----------
app = create_app()
log = io.StringIO()
with app.app_context():
    events = (EcoOilUnloadEvent.query
              .filter(EcoOilUnloadEvent.event_date.isnot(None))
              .order_by(EcoOilUnloadEvent.event_date, EcoOilUnloadEvent.serial)
              .all())
    log.write(f"events: {len(events)} | indexed PDFs: {n_files}\n")

    def owner_score(rec, ev):
        s = 0.0
        for b in billed_variants(ev.billed_to):
            s = max(s, name_score(rec["owner"], b) * 1.2)  # billed first
        if ev.customer:
            s = max(s, name_score(rec["owner"], ev.customer))
        if ev.transporter:
            s = max(s, name_score(rec["owner"], ev.transporter) * 0.9)
        return s

    def pair_score(rec, ev, ev_code):
        """כללי הקבלה של התאמה (לא השתנו): None = הקובץ אינו מועמד לשורה."""
        # קובץ עם קוד של שורה אחרת לעולם לא מוצמד לשורה עם קוד משלה
        if ev_code and rec["code"] and rec["code"] != ev_code:
            return None
        osc = owner_score(rec, ev)
        if osc < 0.5:
            return None
        if rec["name"]:
            nsc = max([name_score(rec["name"], ev.customer or "")] +
                      [name_score(rec["name"], b)
                       for b in billed_variants(ev.billed_to)])
            # weak/internal filename (e.g. 'קוביות', 'בריכה צפונית_160') is fine
            # when the file sits in the billed party's own folder on the right
            # day+stream — that is already strong evidence.
            if nsc < 0.4 and osc < 1.0:
                return None
        else:
            # no customer in the filename (older style) — trust a strong owner match
            if osc < 0.7:
                return None
            nsc = 0.0
        return osc + nsc

    matched = 0
    by_code = 0
    code_conflicts = []   # שורה עם קוד שקובץ הקוד שלה כבר נלקח / כפול
    unmatched = []
    assigned = {}         # ev.id -> rec
    rest = []             # שורות שלא נסגרו לפי קוד
    for ev in events:
        d = ev.event_date
        ev_code = (ev.code or "").strip().upper() or None
        # שלב א — התאמה מוחלטת לפי קוד (חוק לימור 14/09/2026): קובץ שנושא את
        # קוד השורה הוא שלה, בלי ניקוד ובלי ניחוש. פותר את ההחלפה בין שני
        # פינויים של אותו לקוח/זרם/יום (ישקר 04/08, 26/08, 27/08 ועוד).
        if ev_code and (d.year, ev_code) in code_index:
            free = [r for r in code_index[(d.year, ev_code)] if not r["used"]]
            if len(free) == 1:
                free[0]["used"] = True
                assigned[ev.id] = free[0]
                by_code += 1
                continue
            code_conflicts.append((ev, [r["path"] for r in code_index[(d.year, ev_code)]]))
        rest.append((ev, ev_code))

    # שלב ב — כל השורות והקבצים של אותו יום+זרם נשקלים יחד, וההתאמה החזקה
    # נסגרת קודם (לימור 06/12/2026, מקרה טק ג'ט / טורבין ג'ט). עד אז כל שורה
    # לקחה לפי הסדר את הקובץ הטוב ביותר שנשאר, וכך שורת טק ג'ט "חטפה" את
    # 'מינרלי_4.8_טורבין ג'ט.pdf' (אותו מוביל + המילה ג'ט) לפני שהגיע תורה של
    # שורת טורבין ג'ט; האישור של טק ג'ט עצמה נשאר בלי שורה. בדיקה על יבש
    # 06/12: 171 שורות מתוך 10,658 קיבלו קובץ אחר. הדירוג, מעל ניקוד הקבלה:
    #   + שם הלקוח שבשם הקובץ זהה לשם הלקוח בשורה (ולא רק מילה משותפת);
    #   + הזרם שבשם הקובץ זהה לזרם השורה ('מי שטיפה-בוצה' מול 'מי שטיפה');
    #   שוויון מלא → לפי סדר השורות והקבצים, כמו קודם (הקורא מאפס את
    #   pdf_path בכל ריצה, ולכן אין להישען על ההצמדה הקודמת).
    groups = defaultdict(list)
    for n, (ev, ev_code) in enumerate(rest):
        d = ev.event_date
        groups[(d.year, d.month, d.day, base_stream(ev.stream))].append((n, ev, ev_code))
    for key, evs in groups.items():
        pairs = []
        # הזרם מכריע רק כשהוא מבדיל בין שורות היום (למשל 'מי שטיפה' מול
        # 'מי שטיפה-בוצה'). כשכל השורות באותו זרם בדיוק אין בו מידע, והסדר
        # הקודם (שורה ראשונה ← קובץ ראשון) נשמר.
        stream_tells = len({frozenset(tokens(ev.stream or "")) for _, ev, _ in evs}) > 1
        for n, ev, ev_code in evs:
            for k, rec in enumerate(index.get(key, [])):
                if rec["used"]:
                    continue
                sc = pair_score(rec, ev, ev_code)
                if sc is None or sc <= 0:
                    continue
                tf = tokens(re.sub(r"_[0-9]$", "", rec["name"] or ""))
                tc = tokens(ev.customer or "")
                sym = (len(tf & tc) / len(tf | tc)) if (tf and tc) else 0.0
                fm = FNAME_RE.match(os.path.basename(rec["path"]))
                same_stream = (stream_tells and bool(fm)
                               and tokens(fm["stream"]) == tokens(ev.stream or ""))
                pairs.append((-(sc + 0.5 * sym + (1.0 if same_stream else 0.0)),
                              n, k, ev, rec))
        pairs.sort(key=lambda p: p[:3])
        for _, n, k, ev, rec in pairs:
            if ev.id in assigned or rec["used"]:
                continue
            rec["used"] = True
            assigned[ev.id] = rec

    # כתיבה: שורה שהקובץ הישן שלה שויך עכשיו לשורה אחרת משתחררת ממנו (אחרת
    # אותו אישור היה מוצג בשתי שורות) ונכנסת לרשימת ההשלמות.
    taken = {rec["path"]: eid for eid, rec in assigned.items()}
    released = 0
    for ev in events:
        rec = assigned.get(ev.id)
        if rec is not None:
            ev.pdf_path = rec["path"]
            matched += 1
        else:
            if ev.pdf_path and taken.get(ev.pdf_path) not in (None, ev.id):
                ev.pdf_path = None
                released += 1
            unmatched.append(ev)
    log.write(f"released (file now belongs to another row): {released}\n")
    db.session.commit()

    # Rows that never expect a certificate leave the gap list (Limor 20/07/2026):
    # 'no_cert_by_design' = closed for good; 'awaiting_declaration' = its own
    # follow-up list (the sanction rows shown in the portal).
    awaiting = [ev for ev in unmatched if ev.doc_status == "awaiting_declaration"]
    closed_by_design = [ev for ev in unmatched if ev.doc_status == "no_cert_by_design"]
    unmatched = [ev for ev in unmatched if not ev.doc_status]

    total = len(events)
    log.write(f"matched: {matched} ({matched*100//total}%) | by exact code: {by_code}\n")
    if code_conflicts:
        log.write(f"code conflicts (same code on several files / already taken): {len(code_conflicts)}\n")
        for ev, paths in code_conflicts[:30]:
            log.write(f"  {ev.event_date} {ev.billed_to} {ev.stream} code={ev.code}: {paths}\n")
    log.write(f"unmatched (real gaps): {len(unmatched)}\n")
    log.write(f"awaiting declaration (sanction rows): {len(awaiting)}\n")
    log.write(f"closed by design (no cert ever): {len(closed_by_design)}\n")
    per_year = defaultdict(lambda: [0, 0])
    for ev in events:
        per_year[ev.event_date.year][0] += 1
        if ev.pdf_path:
            per_year[ev.event_date.year][1] += 1
    for y in sorted(per_year):
        t, m = per_year[y]
        log.write(f"  {y}: {m}/{t} ({m*100//t}%)\n")

    # ---------- 3. completion list (styled, RTL, bordered — per the rule) ----------
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Border, Side, Alignment

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "לא הותאמו"
    ws.sheet_view.rightToLeft = True
    headers = ["שנה", "חודש", "תאריך", "לקוח (מקור)", "חיוב", "מוביל", "זרם",
               "כמות (טון)", "קוד", "גיליון מקור", "שורה", "הערות", "טופל"]
    thin = Side(style="thin", color="999999")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    head_fill = PatternFill("solid", fgColor="3E6F69")
    head_font = Font(bold=True, color="FFFFFF")
    ws.append(headers)
    for c in ws[1]:
        c.fill, c.font, c.border = head_fill, head_font, border
        c.alignment = Alignment(horizontal="center")
    for ev in unmatched:
        ws.append([ev.year, ev.month,
                   ev.event_date.strftime("%d/%m/%Y") if ev.event_date else "",
                   ev.customer, ev.billed_to, ev.transporter, ev.stream,
                   ev.declared_tons, ev.code, ev.source_sheet, ev.source_row,
                   ev.notes, ""])
    for row in ws.iter_rows(min_row=2):
        for c in row:
            c.border = border
    widths = [7, 7, 12, 30, 26, 26, 14, 11, 12, 12, 8, 24, 8]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w
    ws.freeze_panes = "A2"

    # second sheet: the sanction rows — cert withheld until the declaration lands
    ws2 = wb.create_sheet("ממתינות להצהרה")
    ws2.sheet_view.rightToLeft = True
    ws2.append(headers)
    for c in ws2[1]:
        c.fill, c.font, c.border = head_fill, head_font, border
        c.alignment = Alignment(horizontal="center")
    for ev in awaiting:
        ws2.append([ev.year, ev.month,
                    ev.event_date.strftime("%d/%m/%Y") if ev.event_date else "",
                    ev.customer, ev.billed_to, ev.transporter, ev.stream,
                    ev.declared_tons, ev.code, ev.source_sheet, ev.source_row,
                    ev.notes, ""])
    for row in ws2.iter_rows(min_row=2):
        for c in row:
            c.border = border
    for i, w in enumerate(widths, 1):
        ws2.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w
    ws2.freeze_panes = "A2"

    wb.save(OUT_XLSX)
    log.write(f"\ncompletion list -> {OUT_XLSX}\n")

open(r"C:\eco_oil_platform_git\_ecooil_match_result.md", "w", encoding="utf-8").write(log.getvalue())
print(log.getvalue())
