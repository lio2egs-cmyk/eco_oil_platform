# -*- coding: utf-8 -*-
"""Field-terminals relay (מסופוני שטח) — the cloud mailbox between yard tablets
and the office bridge.

Design (decided with Limor 08/07/2026):
- Tablets (SIM) capture PHYSICAL facts only: asset, event, time, photos,
  wash treatments. Commercial fields are completed at the office.
- The cloud stores and relays; it decides nothing. The office bridge polls,
  files photos per the filing rules, posts rows to the live workbook
  sequentially, then acks — photo bytes are purged on ack.

Auth:
- Terminal endpoints: per-device bearer token (FieldDevice.token).
- Bridge endpoints: FIELD_BRIDGE_TOKEN env var.
- Device management: admin JWT (same admin as the portal).
"""
import json
import os
import secrets
from datetime import datetime, timedelta
from functools import wraps

from flask import Blueprint, request, jsonify
from flask_jwt_extended import jwt_required, get_jwt

from .db import (db, FieldDevice, FieldEvent, FieldPhoto, FieldOnsiteAsset,
                 FieldBoard, FieldInstructions, FieldNotices, FieldPhoneLink, FieldPhonePhoto,
                 FieldForeignAsset, FieldForeignActivity)

field = Blueprint("field", __name__, url_prefix="/field/api")

MAX_PHOTO_BYTES = 8 * 1024 * 1024
MAX_PHOTOS_PER_EVENT = 12
EVENT_TYPES = {"entry", "wash", "exit", "ready", "repairs", "photos"}
# ready = "מוכן ✓" מדוח השחרור; repairs = פעימת התיקונים (20/07)
# photos = "הוספת תמונות" (לימור 17/08): תיעוד בלבד — הגשר מתייק ולא נוגע בקובץ החי
ASSET_TYPES = {"iso", "rt"}
# Column limit of tank_number (String(40)). A real asset id is ~11 chars; anything
# longer is a stray note-row from the workbook — Postgres rejects it and, before
# 15/07/2026, one such row killed the whole onsite snapshot for 6 days.
MAX_TANK_LEN = 40


# --------------------------------------------------------------------- auth
def _bearer_token():
    h = request.headers.get("Authorization", "")
    return h[7:].strip() if h.startswith("Bearer ") else None


def device_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        tok = _bearer_token()
        device = FieldDevice.query.filter_by(token=tok, active=True).first() if tok else None
        if device is None:
            return jsonify({"error": "unauthorized"}), 401
        device.last_seen_at = datetime.utcnow()
        db.session.commit()
        return f(device, *args, **kwargs)
    return wrapper


def bridge_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        expected = os.environ.get("FIELD_BRIDGE_TOKEN")
        if not expected or _bearer_token() != expected:
            return jsonify({"error": "unauthorized"}), 401
        return f(*args, **kwargs)
    return wrapper


def _admin_only():
    claims = get_jwt()
    return claims.get("role") == "admin"


# ---------------------------------------------------- device management (admin)
@field.route("/devices", methods=["POST"])
@jwt_required()
def create_device():
    if not _admin_only():
        return jsonify({"error": "forbidden"}), 403
    data = request.get_json(silent=True) or {}
    worker = (data.get("worker_name") or "").strip()
    if not worker:
        return jsonify({"error": "worker_name required"}), 400
    device = FieldDevice(worker_name=worker, token=secrets.token_hex(24))
    db.session.add(device)
    db.session.commit()
    return jsonify({"id": device.id, "worker_name": worker, "token": device.token}), 201


@field.route("/devices", methods=["GET"])
@jwt_required()
def list_devices():
    if not _admin_only():
        return jsonify({"error": "forbidden"}), 403
    return jsonify({"devices": [
        {"id": d.id, "worker_name": d.worker_name, "active": d.active,
         "last_seen_at": d.last_seen_at.isoformat() if d.last_seen_at else None}
        for d in FieldDevice.query.all()]})


@field.route("/devices/<int:device_id>", methods=["DELETE"])
@jwt_required()
def deactivate_device(device_id):
    if not _admin_only():
        return jsonify({"error": "forbidden"}), 403
    d = db.session.get(FieldDevice, device_id)
    if d is None:
        return jsonify({"error": "not found"}), 404
    d.active = False
    db.session.commit()
    return jsonify({"ok": True})


