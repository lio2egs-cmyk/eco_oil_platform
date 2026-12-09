# -*- coding: utf-8 -*-
"""פורטל הדיפו — צד הלקוח, שלב 1 (לימור 06/08/2026): טופס המידע המקדים.

המחליף של המייל המקדים. הלקוח מגיש בפורטל → הענן שומר (pending) → הגשר של
יעל מושך בכל סבב תקשורת (אותו צינור כמו אירועי המסופונים), פותח שורת
"בדרך להיכנס" מלאה בקובץ החי (חוק 53), מוריד את ה-MSDS לתיוק, ומאשר קליטה
(posted) — ואז קובץ ה-MSDS נמחק מהענן.

רשימות הבחירה (חומרים/מובילים) נדחפות ע"י הגשר — מקור האמת נשאר במשרד
(המסד + CARRIER_OPTIONS, חוק 47ג); הענן רק מציג.
"""
import json
import re
from datetime import date, datetime

from flask import Blueprint, Response, current_app, jsonify, request
from flask_jwt_extended import get_jwt, get_jwt_identity, jwt_required

from .db import (db, Client, DepotAmendment, DepotApiKey, DepotArrivalCancel,
                 DepotFormOptions, DepotPreArrival, User)
from .field import bridge_required

depot_portal = Blueprint("depot_portal", __name__, url_prefix="/depot/portal")

PURPOSES = ("שטיפה + אחסנה", "אחסנה בלבד", "שטיפה בלבד", "אחר")
PHOTO_SETS = ("2 פנים / 4 חוץ", "סט מלא (הכל)")
MAX_MSDS_BYTES = 10 * 1024 * 1024

# מייל אישור קבלה למגיש/ה — רק למי שביקש (לימור 28/10/2026: שרון מלוג אין).
# להוספת אדם: להוסיף את המייל כאן. כל השאר ממשיכים בלי מייל, כמו היום.
PREARRIVAL_RECEIPT_EMAILS = {"sharon@loginsl.com"}

# ISO-6346: ערכי אותיות מדלגים על כפולות 11
_ISO_LETTERS = {c: v for c, v in zip(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
    [10, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 23, 24, 25, 26, 27, 28,
     29, 30, 31, 32, 34, 35, 36, 37, 38])}


def iso6346_ok(tank):
    """אימות ספרת ביקורת — אותו חישוב כמו בטופס המשרד ובמסופונים."""
    t = (tank or "").upper().replace(" ", "")
    if not re.fullmatch(r"[A-Z]{4}\d{7}", t):
        return False
    s = sum((_ISO_LETTERS[ch] if i < 4 else int(ch)) * (2 ** i)
            for i, ch in enumerate(t[:10]))
    return (s % 11) % 10 == int(t[10])


def submitter_text(row, emails=None):
    """מי הגיש — המייל של המשתמש, או "מערכת הלקוח (API)" עם תיאור המפתח
    (02/11/2026). emails = מילון {user_id: email} מוכן מראש לרשימות."""
    if getattr(row, "source", None) in ("api", "priority"):
        k = db.session.get(DepotApiKey, row.api_key_id or 0) if hasattr(row, "api_key_id") else None
        return "מערכת הלקוח (API)" + (f" — {k.label}" if k is not None and k.label else "")
    if emails is not None:
        return emails.get(row.submitted_by_user_id, "")
    u = db.session.get(User, row.submitted_by_user_id or 0)
    return u.email if u else None


def _depot_client_for_request():
    claims = get_jwt()
    if claims.get("role") != "eco_depot_client":
        return None
    client = db.session.get(Client, claims.get("client_id") or 0)
    if client is None or client.division != "eco_depot":
        return None
    return client


# ------------------------------------------------------------ customer side
@depot_portal.route("/form-options", methods=["GET"])
@jwt_required()
def form_options():
    if _depot_client_for_request() is None:
        # תצוגת מנהלת (לימור 24/08): הצוות פותח את הטופס בתיבה מתוך מסך
        # הניהול ורואה אותו עם הרשימות האמיתיות. קריאה בלבד — שליחה נשארת
        # חסומה לצוות בצד השרת (submit_prearrival בודק לקוח דיפו בלבד).
        if get_jwt().get("role") not in ("admin", "depot_admin"):
            return jsonify(error="depot customers only"), 403
    row = DepotFormOptions.query.first()
    data = {}
    if row and row.data:
        try:
            data = json.loads(row.data)
        except ValueError:
            data = {}
    return jsonify(materials=data.get("materials") or [],
                   carriers=data.get("carriers") or [])


