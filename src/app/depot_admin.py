# -*- coding: utf-8 -*-
"""מסך ניהול הדיפו — ה-API (לימור 06/08/2026, אפשרות א):

מסך ניהול נפרד לגמרי מהמסך של אקו-אויל. עובדים בו: לימור, "משרד דיפו"
(שם תפקיד — לא שם אדם, כך שהמעקב שורד החלפת מאיישת) ויואב — כל אחד בכניסה
אישית בקסם-קישור (role=depot_admin), וגם סיסמת המאסטר של לימור עובדת.

כל פעולה נרשמת ב-AdminActionLog על שם מבצעה. המסך רואה ומנהל אך ורק
חברות ומשתמשים של חטיבת הדיפו (division=eco_depot) — עולם האויל לא נגיש.
"""
import secrets as _secrets

from flask import Blueprint, jsonify, request
from flask_jwt_extended import get_jwt, get_jwt_identity
from sqlalchemy.orm import defer
from werkzeug.security import generate_password_hash

from .auth import depot_admin_required, clean_portal_email
from .depot_portal import _payer_text, submitter_text
from .db import (db, AdminActionLog, Client, DepotPreArrival, LoginAuditLog,
                 MagicLinkToken, User)

depot_admin = Blueprint("depot_admin", __name__, url_prefix="/depot/admin")

MASTER_ACTOR = "מנהלת ראשית"


def _actor():
    """שם מבצע הפעולה ליומן: שם התצוגה של איש הצוות, או המאסטר."""
    claims = get_jwt()
    if claims.get("role") == "admin":
        return MASTER_ACTOR
    user = db.session.get(User, int(get_jwt_identity()))
    return user.username if user else "?"


def _log(action, details=""):
    db.session.add(AdminActionLog(actor=_actor(), division="eco_depot",
                                  action=action, details=details[:400]))


def _depot_client_or_404(client_id):
    client = db.session.get(Client, int(client_id))
    if client is None or client.division != "eco_depot":
        return None
    return client


# חשבון הבדיקה הקבוע (הוקם 09/08) — נשאר פעיל ככלי בדיקה, אך מוסתר מכל
# תצוגות מסך הניהול (לימור 24/08: "תעלימי מדף הניהול את כל מה שקשור לבדיקות")
TEST_CLIENT_NAMES = {"בדיקה - פורטל"}


@depot_admin.route("/overview", methods=["GET"])
@depot_admin_required
def overview():
    """הכל למסך במכה אחת: חברות הדיפו + המשתמשים שלהן, הצוות, ויומן אחרון."""
    clients = [c for c in (Client.query.filter_by(division="eco_depot")
                           .order_by(Client.name).all())
               if c.name not in TEST_CLIENT_NAMES]
    users = (User.query.filter_by(role="eco_depot_client")
             .order_by(User.client_id, User.id).all())
    # חותמת "מייל מעבר לפורטל נשלח" (לימור 20/08) — נגזרת מיומן הפעולות,
    # כך שגם שליחות שבוצעו לפני התוספת מוצגות; שליחה חוזרת = החותמת האחרונה.
    notice_by_email = {}
    invite_by_email = {}
    for row in (AdminActionLog.query
                .filter(AdminActionLog.division == "eco_depot",
                        AdminActionLog.action.in_(["מייל מעבר לפורטל",
                                                   "מייל הזמנה לפורטל"]))
                .order_by(AdminActionLog.at).all()):
        target = (notice_by_email if row.action == "מייל מעבר לפורטל"
                  else invite_by_email)
        target[row.details.split(" (")[0]] = row.at
    by_client = {}
    for u in users:
        sent = notice_by_email.get(u.email)
        invited = invite_by_email.get(u.email)
        by_client.setdefault(u.client_id, []).append({
            "id": u.id, "email": u.email,
            "last_login_at": u.last_login_at.isoformat() if u.last_login_at else None,
            "notice_sent_at": sent.isoformat() if sent else None,
            "invite_sent_at": invited.isoformat() if invited else None,
            "daily_report_mail": bool(u.daily_report_mail),
            "contact_name": u.contact_name,
        })
    staff = User.query.filter_by(role="depot_admin").order_by(User.id).all()
    actions = (AdminActionLog.query.filter_by(division="eco_depot")
               .order_by(AdminActionLog.at.desc()).limit(40).all())
    return jsonify({
        "is_master": get_jwt().get("role") == "admin",
        "me": _actor(),
        "clients": [{
            "id": c.id, "name": c.name,
            "billing_aliases": c.billing_aliases or "",
            "movement_mail": bool(c.movement_mail),
            "users": by_client.get(c.id, []),
        } for c in clients],
        "staff": [{
            "id": s.id, "display_name": s.username, "email": s.email,
            "last_login_at": s.last_login_at.isoformat() if s.last_login_at else None,
        } for s in staff],
        "actions": [{
            "at": a.at.isoformat(), "actor": a.actor,
            "action": a.action, "details": a.details,
        } for a in actions],
    })


