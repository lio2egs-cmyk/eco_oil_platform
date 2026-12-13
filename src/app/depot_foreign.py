# -*- coding: utf-8 -*-
"""נכסים / פעילויות זרים במגרש — מסך ניהול הדיפו (הכרעת לימור 13/12/2026).

הרקע (SVSU2400120): מכל של סבן סיז היה במגרש לצורך פיילוט של יואב, לא כשירות
דיפו. העובד דיווח לו כניסה/שטיפה/יציאה כרגיל, והביקור נכנס לקובץ החי, לחשבון
החיוב ולפורטל הלקוח. עד היום למערכת היו רק שני מצבים — "נכס של הדיפו" או
"לא צפוי" (נוהל השער). זה המצב השלישי: נמצא במגרש, לא חלק מהדיפו.

כאן מנהלים את הרשימה (הוספה / הוצאה עם תאריך סיום — אף פעם לא מחיקה) ורואים
את היסטוריית הפעילות של כל נכס. הטאבלט והגשר קוראים את הרשימה דרך field.py.
כל פעולה נרשמת ביומן הפעולות של מסך הדיפו.
"""
import re
from datetime import datetime

from flask import Blueprint, jsonify, request

from .auth import depot_admin_required
from .db import db, FieldForeignAsset, FieldForeignActivity, FieldOnsiteAsset
from .depot_admin import _actor, _log
from .field import norm_tank, ASSET_TYPES

depot_foreign = Blueprint("depot_foreign", __name__, url_prefix="/depot/admin/foreign")

ETYPE_HEB = {"entry": "כניסה", "exit": "יציאה", "wash": "שטיפה", "repairs": "תיקונים",
             "photos": "תמונות", "ready": "סימון מוכן", "other": "אחר"}


def _iso_ok(t):
    """ספרת ביקורת ISO-6346; None = לא בפורמט מכל (למשל מספר רישוי של מכלית)."""
    if not re.fullmatch(r"[A-Z]{4}\d{7}", t or ""):
        return None
    vals, n = {}, 10
    for ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        while n % 11 == 0:
            n += 1
        vals[ch] = n
        n += 1
    s = sum((int(c) if c.isdigit() else vals[c]) * (2 ** i) for i, c in enumerate(t[:10]))
    return s % 11 % 10 == int(t[10])


def _act_json(a):
    return {"id": a.id, "event_type": a.event_type,
            "event_type_heb": ETYPE_HEB.get(a.event_type, a.event_type),
            "event_at": a.event_at.strftime("%d/%m/%Y %H:%M") if a.event_at else "",
            "worker": a.worker_name or "", "photos": a.photos or 0,
            "folder": a.folder or "", "source": a.source or "", "note": a.note or "",
            "event_id": a.event_id}


def _asset_json(f):
    acts = sorted(f.activities, key=lambda a: a.event_at or datetime.min, reverse=True)
    on_file = (FieldOnsiteAsset.query
               .filter(db.func.upper(db.func.replace(FieldOnsiteAsset.tank_number, " ", ""))
                       == norm_tank(f.tank_number)).first())
    return {
        "id": f.id, "tank_number": f.tank_number, "asset_type": f.asset_type,
        "asset_type_heb": "איזוטנק" if f.asset_type == "iso" else "מכלית",
        "reason": f.reason, "approved_by": f.approved_by or "", "added_by": f.added_by or "",
        "added_at": f.added_at.isoformat() if f.added_at else None,
        "ended_at": f.ended_at.isoformat() if f.ended_at else None,
        "ended_by": f.ended_by or "", "end_note": f.end_note or "",
        "activities": [_act_json(a) for a in acts],
        # המכל מופיע גם בקובץ החי כביקור פתוח — לידיעת המשרד (את השורה מטפלים בנפרד)
        "on_live_file": ({"status": on_file.status or "", "customer": on_file.customer or ""}
                         if (on_file and not f.ended_at) else None),
    }


@depot_foreign.route("", methods=["GET"])
@depot_admin_required
def list_foreign():
    rows = FieldForeignAsset.query.order_by(FieldForeignAsset.ended_at.isnot(None),
                                            FieldForeignAsset.added_at.desc()).all()
    return jsonify(assets=[_asset_json(f) for f in rows],
                   active=sum(1 for f in rows if not f.ended_at))