def validate_prearrival(f, msds_bytes=None, msds_name=None, msds_mime=None):
    """הבדיקות של הטופס המקדים — מקום אחד לטופס בפורטל ולמערכת הלקוח (API,
    02/11/2026). f = מילון שדות כמו בטופס (מחרוזות; "1" = מסומן).
    מחזיר (שדות לרשומה, None) או (None, {שדה: שגיאה בעברית}).
    כל שדות החובה נאכפים — שורה נולדת שלמה (חוק 53/54)."""
    errors = {}

    tank = (f.get("tank_number") or "").upper().replace(" ", "").strip()
    if not tank:
        errors["tank_number"] = "חסר מספר איזוטנק"
    elif not iso6346_ok(tank):
        errors["tank_number"] = "מספר האיזוטנק לא עובר את בדיקת ספרת הביקורת — בדקו את ההקלדה"

    material = (f.get("material") or "").strip()
    if not material:
        errors["material"] = "חסר החומר האחרון"
    un_number = (f.get("un_number") or "").strip()
    if not un_number:
        errors["un_number"] = "חסר מספר או\"ם"
    hazard_class = (f.get("hazard_class") or "").strip()
    if not hazard_class:
        errors["hazard_class"] = "חסר Class סכנה"

    carrier = (f.get("carrier") or "").strip()
    carrier_new = (f.get("carrier_new") or "").strip()
    if not carrier and not carrier_new:
        errors["carrier"] = "בוחרים מוביל מהרשימה או מקלידים מוביל חדש"

    purpose = (f.get("purpose") or "").strip()
    purpose_other = (f.get("purpose_other") or "").strip()
    if purpose not in PURPOSES:
        errors["purpose"] = "חסרה מטרת הכניסה"
    elif purpose == "אחר" and not purpose_other:
        errors["purpose"] = "בחרתם \"אחר\" — נא לפרט את מטרת הכניסה"

    expected = None
    if (f.get("expected_date") or "").strip():
        try:
            expected = date.fromisoformat(f["expected_date"].strip())
        except ValueError:
            errors["expected_date"] = "תאריך הגעה לא תקין"
        # יום/חודש שהתחלפו בדפדפן באנגלית (מקרה TARGET LOGISTICS 04/10/2026: 04/10 נשלח
        # כ-10 באפריל). שבוע אחורה מותר — טופס שמוגש אחרי שהנכס כבר הגיע.
        if expected and (date.today() - expected).days > 7:
            errors["expected_date"] = ("תאריך ההגעה שנבחר (%s) כבר עבר — בדקו שהיום והחודש לא התחלפו"
                                       % expected.strftime("%d/%m/%Y"))

    svc_photos = (f.get("svc_photos") or "").strip()
    if f.get("svc_photos_on") == "1" and svc_photos not in PHOTO_SETS:
        errors["svc_photos"] = "סימנתם סט תמונות — נא לבחור את סוג הסט"
    svc_repairs = (f.get("svc_repairs") or "").strip()
    if f.get("svc_repairs_on") == "1" and not svc_repairs:
        errors["svc_repairs"] = "סימנתם תיקונים — נא לפרט מה לתקן"

    if msds_bytes is not None and len(msds_bytes) > MAX_MSDS_BYTES:
        errors["msds"] = "קובץ ה-MSDS גדול מדי (עד 10MB)"

    if errors:
        return None, errors

    return dict(
        tank_number=tank,
        material=material[:200], un_number=un_number[:20],
        hazard_class=hazard_class[:20],
        carrier=carrier[:200] or None, carrier_new=carrier_new[:200] or None,
        purpose=purpose, purpose_other=purpose_other[:200] or None,
        expected_date=expected,
        svc_dry=f.get("svc_dry") == "1",
        svc_vacuum=f.get("svc_vacuum") == "1",
        svc_photos=svc_photos or None,
        svc_repairs=svc_repairs[:400] or None,
        internal_ref=(f.get("internal_ref") or "").strip()[:100] or None,
        emergency_phone=(f.get("emergency_phone") or "").strip()[:60] or None,
        payer_storage=(f.get("payer_storage") or "").strip()[:120] or None,
        payer_wash=(f.get("payer_wash") or "").strip()[:120] or None,
        payer_extras=(f.get("payer_extras") or "").strip()[:120] or None,
        payer_repairs=(f.get("payer_repairs") or "").strip()[:120] or None,
        notes=(f.get("notes") or "").strip()[:400] or None,
        msds_filename=((msds_name or "msds.pdf")[:200]) if msds_bytes else None,
        msds_mime=(msds_mime or "application/pdf")[:60] if msds_bytes else None,
        msds_size=len(msds_bytes) if msds_bytes else None,
        msds_data=msds_bytes or None,
    ), None