# מצבי הטופס במילים של המשרד (הלקוח רואה נוסח אחר בעמוד הטופס שלו)
PREARRIVAL_STATUS_HEB = {
    "pending": "ממתין לקליטה במשרד",
    "fetched": "בקליטה במשרד",
    "posted": "נקלט — נפתחה שורת צפי בקובץ",
    "error": "תקלה בקליטה — ראו הערת גשר",
    "cancelled": "ההגעה בוטלה ע\"י הלקוח",
}


@depot_admin.route("/prearrivals", methods=["GET"])
@depot_admin_required
def prearrivals():
    """הגשות המידע המקדים מהפורטל — תצוגה למשרד (קריאה בלבד).
    קובץ ה-MSDS עצמו לא נטען לרשימה (defer) — רק סימון צורף/לא."""
    q = DepotPreArrival.query.options(defer(DepotPreArrival.msds_data))
    # ?tank=A,B — כל ההגשות של המכלים האלה, בלי תקרת 100 האחרונות (לימור 07/12/2026:
    # השוואת טופס שני מול ראשון לאותו מכל; המסך הרגיל מראה רק את 100 האחרונות).
    tanks = [t for t in ("".join((request.args.get("tank") or "").split()).upper().split(",")) if t][:60]
    if tanks:
        q = q.filter(db.func.upper(db.func.replace(DepotPreArrival.tank_number, " ", "")).in_(tanks))
    rows = [r for r in (q.order_by(DepotPreArrival.created_at.desc())
                        .limit(500 if tanks else 100).all())
            if not (r.client and r.client.name in TEST_CLIENT_NAMES)]
    submitters = {u.id: u.email for u in User.query.filter(
        User.id.in_({r.submitted_by_user_id for r in rows if r.submitted_by_user_id})).all()} if rows else {}
    out = []
    for r in rows:
        services = " · ".join(filter(None, [
            "ייבוש" if r.svc_dry else None,
            "בדיקת ואקום" if r.svc_vacuum else None,
            f"סט תמונות ({r.svc_photos})" if r.svc_photos else None,
            f"תיקונים: {r.svc_repairs}" if r.svc_repairs else None]))
        out.append({
            "id": r.id,
            "created_at": r.created_at.isoformat(),
            "client_id": r.client_id,
            "client_name": r.client.name if r.client else "?",
            "submitted_by": submitter_text(r, submitters) or "",
            "tank_number": r.tank_number,
            "material": r.material,
            "un_class": f"{r.un_number} / {r.hazard_class}",
            "carrier": r.carrier or (f"חדש: {r.carrier_new}" if r.carrier_new else ""),
            "purpose": r.purpose if r.purpose != "אחר" else (r.purpose_other or "אחר"),
            "expected_date": r.expected_date.strftime("%d/%m/%Y") if r.expected_date else "",
            "services": services,
            "payers": _payer_text(r) or "",
            "has_msds": bool(r.msds_size),
            "status": r.status,
            "status_heb": PREARRIVAL_STATUS_HEB.get(r.status, r.status),
            "bridge_note": r.bridge_note or "",
            "internal_ref": r.internal_ref or "",
            "notes": r.notes or "",
            "posted_at": r.posted_at.isoformat() if r.posted_at else None,
        })
    counts = {s: 0 for s in PREARRIVAL_STATUS_HEB}
    for r in out:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return jsonify(prearrivals=out, counts=counts)


@depot_admin.route("/clients", methods=["POST"])
@depot_admin_required
def create_client():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    aliases = (data.get("billing_aliases") or "").strip() or None
    if not name:
        return jsonify(error="חסר שם חברה"), 400
    if Client.query.filter_by(name=name).first():
        return jsonify(error="חברה בשם הזה כבר קיימת"), 409
    client = Client(name=name, division="eco_depot", client_type="direct",
                    billing_aliases=aliases)
    db.session.add(client)
    _log("הקמת חברה", name)
    db.session.commit()
    return jsonify(id=client.id, name=client.name), 201