# ------------------------------------------- pending-reports management (admin)
@field.route("/admin/pending-events", methods=["GET"])
@jwt_required()
def admin_pending_events():
    """Read-only view of reports still waiting for office action.
    Unlike /bridge/pending this NEVER flips status — the bridge flow is untouched."""
    if not _admin_only():
        return jsonify({"error": "forbidden"}), 403
    rows = (FieldEvent.query.filter(FieldEvent.status.in_(("pending", "fetched")))
            .order_by(FieldEvent.id).all())
    return jsonify({"events": [
        {"id": r.id, "worker_name": r.worker_name, "event_type": r.event_type,
         "asset_type": r.asset_type, "tank_number": r.tank_number,
         "event_at": r.event_at.isoformat() if r.event_at else None,
         "status": r.status, "photos": len(r.photos), "note": r.bridge_note}
        for r in rows]})


@field.route("/admin/dismiss-event", methods=["POST"])
@jwt_required()
def admin_dismiss_event():
    """Close a mistaken report so the bridge stops retrying it.
    Body: {"id": ..., "note": "..."} — the note (reason) is mandatory and kept
    on the event record as the audit trail. Photo bytes are intentionally KEPT
    (a dismissed event may never have been fetched — its photos exist nowhere else)."""
    if not _admin_only():
        return jsonify({"error": "forbidden"}), 403
    data = request.get_json(silent=True) or {}
    ev = db.session.get(FieldEvent, data.get("id"))
    if ev is None:
        return jsonify({"error": "not found"}), 404
    if ev.status not in ("pending", "fetched"):
        return jsonify({"error": "already handled"}), 409
    note = (data.get("note") or "").strip()
    if not note:
        return jsonify({"error": "note required"}), 400
    ev.status = "error"
    ev.bridge_note = ("נסגר ידנית במסך הניהול: " + note)[:400]
    db.session.commit()
    return jsonify({"ok": True, "id": ev.id})


# ------------------------------------------------------------- terminal side
@field.route("/events", methods=["POST"])
@device_required
def submit_event(device):
    """Multipart form: 'event' JSON field + photo files (any field name).
    Idempotent by client_uuid — a resend of the same event returns 200, not a dup."""
    try:
        meta = json.loads(request.form.get("event") or "{}")
    except ValueError:
        return jsonify({"error": "bad event json"}), 400

    uuid = (meta.get("client_uuid") or "").strip()
    etype = meta.get("event_type")
    atype = meta.get("asset_type")
    if not uuid or etype not in EVENT_TYPES or atype not in ASSET_TYPES:
        return jsonify({"error": "missing/invalid client_uuid, event_type or asset_type"}), 400

    existing = FieldEvent.query.filter_by(client_uuid=uuid).first()
    if existing is not None:
        return jsonify({"ok": True, "id": existing.id, "duplicate": True}), 200

    try:
        event_at = datetime.fromisoformat(meta.get("event_at"))
    except (TypeError, ValueError):
        event_at = datetime.utcnow()

    ev = FieldEvent(
        client_uuid=uuid,
        device_id=device.id,
        worker_name=device.worker_name,
        event_type=etype,
        asset_type=atype,
        tank_number=(meta.get("tank_number") or "").strip().upper()[:MAX_TANK_LEN] or None,
        event_at=event_at,
        payload=json.dumps(meta.get("payload") or {}, ensure_ascii=False),
    )
    db.session.add(ev)
    db.session.flush()

    n = 0
    for f in request.files.values():
        if n >= MAX_PHOTOS_PER_EVENT:
            break
        blob = f.read(MAX_PHOTO_BYTES + 1)
        if not blob or len(blob) > MAX_PHOTO_BYTES:
            continue
        kind = "plate" if f.name == "plate" else "photo"
        db.session.add(FieldPhoto(event_id=ev.id, kind=kind,
                                  filename=(f.filename or f"photo{n}.jpg")[:200],
                                  mime=f.mimetype or "image/jpeg",
                                  data=blob, size=len(blob)))
        n += 1

    db.session.commit()
    return jsonify({"ok": True, "id": ev.id, "photos": n}), 201