@depot_foreign.route("", methods=["POST"])
@depot_admin_required
def add_foreign():
    d = request.get_json(silent=True) or {}
    tank = norm_tank(d.get("tank_number"))
    atype = d.get("asset_type") if d.get("asset_type") in ASSET_TYPES else "iso"
    reason = (d.get("reason") or "").strip()
    approved = (d.get("approved_by") or "").strip()
    if not re.fullmatch(r"[A-Z0-9\-]{4,40}", tank):
        return jsonify(error="מספר הנכס לא תקין — אותיות לועזיות וספרות בלבד"), 400
    if not reason:
        return jsonify(error="צריך לכתוב למה הנכס במגרש (למשל: פיילוט של יואב)"), 400
    if not approved:
        return jsonify(error="צריך לכתוב מי אישר"), 400
    dup = (FieldForeignAsset.query.filter(FieldForeignAsset.ended_at.is_(None))
           .filter(db.func.upper(db.func.replace(FieldForeignAsset.tank_number, " ", "")) == tank)
           .first())
    if dup:
        return jsonify(error="%s כבר ברשימה (נוסף %s)" % (tank, dup.added_at.strftime("%d/%m/%Y"))), 409
    f = FieldForeignAsset(tank_number=tank, asset_type=atype, reason=reason[:300],
                          approved_by=approved[:120], added_by=_actor())
    db.session.add(f)
    db.session.flush()
    # פעילות שדווחה לפני ההוספה (למשל כניסה שנעצרה בשער) — הגשר יקלוט לבד בסבב הבא
    _log("נכס זר נוסף", "%s (%s) — %s; אישר: %s" % (tank, atype, reason, approved))
    db.session.commit()
    return jsonify(ok=True, asset=_asset_json(f), iso_ok=_iso_ok(tank)), 201


@depot_foreign.route("/<int:fid>/end", methods=["POST"])
@depot_admin_required
def end_foreign(fid):
    f = db.session.get(FieldForeignAsset, fid)
    if f is None:
        return jsonify(error="not found"), 404
    if f.ended_at:
        return jsonify(error="%s כבר הוצא מהרשימה ב-%s" % (f.tank_number, f.ended_at.strftime("%d/%m/%Y"))), 409
    note = ((request.get_json(silent=True) or {}).get("note") or "").strip()
    f.ended_at = datetime.utcnow()
    f.ended_by = _actor()
    f.end_note = note[:300] or None
    _log("נכס זר הוצא מהרשימה", "%s%s" % (f.tank_number, (" — " + note) if note else ""))
    db.session.commit()
    return jsonify(ok=True, asset=_asset_json(f))


@depot_foreign.route("/<int:fid>/activity", methods=["POST"])
@depot_admin_required
def add_activity(fid):
    """רישום ידני — לפעילות שקרתה ולא דווחה בטאבלט (או דווחה לפני שהנכס נוסף לרשימה)."""
    f = db.session.get(FieldForeignAsset, fid)
    if f is None:
        return jsonify(error="not found"), 404
    d = request.get_json(silent=True) or {}
    etype = d.get("event_type") if d.get("event_type") in ETYPE_HEB else None
    try:
        at = datetime.strptime("%s %s" % (d.get("date") or "", d.get("time") or "00:00"), "%Y-%m-%d %H:%M")
    except ValueError:
        return jsonify(error="תאריך או שעה לא תקינים"), 400
    if not etype:
        return jsonify(error="צריך לבחור סוג פעילות"), 400
    a = FieldForeignActivity(foreign_asset_id=f.id, tank_number=norm_tank(f.tank_number),
                             asset_type=f.asset_type, event_type=etype, event_at=at,
                             source="ידני", note=((d.get("note") or "").strip()[:300] or None),
                             recorded_by=_actor())
    db.session.add(a)
    _log("פעילות נכס זר נרשמה ידנית", "%s — %s %s" % (f.tank_number, ETYPE_HEB[etype], at.strftime("%d/%m/%Y %H:%M")))
    db.session.commit()
    return jsonify(ok=True, asset=_asset_json(f)), 201