@depot_admin.route("/clients/<int:client_id>", methods=["PUT"])
@depot_admin_required
def update_client(client_id):
    client = _depot_client_or_404(client_id)
    if client is None:
        return jsonify(error="חברה לא נמצאה"), 404
    data = request.get_json(silent=True) or {}
    if "billing_aliases" in data:
        client.billing_aliases = (data.get("billing_aliases") or "").strip() or None
        _log("עדכון צורות כתיב", client.name)
    # עדכון התנועות כל שעתיים לנמעני הדוח היומי (לימור 22/10/2026)
    if "movement_mail" in data:
        client.movement_mail = bool(data["movement_mail"])
        _log("עדכון תנועות כל שעתיים " + ("הופעל" if client.movement_mail else "כובה"), client.name)
    db.session.commit()
    return jsonify(id=client.id, name=client.name,
                   billing_aliases=client.billing_aliases or "")


@depot_admin.route("/users", methods=["POST"])
@depot_admin_required
def create_user():
    """חשבון לקוח דיפו (קסם-קישור, בלי סיסמה) — לחברה של הדיפו בלבד."""
    data = request.get_json(silent=True) or {}
    email, email_err = clean_portal_email(data.get("email"))
    client_id = data.get("client_id")
    if email_err:
        return jsonify(error=email_err), 400
    client = _depot_client_or_404(client_id) if client_id else None
    if client is None:
        return jsonify(error="חברה לא נמצאה"), 404
    if User.query.filter_by(email=email).first() or User.query.filter_by(username=email).first():
        return jsonify(error="משתמש עם המייל הזה כבר קיים"), 409
    user = User(username=email, email=email,
                password_hash=generate_password_hash(_secrets.token_hex(32)),
                role="eco_depot_client", client_id=client.id)
    db.session.add(user)
    _log("הוספת משתמש לקוח", f"{email} ← {client.name}")
    db.session.commit()
    return jsonify(id=user.id, email=user.email, client_id=client.id), 201


def _build_portal_only_notice():
    """מייל "המעבר לפורטל בלבד" (לימור 20/08/2026) — סוגר את ערוץ המייל
    המקדים שנשאר פתוח בתקופת ההרצה. הנוסח אושר על ידה 20/08 — אין לשנות
    בלי אישורה. בכוונה אין בו שום אזכור פיילוט/"ראשונים" (לקוח לא לומד
    דבר על לקוחות אחרים) ואין קישור ישיר לפורטל — הכניסה דרך האתר בלבד
    (הכרעת לימור 09/08)."""
    site_url = "https://eco-oil.co.il"
    html = f"""<div dir="rtl" style="font-family:Arial,sans-serif;color:#222;">
<p>שלום רב,</p>
<p>לפני כשבועיים פתחנו את פורטל הלקוחות של אקו דיפו — ובו טופס
"הודעה על נכס בדרך אלינו" שמחליף את המייל המקדים.</p>
<p>בתקופת ההרצה פעלו שני הערוצים במקביל. תקופת ההרצה הסתיימה, ואנו
עוברים לעבודה מסודרת בערוץ אחד: <b>החל מיום ראשון, 30/08/2026, הודעה
על נכס בדרך תתקבל דרך הפורטל בלבד, ומיילים מקדימים לא יטופלו עוד.</b></p>
<p><b>למה זה משתלם גם לכם?</b></p>
<ul style="line-height:1.8;">
<li>הטופס קצר — ממלאים אותו בפחות מדקה, מהר יותר מכתיבת מייל.</li>
<li>הנכס נרשם אצלנו אוטומטית ברגע השליחה — בלי תלות בקריאת מייל,
בלי טעויות העתקה ובלי "המייל התפספס".</li>
<li>מזמינים מראש שירותים (שטיפה, אחסנה, ייבוש, תיקונים) ומצרפים
גיליון בטיחות (MSDS) — הכול באותו טופס.</li>
<li>כל ההגשות שלכם מתועדות ושמורות לכם במקום אחד.</li>
</ul>
<p><b>הכניסה פשוטה מאוד, בלי סיסמאות:</b></p>
<ol style="line-height:1.8;">
<li>נכנסים לאתר שלנו: <a href="{site_url}">eco-oil.co.il</a></li>
<li>בתפריט למעלה: "כניסת לקוחות" ← "לקוחות אקו-דיפו"</li>
<li>מקלידים את כתובת המייל הזו — ומקבלים למייל קישור כניסה אישי.</li>
<li>בפורטל לוחצים "הודעה על נכס בדרך אלינו" וממלאים.</li>
</ol>
<p>נשמח ללוות אתכם בהגשה הראשונה — שיחת טלפון קצרה של חמש דקות ואתם
מסודרים לתמיד. אנחנו זמינים בטלפון 054-3232617 או במייל זה.</p>
<p>תודה על שיתוף הפעולה,<br>צוות אקו דיפו</p></div>"""
    return "אקו דיפו — ההודעה על נכס בדרך עוברת לפורטל בלבד", html