def notify_new_prearrival(row, client):
    """מייל למשרד + אישור קבלה למי שביקש — אחרי כל הגשה, מכל מקור."""
    try:
        _notify_office(row, client)
    except Exception as exc:
        current_app.logger.error("prearrival office notification failed: %s", exc)

    try:
        _notify_submitter(row)
    except Exception as exc:
        current_app.logger.error("prearrival receipt to submitter failed: %s", exc)


@depot_portal.route("/prearrivals", methods=["POST"])
@jwt_required()
def submit_prearrival():
    """הגשת טופס מידע מקדים (multipart: שדות + קובץ MSDS רשות)."""
    client = _depot_client_for_request()
    if client is None:
        return jsonify(error="depot customers only"), 403

    msds = request.files.get("msds")
    msds_bytes = msds_name = msds_mime = None
    if msds and msds.filename:
        msds_bytes = msds.read()
        msds_name = msds.filename
        msds_mime = msds.mimetype

    fields, errors = validate_prearrival(request.form, msds_bytes, msds_name, msds_mime)
    if errors:
        return jsonify(errors=errors), 400

    # "עדכון בקשה" (לימור 07-09/12/2026, מקרה HGFU1602119): כל עוד הנכס אצלנו או בדרך
    # אלינו, לא נפתח טופס שני — הלקוח מעדכן את הבקשה הקיימת. אחרי שהנכס יצא, טופס
    # חדש הוא כניסה חדשה ומתקבל כרגיל.
    from .depot_request_state import live_request_for
    existing = live_request_for(client, fields["tank_number"])
    if existing is not None:
        return jsonify(
            existing_id=existing.id,
            error=("למכל %s כבר יש אצלנו בקשה פתוחה מ-%s. כדי לשנות חומר, סוג שירות, "
                   "טיפולים או תאריך — מעדכנים את הבקשה הקיימת."
                   % (existing.tank_number, existing.created_at.strftime("%d/%m/%Y")))), 409

    row = DepotPreArrival(client_id=client.id,
                          submitted_by_user_id=int(get_jwt_identity()),
                          source="portal", **fields)
    db.session.add(row)
    db.session.commit()

    notify_new_prearrival(row, client)

    return jsonify(id=row.id, tank_number=row.tank_number), 201