@field.route("/onsite", methods=["GET"])
@device_required
def onsite_assets(device):
    """The wash/exit dropdown: assets currently on site (pushed by the bridge)."""
    atype = request.args.get("asset_type")
    q = FieldOnsiteAsset.query
    if atype in ASSET_TYPES:
        q = q.filter_by(asset_type=atype)
    assets = [
        {"asset_type": a.asset_type, "tank_number": a.tank_number,
         "customer": a.customer, "status": a.status}
        for a in q.order_by(FieldOnsiteAsset.tank_number).all()]
    # נכסים / פעילויות זרים במגרש (13/12/2026): מופיעים בכל המסכים עם סימון;
    # מכל זר שמופיע גם בקובץ — מוצג פעם אחת, כזר (הסימון גובר).
    foreign = active_foreign(atype)
    if foreign:
        keys = {norm_tank(f.tank_number) for f in foreign}
        assets = [a for a in assets if norm_tank(a["tank_number"]) not in keys]
        assets += [{"asset_type": f.asset_type, "tank_number": f.tank_number,
                    "customer": "", "status": "נכס זר", "foreign": True,
                    "foreign_reason": f.reason}
                   for f in foreign]
    return jsonify({"assets": assets})


def norm_tank(t):
    return "".join(str(t or "").split()).upper()


def active_foreign(atype=None):
    q = FieldForeignAsset.query.filter(FieldForeignAsset.ended_at.is_(None))
    if atype in ASSET_TYPES:
        q = q.filter_by(asset_type=atype)
    return q.order_by(FieldForeignAsset.tank_number).all()


@field.route("/board", methods=["GET"])
@device_required
def get_board(device):
    """The live ops board for the tablet (pushed by the bridge every cycle)."""
    b = db.session.get(FieldBoard, 1)
    if b is None or not b.data:
        return jsonify({"board": None, "updated_at": None})
    return jsonify({"board": json.loads(b.data),
                    "updated_at": b.updated_at.isoformat() if b.updated_at else None})


@field.route("/events/status", methods=["GET"])
@device_required
def events_status(device):
    """Terminal polls this to show the worker green 'נקלט במשרד' checkmarks."""
    uuids = [u for u in (request.args.get("uuids") or "").split(",") if u][:50]
    rows = FieldEvent.query.filter(FieldEvent.client_uuid.in_(uuids)).all() if uuids else []
    return jsonify({"events": {
        r.client_uuid: {"status": r.status, "note": r.bridge_note} for r in rows}})


# --------------------------------------------------------------- bridge side
@field.route("/bridge/pending", methods=["GET"])
@bridge_required
def bridge_pending():
    rows = (FieldEvent.query.filter(FieldEvent.status.in_(("pending", "fetched")))
            .order_by(FieldEvent.id).limit(50).all())
    out = []
    for r in rows:
        r.status = "fetched"
        out.append({
            "id": r.id, "client_uuid": r.client_uuid, "worker_name": r.worker_name,
            "device_id": r.device_id,
            "event_type": r.event_type, "asset_type": r.asset_type,
            "tank_number": r.tank_number, "event_at": r.event_at.isoformat(),
            "payload": json.loads(r.payload or "{}"),
            "photos": [{"id": p.id, "kind": p.kind, "filename": p.filename,
                        "mime": p.mime, "size": p.size} for p in r.photos],
        })
    db.session.commit()
    return jsonify({"events": out})


@field.route("/bridge/photo/<int:photo_id>", methods=["GET"])
@bridge_required
def bridge_photo(photo_id):
    p = db.session.get(FieldPhoto, photo_id)
    if p is None or p.data is None:
        return jsonify({"error": "not found"}), 404
    return p.data, 200, {"Content-Type": p.mime or "image/jpeg"}


@field.route("/bridge/ack", methods=["POST"])
@bridge_required
def bridge_ack():
    """Body: {"events": [{"id": 1, "status": "posted"|"error",
                          "tank_number": "...", "note": "..."}]}
    On 'posted' the photo bytes are purged (they now live on O:)."""
    data = request.get_json(silent=True) or {}
    done = 0
    for item in data.get("events", []):
        ev = db.session.get(FieldEvent, item.get("id"))
        if ev is None:
            continue
        status = item.get("status")
        if status not in ("posted", "error"):
            continue
        ev.status = status
        ev.bridge_note = (item.get("note") or "")[:400]
        if item.get("tank_number"):
            ev.tank_number = str(item["tank_number"]).strip().upper()[:MAX_TANK_LEN]
        if status == "posted":
            ev.posted_at = datetime.utcnow()
            for p in ev.photos:
                p.data = None
        done += 1
    db.session.commit()
    return jsonify({"ok": True, "updated": done})