def _build_depot_invitation():
    """מייל ההזמנה — פתיחת פורטל הדיפו לכלל הלקוחות (לימור 02/09/2026,
    "מאושר כמו שהוא"; סעיף 8 בקובץ הנוסחים המאוחד — אין לשנות בלי אישורה).
    מחליף את נוסח הפיילוט מ-09/08 ("המייל המקדים ממשיך לעבוד" כבר לא נכון):
    הזמנה + הכרזת פורטל-בלבד מ-01/09 + תעודות השטיפה. בכוונה אין אזכור
    לקוחות אחרים ואין קישור ישיר לפורטל — כניסה דרך האתר בלבד (הכרעת 09/08)."""
    site_url = "https://eco-oil.co.il"
    html = f"""<div dir="rtl" style="font-family:Arial,sans-serif;color:#222;">
<p>שלום רב,</p>
<p>אנחנו שמחים לעדכן על שירות חדש: פורטל הלקוחות של אקו דיפו יצא לדרך.</p>
<p><b>מה יש בו עבורכם?</b></p>
<ul style="line-height:1.8;">
<li><b>הודעה על נכס בדרך אלינו</b> — טופס קצר שמחליף את המייל המקדים:
החומר האחרון, המוביל, שירותים שתרצו להזמין מראש (שטיפה, אחסנה, ייבוש,
תיקונים) וצירוף גיליון בטיחות (MSDS) — הכול במקום אחד, בפחות מדקה,
והנכס נרשם אצלנו אוטומטית עוד לפני שהגיע לשער.</li>
<li><b>תעודות השטיפה שלכם</b> — צפייה והורדה בכל רגע, מסודרות לפי מכל
ותאריך, כולל חיפוש. כל תעודה חדשה מצטרפת אוטומטית.</li>
</ul>
<p><b>חשוב לדעת: החל מ-01/09/2026 הודעה על נכס בדרך מתקבלת דרך הפורטל
בלבד, ומיילים מקדימים אינם מטופלים עוד.</b></p>
<p><b>איך נכנסים? (בלי סיסמאות)</b></p>
<ol style="line-height:1.8;">
<li>נכנסים לאתר שלנו: <a href="{site_url}">eco-oil.co.il</a></li>
<li>בתפריט למעלה: "כניסת לקוחות" ← "לקוחות אקו-דיפו"</li>
<li>מקלידים את כתובת המייל הזו (שאליה קיבלתם את ההודעה) — ומקבלים
למייל קישור כניסה אישי.</li>
</ol>
<p>נשמח ללוות אתכם בהגשה הראשונה — שיחת טלפון קצרה של חמש דקות ואתם
מסודרים. אנחנו זמינים בטלפון 054-3232617 או במייל זה.</p>
<p>לכל שאלה אנחנו כאן,<br>צוות אקו דיפו</p></div>"""
    return ("חדש מאקו דיפו — פורטל לקוחות: הודעה על נכס בדרך + תעודות "
            "השטיפה שלכם", html)


@depot_admin.route("/users/<int:user_id>/invitation", methods=["POST"])
@depot_admin_required
def send_invitation(user_id):
    """שליחת מייל ההזמנה הראשוני לאיש קשר אחד — כפתור בשורת המורשה בכרטיס
    הלקוח (לימור 02/09, פתיחת הפורטל לכלל הלקוחות בהכרזת יואב). שליחה
    פרטנית לכל נמען — אין חשיפת כתובות בין חברות; נרשמת ביומן הפעולות."""
    from .mailer import send_office_email

    user = db.session.get(User, user_id)
    if user is None or user.role != "eco_depot_client" or not user.email:
        return jsonify(error="משתמש לא נמצא"), 404
    client = db.session.get(Client, user.client_id) if user.client_id else None
    subject, html = _build_depot_invitation()
    if not send_office_email(subject=subject, html=html, to=user.email):
        return jsonify(error="שליחת המייל נכשלה — נסו שוב מאוחר יותר"), 502
    _log("מייל הזמנה לפורטל", f"{user.email} ({client.name if client else '?'})")
    db.session.commit()
    return jsonify(ok=True, email=user.email)