@depot_portal.route("/prearrivals", methods=["GET"])
@jwt_required()
def my_prearrivals():
    """ההגשות של הלקוח המחובר — כדי שיראה שהמידע נקלט (הגרעין של תיק הביקור)."""
    client = _depot_client_for_request()
    if client is None:
        return jsonify(error="depot customers only"), 403
    rows = (DepotPreArrival.query.filter_by(client_id=client.id)
            .order_by(DepotPreArrival.created_at.desc()).limit(50).all())
    heb = {"pending": "נקלט — ממתין לפתיחת שורה במשרד",
           "fetched": "בקליטה במשרד",
           "posted": "נפתחה שורת צפי — הנכס מוכר למערכת",
           "error": "בבירור מול המשרד",
           "cancelled": "ההגעה בוטלה"}
    # ביטול הגעה (17/09/2026): מצב הביטול הפתוח של כל הגשה, כדי שהלקוח יראה
    # "הביטול בטיפול" / "הביטול נדחה — פנו למשרד" ולא ילחץ שוב.
    open_cancels = {c.prearrival_id: c for c in (
        DepotArrivalCancel.query
        .filter(DepotArrivalCancel.client_id == client.id,
                DepotArrivalCancel.prearrival_id.in_([r.id for r in rows] or [0]))
        .order_by(DepotArrivalCancel.id).all())}
    # תיקון פרטים אחרי שליחה (לימור 06/10/2026): התיקון האחרון לכל (הגשה, שדה)
    amends, history = {}, {}
    all_amends = (DepotAmendment.query
                  .filter(DepotAmendment.kind == "prearrival",
                          DepotAmendment.prearrival_id.in_([r.id for r in rows] or [0]))
                  .order_by(DepotAmendment.id).all())
    who = {u.id: (u.contact_name or u.email or "") for u in User.query.filter(
        User.id.in_({a.submitted_by_user_id for a in all_amends if a.submitted_by_user_id} or {0})).all()}
    from .depot_amend import FIELD_HEB as _FIELD_HEB
    from .depot_request_state import request_states
    for a in all_amends:
        amends[(a.prearrival_id, a.field)] = a
        history.setdefault(a.prearrival_id, []).append({
            "at": a.created_at.isoformat(), "by": (who.get(a.submitted_by_user_id, "") if a.submitted_by_user_id else "מערכת הלקוח (API)"),
            "field": _FIELD_HEB.get(a.field, a.field),
            "old": a.old_value or "", "new": a.new_value or "",
            "status": a.status, "status_heb": AMEND_STATUS_HEB.get(a.status, a.status),
            "note": a.bridge_note if a.status in ("rejected", "error") else None})
    states = request_states(client, rows)
    out = []
    for r in rows:
        c = open_cancels.get(r.id)
        status = heb.get(r.status, r.status)
        can_cancel = r.status in CANCELLABLE_STATES and c is None
        st = states.get(r.id) or {"live": False, "locks": {}, "where": ""}
        can_amend = st["live"]
        if c is not None and c.status in ("pending", "fetched"):
            status = "ביטול ההגעה בטיפול המשרד"
        elif c is not None and c.status == "rejected":
            status = "הביטול לא בוצע — " + (c.bridge_note or "פנו למשרד")
        elif c is not None and c.status == "error":
            status = "הביטול בבירור מול המשרד"
        out.append({
            "id": r.id,
            "created_at": r.created_at.isoformat(),
            "tank_number": r.tank_number,
            "material": r.material,
            "purpose": r.purpose if r.purpose != "אחר" else (r.purpose_other or "אחר"),
            "expected_date": r.expected_date.strftime("%d/%m/%Y") if r.expected_date else None,
            "status": status,
            "can_cancel": can_cancel,
            "can_amend": can_amend,
            "internal_ref": r.internal_ref or "",
            "carrier": r.carrier or "",
            "carrier_new": r.carrier_new or "",
            "amend": {f: _amend_view(amends.get((r.id, f))) for f in ("internal_ref", "carrier_in")},
            # עדכון בקשה (09/12/2026): הערכים הנוכחיים של כל שדה שאפשר לעדכן
            "where": st["where"], "locks": st["locks"],
            "un_number": r.un_number or "", "hazard_class": r.hazard_class or "",
            "purpose_raw": r.purpose or "", "purpose_other": r.purpose_other or "",
            "expected_iso": r.expected_date.isoformat() if r.expected_date else "",
            "svc_dry": bool(r.svc_dry), "svc_vacuum": bool(r.svc_vacuum),
            "svc_photos": r.svc_photos or "", "svc_repairs": r.svc_repairs or "",
            "notes": r.notes or "",
            "history": history.get(r.id, []),
        })
    return jsonify(prearrivals=out)


AMEND_STATUS_HEB = {
    "pending": "ממתין לעדכון במשרד", "fetched": "ממתין לעדכון במשרד", "posted": "עודכן",
    "rejected": "לא עודכן — פנו למשרד", "error": "בבירור מול המשרד",
}


def _amend_view(a):
    """מה הלקוח רואה ליד פרט שתוקן: הערך החדש + מצב (None = לא תוקן)."""
    if a is None:
        return None
    return {"value": a.new_value or "", "status": a.status,
            "status_heb": AMEND_STATUS_HEB.get(a.status, a.status),
            "note": a.bridge_note if a.status in ("rejected", "error") else None}