# ------------------------------------- נכסים / פעילויות זרים במגרש (13/12/2026)
@field.route("/bridge/foreign", methods=["GET"])
@bridge_required
def bridge_foreign():
    """הרשימה הפעילה — הגשר שואל בכל סבב ומדלג על הקובץ החי לנכסים האלה."""
    return jsonify({"assets": [
        {"id": f.id, "tank_number": norm_tank(f.tank_number), "asset_type": f.asset_type,
         "reason": f.reason} for f in active_foreign()]})


@field.route("/bridge/foreign-activity", methods=["POST"])
@bridge_required
def bridge_foreign_activity():
    """הגשר רשם דיווח של נכס זר כנוכחות. אידמפוטנטי לפי event_id (סבב שחוזר
    על אותו דיווח לא יוצר שורה כפולה)."""
    d = request.get_json(silent=True) or {}
    tank = norm_tank(d.get("tank_number"))[:MAX_TANK_LEN]
    etype = str(d.get("event_type") or "").strip()[:20]
    try:
        event_at = datetime.fromisoformat(d.get("event_at"))
    except (TypeError, ValueError):
        return jsonify({"error": "event_at required"}), 400
    if not tank or not etype:
        return jsonify({"error": "tank_number and event_type required"}), 400
    eid = d.get("event_id")
    fa = (FieldForeignAsset.query.filter(FieldForeignAsset.ended_at.is_(None))
          .filter(db.func.upper(db.func.replace(FieldForeignAsset.tank_number, " ", "")) == tank)
          .first())
    row = FieldForeignActivity.query.filter_by(event_id=eid).first() if eid else None
    if row is None:
        row = FieldForeignActivity(event_id=eid)
        db.session.add(row)
    row.foreign_asset_id = fa.id if fa else d.get("foreign_asset_id")
    row.tank_number = tank
    row.asset_type = (d.get("asset_type") or "")[:10] or None
    row.event_type = etype
    row.event_at = event_at
    row.worker_name = (d.get("worker_name") or "")[:120] or None
    row.photos = int(d.get("photos") or 0)
    row.folder = (d.get("folder") or "")[:400] or None
    row.source = "מסופון"
    row.note = (d.get("note") or "")[:300] or None
    db.session.commit()
    return jsonify({"ok": True, "id": row.id})


# ------------------------------------------------ office → tablet notices (10/09/2026)
# תור הטיפול (לימור): "תמונה לא קריאה" → דרישה לצלם שוב בטאבלט שדיווח; "בבירור במשרד";
# "להחזיר לנהג". הגשר דוחף את הרשימה המלאה בכל סבב; הטאבלט שואל ומקבל רק את שלו.
@field.route("/bridge/notices", methods=["POST"])
@bridge_required
def bridge_notices():
    data = request.get_json(silent=True) or {}
    notices = data.get("notices")
    if not isinstance(notices, list):
        return jsonify({"error": "notices list required"}), 400
    b = db.session.get(FieldNotices, 1)
    if b is None:
        b = FieldNotices(id=1)
        db.session.add(b)
    b.data = json.dumps(notices, ensure_ascii=False)
    b.updated_at = datetime.utcnow()
    db.session.commit()
    return jsonify({"ok": True, "count": len(notices)})


@field.route("/notices", methods=["GET"])
@device_required
def get_notices(device):
    b = db.session.get(FieldNotices, 1)
    items = []
    if b is not None and b.data:
        try:
            items = json.loads(b.data)
        except ValueError:
            items = []
    mine = [n for n in items if n.get("device_id") in (None, device.id)]
    return jsonify({"notices": mine, "device_id": device.id, "worker_name": device.worker_name,
                    "updated_at": b.updated_at.isoformat() if b is not None and b.updated_at else None})


# -------------------------------------------- phone-photo handoff (08/09/2026)
# אישור לימור: צילום מהטלפון בשטיפה ותיקונים בלבד (לא כניסה/יציאה). הטאבלט
# יוצר קישור-צילום ומציג QR; הטלפון מעלה תמונות תחת הטוקן בלי שום התחברות;
# הטאבלט מושך אותן לתוך האירוע לפני השליחה — הגשר והתיוק לא השתנו.
PHONE_FLOWS = {"wash", "repairs"}
PHONE_LINK_TTL_MIN = 30
PHONE_FLOW_HEB = {"wash": "🧼 שטיפה", "repairs": "🔧 תיקונים"}