@depot_admin.route("/users/<int:user_id>/portal-only-notice", methods=["POST"])
@depot_admin_required
def send_portal_only_notice(user_id):
    """שליחת מייל "המעבר לפורטל בלבד" לאיש קשר אחד — כפתור בשורת המורשה
    בכרטיס הלקוח (לימור 20/08). שליחה פרטנית לכל נמען — אין חשיפת כתובות
    בין חברות; כל שליחה נרשמת ביומן הפעולות."""
    from .mailer import send_office_email

    user = db.session.get(User, user_id)
    if user is None or user.role != "eco_depot_client" or not user.email:
        return jsonify(error="משתמש לא נמצא"), 404
    client = db.session.get(Client, user.client_id) if user.client_id else None
    subject, html = _build_portal_only_notice()
    if not send_office_email(subject=subject, html=html, to=user.email):
        return jsonify(error="שליחת המייל נכשלה — נסו שוב מאוחר יותר"), 502
    _log("מייל מעבר לפורטל", f"{user.email} ({client.name if client else '?'})")
    db.session.commit()
    return jsonify(ok=True, email=user.email)


@depot_admin.route("/users/<int:user_id>", methods=["PATCH"])
@depot_admin_required
def update_user(user_id):
    """עריכת מייל של איש קשר דיפו (לימור 23/08, בעקבות מקרה אסף/פאוורג'ן
    בצד האויל) — המשתמש וההיסטוריה שלו נשמרים, רק הכתובת מתחלפת;
    קישורי כניסה ישנים מבוטלים. כל עריכה נרשמת ביומן הפעולות."""
    user = db.session.get(User, user_id)
    if user is None or user.role != "eco_depot_client":
        return jsonify(error="משתמש לא נמצא"), 404
    data = request.get_json(silent=True) or {}
    # שם איש הקשר (לימור 14/09/2026 — "לא יודעת לזהות מי זו כל כתובת"):
    # בקשה בלי שדה מייל = עדכון השם בלבד; מחרוזת ריקה מוחקת את השם.
    if "contact_name" in data and "email" not in data:
        old_name = user.contact_name
        user.contact_name = (str(data.get("contact_name") or "")).strip()[:120] or None
        client = db.session.get(Client, user.client_id) if user.client_id else None
        _log("עדכון שם איש קשר",
             f"{user.email}: {old_name or '—'} ← {user.contact_name or '—'} ({client.name if client else '?'})")
        db.session.commit()
        return jsonify(id=user.id, email=user.email, contact_name=user.contact_name)
    # סימון "דוח יומי במייל" (לימור 14/09/2026) — בקשה בלי שדה מייל = רק הסימון
    if "daily_report_mail" in data and "email" not in data:
        user.daily_report_mail = bool(data["daily_report_mail"])
        client = db.session.get(Client, user.client_id) if user.client_id else None
        _log("דוח יומי במייל " + ("הופעל" if user.daily_report_mail else "כובה"),
             f"{user.email} ({client.name if client else '?'})")
        db.session.commit()
        return jsonify(id=user.id, email=user.email,
                       daily_report_mail=bool(user.daily_report_mail))
    new_email, email_err = clean_portal_email(data.get("email"))
    if email_err:
        return jsonify(error=email_err), 400
    old = user.email
    if new_email != (old or "").lower():
        clash = User.query.filter(
            db.or_(User.email == new_email, User.username == new_email),
            User.id != user.id).first()
        if clash:
            return jsonify(error="הכתובת הזו כבר קיימת אצל משתמש אחר"), 409
        if user.username == old:
            user.username = new_email
        user.email = new_email
        MagicLinkToken.query.filter_by(user_id=user.id).delete()
        client = db.session.get(Client, user.client_id) if user.client_id else None
        _log("עדכון מייל משתמש", f"{old} ← {new_email} ({client.name if client else '?'})")
        db.session.commit()
    return jsonify(id=user.id, email=user.email)


@depot_admin.route("/users/<int:user_id>", methods=["DELETE"])
@depot_admin_required
def delete_user(user_id):
    user = db.session.get(User, user_id)
    if user is None or user.role != "eco_depot_client":
        return jsonify(error="משתמש לא נמצא"), 404
    client = db.session.get(Client, user.client_id) if user.client_id else None
    MagicLinkToken.query.filter_by(user_id=user.id).delete()
    LoginAuditLog.query.filter_by(user_id=user.id).update({"user_id": None})
    email = user.email
    _log("הסרת משתמש לקוח", f"{email} ({client.name if client else '?'})")
    db.session.delete(user)
    db.session.commit()
    return jsonify(deleted=True, email=email)