# ---------------------------------------------------------- ביטול הגעה
# (לימור 17/09/2026, מקרה HOYU9667783: מרינה מטנקו הודיעה במייל ליואב
# שהנכס לא יגיע, והטופס במשרד לא ידע לבטל שורת צפי.)
CANCELLABLE_STATES = ("pending", "fetched", "posted")


def create_arrival_cancel(client, tank, source="portal", reason=None,
                          prearrival=None, user_id=None):
    """הרשומה האחת לביטול הגעה, מכל מקור: כפתור בפורטל היום, הודעת מערכת
    (פריוריטי של טנקו) מחר — אותו צינור לגשר של יעל, אותו סימון בקובץ.
    הגשה שעוד לא נמשכה ע"י הגשר (pending) נסגרת מיד כ'בוטלה' — לא תיפתח
    לה שורה; כל השאר מחכה לאישור הגשר (השורה בקובץ מסומנת "בוטל שגוי")."""
    row = DepotArrivalCancel(
        client_id=client.id, submitted_by_user_id=user_id,
        prearrival_id=prearrival.id if prearrival is not None else None,
        tank=tank, source=source[:20], reason=(reason or "")[:400] or None,
    )
    db.session.add(row)
    if prearrival is not None and prearrival.status == "pending":
        prearrival.status = "cancelled"
        prearrival.cancelled_at = datetime.utcnow()
        prearrival.bridge_note = "בוטל לפני פתיחת שורה"
        row.status = "posted"
        row.posted_at = datetime.utcnow()
        row.bridge_note = "ההגשה בוטלה לפני שנפתחה שורת צפי"
    db.session.commit()
    return row


@depot_portal.route("/prearrivals/<int:row_id>/cancel", methods=["POST"])
@jwt_required()
def cancel_prearrival(row_id):
    """ביטול הגעה מהפורטל: רק ההגשה של הלקוח המחובר, רק כשעדיין לא בוטלה
    ואין ביטול פתוח. הביצוע בקובץ — אצל הגשר (בדיקת-האמת ברגע הביצוע)."""
    client = _depot_client_for_request()
    if client is None:
        return jsonify(error="depot customers only"), 403
    r = db.session.get(DepotPreArrival, row_id)
    if r is None or r.client_id != client.id:
        return jsonify(error="ההגשה לא נמצאה"), 404
    if r.status not in CANCELLABLE_STATES:
        return jsonify(error="את ההגשה הזו כבר אי-אפשר לבטל מהפורטל — פנו למשרד"), 409
    existing = (DepotArrivalCancel.query
                .filter(DepotArrivalCancel.prearrival_id == r.id).first())
    if existing is not None:
        return jsonify(error="כבר נשלח ביטול להגשה הזו — הוא בטיפול המשרד"), 409
    data = request.get_json(silent=True) or {}
    row = create_arrival_cancel(client, r.tank_number, source="portal",
                                reason=(data.get("reason") or "").strip(),
                                prearrival=r, user_id=int(get_jwt_identity()))
    try:
        _notify_office_cancel(row, r, client)
    except Exception as exc:
        current_app.logger.error("arrival-cancel office notification failed: %s", exc)
    return jsonify(id=row.id, tank=row.tank, status=row.status), 201