def _phone_link(token):
    if not token:
        return None
    return FieldPhoneLink.query.filter_by(token=token).first()


@field.route("/phone-link", methods=["POST"])
@device_required
def create_phone_link(device):
    data = request.get_json(silent=True) or {}
    flow = data.get("flow")
    if flow not in PHONE_FLOWS:
        return jsonify({"error": "phone photos allowed for wash/repairs only"}), 400
    # ניקוי הזדמנותי: קישורים שפג תוקפם מעל שעתיים נמחקים (כולל התמונות)
    cutoff = datetime.utcnow() - timedelta(hours=2)
    for old in FieldPhoneLink.query.filter(FieldPhoneLink.expires_at < cutoff).all():
        db.session.delete(old)
    link = FieldPhoneLink(
        token=secrets.token_urlsafe(24),
        device_id=device.id,
        flow=flow,
        tank=(data.get("tank") or "").strip().upper()[:MAX_TANK_LEN] or None,
        expires_at=datetime.utcnow() + timedelta(minutes=PHONE_LINK_TTL_MIN),
    )
    db.session.add(link)
    db.session.commit()
    scheme = "https" if "localhost" not in request.host and "127.0.0.1" not in request.host else "http"
    return jsonify({"token": link.token,
                    "url": f"{scheme}://{request.host}/phone-cam?t={link.token}",
                    "expires_at": link.expires_at.isoformat()}), 201


@field.route("/phone-link/<token>/qr.svg", methods=["GET"])
@device_required
def phone_link_qr(device, token):
    link = _phone_link(token)
    if link is None:
        return jsonify({"error": "not found"}), 404
    import qrcode
    import qrcode.image.svg
    scheme = "https" if "localhost" not in request.host and "127.0.0.1" not in request.host else "http"
    url = f"{scheme}://{request.host}/phone-cam?t={link.token}"
    img = qrcode.make(url, image_factory=qrcode.image.svg.SvgPathImage,
                      box_size=14, border=2)
    return img.to_string(), 200, {"Content-Type": "image/svg+xml"}


@field.route("/phone-link/<token>/photos", methods=["GET"])
@device_required
def phone_link_photos(device, token):
    """הטאבלט סוקר: אילו תמונות הגיעו מהטלפון תחת הקישור."""
    link = _phone_link(token)
    if link is None:
        return jsonify({"error": "not found"}), 404
    return jsonify({
        "expired": link.expires_at < datetime.utcnow(),
        "photos": [{"id": p.id, "filename": p.filename, "size": p.size}
                   for p in link.photos]})


@field.route("/phone-link/<token>/photo/<int:photo_id>", methods=["GET"])
@device_required
def phone_link_photo(device, token, photo_id):
    link = _phone_link(token)
    p = db.session.get(FieldPhonePhoto, photo_id)
    if link is None or p is None or p.link_id != link.id or p.data is None:
        return jsonify({"error": "not found"}), 404
    return p.data, 200, {"Content-Type": p.mime or "image/jpeg"}


# --- הצד של הטלפון: טוקן בלבד, בלי שום התחברות ---
@field.route("/phone/<token>/info", methods=["GET"])
def phone_info(token):
    link = _phone_link(token)
    if link is None:
        return jsonify({"error": "not found"}), 404
    if link.expires_at < datetime.utcnow():
        return jsonify({"error": "expired"}), 410
    return jsonify({
        "flow": link.flow,
        "flow_heb": PHONE_FLOW_HEB.get(link.flow, link.flow),
        "tank": link.tank or "",
        "uploaded": len(link.photos),
        "max_photos": MAX_PHOTOS_PER_EVENT,
        "seconds_left": int((link.expires_at - datetime.utcnow()).total_seconds()),
    })


