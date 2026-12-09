# -*- coding: utf-8 -*-
"""פורטל הדיפו — "עדכון בקשה": מצב הבקשה של הלקוח מול הביקור בקובץ החי
(לימור 07-09/12/2026, מקרה HGFU1602119: טופס שני לאותו מכל נבלע בלי עדכון).

הטופס המקדים הוא גם טופס הבקשה לטיפולים. כל עוד הנכס אצלנו (או בדרך אלינו)
הלקוח מעדכן את הבקשה הקיימת במקום לשלוח טופס חדש; אחרי שהנכס יצא — טופס חדש
הוא כניסה חדשה. מה מותר לעדכן תלוי במה שכבר בוצע:
  · הנכס נכנס      → תאריך ההגעה הצפוי ננעל
  · השטיפה בוצעה   → חומר, או"ם/Class, סוג שירות, ייבוש, ואקום וסט תמונות ננעלים
הגשר של יעל בודק שוב מול הקובץ ברגע הכתיבה (בדיקת האמת) — הנעילות כאן הן
מה שהלקוח רואה מראש.

מקור המצב: DepotOpenVisit (הגשר דוחף בכל סבב את הביקורים הפתוחים, כולל שורות
צפי). כשהנתון חסר או ישן (קוד הגשר עוד לא עודכן) — מתירים עדכון בלי נעילות,
והגשר מכריע.
"""
from datetime import datetime, timedelta

from .db import db, DepotArrivalCancel, DepotOpenVisit, DepotPreArrival

LIVE_STATES = ("pending", "fetched", "posted")
FRESH = timedelta(minutes=45)          # דחיפת הגשר נחשבת עדכנית
FALLBACK_DAYS = 30                     # בלי נתון מהגשר: בקשה נחשבת חיה עד 30 יום
EXPECTED = "בדרך להיכנס"
WASH_LOCKED = ("material", "un_class", "purpose", "svc_dry", "svc_vacuum", "svc_photos")


def tank_key(t):
    return str(t or "").upper().replace(" ", "").strip()


def _open_visits():
    """({מכל: DepotOpenVisit}, מועד הדחיפה האחרונה או None)."""
    rows = DepotOpenVisit.query.all()
    if not rows:
        return {}, None
    return {r.tank: r for r in rows}, max(r.pushed_at for r in rows)


def _same_customer(client, ov):
    from .depot_assets import _client_payer_keys
    from .depot_certs import _norm
    return _norm(ov.customer) in _client_payer_keys(client)


def request_states(client, rows):
    """מצב כל הגשה של הלקוח: {id: {"live": bool, "locks": {שדה: סיבה}, "where": טקסט}}.
    rows = ההגשות של הלקוח (כל סדר). בקשה חיה = האחרונה של המכל, לא בוטלה,
    והביקור שלה עדיין פתוח."""
    latest = {}
    for r in sorted(rows, key=lambda x: x.id):
        if r.status in LIVE_STATES:
            latest[tank_key(r.tank_number)] = r.id
    open_cancels = {c.prearrival_id for c in DepotArrivalCancel.query.filter(
        DepotArrivalCancel.prearrival_id.in_([r.id for r in rows] or [0]),
        DepotArrivalCancel.status.in_(("pending", "fetched"))).all()}
    visits, pushed = _open_visits()
    now = datetime.utcnow()
    fresh = pushed is not None and (now - pushed) <= FRESH
    out = {}
    for r in rows:
        st = {"live": False, "locks": {}, "where": ""}
        out[r.id] = st
        key = tank_key(r.tank_number)
        if r.status not in LIVE_STATES or latest.get(key) != r.id or r.id in open_cancels:
            continue
        if r.status != "posted":
            st["live"], st["where"] = True, "הבקשה נקלטה, השורה אצלנו עוד לא נפתחה"
            continue
        ov = visits.get(key)
        if not fresh:
            # אין נתון עדכני מהגשר — מתירים (הגשר בודק מול הקובץ), עד 30 יום מההגשה
            st["live"] = (now - r.created_at) <= timedelta(days=FALLBACK_DAYS)
            continue
        if ov is None:
            # השורה נפתחה אחרי הדחיפה האחרונה → עוד לא בתמונה; אחרת הביקור הסתיים
            st["live"] = bool(r.posted_at and r.posted_at > pushed)
            st["where"] = "בדרך אלינו" if st["live"] else ""
            continue
        if not _same_customer(client, ov):
            continue
        st["live"] = True
        if ov.status == EXPECTED:
            st["where"] = "בדרך אלינו"
        else:
            st["where"] = "הנכס אצלנו"
            st["locks"]["expected_date"] = "הנכס כבר נכנס"
        if ov.wash_date:
            why = "השטיפה בוצעה ב-%s" % ov.wash_date.strftime("%d/%m/%Y")
            st["where"] = "הנכס אצלנו · " + why
            for f in WASH_LOCKED:
                st["locks"][f] = why
    return out


def live_request_for(client, tank):
    """הבקשה החיה של הלקוח למכל הזה, או None — לבדיקה לפני קבלת טופס חדש."""
    key = tank_key(tank)
    rows = (DepotPreArrival.query
            .filter(DepotPreArrival.client_id == client.id,
                    db.func.upper(db.func.replace(DepotPreArrival.tank_number, " ", "")) == key)
            .order_by(DepotPreArrival.id.desc()).limit(20).all())
    if not rows:
        return None
    states = request_states(client, rows)
    for r in rows:
        if states[r.id]["live"]:
            return r
    return None


def replace_open_visits(items):
    """הגשר דוחף את כל הביקורים הפתוחים — החלפה מלאה. מחזיר כמה נשמרו."""
    from datetime import date
    now = datetime.utcnow()
    DepotOpenVisit.query.delete()
    seen = set()
    for it in items:
        key = tank_key(it.get("tank"))
        status = str(it.get("status") or "").strip()
        if not key or not status or key in seen:
            continue
        seen.add(key)
        wd = None
        try:
            wd = date.fromisoformat(str(it.get("wash_date") or "")[:10]) if it.get("wash_date") else None
        except ValueError:
            wd = None
        db.session.add(DepotOpenVisit(
            tank=key[:40], status=status[:40],
            customer=(str(it.get("customer") or "").strip()[:200] or None),
            wash_date=wd, pushed_at=now))
    db.session.commit()
    return len(seen)