def _notify_office_cancel(row, pa, client):
    from .mailer import send_office_email

    def tr(k, v):
        return (f'<tr><td style="border:1px solid #999;padding:6px 10px;'
                f'background:#EDF3F2;font-weight:bold">{k}</td>'
                f'<td style="border:1px solid #999;padding:6px 10px">{v or "—"}</td></tr>')

    what = ("ההגשה בוטלה לפני שנפתחה שורת צפי — אין מה לעשות."
            if row.status == "posted" else
            "שורת הצפי בקובץ תסומן אוטומטית \"בוטל שגוי\" ע\"י הגשר.")
    html = f"""<div dir="rtl" style="font-family:Arial,sans-serif">
<p>הלקוח הודיע {"ממערכת הלקוח (API)" if row.source in ("api", "priority") else "בפורטל הדיפו"} על <b>ביטול הגעה</b> של נכס שהוגשה לו בקשה מקדימה. {what}</p>
<table style="border-collapse:collapse">
{tr("לקוח", client.name)}
{tr("מספר איזוטנק", row.tank)}
{tr("חומר אחרון", pa.material)}
{tr("תאריך הגעה משוער שהיה", pa.expected_date.strftime('%d/%m/%Y') if pa.expected_date else None)}
{tr("הבקשה המקדימה הוגשה", pa.created_at.strftime('%d/%m/%Y %H:%M'))}
{tr("סיבת הביטול (לפי הלקוח)", row.reason)}
{tr("בוטל על ידי", submitter_text(row))}
</table>
<p style="margin-top:14px"><a href="https://depot.eco-oil.co.il/depot-admin"
style="background:#5B9E96;color:#fff;padding:9px 18px;border-radius:8px;
text-decoration:none;font-weight:bold">לצפייה — מסך ניהול הדיפו</a></p></div>"""
    send_office_email(subject=f"ביטול הגעה — {row.tank} ({client.name})",
                      html=html, to="shtifot@eco-oil.co.il")


@depot_portal.route("/bridge/arrival-cancels", methods=["GET"])
@bridge_required
def bridge_pending_cancels():
    """הגשר מושך ביטולי הגעה פתוחים (גם fetched מוגש שוב — כמו שאר הצינורות)."""
    rows = (DepotArrivalCancel.query
            .filter(DepotArrivalCancel.status.in_(("pending", "fetched")))
            .order_by(DepotArrivalCancel.id).limit(50).all())
    for r in rows:
        r.status = "fetched"
    db.session.commit()
    return jsonify(cancels=[{
        "id": r.id, "client_id": r.client_id,
        "client_name": r.client.name if r.client else "?",
        "created_at": r.created_at.isoformat(),
        "tank": r.tank, "source": r.source, "reason": r.reason,
        "prearrival_id": r.prearrival_id,
        "expected_date": (r.prearrival.expected_date.isoformat()
                          if r.prearrival is not None and r.prearrival.expected_date else None),
    } for r in rows])


@depot_portal.route("/bridge/arrival-cancels/ack", methods=["POST"])
@bridge_required
def bridge_ack_cancel():
    """posted = השורה סומנה "בוטל שגוי" (או לא הייתה שורה); rejected = הנכס
    כבר נכנס — הלקוח רואה את ההסבר בפורטל; error = תקלה."""
    data = request.get_json(silent=True) or {}
    r = db.session.get(DepotArrivalCancel, int(data.get("id") or 0))
    if r is None:
        return jsonify(error="not found"), 404
    status = data.get("status")
    if status not in ("posted", "rejected", "error"):
        return jsonify(error="status must be posted/rejected/error"), 400
    r.status = status
    r.bridge_note = (data.get("note") or "")[:400] or None
    if status == "posted":
        r.posted_at = datetime.utcnow()
        if r.prearrival is not None:
            r.prearrival.status = "cancelled"
            r.prearrival.cancelled_at = datetime.utcnow()
            r.prearrival.bridge_note = r.bridge_note
    db.session.commit()
    return jsonify(ok=True, id=r.id, status=r.status)


def _payer_text(row, sep=" · "):
    """הצהרת "גורם מחוייב" של הלקוח כטקסט אחד — רק מה שמולא. ריק = None."""
    parts = [f"{label} — {val}" for label, val in (
        ("אחסנה", row.payer_storage), ("שטיפה", row.payer_wash),
        ("הנפות/תמונות/ואקום", row.payer_extras),
        ("תיקונים/הובלה", row.payer_repairs)) if val]
    return sep.join(parts) or None