@field.route("/phone/<token>/photos", methods=["POST"])
def phone_upload(token):
    link = _phone_link(token)
    if link is None:
        return jsonify({"error": "not found"}), 404
    if link.expires_at < datetime.utcnow():
        return jsonify({"error": "expired"}), 410
    existing = len(link.photos)
    added, rejected = 0, 0
    for f in request.files.values():
        if existing + added >= MAX_PHOTOS_PER_EVENT:
            rejected += 1
            continue
        blob = f.read(MAX_PHOTO_BYTES + 1)
        if not blob or len(blob) > MAX_PHOTO_BYTES:
            rejected += 1
            continue
        db.session.add(FieldPhonePhoto(
            link_id=link.id,
            filename=(f.filename or f"phone{existing + added}.jpg")[:200],
            mime=f.mimetype or "image/jpeg",
            data=blob, size=len(blob)))
        added += 1
    db.session.commit()
    return jsonify({"ok": True, "added": added, "rejected": rejected,
                    "total": existing + added,
                    "max_photos": MAX_PHOTOS_PER_EVENT}), 201


@field.route("/instructions", methods=["GET"])
@device_required
def get_instructions(device):
    """Phase-3 per-tank work instructions (wash type / PPE), pushed by the bridge."""
    b = db.session.get(FieldInstructions, 1)
    if b is None or not b.data:
        return jsonify({"instructions": None, "updated_at": None})
    return jsonify({"instructions": json.loads(b.data),
                    "updated_at": b.updated_at.isoformat() if b.updated_at else None})


@field.route("/bridge/instructions", methods=["POST"])
@bridge_required
def bridge_instructions():
    """Wholesale replace of the per-tank instructions blob. Body: {"instructions": {...}}"""
    data = request.get_json(silent=True) or {}
    instr = data.get("instructions")
    if not isinstance(instr, dict):
        return jsonify({"error": "instructions object required"}), 400
    b = db.session.get(FieldInstructions, 1)
    if b is None:
        b = FieldInstructions(id=1)
        db.session.add(b)
    b.data = json.dumps(instr, ensure_ascii=False)
    b.updated_at = datetime.utcnow()
    db.session.commit()
    return jsonify({"ok": True})


@field.route("/bridge/board", methods=["GET"])
@bridge_required
def bridge_board_get():
    """Read back the current board blob — office-side monitoring (02/08/2026):
    lets the office verify remotely what the bridge last pushed (and when),
    e.g. to prove a bridge restart actually picked up new board code."""
    b = db.session.get(FieldBoard, 1)
    if b is None or not b.data:
        return jsonify({"board": None, "updated_at": None})
    return jsonify({"board": json.loads(b.data),
                    "updated_at": b.updated_at.isoformat() if b.updated_at else None})


@field.route("/bridge/board", methods=["POST"])
@bridge_required
def bridge_board():
    """Wholesale replace of the ops-board blob. Body: {"board": {...}}"""
    data = request.get_json(silent=True) or {}
    board = data.get("board")
    if not isinstance(board, dict):
        return jsonify({"error": "board object required"}), 400
    b = db.session.get(FieldBoard, 1)
    if b is None:
        b = FieldBoard(id=1)
        db.session.add(b)
    b.data = json.dumps(board, ensure_ascii=False)
    b.updated_at = datetime.utcnow()
    db.session.commit()
    return jsonify({"ok": True})


@field.route("/bridge/onsite", methods=["POST"])
@bridge_required
def bridge_onsite():
    """Wholesale replace of the on-site assets snapshot.
    Body: {"assets": [{"asset_type": "iso", "tank_number": "...", "customer": "...", "status": "..."}]}"""
    data = request.get_json(silent=True) or {}
    assets = data.get("assets")
    if not isinstance(assets, list):
        return jsonify({"error": "assets list required"}), 400
    FieldOnsiteAsset.query.delete()
    now = datetime.utcnow()
    skipped = []
    for a in assets[:2000]:
        tank = (a.get("tank_number") or "").strip()
        if not tank or a.get("asset_type") not in ASSET_TYPES:
            continue
        if len(tank) > MAX_TANK_LEN:
            # No silent drops (Limor 15/07/2026): report every skipped row back
            # to the bridge, which raises an office alert for it.
            skipped.append({"asset_type": a["asset_type"], "tank_number": tank[:120],
                            "status": (a.get("status") or "")[:60]})
            continue
        db.session.add(FieldOnsiteAsset(
            asset_type=a["asset_type"], tank_number=tank,
            customer=(a.get("customer") or "")[:200],
            status=(a.get("status") or "")[:60], updated_at=now))
    db.session.commit()
    return jsonify({"ok": True, "skipped": skipped})