def _notify_office(row, client):
    """מייל פנימי למשרד הדיפו על כל הגשה — טבלה RTL עם מסגרות (כלל העיצוב)."""
    from .mailer import send_office_email

    def tr(k, v):
        return (f'<tr><td style="border:1px solid #999;padding:6px 10px;'
                f'background:#EDF3F2;font-weight:bold">{k}</td>'
                f'<td style="border:1px solid #999;padding:6px 10px">{v or "—"}</td></tr>')

    services = " · ".join(filter(None, [
        "ייבוש" if row.svc_dry else None,
        "בדיקת ואקום" if row.svc_vacuum else None,
        f"סט תמונות ({row.svc_photos})" if row.svc_photos else None,
        f"תיקונים: {row.svc_repairs}" if row.svc_repairs else None])) or "—"
    html = f"""<div dir="rtl" style="font-family:Arial,sans-serif">
<p>התקבל טופס מידע מקדים חדש {"ממערכת הלקוח (API)" if row.source == "api" else "בפורטל הדיפו"} — שורת הצפי תיפתח אוטומטית ע"י הגשר.</p>
<table style="border-collapse:collapse">
{tr("לקוח", client.name)}
{tr("מספר איזוטנק", row.tank_number)}
{tr("חומר אחרון", row.material)}
{tr('או"ם / Class', f"{row.un_number} / {row.hazard_class}")}
{tr("מוביל", row.carrier or (row.carrier_new and 'חדש: ' + row.carrier_new))}
{tr("מטרת הכניסה", row.purpose if row.purpose != 'אחר' else row.purpose_other)}
{tr("תאריך הגעה משוער", row.expected_date.strftime('%d/%m/%Y') if row.expected_date else None)}
{tr("שירותים מוזמנים", services)}
{tr("גורם מחוייב (לפי הלקוח)", _payer_text(row))}
{tr("אסמכתא פנימית", row.internal_ref)}
{tr("טלפון חרום", row.emergency_phone)}
{tr("הערות", row.notes)}
{tr("MSDS", row.msds_filename or "לא צורף")}
{tr("הוגש על ידי", submitter_text(row))}
</table>
<p style="margin-top:14px"><a href="https://depot.eco-oil.co.il/depot-admin"
style="background:#5B9E96;color:#fff;padding:9px 18px;border-radius:8px;
text-decoration:none;font-weight:bold">לצפייה בכל ההגשות — מסך ניהול הדיפו</a></p></div>"""
    send_office_email(subject=f"מידע מקדים חדש — {row.tank_number} ({client.name})",
                      html=html, to="shtifot@eco-oil.co.il")


def _notify_submitter(row):
    """אישור קבלה למגיש/ה — רק מי שב-PREARRIVAL_RECEIPT_EMAILS."""
    from .mailer import send_office_email
    user = db.session.get(User, row.submitted_by_user_id or 0)
    email = (user.email or "").strip().lower() if user else ""
    if email not in PREARRIVAL_RECEIPT_EMAILS:
        return
    expected = row.expected_date.strftime('%d/%m/%Y') if row.expected_date else "—"
    purpose = row.purpose if row.purpose != 'אחר' else row.purpose_other
    html = f"""<div dir="rtl" style="font-family:Arial,sans-serif">
<p>שלום,</p>
<p>בקשתך למידע מקדים התקבלה בפורטל אקו דיפו ועברה לטיפול.</p>
<table style="border-collapse:collapse">
<tr><td style="border:1px solid #999;padding:6px 10px;background:#EDF3F2;font-weight:bold">מספר איזוטנק</td>
<td style="border:1px solid #999;padding:6px 10px">{row.tank_number}</td></tr>
<tr><td style="border:1px solid #999;padding:6px 10px;background:#EDF3F2;font-weight:bold">מטרת הכניסה</td>
<td style="border:1px solid #999;padding:6px 10px">{purpose or "—"}</td></tr>
<tr><td style="border:1px solid #999;padding:6px 10px;background:#EDF3F2;font-weight:bold">תאריך הגעה משוער</td>
<td style="border:1px solid #999;padding:6px 10px">{expected}</td></tr>
</table>
<p>בברכה,<br>אקו דיפו</p></div>"""
    send_office_email(subject=f"בקשתך התקבלה — {row.tank_number}", html=html, to=user.email)


# ------------------------------------------------------------- bridge side
@depot_portal.route("/bridge/prearrivals", methods=["GET"])
@bridge_required
def bridge_pending():
    # כמו אירועי המסופונים: גם fetched מוגש שוב — טופס שנמשך אבל לא אושר
    # (קובץ נעול / סבב שנפל) חוזר בסבב הבא במקום להיתקע לנצח
    rows = (DepotPreArrival.query.filter(DepotPreArrival.status.in_(("pending", "fetched")))
            .order_by(DepotPreArrival.id).limit(50).all())
    for r in rows:
        r.status = "fetched"
    db.session.commit()
    return jsonify(prearrivals=[{
        "id": r.id, "client_id": r.client_id, "client_name": r.client.name,
        "created_at": r.created_at.isoformat(),
        "tank_number": r.tank_number, "material": r.material,
        "un_number": r.un_number, "hazard_class": r.hazard_class,
        "carrier": r.carrier, "carrier_new": r.carrier_new,
        "purpose": r.purpose, "purpose_other": r.purpose_other,
        "expected_date": r.expected_date.isoformat() if r.expected_date else None,
        "svc_dry": r.svc_dry, "svc_vacuum": r.svc_vacuum,
        "svc_photos": r.svc_photos, "svc_repairs": r.svc_repairs,
        "internal_ref": r.internal_ref, "emergency_phone": r.emergency_phone,
        # הצהרת גורם-מחוייב זורמת לקובץ דרך צינור ההערות הקיים (AF) —
        # כך הגשר במחשב של יעל לא נזקק לשום שינוי (הכרעת לימור 24/08:
        # הערה למשרד, לא כתיבה לעמודות החיוב).
        "notes": " | ".join(filter(None, [
            r.notes,
            ("גורם מחוייב לפי הלקוח: " + _payer_text(r)) if _payer_text(r) else None,
        ])) or None,
        "has_msds": bool(r.msds_size),
        "msds_filename": r.msds_filename,
    } for r in rows])


@depot_portal.route("/bridge/prearrivals/<int:row_id>/msds", methods=["GET"])
@bridge_required
def bridge_msds(row_id):
    r = db.session.get(DepotPreArrival, row_id)
    if r is None or not r.msds_data:
        return jsonify(error="not found"), 404
    return Response(r.msds_data, mimetype=r.msds_mime or "application/pdf",
                    headers={"Content-Disposition":
                             f"attachment; filename={r.msds_filename or 'msds.pdf'}"})


@depot_portal.route("/bridge/prearrivals/ack", methods=["POST"])
@bridge_required
def bridge_ack():
    """הגשר מאשר: posted (שורת צפי נפתחה) או error. ב-posted קובץ ה-MSDS
    נמחק מהענן (כמו תמונות השטח) — הוא כבר מתויק במשרד."""
    data = request.get_json(silent=True) or {}
    r = db.session.get(DepotPreArrival, int(data.get("id") or 0))
    if r is None:
        return jsonify(error="not found"), 404
    status = data.get("status")
    if status not in ("posted", "error"):
        return jsonify(error="status must be posted/error"), 400
    r.status = status
    r.bridge_note = (data.get("note") or "")[:400] or None
    if status == "posted":
        r.posted_at = datetime.utcnow()
        r.msds_data = None
    db.session.commit()
    return jsonify(ok=True, id=r.id, status=r.status)


@depot_portal.route("/bridge/open-visits", methods=["POST"])
@bridge_required
def bridge_open_visits():
    """הגשר של יעל דוחף את כל הביקורים הפתוחים בקובץ החי (כולל שורות צפי) —
    החלפה מלאה. מזה הפורטל יודע אם לבקשה יש ביקור חי ומה כבר בוצע בו."""
    items = (request.get_json(silent=True) or {}).get("items")
    if not isinstance(items, list):
        return jsonify(error="items list required"), 400
    from .depot_request_state import replace_open_visits
    return jsonify(ok=True, count=replace_open_visits(items))


@depot_portal.route("/bridge/form-options", methods=["POST"])
@bridge_required
def bridge_form_options():
    data = request.get_json(silent=True) or {}
    materials = data.get("materials")
    carriers = data.get("carriers")
    if not isinstance(materials, list) or not isinstance(carriers, list):
        return jsonify(error="materials + carriers lists required"), 400
    row = DepotFormOptions.query.first()
    if row is None:
        row = DepotFormOptions()
        db.session.add(row)
    row.data = json.dumps({"materials": materials[:3000], "carriers": carriers[:200]},
                          ensure_ascii=False)
    row.updated_at = datetime.utcnow()
    db.session.commit()
    return jsonify(ok=True, materials=len(materials), carriers=len(carriers))
