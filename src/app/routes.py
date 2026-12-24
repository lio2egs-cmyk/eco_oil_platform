from flask import Blueprint, request, current_app
from datetime import datetime
from calendar import monthrange
import secrets
from pathlib import Path
from jinja2 import Environment, FileSystemLoader
from xhtml2pdf import pisa
from flask_jwt_extended import jwt_required, get_jwt, get_jwt_identity
from .db import db, Client, DepotPreArrival, Asset, Compartment, WashCycle, WashCertificate, TransportEvent, IsotankWashCycle, RepairEvent, ReleaseDocument, PhotoRecord, Carrier, DisposalEvent, DisposalCertificate, ProducerDeclaration, AgreementDocument
from .auth import get_allowed_client_ids, admin_required
from .declaration_data import STREAMS, STREAM_NAME_TO_CLASSIFICATION, QUANTITY_BANDS

main = Blueprint("main", __name__)


@main.route("/")
def home():
    # The bare domain shows the customer login page.
    from flask import redirect
    return redirect("/login")


# ------------------------
# Clients
# ------------------------
@main.route("/clients", methods=["POST"])
@admin_required
def create_client():
    data = request.get_json() or {}

    client = Client(
        name=data["name"],
        division=data["division"],
        client_type=data.get("client_type"),
        billing_aliases=Client.clean_aliases(data.get("billing_aliases")),
        # המוביל האחראי של יצרן עקיף (לימור 13/08) — הקשר מהחלטת יסוד 4
        parent_client_id=data.get("parent_client_id") or None,
    )

    db.session.add(client)
    db.session.commit()

    return {"message": "Client created successfully", "client_id": client.id}, 201


@main.route("/clients/<int:client_id>", methods=["PUT"])
@admin_required
def update_client(client_id):
    client = db.session.get(Client, client_id)
    if client is None:
        return {"error": "Client not found"}, 404

    data = request.get_json() or {}
    for field in ("name", "division", "client_type", "billing_aliases",
                  "file_short_name"):
        if field in data:
            setattr(client, field, data[field])
    if "billing_aliases" in data:
        client.billing_aliases = Client.clean_aliases(data["billing_aliases"])
    if "parent_client_id" in data:
        # מוביל אחראי (13/08): ריק = ניתוק; אחרת חייב להיות חברה קיימת ושונה
        pid = data.get("parent_client_id") or None
        if pid is not None:
            pid = int(pid)
            if pid == client.id or db.session.get(Client, pid) is None:
                return {"error": "מוביל אחראי לא תקין"}, 400
        client.parent_client_id = pid
    db.session.commit()

    return {
        "message": "Client updated successfully",
        "client": {
            "id": client.id,
            "name": client.name,
            "division": client.division,
            "client_type": client.client_type,
            "billing_aliases": client.billing_aliases,
        },
    }, 200


@main.route("/clients/<int:client_id>/docs-block", methods=["POST"])
@admin_required
def set_client_docs_block(client_id):
    """חסימת/שחרור מסמכים ברמת החברה (לימור 17/08, בקשת הנהלת החשבונות).

    חוסמת אישורי פריקה + טופסי מלווה בלבד — הקיימים וכל מה שייכנס בעתיד;
    ההצהרות ומסמכי ההסכמה נשארים פתוחים. body: {"blocked": true/false,
    "reason": "..."} — הסיבה חובה בחסימה, כדי שתמיד יהיה ברור מי ביקש ולמה."""
    client = db.session.get(Client, client_id)
    if client is None:
        return {"error": "Client not found"}, 404

    data = request.get_json(silent=True) or {}
    blocked = bool(data.get("blocked"))
    if blocked:
        reason = (data.get("reason") or "").strip()
        if not reason:
            return {"error": "חובה לציין סיבה לחסימה"}, 400
        from .db import User

        admin = db.session.get(User, int(get_jwt_identity()))
        client.docs_blocked = True
        client.docs_blocked_at = datetime.utcnow()
        client.docs_blocked_by = (admin.username if admin else None)
        client.docs_blocked_reason = reason
    else:
        client.docs_blocked = False
        client.docs_blocked_at = None
        client.docs_blocked_by = None
        client.docs_blocked_reason = None
    db.session.commit()
    return {
        "id": client.id,
        "docs_blocked": client.docs_blocked,
        "docs_blocked_at": (client.docs_blocked_at.isoformat()
                            if client.docs_blocked_at else None),
        "docs_blocked_by": client.docs_blocked_by,
        "docs_blocked_reason": client.docs_blocked_reason,
    }, 200


@main.route("/clients", methods=["GET"])
@admin_required
def list_clients():
    clients = Client.query.order_by(Client.id).all()
    return {
        "clients": [
            {
                "id": c.id,
                "name": c.name,
                "division": c.division,
                "client_type": c.client_type,
                "billing_aliases": c.billing_aliases,
                "file_short_name": c.file_short_name,
                "parent_client_id": c.parent_client_id,
                "docs_blocked": bool(c.docs_blocked),
                "docs_blocked_at": (c.docs_blocked_at.isoformat()
                                    if c.docs_blocked_at else None),
                "docs_blocked_by": c.docs_blocked_by,
                "docs_blocked_reason": c.docs_blocked_reason,
            }
            for c in clients
        ]
    }, 200


# ------------------------
# Assets
# ------------------------
@main.route("/assets", methods=["POST"])
@admin_required
def create_asset():
    data = request.get_json() or {}

    asset_type = data.get("asset_type")
    allowed_types = {"roadtanker", "isotank"}
    if asset_type not in allowed_types:
        return {"error": f"asset_type must be one of {sorted(list(allowed_types))}"}, 400

    compartments_count = data.get("compartments_count")
    if asset_type == "roadtanker" and compartments_count is not None:
        try:
            compartments_count = int(compartments_count)
        except Exception:
            return {"error": "compartments_count must be an integer"}, 400
        if not (1 <= compartments_count <= 6):
            return {"error": "compartments_count must be between 1 and 6"}, 400

    if asset_type == "isotank":
        compartments_count = None  # לאיזוטנק אין תאים

    asset = Asset(
        identifier=data["identifier"],
        division=data["division"],
        asset_type=asset_type,
        compartments_count=compartments_count,
        process_stage="created"
    )

    db.session.add(asset)
    db.session.commit()

    return {"message": "Asset created successfully", "asset_id": asset.id}, 201


@main.route("/assets", methods=["GET"])
@admin_required
def list_assets():
    status = request.args.get("status")
    asset_type = request.args.get("asset_type")
    process_stage = request.args.get("process_stage")

    query = Asset.query
    if status:
        query = query.filter_by(status=status)
    if asset_type:
        query = query.filter_by(asset_type=asset_type)
    if process_stage:
        query = query.filter_by(process_stage=process_stage)

    assets = query.order_by(Asset.id).all()
    return {
        "assets": [
            {
                "id": a.id,
                "identifier": a.identifier,
                "division": a.division,
                "asset_type": a.asset_type,
                "status": a.status,
                "process_stage": a.process_stage,
                "compartments_count": a.compartments_count,
            }
            for a in assets
        ]
    }, 200


# ------------------------
# Pre-Arrivals
# ------------------------
@main.route("/pre-arrivals", methods=["POST"])
@admin_required
def create_pre_arrival():
    data = request.get_json() or {}

    asset_identifier = data.get("asset_identifier")
    if not asset_identifier:
        return {"error": "asset_identifier is required"}, 400

    declared_compartments_count = data.get("declared_compartments_count")
    declared_wash_compartments = data.get("declared_wash_compartments")  # "2" / "1,3" / None

    asset = Asset.query.filter_by(identifier=asset_identifier).first()
    if not asset:
        asset_type = data.get("asset_type")
        if asset_type not in {"roadtanker", "isotank"}:
            return {
                "error": "asset_type is required and must be 'roadtanker' or 'isotank' when creating a new asset"
            }, 400

        asset = Asset(
            identifier=asset_identifier,
            division="eco_depot",
            asset_type=asset_type,
            status="confirmed",
            process_stage="created",
            compartments_count=None,  # בפועל נקבע בעמדת שטיפה (B)
        )
        db.session.add(asset)
        db.session.commit()

    pre_arrival = DepotPreArrival(
        asset_id=asset.id,
        client_id=data["client_id"],
        msds_filename=data.get("msds_filename"),
            msds_chemical_name=data.get("msds_chemical_name"),
            msds_manufacturer=data.get("msds_manufacturer"),
            msds_hazard_notes=data.get("msds_hazard_notes"),
            requested_service=data.get("requested_service"),
            declared_compartments_count=declared_compartments_count,
            declared_wash_compartments=declared_wash_compartments,
        )

    db.session.add(pre_arrival)
    db.session.commit()

    return {
        "message": "PreArrival created successfully",
        "pre_arrival_id": pre_arrival.id,
        "asset_id": asset.id,
    }, 201


@main.route("/pre-arrivals", methods=["GET"])
@admin_required
def list_pre_arrivals():
    rows = DepotPreArrival.query.order_by(DepotPreArrival.id).all()
    return {
        "pre_arrivals": [
            {
                "id": r.id,
                "asset_id": r.asset_id,
                "client_id": r.client_id,
                "msds_filename": r.msds_filename,
                "msds_chemical_name": r.msds_chemical_name,
                "msds_manufacturer": r.msds_manufacturer,
                "msds_hazard_notes": r.msds_hazard_notes,
                "requested_service": r.requested_service,
                "declared_compartments_count": r.declared_compartments_count,
                "declared_wash_compartments": r.declared_wash_compartments,
                "asset_status": r.asset.status if r.asset else None,
                "asset_process_stage": r.asset.process_stage if r.asset else None,
                "asset_type": r.asset.asset_type if r.asset else None,
                "asset_compartments_count": r.asset.compartments_count if r.asset else None,
            }
            for r in rows
        ]
    }, 200


@main.route("/pre-arrivals/<int:pre_arrival_id>/arrive", methods=["PATCH"])
@admin_required
def mark_pre_arrival_arrived(pre_arrival_id):
    pre = DepotPreArrival.query.get(pre_arrival_id)
    if not pre:
        return {"error": "PreArrival not found"}, 404

    asset = Asset.query.get(pre.asset_id)
    if not asset:
        return {"error": "Asset not found for this PreArrival"}, 404

    asset.status = "arrived"
    if asset.asset_type == "roadtanker":
        asset.process_stage = "waiting"
    else:
        asset.process_stage = "arrived"
    db.session.commit()

    return {
        "message": "Arrived: asset moved to waiting",
        "pre_arrival": {"id": pre.id, "asset_id": pre.asset_id, "client_id": pre.client_id},
        "asset": {
            "id": asset.id,
            "identifier": asset.identifier,
            "asset_type": asset.asset_type,
            "status": asset.status,
            "process_stage": asset.process_stage,
            "compartments_count": asset.compartments_count,
        },
    }, 200


# ------------------------
# Compartments (רק ל-roadtanker)
# ------------------------
@main.route("/assets/<int:asset_id>/compartments/setup", methods=["PATCH"])
@admin_required
def setup_roadtanker_compartments(asset_id):
    """
    שלב עמדת שטיפה (B):
    - מעדכן Asset.compartments_count (המספר בפועל אחרי בדיקה)
    - יוצר אוטומטית Compartment 1..N אם עדיין לא קיימים
    - מעדכן requested_to_wash לפי declared_wash_compartments מה-PreArrival האחרון:
        * אם אין הצהרה -> כל התאים True
        * אם יש הצהרה -> רק התאים המוצהרים True, כל השאר False
    """
    data = request.get_json() or {}
    count = data.get("compartments_count")

    asset = Asset.query.get(asset_id)
    if not asset:
        return {"error": "Asset not found"}, 404

    if asset.asset_type != "roadtanker":
        return {"error": "Compartments setup is only for roadtanker assets"}, 400

    try:
        count = int(count)
    except Exception:
        return {"error": "compartments_count must be an integer"}, 400

    if not (1 <= count <= 6):
        return {"error": "compartments_count must be between 1 and 6"}, 400

    asset.compartments_count = count

    existing_numbers = {c.number for c in asset.compartments}
    created = []
    for n in range(1, count + 1):
        if n not in existing_numbers:
            c = Compartment(asset_id=asset.id, number=n)
            db.session.add(c)
            created.append(n)
    db.session.flush()

    # fetch latest pre-arrival for this asset
    latest_pre = (
        DepotPreArrival.query
        .filter_by(asset_id=asset.id)
        .order_by(DepotPreArrival.id.desc())
        .first()
    )

    declared = (latest_pre.declared_wash_compartments if latest_pre else None)
    declared = declared.strip() if declared else None
    print("DEBUG declared:", declared)

    requested_set = None
    if declared:
        try:
            requested_set = {int(x.strip()) for x in declared.split(",") if x.strip()}
        except Exception:
            return {
                "error": "declared_wash_compartments must be a comma-separated list of numbers (e.g. '2' or '1,3')",
                "declared_wash_compartments": declared,
            }, 400

    for c in asset.compartments:
        if requested_set is None:
            c.requested_to_wash = True
        else:
            c.requested_to_wash = (c.number in requested_set)

    db.session.commit()

    return {
        "message": "Compartments setup completed",
        "asset": {
            "id": asset.id,
            "identifier": asset.identifier,
            "compartments_count": asset.compartments_count,
        },
        "created_compartment_numbers": created,
        "compartments": [
            {
                "id": c.id,
                "number": c.number,
                "last_cargo_material": c.last_cargo_material,
                "requested_to_wash": c.requested_to_wash,
            }
            for c in sorted(asset.compartments, key=lambda x: x.number)
        ],
        "declared_wash_compartments": declared if declared else None,
    }, 200


@main.route("/assets/<int:asset_id>/compartments", methods=["GET"])
@admin_required
def list_compartments(asset_id):
    asset = Asset.query.get(asset_id)
    if not asset:
        return {"error": "Asset not found"}, 404

    return {
        "asset": {
            "id": asset.id,
            "identifier": asset.identifier,
            "asset_type": asset.asset_type,
        },
        "compartments": [
            {
                "id": c.id,
                "number": c.number,
                "last_cargo_material": c.last_cargo_material,
                "requested_to_wash": c.requested_to_wash,
            }
            for c in sorted(asset.compartments, key=lambda x: x.number)
        ],
    }, 200


# ------------------------
# Wash Cycles (לפי תא)
# ------------------------
@main.route("/assets/<int:asset_id>/compartments/<int:number>/wash-cycles", methods=["POST"])
@admin_required
def start_wash_cycle(asset_id, number):
    data = request.get_json() or {}

    asset = Asset.query.get(asset_id)
    if not asset:
        return {"error": "Asset not found"}, 404

    if asset.asset_type != "roadtanker":
        return {"error": "Wash cycles by compartment are only for roadtanker (isotank will be handled separately later)"}, 400

    comp = Compartment.query.filter_by(asset_id=asset_id, number=number).first()
    if not comp:
        return {"error": f"Compartment {number} not found for this asset. Run /assets/{asset_id}/compartments/setup first."}, 404

    # Hard rule: cannot start wash on a compartment that wasn't requested
    if comp.requested_to_wash is False:
        latest_pre = (
            DepotPreArrival.query
            .filter_by(asset_id=asset.id)
            .order_by(DepotPreArrival.id.desc())
            .first()
        )
        declared = (latest_pre.declared_wash_compartments if latest_pre else None)
        declared = (declared or "").strip()

        return {
            "error": f"Compartment {number} was not requested to wash (declared_wash_compartments='{declared}')",
            "declared_wash_compartments": declared if declared else None,
        }, 400

    last_cycle = (
        WashCycle.query.filter_by(compartment_id=comp.id)
        .order_by(WashCycle.cycle_number.desc())
        .first()
    )
    next_num = 1 if not last_cycle else last_cycle.cycle_number + 1

    cycle = WashCycle(
        compartment_id=comp.id,
        cycle_number=next_num,
        chemical_used=data.get("chemical_used"),
        notes=data.get("notes"),
    )
    db.session.add(cycle)

    asset.process_stage = "washing"
    db.session.commit()

    return {
        "message": "Wash cycle started",
        "asset": {"id": asset.id, "process_stage": asset.process_stage, "status": asset.status},
        "compartment": {"id": comp.id, "number": comp.number, "requested_to_wash": comp.requested_to_wash},
        "wash_cycle": {
            "id": cycle.id,
            "compartment_id": cycle.compartment_id,
            "cycle_number": cycle.cycle_number,
            "chemical_used": cycle.chemical_used,
            "notes": cycle.notes,
            "started_at": cycle.started_at,
        },
    }, 201


@main.route("/wash-cycles/<int:cycle_id>/finish", methods=["PATCH"])
@admin_required
def finish_wash_cycle(cycle_id):
    data = request.get_json() or {}

    cycle = WashCycle.query.get(cycle_id)
    if not cycle:
        return {"error": "Wash cycle not found"}, 404

    cycle.result = data.get("result")  # pass / fail
    cycle.ended_at = db.func.now()
    cycle.notes = data.get("notes", cycle.notes)

    cycle.checked_by_role = data.get("checked_by_role", cycle.checked_by_role)
    cycle.checked_by_name = data.get("checked_by_name", cycle.checked_by_name)

        # אם זה roadtanker – לבדוק האם כל התאים שנדרשו לשטיפה עברו PASS
    asset = cycle.compartment.asset

    if asset and asset.asset_type == "roadtanker":
        requested_comps = [c for c in asset.compartments if c.requested_to_wash]

        all_passed = True
        for c in requested_comps:
            last_cycle = (
                WashCycle.query.filter_by(compartment_id=c.id)
                .order_by(WashCycle.cycle_number.desc())
                .first()
            )

            if not last_cycle or last_cycle.result != "pass":
                all_passed = False
                break
        db.session.commit()
        if all_passed:
            asset.status = "ready_for_release"
            asset.process_stage = "ready_for_release"

            db.session.commit()            

    return {
        "message": "Wash cycle finished",
        "wash_cycle": {
            "id": cycle.id,
            "compartment_id": cycle.compartment_id,
            "cycle_number": cycle.cycle_number,
            "result": cycle.result,
            "started_at": cycle.started_at,
            "ended_at": cycle.ended_at,
            "checked_by_role": cycle.checked_by_role,
            "checked_by_name": cycle.checked_by_name,
        },
    }, 200

@main.route("/assets/<int:asset_id>/ready-for-release", methods=["PATCH"])
@admin_required
def mark_ready_for_release(asset_id):
    asset = Asset.query.get(asset_id)
    if not asset:
        return {"error": "Asset not found"}, 404

    # כרגע אנחנו מיישמים את זה רק ל-roadtanker
    if asset.asset_type != "roadtanker":
        return {"error": "ready-for-release is currently implemented only for roadtanker"}, 400

    # חייבים תאים מוגדרים
    if not asset.compartments or not asset.compartments_count:
        return {"error": "No compartments found. Run /assets/<id>/compartments/setup first."}, 400

    # בודקים רק תאים שהלקוח ביקש לשטוף (או ברירת מחדל: כולם True)
    to_check = [c for c in asset.compartments if getattr(c, "requested_to_wash", True) is True]

    if not to_check:
        return {"error": "No compartments marked as requested_to_wash=True"}, 400

    problems = []
    for c in to_check:
        last_cycle = (
            WashCycle.query.filter_by(compartment_id=c.id)
            .order_by(WashCycle.cycle_number.desc())
            .first()
        )
        if not last_cycle:
            problems.append({"compartment": c.number, "error": "no wash cycles found"})
            continue

        if last_cycle.result != "pass" or last_cycle.ended_at is None:
            problems.append({
                "compartment": c.number,
                "error": "last cycle is not a completed PASS",
                "last_cycle_number": last_cycle.cycle_number,
                "last_cycle_result": last_cycle.result,
                "last_cycle_ended_at": str(last_cycle.ended_at) if last_cycle.ended_at else None,
            })

    if problems:
        return {
            "error": "Not ready for release: some requested compartments are not completed PASS",
            "details": problems,
        }, 400

    # הכל עבר QC -> מוכנים לשחרור (פה בעתיד נחבר הפקת תעודת שטיפה)
    asset.process_stage = "ready_for_release"
    db.session.commit()

    return {
        "message": "Asset marked as ready_for_release",
        "asset": {
            "id": asset.id,
            "identifier": asset.identifier,
            "asset_type": asset.asset_type,
            "status": asset.status,
            "process_stage": asset.process_stage,
        },
    }, 200
# ------------------------
# Asset status (summary)
# ------------------------
@main.route("/assets/<int:asset_id>/status", methods=["GET"])
@admin_required
def get_asset_status(asset_id):
    asset = Asset.query.get(asset_id)
    if not asset:
        return {"error": "Asset not found"}, 404

    pre_arrival = (
        DepotPreArrival.query
        .filter_by(asset_id=asset.id)
        .order_by(DepotPreArrival.id.desc())
        .first()
    )

    compartments = []
    if asset.asset_type == "roadtanker":
        for c in sorted(asset.compartments, key=lambda x: x.number):
            cycles = [
                {
                    "cycle_number": wc.cycle_number,
                    "result": wc.result,
                    "started_at": wc.started_at,
                    "ended_at": wc.ended_at
                }
                for wc in c.wash_cycles
            ]

            compartments.append({
                "number": c.number,
                "last_cargo_material": c.last_cargo_material,
                "requested_to_wash": c.requested_to_wash,
                "wash_cycles": cycles
            })

    isotank_data = {}
    if asset.asset_type == "isotank":
        wash_cycles = [
            {
                "cycle_number": wc.cycle_number,
                "chemical_used": wc.chemical_used,
                "result": wc.result,
                "started_at": wc.started_at,
                "ended_at": wc.ended_at,
                "checked_by_name": wc.checked_by_name,
                "checked_by_role": wc.checked_by_role,
                "notes": wc.notes,
            }
            for wc in sorted(asset.isotank_wash_cycles, key=lambda x: x.cycle_number)
        ]

        repair_events = [
            {
                "id": r.id,
                "description": r.description,
                "result": r.result,
                "checked_by_name": r.checked_by_name,
                "price": r.price,
                "notes": r.notes,
            }
            for r in asset.repair_events
        ]

        transport_events = [
            {
                "id": t.id,
                "direction": t.direction,
                "transport_by": t.transport_by,
                "carrier_name": t.carrier_name,
                "origin": t.origin,
                "destination": t.destination,
                "transport_date": t.transport_date,
                "price": t.price,
            }
            for t in asset.transport_events
        ]

        release_doc = (
            ReleaseDocument.query
            .filter_by(asset_id=asset.id)
            .first()
        )

        isotank_data = {
            "wash_cycles": wash_cycles,
            "repair_events": repair_events,
            "transport_events": transport_events,
            "release_document": {
                "id": release_doc.id,
                "client_name": release_doc.client_name,
                "carrier_name": release_doc.carrier_name,
                "estimated_pickup_date": release_doc.estimated_pickup_date,
                "destination": release_doc.destination,
                "is_ready_for_pickup": release_doc.is_ready_for_pickup,
                "issued_at": release_doc.issued_at,
            } if release_doc else None,
        }

    return {
        "asset": {
            "id": asset.id,
            "identifier": asset.identifier,
            "asset_type": asset.asset_type,
            "status": asset.status,
            "process_stage": asset.process_stage,
            "compartments_count": asset.compartments_count
        },
        "pre_arrival": {
            "id": pre_arrival.id if pre_arrival else None,
            "requested_service": pre_arrival.requested_service if pre_arrival else None,
            "declared_compartments_count": pre_arrival.declared_compartments_count if pre_arrival else None,
            "declared_wash_compartments": pre_arrival.declared_wash_compartments if pre_arrival else None
        },
        "compartments": compartments,
        "isotank_data": isotank_data if asset.asset_type == "isotank" else None,
    }, 200

# ------------------------
# Wash Certificates
# ------------------------
@main.route("/assets/<int:asset_id>/wash-certificate", methods=["POST"])
@admin_required
def issue_wash_certificate(asset_id):
    data = request.get_json() or {}
    wash_completed_at = data.get("wash_completed_at")
    if wash_completed_at:
        wash_completed_at = datetime.fromisoformat(wash_completed_at)

    asset = Asset.query.get(asset_id)
    if not asset:
        return {"error": "Asset not found"}, 404

    if asset.asset_type not in ("roadtanker", "isotank"):
        return {"error": "Wash certificate is only for roadtanker or isotank"}, 400

    if asset.status != "ready_for_release":
        return {
            "error": "Wash certificate can only be issued when asset.status == 'ready_for_release'",
            "current_status": asset.status
        }, 400

    existing = WashCertificate.query.filter_by(asset_id=asset.id).first()
    if existing:
        return {
            "error": "Wash certificate already exists for this asset",
            "certificate_id": existing.id
        }, 400

    # לאיזוטנק — בדיקה שיש מחזור שטיפה מאושר
    if asset.asset_type == "isotank":
        last_wash = (
            IsotankWashCycle.query
            .filter_by(asset_id=asset.id)
            .order_by(IsotankWashCycle.cycle_number.desc())
            .first()
        )
        if not last_wash or last_wash.result != "pass":
            return {
                "error": "Cannot issue certificate: no approved wash cycle found",
                "last_wash_result": last_wash.result if last_wash else None
            }, 400

        total_cycles = IsotankWashCycle.query.filter_by(asset_id=asset.id).count()
    else:
        total_cycles = None

    cert = WashCertificate(
        asset_id=asset.id,
        issued_by_name=data["issued_by_name"],
        issued_by_role=data["issued_by_role"],
        notes=data.get("notes"),
        client_name=data.get("client_name"),
        client_address=data.get("client_address"),
        last_cargo=data.get("last_cargo"),
        wash_completed_at=wash_completed_at,
        drying_performed=data.get("drying_performed"),
        cleaning_details=data.get("cleaning_details"),
        additional_services=data.get("additional_services"),
        total_wash_cycles=total_cycles,
        service_transportation=data.get("service_transportation"),
        service_polish=data.get("service_polish"),
        service_repair=data.get("service_repair"),
        service_photo_set=data.get("service_photo_set"),
        service_vacuum_test=data.get("service_vacuum_test"),
        service_storage=data.get("service_storage"),
        service_maintenance=data.get("service_maintenance"),
        service_test=data.get("service_test"),
    )
    db.session.add(cert)
    db.session.commit()

    if asset.asset_type == "roadtanker":
            pdf_path, pdf_error = generate_roadtanker_wash_certificate(cert, asset)
    else:
            pdf_path, pdf_error = None, None

    return {
        "message": "Wash certificate issued",
        "certificate": {
            "id": cert.id,
            "asset_id": cert.asset_id,
            "asset_type": asset.asset_type,
            "issued_at": cert.issued_at,
            "issued_by_name": cert.issued_by_name,
            "issued_by_role": cert.issued_by_role,
            "client_name": cert.client_name,
            "client_address": cert.client_address,
            "last_cargo": cert.last_cargo,
            "wash_completed_at": cert.wash_completed_at,
            "drying_performed": cert.drying_performed,
            "cleaning_details": cert.cleaning_details,
            "additional_services": cert.additional_services,
            "total_wash_cycles": cert.total_wash_cycles,
            "service_transportation": cert.service_transportation,
            "service_polish": cert.service_polish,
            "service_repair": cert.service_repair,
            "service_photo_set": cert.service_photo_set,
            "service_vacuum_test": cert.service_vacuum_test,
            "service_storage": cert.service_storage,
            "service_maintenance": cert.service_maintenance,
            "service_test": cert.service_test,
            "status": cert.status,
            "pdf_saved_to": pdf_path,
            "pdf_error": pdf_error,
        }
    }, 201

@main.route("/wash-certificates/<int:certificate_id>", methods=["GET"])
@admin_required
def get_wash_certificate(certificate_id):
    cert = WashCertificate.query.get(certificate_id)
    if not cert:
        return {"error": "Wash certificate not found"}, 404

    return {
        "certificate": {
            "id": cert.id,
            "asset_id": cert.asset_id,
            "asset_identifier": cert.asset.identifier if cert.asset else None,
            "issued_at": cert.issued_at,
            "issued_by_name": cert.issued_by_name,
            "issued_by_role": cert.issued_by_role,
            "notes": cert.notes,
            "status": cert.status
        }
    }, 200

@main.route("/isotanks/<int:asset_id>/send-to-storage", methods=["PATCH"])
@admin_required
def isotank_send_to_storage(asset_id):
    asset = Asset.query.get(asset_id)
    if not asset:
        return {"error": "Asset not found"}, 404

    if asset.asset_type != "isotank":
        return {"error": "This endpoint is only for isotank assets"}, 400

    if asset.status != "arrived":
        return {
            "error": "Asset must have status 'arrived' to be sent to storage",
            "current_status": asset.status
        }, 400

    if asset.process_stage not in ("arrived", "washing", "in_repair", "transport"):
        return {
            "error": f"Cannot move to in_storage from current stage: {asset.process_stage}",
            "current_process_stage": asset.process_stage
        }, 400

    asset.process_stage = "in_storage"
    db.session.commit()

    return {
        "message": "Isotank moved to in_storage",
        "asset": {
            "id": asset.id,
            "identifier": asset.identifier,
            "status": asset.status,
            "process_stage": asset.process_stage,
        }
    }, 200

@main.route("/isotanks/<int:asset_id>/send-to-washing", methods=["PATCH"])
@admin_required
def isotank_send_to_washing(asset_id):
    asset = Asset.query.get(asset_id)
    if not asset:
        return {"error": "Asset not found"}, 404

    if asset.asset_type != "isotank":
        return {"error": "This endpoint is only for isotank assets"}, 400

    if asset.status != "arrived":
        return {
            "error": "Asset must have status 'arrived' to be sent to washing",
            "current_status": asset.status
        }, 400

    if asset.process_stage not in ("arrived", "in_storage", "in_repair"):
        return {
            "error": f"Cannot move to washing from current stage: {asset.process_stage}",
            "current_process_stage": asset.process_stage
        }, 400

    asset.process_stage = "washing"
    db.session.commit()

    return {
        "message": "Isotank moved to washing",
        "asset": {
            "id": asset.id,
            "identifier": asset.identifier,
            "status": asset.status,
            "process_stage": asset.process_stage,
        }
    }, 200

@main.route("/isotanks/<int:asset_id>/send-to-repair", methods=["PATCH"])
@admin_required
def isotank_send_to_repair(asset_id):
    asset = Asset.query.get(asset_id)
    if not asset:
        return {"error": "Asset not found"}, 404

    if asset.asset_type != "isotank":
        return {"error": "This endpoint is only for isotank assets"}, 400

    if asset.status != "arrived":
        return {
            "error": "Asset must have status 'arrived' to be sent to repair",
            "current_status": asset.status
        }, 400

    if asset.process_stage not in ("arrived", "in_storage", "washing"):
        return {
            "error": f"Cannot move to in_repair from current stage: {asset.process_stage}",
            "current_process_stage": asset.process_stage
        }, 400

    asset.process_stage = "in_repair"
    db.session.commit()

    return {
        "message": "Isotank moved to in_repair",
        "asset": {
            "id": asset.id,
            "identifier": asset.identifier,
            "status": asset.status,
            "process_stage": asset.process_stage,
        }
    }, 200

@main.route("/isotanks/<int:asset_id>/transport-events", methods=["POST"])
@admin_required
def create_transport_event(asset_id):
    data = request.get_json() or {}

    asset = Asset.query.get(asset_id)
    if not asset:
        return {"error": "Asset not found"}, 404

    if asset.asset_type != "isotank":
        return {"error": "Transport events are only for isotank assets"}, 400

    # ולידציה של שדות חובה
    direction = data.get("direction")
    if direction not in ("inbound", "outbound"):
        return {"error": "direction must be 'inbound' or 'outbound'"}, 400

    transport_by = data.get("transport_by")
    if transport_by not in ("eco_depot", "external"):
        return {"error": "transport_by must be 'eco_depot' or 'external'"}, 400

    transport_date = data.get("transport_date")
    if not transport_date:
        return {"error": "transport_date is required"}, 400
    try:
        transport_date = datetime.fromisoformat(transport_date)
    except Exception:
        return {"error": "transport_date must be a valid ISO date (e.g. '2026-03-08T10:00:00')"}, 400

    # carrier_name חובה כש external
    carrier_name = data.get("carrier_name")
    if transport_by == "external" and not carrier_name:
        return {"error": "carrier_name is required when transport_by is 'external'"}, 400

    # price רלוונטי רק כש eco_depot
    price = data.get("price")
    if transport_by == "external" and price:
        return {"error": "price is not relevant when transport_by is 'external'"}, 400

    event = TransportEvent(
        asset_id=asset.id,
        direction=direction,
        transport_by=transport_by,
        carrier_name=carrier_name,
        origin=data.get("origin"),
        destination=data.get("destination"),
        transport_date=transport_date,
        price=price,
        notes=data.get("notes"),
    )
    db.session.add(event)
    db.session.commit()

    return {
        "message": "Transport event created",
        "transport_event": {
            "id": event.id,
            "asset_id": event.asset_id,
            "direction": event.direction,
            "transport_by": event.transport_by,
            "carrier_name": event.carrier_name,
            "origin": event.origin,
            "destination": event.destination,
            "transport_date": event.transport_date,
            "price": event.price,
            "notes": event.notes,
        }
    }, 201

@main.route("/isotanks/<int:asset_id>/wash-cycles", methods=["POST"])
@admin_required
def start_isotank_wash_cycle(asset_id):
    data = request.get_json() or {}

    asset = Asset.query.get(asset_id)
    if not asset:
        return {"error": "Asset not found"}, 404

    if asset.asset_type != "isotank":
        return {"error": "This endpoint is only for isotank assets"}, 400

    if asset.status != "arrived":
        return {
            "error": "Asset must have status 'arrived' to start a wash cycle",
            "current_status": asset.status
        }, 400

    if asset.process_stage != "washing":
        return {
            "error": "Asset must be in process_stage 'washing' to start a wash cycle",
            "current_process_stage": asset.process_stage
        }, 400

    last_cycle = (
        IsotankWashCycle.query
        .filter_by(asset_id=asset.id)
        .order_by(IsotankWashCycle.cycle_number.desc())
        .first()
    )
    next_num = 1 if not last_cycle else last_cycle.cycle_number + 1

    cycle = IsotankWashCycle(
        asset_id=asset.id,
        cycle_number=next_num,
        chemical_used=data.get("chemical_used"),
        notes=data.get("notes"),
    )
    db.session.add(cycle)
    db.session.commit()

    return {
        "message": "Isotank wash cycle started",
        "asset": {
            "id": asset.id,
            "identifier": asset.identifier,
            "status": asset.status,
            "process_stage": asset.process_stage,
        },
        "wash_cycle": {
            "id": cycle.id,
            "cycle_number": cycle.cycle_number,
            "chemical_used": cycle.chemical_used,
            "started_at": cycle.started_at,
            "notes": cycle.notes,
        }
    }, 201


@main.route("/isotank-wash-cycles/<int:cycle_id>/finish", methods=["PATCH"])
@admin_required
def finish_isotank_wash_cycle(cycle_id):
    data = request.get_json() or {}

    cycle = IsotankWashCycle.query.get(cycle_id)
    if not cycle:
        return {"error": "Isotank wash cycle not found"}, 404

    result = data.get("result")
    if result not in ("pass", "fail"):
        return {"error": "result must be 'pass' or 'fail'"}, 400

    cycle.result = result
    cycle.ended_at = datetime.utcnow()
    cycle.notes = data.get("notes", cycle.notes)
    cycle.checked_by_name = data.get("checked_by_name")
    cycle.checked_by_role = data.get("checked_by_role", cycle.checked_by_role)

    db.session.commit()

    pdf_path, pdf_error = generate_isotank_wash_certificate(cycle, cycle.asset)

    return {
        "message": "Isotank wash cycle finished",
        "wash_cycle": {
            "id": cycle.id,
            "asset_id": cycle.asset_id,
            "cycle_number": cycle.cycle_number,
            "result": cycle.result,
            "started_at": cycle.started_at,
            "ended_at": cycle.ended_at,
            "checked_by_name": cycle.checked_by_name,
            "checked_by_role": cycle.checked_by_role,
            "notes": cycle.notes,
            "pdf_saved_to": pdf_path,
            "pdf_error": pdf_error,
        }
    }, 200

@main.route("/isotanks/<int:asset_id>/repair-events", methods=["POST"])
@admin_required
def create_repair_event(asset_id):
    data = request.get_json() or {}

    asset = Asset.query.get(asset_id)
    if not asset:
        return {"error": "Asset not found"}, 404

    if asset.asset_type != "isotank":
        return {"error": "Repair events are only for isotank assets"}, 400

    if asset.status != "arrived":
        return {
            "error": "Asset must have status 'arrived' to create a repair event",
            "current_status": asset.status
        }, 400

    if asset.process_stage != "in_repair":
        return {
            "error": "Asset must be in process_stage 'in_repair' to create a repair event",
            "current_process_stage": asset.process_stage
        }, 400

    result = data.get("result")
    if result not in ("pass", "fail"):
        return {"error": "result must be 'pass' or 'fail'"}, 400

    event = RepairEvent(
        asset_id=asset.id,
        description=data.get("description"),
        result=result,
        checked_by_name=data.get("checked_by_name"),
        checked_by_role=data.get("checked_by_role", "qc"),
        price=data.get("price"),
        notes=data.get("notes"),
    )
    db.session.add(event)
    db.session.commit()

    return {
        "message": "Repair event created",
        "repair_event": {
            "id": event.id,
            "asset_id": event.asset_id,
            "description": event.description,
            "result": event.result,
            "checked_by_name": event.checked_by_name,
            "checked_by_role": event.checked_by_role,
            "price": event.price,
            "notes": event.notes,
        }
    }, 201

@main.route("/isotanks/<int:asset_id>/mark-ready-for-release", methods=["PATCH"])
@admin_required
def isotank_mark_ready_for_release(asset_id):
    asset = Asset.query.get(asset_id)
    if not asset:
        return {"error": "Asset not found"}, 404

    if asset.asset_type != "isotank":
        return {"error": "This endpoint is only for isotank assets"}, 400

    if asset.status != "arrived":
        return {
            "error": "Asset must have status 'arrived'",
            "current_status": asset.status
        }, 400

    # בדיקת שטיפה — חובה
    last_wash = (
        IsotankWashCycle.query
        .filter_by(asset_id=asset.id)
        .order_by(IsotankWashCycle.cycle_number.desc())
        .first()
    )
    if not last_wash or last_wash.result != "pass":
        return {
            "error": "Asset cannot be marked ready: no approved wash cycle found",
            "last_wash_result": last_wash.result if last_wash else None
        }, 400

    # בדיקת תיקון — רק אם קיים
    last_repair = (
        RepairEvent.query
        .filter_by(asset_id=asset.id)
        .order_by(RepairEvent.id.desc())
        .first()
    )
    if last_repair and last_repair.result != "pass":
        return {
            "error": "Asset cannot be marked ready: last repair event is not approved",
            "last_repair_result": last_repair.result
        }, 400

    asset.status = "ready_for_release"
    asset.process_stage = "ready_for_release"
    db.session.commit()

    return {
        "message": "Isotank marked as ready for release",
        "asset": {
            "id": asset.id,
            "identifier": asset.identifier,
            "status": asset.status,
            "process_stage": asset.process_stage,
        }
    }, 200

@main.route("/isotanks/<int:asset_id>/release-document", methods=["POST"])
@admin_required
def create_release_document(asset_id):
    data = request.get_json() or {}

    asset = Asset.query.get(asset_id)
    if not asset:
        return {"error": "Asset not found"}, 404

    if asset.asset_type != "isotank":
        return {"error": "Release document is only for isotank assets"}, 400

    if asset.status != "ready_for_release":
        return {
            "error": "Release document can only be created when asset.status == 'ready_for_release'",
            "current_status": asset.status
        }, 400

    # ולידציה של שדות חובה
    client_name = data.get("client_name")
    if not client_name:
        return {"error": "client_name is required"}, 400

    issued_by_name = data.get("issued_by_name")
    if not issued_by_name:
        return {"error": "issued_by_name is required"}, 400

    issued_by_role = data.get("issued_by_role")
    if not issued_by_role:
        return {"error": "issued_by_role is required"}, 400

    carrier_type = data.get("carrier_type")
    if carrier_type and carrier_type not in ("eco_depot", "external"):
        return {"error": "carrier_type must be 'eco_depot' or 'external'"}, 400

    estimated_pickup_date = data.get("estimated_pickup_date")
    if estimated_pickup_date:
        try:
            estimated_pickup_date = datetime.fromisoformat(estimated_pickup_date)
        except Exception:
            return {"error": "estimated_pickup_date must be a valid ISO date"}, 400

    doc = ReleaseDocument(
        asset_id=asset.id,
        client_name=client_name,
        carrier_name=data.get("carrier_name"),
        carrier_type=carrier_type,
        estimated_pickup_date=estimated_pickup_date,
        destination=data.get("destination"),
        wash_approved=data.get("wash_approved"),
        drying_approved=data.get("drying_approved"),
        is_ready_for_pickup=data.get("is_ready_for_pickup", False),
        notes=data.get("notes"),
        issued_by_name=issued_by_name,
        issued_by_role=issued_by_role,
    )
    db.session.add(doc)
    db.session.commit()

    pdf_path, pdf_error = generate_isotank_release_document_pdf(doc, asset)

    return {
        "message": "Release document created",
        "release_document": {
            "id": doc.id,
            "asset_id": doc.asset_id,
            "client_name": doc.client_name,
            "carrier_name": doc.carrier_name,
            "carrier_type": doc.carrier_type,
            "estimated_pickup_date": doc.estimated_pickup_date,
            "destination": doc.destination,
            "wash_approved": doc.wash_approved,
            "drying_approved": doc.drying_approved,
            "is_ready_for_pickup": doc.is_ready_for_pickup,
            "notes": doc.notes,
            "issued_at": doc.issued_at,
            "issued_by_name": doc.issued_by_name,
            "issued_by_role": doc.issued_by_role,
            "pdf_saved_to": pdf_path,
            "pdf_error": pdf_error,
        }
    }, 201

@main.route("/assets/<int:asset_id>/release", methods=["PATCH"])
@admin_required
def release_asset(asset_id):
    asset = Asset.query.get(asset_id)
    if not asset:
        return {"error": "Asset not found"}, 404

    if asset.status != "ready_for_release":
        return {
            "error": "Asset must have status 'ready_for_release' to be released",
            "current_status": asset.status
        }, 400

    # רואדטנקר — חייב תעודת שטיפה
    if asset.asset_type == "roadtanker":
        cert = WashCertificate.query.filter_by(asset_id=asset.id).first()
        if not cert:
            return {
                "error": "Cannot release roadtanker: no wash certificate found"
            }, 400

    # איזוטנק — חייב תעודת שחרור
    if asset.asset_type == "isotank":
        release_doc = ReleaseDocument.query.filter_by(asset_id=asset.id).first()
        if not release_doc:
            return {
                "error": "Cannot release isotank: no release document found"
            }, 400

    asset.status = "released"
    asset.process_stage = "released"
    db.session.commit()

    return {
        "message": "Asset released successfully",
        "asset": {
            "id": asset.id,
            "identifier": asset.identifier,
            "asset_type": asset.asset_type,
            "status": asset.status,
            "process_stage": asset.process_stage,
        }
    }, 200

@main.route("/wash-certificates", methods=["GET"])
@admin_required
def list_wash_certificates():
    asset_type = request.args.get("asset_type")

    query = WashCertificate.query
    if asset_type:
        query = query.join(Asset).filter(Asset.asset_type == asset_type)

    certs = query.order_by(WashCertificate.id).all()

    return {
        "wash_certificates": [
            {
                "id": c.id,
                "asset_id": c.asset_id,
                "asset_identifier": c.asset.identifier if c.asset else None,
                "asset_type": c.asset.asset_type if c.asset else None,
                "issued_at": c.issued_at,
                "issued_by_name": c.issued_by_name,
                "client_name": c.client_name,
                "last_cargo": c.last_cargo,
                "status": c.status,
            }
            for c in certs
        ]
    }, 200

@main.route("/isotanks/<int:asset_id>/wash-cycles", methods=["GET"])
@admin_required
def list_isotank_wash_cycles(asset_id):
    asset = Asset.query.get(asset_id)
    if not asset or asset.asset_type != "isotank":
        return {"error": "Isotank not found"}, 404

    cycles = sorted(asset.isotank_wash_cycles, key=lambda x: x.cycle_number)
    return {
        "asset_id": asset_id,
        "asset_identifier": asset.identifier,
        "wash_cycles": [
            {
                "id": wc.id,
                "cycle_number": wc.cycle_number,
                "chemical_used": wc.chemical_used,
                "result": wc.result,
                "started_at": wc.started_at,
                "ended_at": wc.ended_at,
                "checked_by_name": wc.checked_by_name,
                "checked_by_role": wc.checked_by_role,
                "notes": wc.notes,
            }
            for wc in cycles
        ]
    }, 200


@main.route("/isotanks/<int:asset_id>/repair-events", methods=["GET"])
@admin_required
def list_isotank_repair_events(asset_id):
    asset = Asset.query.get(asset_id)
    if not asset or asset.asset_type != "isotank":
        return {"error": "Isotank not found"}, 404

    return {
        "asset_id": asset_id,
        "asset_identifier": asset.identifier,
        "repair_events": [
            {
                "id": r.id,
                "description": r.description,
                "result": r.result,
                "checked_by_name": r.checked_by_name,
                "checked_by_role": r.checked_by_role,
                "price": r.price,
                "notes": r.notes,
            }
            for r in asset.repair_events
        ]
    }, 200


@main.route("/isotanks/<int:asset_id>/transport-events", methods=["GET"])
@admin_required
def list_isotank_transport_events(asset_id):
    asset = Asset.query.get(asset_id)
    if not asset or asset.asset_type != "isotank":
        return {"error": "Isotank not found"}, 404

    return {
        "asset_id": asset_id,
        "asset_identifier": asset.identifier,
        "transport_events": [
            {
                "id": t.id,
                "direction": t.direction,
                "transport_by": t.transport_by,
                "carrier_name": t.carrier_name,
                "origin": t.origin,
                "destination": t.destination,
                "transport_date": t.transport_date,
                "price": t.price,
                "notes": t.notes,
            }
            for t in asset.transport_events
        ]
    }, 200


@main.route("/isotanks/<int:asset_id>/release-document", methods=["GET"])
@admin_required
def get_isotank_release_document(asset_id):
    asset = Asset.query.get(asset_id)
    if not asset or asset.asset_type != "isotank":
        return {"error": "Isotank not found"}, 404

    doc = ReleaseDocument.query.filter_by(asset_id=asset_id).first()
    if not doc:
        return {"error": "No release document found for this isotank"}, 404

    return {
        "asset_id": asset_id,
        "asset_identifier": asset.identifier,
        "release_document": {
            "id": doc.id,
            "client_name": doc.client_name,
            "carrier_name": doc.carrier_name,
            "carrier_type": doc.carrier_type,
            "estimated_pickup_date": doc.estimated_pickup_date,
            "destination": doc.destination,
            "wash_approved": doc.wash_approved,
            "drying_approved": doc.drying_approved,
            "is_ready_for_pickup": doc.is_ready_for_pickup,
            "notes": doc.notes,
            "issued_at": doc.issued_at,
            "issued_by_name": doc.issued_by_name,
            "issued_by_role": doc.issued_by_role,
        }
    }, 200

@main.route("/isotanks/<int:asset_id>/photos", methods=["POST"])
@admin_required
def add_photo_record(asset_id):
    asset = Asset.query.get(asset_id)
    if not asset or asset.asset_type != "isotank":
        return {"error": "Isotank not found"}, 404

    data = request.get_json() or {}

    filename = data.get("filename")
    if not filename:
        return {"error": "filename is required"}, 400

    taken_by = data.get("taken_by")
    if not taken_by:
        return {"error": "taken_by is required"}, 400

    photo = PhotoRecord(
        asset_id=asset.id,
        filename=filename,
        taken_by=taken_by,
        stage=data.get("stage"),
        notes=data.get("notes"),
    )

    db.session.add(photo)
    db.session.commit()

    return {
        "message": "Photo record added",
        "photo": {
            "id": photo.id,
            "asset_id": photo.asset_id,
            "filename": photo.filename,
            "taken_at": photo.taken_at,
            "taken_by": photo.taken_by,
            "stage": photo.stage,
            "notes": photo.notes,
        }
    }, 201


@main.route("/isotanks/<int:asset_id>/photos", methods=["GET"])
@admin_required
def list_photo_records(asset_id):
    asset = Asset.query.get(asset_id)
    if not asset or asset.asset_type != "isotank":
        return {"error": "Isotank not found"}, 404

    photos = sorted(asset.photo_records, key=lambda x: x.taken_at)

    return {
        "asset_id": asset_id,
        "asset_identifier": asset.identifier,
        "photos": [
            {
                "id": p.id,
                "filename": p.filename,
                "taken_at": p.taken_at,
                "taken_by": p.taken_by,
                "stage": p.stage,
                "notes": p.notes,
            }
            for p in photos
        ]
    }, 200

@main.route("/clients/<int:client_id>/portal", methods=["GET"])
@jwt_required()
def client_portal(client_id):
    allowed = get_allowed_client_ids()
    if allowed is not None and client_id not in allowed:
        return {"error": "Forbidden"}, 403

    client = Client.query.get(client_id)
    if not client:
        return {"error": "Client not found"}, 404

    if client.division != "eco_depot":
        return {"error": "Wrong portal for this client's division"}, 403

    assets = Asset.query.filter(
        Asset.pre_arrivals.any(client_id=client_id)
    ).all()

    result = []
    for asset in assets:
        wash_cert = WashCertificate.query.filter_by(asset_id=asset.id).first()
        release_doc = ReleaseDocument.query.filter_by(asset_id=asset.id).first() if asset.asset_type == "isotank" else None
        photos = sorted(asset.photo_records, key=lambda x: x.taken_at) if asset.asset_type == "isotank" else []

        result.append({
            "asset_id": asset.id,
            "identifier": asset.identifier,
            "asset_type": asset.asset_type,
            "status": asset.status,
            "process_stage": asset.process_stage,
            "wash_certificate": {
                "id": wash_cert.id,
                "issued_at": wash_cert.issued_at,
                "status": wash_cert.status,
            } if wash_cert else None,
            "release_document": {
                "id": release_doc.id,
                "destination": release_doc.destination,
                "estimated_pickup_date": release_doc.estimated_pickup_date,
                "is_ready_for_pickup": release_doc.is_ready_for_pickup,
            } if release_doc else None,
            "photos": [
                {
                    "id": p.id,
                    "filename": p.filename,
                    "stage": p.stage,
                    "taken_at": p.taken_at,
                }
                for p in photos
            ],
        })

    return {
        "client_id": client_id,
        "client_name": client.name,
        "assets": result,
    }, 200

def generate_isotank_release_document_pdf(doc, asset):
    try:
        from reportlab.pdfgen import canvas
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.units import cm

        pdfmetrics.registerFont(TTFont('Calibri', str(Path(__file__).parent / 'templates' / 'calibri.ttf')))
        pdfmetrics.registerFont(TTFont('CalibriBold', str(Path(__file__).parent / 'templates' / 'calibrib.ttf')))

        client_name = doc.client_name or 'Unknown'
        output_dir = Path(__file__).parents[2] / "output" / "release_documents" / client_name
        output_dir.mkdir(parents=True, exist_ok=True)
        filename = f"release_{asset.identifier}_{doc.id}.pdf"
        output_path = output_dir / filename

        c = canvas.Canvas(str(output_path), pagesize=A4)
        width, height = A4

        # ניירת מכתבים
        letterhead_path = str(Path(__file__).parent / 'templates' / 'letterhead_depot_english.jpg')
        c.drawImage(letterhead_path, 0, 0, width=width, height=height)

        # כותרת
        c.setFont('CalibriBold', 16)
        c.drawString(1.5*cm, height - 4.5*cm, 'Release Document')

        # מספר האיזוטנק
        c.setFont('CalibriBold', 28)
        c.drawString(1.5*cm, height - 7*cm, asset.identifier or '')

        # פרטים
        c.setFont('Calibri', 11)
        y = height - 9*cm

        c.drawString(1.5*cm, y, 'Client:')
        c.setFont('CalibriBold', 11)
        c.drawString(5*cm, y, client_name)

        y -= 1.2*cm
        c.setFont('Calibri', 11)
        c.drawString(1.5*cm, y, 'Carrier:')
        c.setFont('CalibriBold', 11)
        c.drawString(5*cm, y, doc.carrier_name or '')

        y -= 1.2*cm
        c.setFont('Calibri', 11)
        c.drawString(1.5*cm, y, 'Destination:')
        c.setFont('CalibriBold', 11)
        c.drawString(5*cm, y, doc.destination or '')

        y -= 1.2*cm
        c.setFont('Calibri', 11)
        c.drawString(1.5*cm, y, 'Estimated pickup date:')
        c.setFont('CalibriBold', 11)
        pickup_date = doc.estimated_pickup_date.strftime("%d/%m/%Y") if doc.estimated_pickup_date else ''
        c.drawString(6.5*cm, y, pickup_date)

        y -= 1.2*cm
        c.setFont('Calibri', 11)
        c.drawString(1.5*cm, y, 'Issued by:')
        c.setFont('CalibriBold', 11)
        c.drawString(5*cm, y, 'Eco Depot')

        if doc.notes:
            y -= 1.2*cm
            c.setFont('Calibri', 11)
            c.drawString(1.5*cm, y, 'Notes:')
            c.setFont('Calibri', 11)
            c.drawString(5*cm, y, doc.notes)

        
        c.save()
        return str(output_path), None

    except Exception as e:
        return None, str(e)

def generate_roadtanker_wash_certificate(cert, asset):
    try:
        from reportlab.pdfgen import canvas
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.units import cm

        pdfmetrics.registerFont(TTFont('Calibri', str(Path(__file__).parent / 'templates' / 'calibri.ttf')))
        pdfmetrics.registerFont(TTFont('CalibriBold', str(Path(__file__).parent / 'templates' / 'calibrib.ttf')))

        client_name = cert.client_name or 'Unknown'
        output_dir = Path(__file__).parents[2] / "output" / "wash_certificates" / client_name
        output_dir.mkdir(parents=True, exist_ok=True)
        filename = f"wash_cert_{asset.identifier}_{cert.id}.pdf"
        output_path = output_dir / filename

        c = canvas.Canvas(str(output_path), pagesize=A4)
        width, height = A4

        # ניירת מכתבים
        letterhead_path = str(Path(__file__).parent / 'templates' / 'letterhead_depot_english.jpg')
        c.drawImage(letterhead_path, 0, 0, width=width, height=height)

        # כותרת
        c.setFont('CalibriBold', 16)
        c.drawString(1.5*cm, height - 4.5*cm, 'Cleaning certificate')

        # מספר הנכס
        c.setFont('CalibriBold', 28)
        c.drawString(1.5*cm, height - 7*cm, asset.identifier or '')

        # פרטים
        c.setFont('Calibri', 11)
        y = height - 9*cm

        c.drawString(1.5*cm, y, 'Material')
        c.setFont('CalibriBold', 11)
        c.drawString(5*cm, y, cert.last_cargo or '')
        c.setFont('Calibri', 10)
        c.drawString(5*cm, y - 0.5*cm, 'Last material according to owner declaration')

        y -= 1.5*cm
        c.setFont('Calibri', 11)
        c.drawString(1.5*cm, y, 'Client')
        c.setFont('CalibriBold', 11)
        c.drawString(5*cm, y, client_name)

        y -= 1.2*cm
        c.setFont('Calibri', 11)
        c.drawString(1.5*cm, y, 'Date [dd/mm]:')
        c.setFont('CalibriBold', 11)
        issued_date = cert.issued_at.strftime("%d/%m/%Y %H:%M") if cert.issued_at else ''
        c.drawString(5*cm, y, issued_date)

        y -= 0.7*cm
        c.setFont('Calibri', 11)
        c.drawString(1.5*cm, y, 'Tank type:')
        c.setFont('CalibriBold', 11)
        c.drawString(5*cm, y, 'ROADTANKER')

        # תאים
        total_comps = asset.compartments_count or 0
        washed_comps = sorted([c2.number for c2 in asset.compartments if c2.requested_to_wash])
        if len(washed_comps) == total_comps:
            washed_str = 'All compartments'
        else:
            washed_str = ', '.join(str(n) for n in washed_comps)

        y -= 1.2*cm
        c.setFont('Calibri', 11)
        c.drawString(1.5*cm, y, 'Total compartments:')
        c.setFont('CalibriBold', 11)
        c.drawString(6*cm, y, str(total_comps))

        y -= 0.7*cm
        c.setFont('Calibri', 11)
        c.drawString(1.5*cm, y, 'Washed compartments:')
        c.setFont('CalibriBold', 11)
        c.drawString(6*cm, y, washed_str)

        # חתימה וחותמת
        sig_path = str(Path(__file__).parent / 'templates' / 'signature_yoav.png')
        stamp_path = str(Path(__file__).parent / 'templates' / 'stamp_english.png')
        c.drawImage(stamp_path, width - 8*cm, y - 2*cm, width=7*cm, height=6*cm, preserveAspectRatio=True, mask='auto')
        c.drawImage(sig_path, width - 7.5*cm, y - 3*cm, width=6*cm, height=4*cm, preserveAspectRatio=True, mask='auto')

        c.save()
        return str(output_path), None

    except Exception as e:
        return None, str(e)

def generate_isotank_wash_certificate(wash_cycle, asset):
    try:
        from reportlab.pdfgen import canvas
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.units import cm

        pdfmetrics.registerFont(TTFont('Calibri', str(Path(__file__).parent / 'templates' / 'calibri.ttf')))
        pdfmetrics.registerFont(TTFont('CalibriBold', str(Path(__file__).parent / 'templates' / 'calibrib.ttf')))

        latest_pre = (
                DepotPreArrival.query
                .filter_by(asset_id=asset.id)
                .order_by(DepotPreArrival.id.desc())
                .first())
        client_name = (latest_pre.client.name if latest_pre and latest_pre.client else 'TANKO')
        last_material = (latest_pre.msds_chemical_name if latest_pre else '')
        wash_date = wash_cycle.started_at.strftime("%d/%m/%Y") if wash_cycle.started_at else ''
        wash_time = wash_cycle.started_at.strftime("%H:%M") if wash_cycle.started_at else ''

        output_dir = Path(__file__).parents[2] / "output" / "wash_certificates" / client_name
        output_dir.mkdir(parents=True, exist_ok=True)
        filename = f"wash_cert_{asset.identifier}_{wash_cycle.id}.pdf"
        output_path = output_dir / filename

        c = canvas.Canvas(str(output_path), pagesize=A4)
        width, height = A4

        # רקע מלא (ניירת מכתבים)
        letterhead_path = str(Path(__file__).parent / 'templates' / 'letterhead_depot_english.jpg')
        c.drawImage(letterhead_path, 0, 0, width=width, height=height)

        # Cleaning Certificate
        c.setFont('CalibriBold', 16)
        c.drawString(1.5*cm, height - 4.5*cm, 'Cleaning certificate')

        # מספר טנק
        c.setFont('CalibriBold', 28)
        c.drawString(1.5*cm, height - 7*cm, asset.identifier or '')

        # פרטים
        c.setFont('Calibri', 11)
        y = height - 9*cm
        c.drawString(1.5*cm, y, 'Material')
        c.setFont('CalibriBold', 11)
        c.drawString(5*cm, y, last_material or '')
        c.setFont('Calibri', 10)
        c.drawString(5*cm, y - 0.5*cm, 'Last material according to owner declaration')

        y -= 1.5*cm
        c.setFont('Calibri', 11)
        c.drawString(1.5*cm, y, 'Client')
        c.setFont('CalibriBold', 11)
        c.drawString(5*cm, y, client_name)

        y -= 1.2*cm
        c.setFont('Calibri', 11)
        c.drawString(1.5*cm, y, 'Date [dd/mm]:')
        c.setFont('CalibriBold', 11)
        c.drawString(5*cm, y, f'{wash_date}  {wash_time}')

        y -= 0.7*cm
        c.drawString(1.5*cm, y, 'Tank type:')
        c.setFont('CalibriBold', 11)
        c.drawString(5*cm, y, 'ISOTANK')

        # Cleaning details
        y -= 1.2*cm
        c.setFont('Calibri', 11)
        c.drawString(1.5*cm, y, 'Cleaning details:')

        def checkmark(val):
            return '✓' if val else ''

        y -= 0.7*cm
        rows = [
            ('Hot water', wash_cycle.wash_hot_water, 'Steam [IT]', wash_cycle.wash_steam, 'Drying', wash_cycle.wash_drying),
            ('Cold water', wash_cycle.wash_cold_water, 'Aceton [IT]', wash_cycle.wash_aceton, '', False),
            ('Detergent', wash_cycle.wash_detergent, 'Xylen [IT]', wash_cycle.wash_xylen, '', False),
        ]

        for row in rows:
            c.setFont('Calibri', 10)
            c.rect(1.5*cm, y - 0.1*cm, 3*cm, 0.6*cm)
            c.drawString(1.6*cm, y + 0.1*cm, row[0])
            c.drawString(4.6*cm, y + 0.1*cm, checkmark(row[1]))
            c.rect(5*cm, y - 0.1*cm, 3*cm, 0.6*cm)
            c.drawString(5.1*cm, y + 0.1*cm, row[2])
            if row[3] is not False:
                c.drawString(8.1*cm, y + 0.1*cm, checkmark(row[3]))
            if row[4]:
                c.rect(8.5*cm, y - 0.1*cm, 3*cm, 0.6*cm)
                c.drawString(8.6*cm, y + 0.1*cm, row[4])
                c.drawString(11.6*cm, y + 0.1*cm, checkmark(row[5]))
            y -= 0.7*cm

        # Additional services
        y -= 0.5*cm
        c.setFont('Calibri', 11)
        c.drawString(1.5*cm, y, 'Additional services:')
        y -= 0.7*cm

        services_left = [
            ('Transportation', wash_cycle.service_transportation),
            ('Polish', wash_cycle.service_polish),
            ('Repair', wash_cycle.service_repair),
            ('Test', wash_cycle.service_test),
            ('Maintenance', wash_cycle.service_maintenance),
        ]
        services_right = [
            ('Photo set', wash_cycle.service_photo_set),
            ('Vacuum test', wash_cycle.service_vacuum_test),
            ('Storage', wash_cycle.service_storage),
        ]

        max_rows = max(len(services_left), len(services_right))
        for i in range(max_rows):
            c.setFont('Calibri', 10)
            if i < len(services_left):
                c.rect(1.5*cm, y - 0.1*cm, 4*cm, 0.6*cm)
                c.drawString(1.6*cm, y + 0.1*cm, services_left[i][0])
                c.drawString(5.6*cm, y + 0.1*cm, checkmark(services_left[i][1]))
            if i < len(services_right):
                c.rect(7*cm, y - 0.1*cm, 4*cm, 0.6*cm)
                c.drawString(7.1*cm, y + 0.1*cm, services_right[i][0])
                c.drawString(11.1*cm, y + 0.1*cm, checkmark(services_right[i][1]))
            y -= 0.7*cm

        # חתימה
        c.setFont('Calibri', 11)
        c.drawRightString(width - 1.5*cm, y - 0.5*cm, 'Regards')
        c.drawRightString(width - 1.5*cm, y - 1.1*cm, 'Yoav Toueg')
        c.drawRightString(width - 1.5*cm, y - 1.7*cm, 'Eco Oil Ltd.')

        sig_path = str(Path(__file__).parent / 'templates' / 'signature_yoav.png')
        c.drawImage(sig_path, width - 5*cm, y - 3.5*cm, width=3*cm, height=2*cm, preserveAspectRatio=True, mask='auto')
       
        c.save()
        return str(output_path), None

    except Exception as e:
        return None, str(e)

def generate_disposal_certificate_pdf(event, cert):
    try:
        from reportlab.pdfgen import canvas
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.units import cm
        from bidi.algorithm import get_display

        pdfmetrics.registerFont(TTFont('Calibri', str(Path(__file__).parent / 'templates' / 'calibri.ttf')))
        pdfmetrics.registerFont(TTFont('CalibriBold', str(Path(__file__).parent / 'templates' / 'calibrib.ttf')))

        import re
        client_folder = event.client_name or event.billed_to
        client_folder = re.sub(r'[\\/:*?"<>|]', '_', client_folder)
        year = event.event_date.strftime("%Y")
        month = event.event_date.strftime("%m").lstrip("0")
        output_dir = Path(__file__).parents[2] / "output" / "לקוחות" / client_folder / "אישורים" / year / month
        output_dir.mkdir(parents=True, exist_ok=True)
        filename = f"אישור_פריקה_{event.certificate_number}.pdf"
        output_path = output_dir / filename

        client = event.client_name or ''
        carrier = event.carrier_name or ''
        weight = str(event.weight_declared or '')
        packaging = f"{event.packaging_type or ''} {event.packaging_count or ''}".strip()
        notes = event.notes or ''
        event_date_str = event.event_date.strftime("%d/%m/%Y")

        STREAMS = {
            'emulsion': {
                'subject': 'הנדון : אישור קליטת שפכי אמולסיה.',
                'item1': f'הרינו לאשר כי קלטנו במתקן הטיפול שלנו : {weight} טון שפכי אמולסיה; {packaging}. {notes}',
                'legal': [
                    'אישור זה אינו מהווה אישור של אקו אויל או אחריות של אקו אויל למקור השפכים או אופיים.',
                    f'אישור זה אינו מהווה, בשום צורה שהיא, אישור של אקו אויל לכך שהשפכים אשר נפרקו במתקני אקו אויל מקורם : {client}',
                    f'האחריות על השפכים עד להגעתם למתקני אקו אויל הנה על {client} בלבד ואקו אויל אינה אחראית בשום צורה שהיא על אופן שאיבת השפכים, אופן הטענתם ואופן ההובלה של השפכים.',
                    f'על פי הצהרת : {carrier} (המוביל) החומר הגיע מחברת : {client}.',
                    'על פי הנחיית הרשויות אישור זה אינו מהווה אישור קליטה קבוע לקליטת שפכי אמולסיה, כי אם אישור חד פעמי לפינוי.',
                    'אישור זה אינו ניתן להסבה.',
                    'אישור זה הינו אישור זמני עד פרעון התשלום עבור קליטת השפכים במתקן אקו אויל.',
                    'אי פרעון התשלום יגרור ביטול האישור לאלתר.',
                ],
            },
            'base': {
                'subject': 'הנדון : אישור קליטת שפכי בסיס.',
                'item1': f'הרינו לאשר כי קלטנו במתקן הטיפול שלנו : {weight} טון שפכי בסיס; {packaging}. {notes}',
                'legal': [
                    'אישור זה אינו מהווה אישור של אקו אויל או אחריות של אקו אויל למקור השפכים או אופיים.',
                    f'האחריות על השפכים עד להגעתם למתקני אקו אויל הנה על {client} בלבד, ואקו אויל אינה אחראית בשום צורה שהיא על אופן שאיבת השפכים, אופן הטענתם ואופן ההובלה של השפכים.',
                    f'על פי הצהרת : {carrier} (המוביל) החומר הגיע מחברת : {client}',
                    'על פי הנחיית הרשויות אישור זה אינו מהווה אישור קליטה קבוע לקליטת זרם בסיס, כי אם אישור חד פעמי לפינוי.',
                    'אישור זה אינו ניתן להסבה.',
                    'אישור זה הינו אישור זמני עד פרעון התשלום עבור קליטת השפכים במתקן אקו אויל.',
                    'אי פרעון התשלום יגרור ביטול האישור לאלתר.',
                ],
            },
            'acid': {
                'subject': 'הנדון : אישור קליטת שפכי חומצה.',
                'item1': f'הרינו לאשר כי קלטנו במתקן הטיפול שלנו : {weight} טון חומצה; {packaging}. {notes}',
                'item4': f'על פי הצהרת : {carrier} (המוביל) החומר הגיע מחברת : {client}',
                'legal': [
                    'אישור זה אינו מהווה אישור של אקו אויל או אחריות של אקו אויל למקור השפכים או אופיים.',
                    f'האחריות על השפכים עד להגעתם למתקני אקו אויל הנה על {client} בלבד, ואקו אויל אינה אחראית בשום צורה שהיא על אופן שאיבת השפכים, אופן הטענתם ואופן ההובלה של השפכים.',
                    'על פי הנחיית הרשויות אישור זה אינו מהווה אישור קליטה קבוע לקליטת חומצה, כי אם אישור חד פעמי לפינוי.',
                    'אישור זה אינו ניתן להסבה.',
                    'אישור זה הינו אישור זמני עד פרעון התשלום עבור קליטת השפכים במתקן אקו אויל.',
                    'אי פרעון התשלום יגרור ביטול האישור לאלתר.',
                ],
            },
            'mineral_pit': {
                'subject': 'הנדון : אישור קליטת שפכי שמנים מינראליים.',
                'item1': f'הרינו לאשר כי קלטנו במתקן הטיפול שלנו : {weight} טון שפכי שמנים מינראליים. {notes}',
                'legal': [
                    'אישור זה אינו מהווה אישור של אקו אויל או אחריות של אקו אויל למקור השפכים או אופיים.',
                    f'אישור זה אינו מהווה, בשום צורה שהיא, אישור של אקו אויל לכך שהשפכים אשר נפרקו במתקני אקו אויל מקורם בבור ההפרדה של חברת {client}.',
                    f'האחריות על השפכים עד להגעתם למתקני אקו אויל הנה על {client} בלבד ואקו אויל אינה אחראית בשום צורה שהיא על אופן שאיבת השפכים, אופן הטענתם ואופן ההובלה של השפכים.',
                    f'על פי הצהרת {carrier} (המוביל) החומר הגיע מחברת {client}.',
                    'על פי הנחיית הרשויות אישור זה אינו מהווה אישור קליטה קבוע לקליטת שפכי שמנים מינראליים כי אם אישור חד פעמי לפינוי.',
                    'אישור זה אינו ניתן להסבה.',
                    'אישור זה הינו אישור זמני עד פרעון התשלום עבור קליטת השפכים במתקן אקו אויל.',
                    'אי פרעון התשלום יגרור ביטול האישור לאלתר.',
                ],
            },
            'mineral_cube': {
                'subject': 'הנדון : אישור קליטת שפכי שמנים מינראליים.',
                'item1': f'הרינו לאשר כי קלטנו במתקן הטיפול שלנו : {weight} טון שפכי שמנים מינראליים, {packaging} {notes}.',
                'legal': [
                    'אישור זה אינו מהווה אישור של אקו אויל או אחריות של אקו אויל למקור השפכים או אופיים.',
                    f'אישור זה אינו מהווה, בשום צורה שהיא, אישור של אקו אויל לכך שהשפכים אשר נפרקו במתקני אקו אויל מקורם בחברת : {client}.',
                    f'האחריות על השפכים עד להגעתם למתקני אקו אויל הנה על {client} בלבד ואקו אויל אינה אחראית בשום צורה שהיא על אופן שאיבת השפכים, אופן הטענתם ואופן ההובלה של השפכים.',
                    f'על פי הצהרת {carrier} (המוביל) החומר הגיע מחברת {client}.',
                    'על פי הנחיית הרשויות אישור זה אינו מהווה אישור קליטה קבוע לקליטת שפכי שמנים מינראליים כי אם אישור חד פעמי לפינוי.',
                    'אישור זה אינו ניתן להסבה.',
                    'אישור זה הינו אישור זמני עד פרעון התשלום עבור קליטת השפכים במתקן אקו אויל.',
                    'אי פרעון התשלום יגרור ביטול האישור לאלתר.',
                ],
            },
            'mazut': {
                'subject': 'הנדון : אישור קליטת שפכי שמנים מינראליים.',
                'item1': f'הרינו לאשר כי קלטנו במתקן הטיפול שלנו : {weight} טון שפכי שמנים מינראליים, {packaging} {notes}.',
                'legal': [
                    'אישור זה אינו מהווה אישור של אקו אויל או אחריות של אקו אויל למקור השפכים או אופיים.',
                    f'אישור זה אינו מהווה, בשום צורה שהיא, אישור של אקו אויל לכך שהשפכים אשר נפרקו במתקני אקו אויל מקורם בחברת : {client}.',
                    f'האחריות על השפכים עד להגעתם למתקני אקו אויל הנה על {client} בלבד ואקו אויל אינה אחראית בשום צורה שהיא על אופן שאיבת השפכים, אופן הטענתם ואופן ההובלה של השפכים.',
                    f'על פי הצהרת {carrier} (המוביל) החומר הגיע מחברת {client}.',
                    'על פי הנחיית הרשויות אישור זה אינו מהווה אישור קליטה קבוע לקליטת שפכי שמנים מינראליים כי אם אישור חד פעמי לפינוי.',
                    'אישור זה אינו ניתן להסבה.',
                    'אישור זה הינו אישור זמני עד פרעון התשלום עבור קליטת השפכים במתקן אקו אויל.',
                    'אי פרעון התשלום יגרור ביטול האישור לאלתר.',
                ],
            },
            'washwater': {
                'subject': 'הנדון : אישור קליטת מי שטיפה.',
                'item1': f'הרינו לאשר כי קלטנו במתקן הטיפול שלנו : {weight} טון מי שטיפה. {packaging} {notes}',
                'legal': [
                    'אישור זה אינו מהווה אישור של אקו אויל או אחריות של אקו אויל למקור השפכים או אופיים.',
                    f'אישור זה אינו מהווה, בשום צורה שהיא, אישור של אקו אויל לכך שהשפכים אשר נפרקו במתקני אקו אויל מקורם {client}.',
                    f'האחריות על השפכים עד להגעתם למתקני אקו אויל הנה על {client} בלבד; ואקו אויל אינה אחראית בשום צורה שהיא על אופן שאיבת השפכים, אופן הטענתם ואופן ההובלה של השפכים.',
                    f'על פי הצהרת {carrier} (המוביל) החומר הגיע {client}.',
                    'על פי הנחיית הרשויות אישור זה אינו מהווה אישור קליטה קבוע לקליטת מי שטיפה כי אם אישור חד פעמי לפינוי.',
                    'אישור זה אינו ניתן להסבה.',
                    'אישור זה הינו אישור זמני עד פרעון התשלום עבור קליטת השפכים במתקן אקו אויל.',
                    'אי פרעון התשלום יגרור ביטול האישור לאלתר.',
                ],
            },
            'sanitary': {
                'subject': 'הנדון : אישור קליטת מי ביוב (מקלחות ושירותים מבניין פרטי או ציבורי בלבד).',
                'subject2': '(מי ביוב – חוק הרשויות המקומיות (ביוב) – תשכ"ב 1962).',
                'item1': f'הרינו לאשר כי קלטנו במתקן הטיפול שלנו : {weight} טון מי ביוב. {packaging}',
                'legal': [
                    'אישור זה אינו מהווה אישור של אקו אויל או אחריות של אקו אויל למקור השפכים או אופיים.',
                    f'אישור זה אינו מהווה, בשום צורה שהיא, אישור של אקו אויל לכך שהשפכים אשר נפרקו במתקננו מקורם בחברת : {client}',
                    f'האחריות על השפכים עד להגעתם למתקני אקו אויל הנה על {client} בלבד ואקו אויל אינה אחראית בשום צורה שהיא על אופן שאיבת השפכים, אופן הטענתם ואופן ההובלה של השפכים.',
                    f'על פי הצהרת : {carrier} (המוביל) החומר הגיע מחברת : {client}.',
                    'על פי הנחיית הרשויות אישור זה אינו מהווה אישור קליטה קבוע לקליטת שפכי מי ביוב, כי אם אישור חד פעמי לפינוי.',
                    'אישור זה אינו ניתן להסבה.',
                    'אישור זה הינו אישור זמני עד פרעון התשלום עבור קליטת השפכים במתקן אקו אויל.',
                    'אי פרעון התשלום יגרור ביטול האישור לאלתר.',
                ],
            },
            'sanitary_eco': {
                'subject': 'הנדון : אישור קליטת מי ביוב (מקלחות ושירותים מבניין פרטי או ציבורי בלבד).',
                'subject2': '(מי ביוב – חוק הרשויות המקומיות (ביוב) – תשכ"ב 1962).',
                'item1': f'הרינו לאשר כי קלטנו במתקן הטיפול שלנו : {weight} טון מי ביוב.',
                'legal': [
                    'אישור זה אינו מהווה אישור של אקו אויל או אחריות של אקו אויל למקור השפכים או אופיים.',
                    f'אישור זה אינו מהווה, בשום צורה שהיא, אישור של אקו אויל לכך שהשפכים אשר נפרקו במתקננו מקורם בחברת : {client}',
                    f'על פי הצהרת : {carrier} (המוביל) החומר הגיע מחברת : {client}.',
                    'על פי הנחיית הרשויות אישור זה אינו מהווה אישור קליטה קבוע לקליטת מי ביוב, כי אם אישור חד פעמי לפינוי.',
                    'אישור זה אינו ניתן להסבה.',
                    'אישור זה הינו אישור זמני עד פרעון התשלום עבור קליטת השפכים במתקן אקו אויל.',
                    'אי פרעון התשלום יגרור ביטול האישור לאלתר.',
                ],
            },
            'vegetable': {
                'subject': 'הנדון : אישור קליטת שפכי שומנים צמחיים.',
                'item1': f'הרינו לאשר כי קלטנו במתקן הטיפול שלנו : {weight} טון שפכי שומנים צמחיים. {notes}',
                'legal': [
                    'אישור זה אינו מהווה אישור של אקו-אויל או אחריות של אקו-אויל למקור השפכים או אופיים.',
                    f'אישור זה אינו מהווה, בשום צורה שהיא, אישור של אקו-אויל לכך שהשפכים אשר נפרקו במתקננו מקורם בבור ההפרדה של : {client}.',
                    f'האחריות על השפכים, עד להגעתם למתקני אקו-אויל, הנה על : {client} בלבד, ואקו-אויל אינה אחראית בשום צורה שהיא על אופן שאיבת השפכים, אופן הטענתם ואופן ההובלה של השפכים.',
                    f'על-פי הצהרת : {carrier} (המוביל) החומר הגיע מחברת : {client}, ומקורו בבור מפריד השומנים.',
                    'על-פי הנחיית הרשויות, אישור זה אינו מהווה אישור קליטה קבוע לקליטת שפכי שומנים צמחיים, כי אם אישור חד-פעמי.',
                    'אישור זה אינו ניתן להסבה.',
                    'אישור זה הינו אישור זמני עד פרעון התשלום עבור קליטת השפכים במתקן אקו-אויל.',
                    'אי פרעון התשלום יגרור ביטול האישור לאלתר.',
                ],
            },
            'concentrate': {
                'subject': 'הנדון : אישור קליטת רכז שפכים.',
                'item1': f'הרינו לאשר כי קלטנו במתקן הטיפול שלנו : {weight} טון רכז שפכים. {packaging} {notes}',
                'legal': [
                    'אישור זה אינו מהווה אישור של אקו אויל או אחריות של אקו אויל למקור השפכים או אופיים.',
                    f'אישור זה אינו מהווה, בשום צורה שהיא, אישור של אקו אויל לכך שהשפכים אשר נפרקו במתקני אקו אויל מקורם : {client}',
                    f'האחריות על השפכים עד להגעתם למתקני אקו אויל הנה על {client} בלבד ואקו אויל אינה אחראית בשום צורה שהיא על אופן שאיבת השפכים, אופן הטענתם ואופן ההובלה של השפכים.',
                    f'על פי הצהרת : {carrier} (המוביל) החומר הגיע מחברת : {client}.',
                    'על פי הנחיית הרשויות אישור זה אינו מהווה אישור קליטה קבוע לקליטת רכז שפכים, כי אם אישור חד פעמי לפינוי.',
                    'אישור זה אינו ניתן להסבה.',
                    'אישור זה הינו אישור זמני עד פרעון התשלום עבור קליטת השפכים במתקן אקו אויל.',
                    'אי פרעון התשלום יגרור ביטול האישור לאלתר.',
                ],
            },
        }

        stream = STREAMS.get(event.material_classification)
        if not stream:
            return None, f"No template found for material: {event.material_classification}"

        c = canvas.Canvas(str(output_path), pagesize=A4)
        width, height = A4

        def rtl(text):
            return get_display(str(text), base_dir='R')

        def draw_rtl(canvas_obj, x, y, text, font='Calibri', size=11):
            canvas_obj.setFont(font, size)
            canvas_obj.drawRightString(x, y, rtl(text))

        def draw_rtl_wrapped(canvas_obj, x, y, text, font='Calibri', size=11, max_width=None):
            if max_width is None:
                max_width = width - 3*cm
            canvas_obj.setFont(font, size)
            words = text.split(' ')
            lines = []
            current_line = []
            for word in words:
                test_line = ' '.join(current_line + [word])
                if canvas_obj.stringWidth(rtl(test_line), font, size) <= max_width:
                    current_line.append(word)
                else:
                    if current_line:
                        lines.append(' '.join(current_line))
                    current_line = [word]
            if current_line:
                lines.append(' '.join(current_line))
            for line in lines:
                canvas_obj.drawRightString(x, y, rtl(line))
                y -= 0.6*cm
            return y

        # לוגו ראשי - פינה ימין עליון
        logo_path = str(Path(__file__).parent / 'templates' / 'logo_eco-oil.png')
        c.drawImage(logo_path, width - 5*cm, height - 3.5*cm, width=4*cm, height=2.5*cm, preserveAspectRatio=True)

        # סוג חומר - פינה שמאל עליון
        c.setFont('Calibri', 11)
        c.drawString(1.5*cm, height - 2*cm, rtl(stream['subject'].replace('הנדון : אישור קליטת ', '').replace('.', '')))

        # תאריך
        draw_rtl(c, width - 1.5*cm, height - 4.5*cm, event_date_str)

        # לכבוד + פרטי לקוח
        draw_rtl(c, width - 1.5*cm, height - 5.5*cm, 'לכבוד')
        draw_rtl(c, width - 1.5*cm, height - 6.2*cm, client)
        draw_rtl(c, width - 1.5*cm, height - 6.9*cm, event.client_address or '')

        # הנדון
        y_subject = height - 8.2*cm
        draw_rtl(c, width - 1.5*cm, y_subject, stream['subject'], font='CalibriBold', size=12)
        if stream.get('subject2'):
            y_subject -= 0.7*cm
            draw_rtl(c, width - 1.5*cm, y_subject, stream['subject2'], font='CalibriBold', size=12)

        # סעיף 1
        y = y_subject - 1.3*cm
        y = draw_rtl_wrapped(c, width - 1.5*cm, y, f'.1    {stream["item1"]}')

        # סעיף 2
        y -= 0.2*cm
        draw_rtl(c, width - 1.5*cm, y, f'.2    החומר נפרק במפעלנו בתאריך : {event_date_str}')
        y -= 0.7*cm

        # סעיף 3
        draw_rtl(c, width - 1.5*cm, y, f'.3    החומר הועבר ע"י : {carrier} (להלן :"המוביל").')
        y -= 0.7*cm

        # סעיף 4 — רק לחומצה
        if stream.get('item4'):
            draw_rtl(c, width - 1.5*cm, y, f'.4    {stream["item4"]}')
            y -= 0.7*cm

        # פסקאות משפטיות
        y -= 0.3*cm
        for line in stream['legal']:
            y = draw_rtl_wrapped(c, width - 1.5*cm, y, line)

        # חתימה
        draw_rtl(c, width - 1.5*cm, y - 0.8*cm, 'בברכה')
        draw_rtl(c, width - 1.5*cm, y - 1.5*cm, 'חברת "אקו-אויל"')

        # קוד אישור
        exit_time = str(event.exit_time) if event.exit_time else ''
        verification_line = f'קוד אישור : {event_date_str}  {exit_time}    {cert.verification_code}'
        draw_rtl(c, width - 1.5*cm, 4.5*cm, verification_line)

        # העתק
        copy_lines = [
            'העתק : המשרד לאיכות הסביבה – מחוז חיפה',
            '           מכון טיהור שפכים חיפה',
            '           איגוד ערים חיפה',
        ]
        y_copy = 3.8*cm
        for line in copy_lines:
            draw_rtl(c, width - 1.5*cm, y_copy, line)
            y_copy -= 0.5*cm

        # פוטר
        footer_path = str(Path(__file__).parent / 'templates' / 'footer_logo.png')
        c.drawImage(footer_path, 1*cm, 0.5*cm, width=width - 2*cm, height=1.5*cm, preserveAspectRatio=True)

        c.save()
        return str(output_path), None

    except Exception as e:
        return None, str(e)

# ------------------------
# Eco-Oil / Disposal Events
# ------------------------
@main.route("/eco-oil/disposal-events", methods=["POST"])
@admin_required
def create_disposal_event():
    data = request.get_json() or {}

    # שדות חובה
    certificate_number = data.get("certificate_number")
    if not certificate_number:
        return {"error": "certificate_number is required"}, 400

    event_date = data.get("event_date")
    if not event_date:
        return {"error": "event_date is required"}, 400
    try:
        event_date = datetime.fromisoformat(event_date)
    except Exception:
        return {"error": "event_date must be a valid ISO date (e.g. '2026-03-11T08:00:00')"}, 400

    billed_to = data.get("billed_to")
    if not billed_to:
        return {"error": "billed_to is required"}, 400

    material_classification = data.get("material_classification")
    if not material_classification:
        return {"error": "material_classification is required"}, 400
    client_id = data.get("client_id")

    # בדיקת כפילות
    existing = DisposalEvent.query.filter_by(certificate_number=certificate_number).first()
    if existing:
        return {"error": f"certificate_number '{certificate_number}' already exists"}, 400

    event = DisposalEvent(
        certificate_number=certificate_number,
        random_code=data.get("random_code"),
        event_date=event_date,
        carrier_id=data.get("carrier_id"),
        carrier_name=data.get("carrier_name"),
        vehicle_number=data.get("vehicle_number"),
        client_name=data.get("client_name"),
        client_address=data.get("client_address"),
        billed_to=billed_to,
        material_classification=material_classification,
        client_id=client_id,
        is_hazardous=data.get("is_hazardous", False),
        weight_entry=data.get("weight_entry"),
        weight_declared=data.get("weight_declared"),
        packaging_type=data.get("packaging_type"),
        packaging_count=data.get("packaging_count"),
        notes=data.get("notes"),
    )
    db.session.add(event)
    db.session.commit()

    return {
        "message": "Disposal event created",
        "disposal_event": {
            "id": event.id,
            "certificate_number": event.certificate_number,
            "event_date": event.event_date,
            "client_name": event.client_name,
            "billed_to": event.billed_to,
            "material_classification": event.material_classification,
            "is_hazardous": event.is_hazardous,
            "weight_entry": event.weight_entry,
            "weight_declared": event.weight_declared,
        }
    }, 201


@main.route("/eco-oil/disposal-events/<int:event_id>/close", methods=["PATCH"])
@admin_required
def close_disposal_event(event_id):
    data = request.get_json() or {}

    event = DisposalEvent.query.get(event_id)
    if not event:
        return {"error": "Disposal event not found"}, 404

    # בדיקת כפילות — אם כבר קיים certificate לאירוע הזה
    existing_cert = DisposalCertificate.query.filter_by(disposal_event_id=event.id).first()
    if existing_cert:
        return {
            "error": "Disposal event is already closed",
            "certificate_id": existing_cert.id
        }, 400

    # weight_exit חובה
    weight_exit = data.get("weight_exit")
    if weight_exit is None:
        return {"error": "weight_exit is required"}, 400
    try:
        weight_exit = float(weight_exit)
    except Exception:
        return {"error": "weight_exit must be a number"}, 400

    # issued_by_name חובה (לצורך ה-certificate)
    issued_by_name = data.get("issued_by_name")
    if not issued_by_name:
        return {"error": "issued_by_name is required"}, 400

    # exit_time — אופציונלי, פורמט HH:MM
    exit_time_str = data.get("exit_time")
    if exit_time_str:
        try:
            exit_time = datetime.strptime(exit_time_str, "%H:%M").time()
        except Exception:
            return {"error": "exit_time must be in HH:MM format (e.g. '14:30')"}, 400
    else:
        exit_time = None

    # עדכון האירוע
    event.weight_exit = weight_exit
    event.exit_time = exit_time

    if event.weight_entry is not None:
        event.weight_net = event.weight_entry - weight_exit

    # בדיקת הצהרת יצרן תקפה — רק אם יש client_id על האירוע
    if event.client_id:
        valid_declaration = ProducerDeclaration.query.filter_by(
            client_id=event.client_id,
            material_classification=event.material_classification,
            is_active=True,
        ).filter(
            ProducerDeclaration.valid_from <= event.event_date,
            ProducerDeclaration.valid_until >= event.event_date,
        ).first()

        if not valid_declaration:
            return {
                "error": "Cannot issue certificate: no valid producer declaration found for this client and material",
                "client_id": event.client_id,
                "material_classification": event.material_classification,
                "event_date": str(event.event_date),
            }, 400

    # יצירת certificate אוטומטית
    verification_code = f"ECO-{event.event_date.strftime('%Y%m%d')}-{event.id:03d}-{secrets.token_hex(3).upper()}"
    cert = DisposalCertificate(
        disposal_event_id=event.id,
        issued_by_name=issued_by_name,
        sent_to_email=data.get("sent_to_email"),
        notes=data.get("notes"),
        verification_code=verification_code,
    )
    db.session.add(cert)
    db.session.commit()



    # יצירת PDF אוטומטית
    pdf_path, pdf_error = generate_disposal_certificate_pdf(event, cert)
    return {
        "message": "Disposal event closed and certificate issued",
        "disposal_event": {
            "id": event.id,
            "certificate_number": event.certificate_number,
            "weight_entry": event.weight_entry,
            "weight_exit": event.weight_exit,
            "weight_net": event.weight_net,
            "exit_time": exit_time_str if exit_time_str else None,
        },
        "disposal_certificate": {
            "id": cert.id,
            "disposal_event_id": cert.disposal_event_id,
            "issued_at": cert.issued_at,
            "issued_by_name": cert.issued_by_name,
            "sent_to_email": cert.sent_to_email,
            "verification_code": cert.verification_code,
            "pdf_saved_to": pdf_path,
            "pdf_error": pdf_error,
        }
    }, 201

@main.route("/eco-oil/disposal-events", methods=["GET"])
@admin_required
def list_disposal_events():
    material_classification = request.args.get("material_classification")
    date_from = request.args.get("date_from")
    date_to = request.args.get("date_to")
    status = request.args.get("status")  # open / closed

    query = DisposalEvent.query

    if material_classification:
        query = query.filter_by(material_classification=material_classification)

    if date_from:
        try:
            date_from = datetime.fromisoformat(date_from)
            query = query.filter(DisposalEvent.event_date >= date_from)
        except Exception:
            return {"error": "date_from must be a valid ISO date (e.g. '2026-03-01')"}, 400

    if date_to:
        try:
            date_to = datetime.fromisoformat(date_to)
            query = query.filter(DisposalEvent.event_date <= date_to)
        except Exception:
            return {"error": "date_to must be a valid ISO date (e.g. '2026-03-31')"}, 400

    if status == "open":
        query = query.filter(~DisposalEvent.disposal_certificate.any())
    elif status == "closed":
        query = query.filter(DisposalEvent.disposal_certificate.any())

    events = query.order_by(DisposalEvent.event_date.desc()).all()

    return {
        "total": len(events),
        "disposal_events": [
            {
                "id": e.id,
                "certificate_number": e.certificate_number,
                "event_date": e.event_date,
                "client_name": e.client_name,
                "billed_to": e.billed_to,
                "material_classification": e.material_classification,
                "is_hazardous": e.is_hazardous,
                "weight_entry": e.weight_entry,
                "weight_exit": e.weight_exit,
                "weight_net": e.weight_net,
                "status": "closed" if e.disposal_certificate else "open",
            }
            for e in events
        ]
    }, 200


@main.route("/eco-oil/disposal-events/<int:event_id>", methods=["GET"])
@admin_required
def get_disposal_event(event_id):
    event = DisposalEvent.query.get(event_id)
    if not event:
        return {"error": "Disposal event not found"}, 404

    cert = event.disposal_certificate[0] if event.disposal_certificate else None

    return {
        "disposal_event": {
            "id": event.id,
            "certificate_number": event.certificate_number,
            "random_code": event.random_code,
            "event_date": event.event_date,
            "exit_time": str(event.exit_time) if event.exit_time else None,
            "carrier_id": event.carrier_id,
            "carrier_name": event.carrier_name,
            "vehicle_number": event.vehicle_number,
            "client_name": event.client_name,
            "client_address": event.client_address,
            "billed_to": event.billed_to,
            "material_classification": event.material_classification,
            "is_hazardous": event.is_hazardous,
            "weight_entry": event.weight_entry,
            "weight_exit": event.weight_exit,
            "weight_net": event.weight_net,
            "weight_declared": event.weight_declared,
            "packaging_type": event.packaging_type,
            "packaging_count": event.packaging_count,
            "notes": event.notes,
            "status": "closed" if cert else "open",
        },
        "disposal_certificate": {
            "id": cert.id,
            "issued_at": cert.issued_at,
            "issued_by_name": cert.issued_by_name,
            "sent_at": cert.sent_at,
            "sent_to_email": cert.sent_to_email,
            "notes": cert.notes,
        } if cert else None,
    }, 200

# ------------------------
# Eco-Oil / Producer Declarations
# ------------------------
@main.route("/eco-oil/producer-declarations", methods=["POST"])
@admin_required
def create_producer_declaration():
    data = request.get_json() or {}

    client_id = data.get("client_id")
    if not client_id:
        return {"error": "client_id is required"}, 400
    client = Client.query.get(client_id)
    if not client:
        return {"error": "Client not found"}, 404

    material_name = data.get("material_name")
    if not material_name:
        return {"error": "material_name is required"}, 400

    material_classification = data.get("material_classification")
    if not material_classification:
        return {"error": "material_classification is required"}, 400

    valid_from = data.get("valid_from")
    if not valid_from:
        return {"error": "valid_from is required"}, 400
    try:
        valid_from = datetime.fromisoformat(valid_from)
    except Exception:
        return {"error": "valid_from must be ISO date (e.g. '2026-01-01T00:00:00')"}, 400

    valid_until = data.get("valid_until")
    if not valid_until:
        return {"error": "valid_until is required"}, 400
    try:
        valid_until = datetime.fromisoformat(valid_until)
    except Exception:
        return {"error": "valid_until must be ISO date (e.g. '2026-12-31T00:00:00')"}, 400

    declaration = ProducerDeclaration(
        client_id=client_id,
        material_name=material_name,
        material_classification=material_classification,
        valid_from=valid_from,
        valid_until=valid_until,
        # פרטי לקוח
        client_address=data.get("client_address"),
        business_id=data.get("business_id"),
        permit_number=data.get("permit_number"),
        ceo_name=data.get("ceo_name"),
        client_email=data.get("client_email"),
        addressed_to=data.get("addressed_to"),
        producer_size=data.get("producer_size"),
        # פרטי זרם
        waste_stream_number=data.get("waste_stream_number"),
        production_facility=data.get("production_facility"),
        basel_y_code=data.get("basel_y_code"),
        basel_annexviii_code=data.get("basel_annexviii_code"),
        basel_h_code=data.get("basel_h_code"),
        un_risk_group=data.get("un_risk_group"),
        european_catalog_code=data.get("european_catalog_code"),
        treatment_facility_type=data.get("treatment_facility_type"),
        basel_r_code=data.get("basel_r_code"),
        basel_d_code=data.get("basel_d_code"),
        annual_quantity_text=data.get("annual_quantity_text"),
        packaging_type=data.get("packaging_type"),
        waste_main_characteristic=data.get("waste_main_characteristic"),
        pollutant_type=data.get("pollutant_type"),
        concentration_range=data.get("concentration_range"),
        notes=data.get("notes"),
        is_active=True,
    )
    db.session.add(declaration)
    db.session.commit()

    return {
        "message": "Producer declaration created",
        "producer_declaration": {
            "id": declaration.id,
            "client_id": declaration.client_id,
            "client_name": client.name,
            "material_name": declaration.material_name,
            "material_classification": declaration.material_classification,
            "producer_size": declaration.producer_size,
            "valid_from": declaration.valid_from.isoformat(),
            "valid_until": declaration.valid_until.isoformat(),
            "is_active": declaration.is_active,
        }
    }, 201

def generate_agreement_pdf(agreement, declaration, client):
    from docxtpl import DocxTemplate
    import subprocess, os

    # בחירת תבנית לפי סיווג החומר
    mineral_types = ["mineral", "emulsion", "gasoil"]
    acid_types = ["acid", "base", "washwater"]

    base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    if declaration.material_classification in mineral_types:
        template_path = os.path.join(base_dir, "artifacts", "templates", "הסכמה_מינרלי, אמולסיה, מזוט_מקושר.docx")
    else:
        template_path = os.path.join(base_dir, "artifacts", "templates", "הסכמה_חומצה, בסיס, מי שטיפה_מקושר.docx")

    # תיקיית שמירה
    year = agreement.issued_at.strftime("%Y")
    month = agreement.issued_at.strftime("%m")
    client_folder = f"client_{client.id}"
    base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
    folder = os.path.join(base_dir, "output", "לקוחות", client_folder, "הסכמים", year, month)
    os.makedirs(folder, exist_ok=True)

    docx_path = os.path.join(folder, f"הסכם_{agreement.id}.docx")
    pdf_path = os.path.join(folder, f"הסכם_{agreement.id}.pdf")

    # מילוי התבנית
    tpl = DocxTemplate(template_path)
    context = {
        "תאריך_הוצאת_הצהרת_יצרן": agreement.issued_at.strftime("%d/%m/%Y"),
        "יצרן_הפסולת_לקוח": client.name,
        "מכותב": declaration.addressed_to or client.name,
        "מס_חפ": declaration.business_id or "",
        "מס_היתר": declaration.permit_number or "",
        "כתובת": declaration.client_address or "",
        "שם_זרם_הפסולת_": declaration.material_name or "",
        "מספר_זרם_פסולת_": declaration.waste_stream_number or "",
        "מתקן_הייצור_ממנו_יוצרה_הפסולת": declaration.production_facility or "",
        "קוד_Y_נספח_I_ו_II_לאמנת_באזל__קוד_ות": declaration.basel_y_code or "",
        "סווג_הפסולת_נספח_VIII_לאמנת_באזל__סיו": declaration.basel_annexviii_code or "",
        "קוד_סיכון_H_לאמנת_באזל": declaration.basel_h_code or "",
        "קבוצת_סיכון_עפ_האום": declaration.un_risk_group or "",
        "סיווג_עפ_קטלוג_הפסולות_האירופאי": declaration.european_catalog_code or "",
        "מתקן_סוג_טיפול": declaration.treatment_facility_type or "",
        "קוד_פעולות_השבה_R__לאמנת_באזל": declaration.basel_r_code or "",
        "קוד_טיפול_בפסולת_D_לאמנת_באזל": declaration.basel_d_code or "",
        "כמות_שנתית_טון": declaration.annual_quantity_text or "",
        "סוג_האריזה": declaration.packaging_type or "",
        "מאפיין_עיקרי_של_הפסולות": declaration.waste_main_characteristic or "",
        "סוג_המזהם": declaration.pollutant_type or "",
    }
    tpl.render(context)
    tpl.save(docx_path)

    # המרה ל-PDF עם LibreOffice
    soffice = r"C:\Program Files\LibreOffice\program\soffice.exe"
    subprocess.run([
        soffice, "--headless", "--convert-to", "pdf",
        "--outdir", folder, docx_path
    ], check=True)

    return pdf_path

@main.route("/eco-oil/agreements", methods=["POST"])
@admin_required
def create_agreement():
    data = request.get_json() or {}

    declaration_id = data.get("declaration_id")
    if not declaration_id:
        return {"error": "declaration_id is required"}, 400
    declaration = ProducerDeclaration.query.get(declaration_id)
    if not declaration:
        return {"error": "ProducerDeclaration not found"}, 404

    issued_by_name = data.get("issued_by_name")
    if not issued_by_name:
        return {"error": "issued_by_name is required"}, 400

    valid_from = data.get("valid_from")
    if not valid_from:
        return {"error": "valid_from is required"}, 400
    try:
        valid_from = datetime.fromisoformat(valid_from)
    except Exception:
        return {"error": "valid_from must be ISO date (e.g. '2026-01-01T00:00:00')"}, 400

    valid_until = data.get("valid_until")
    if not valid_until:
        return {"error": "valid_until is required"}, 400
    try:
        valid_until = datetime.fromisoformat(valid_until)
    except Exception:
        return {"error": "valid_until must be ISO date (e.g. '2026-12-31T00:00:00')"}, 400

    agreement = AgreementDocument(
        declaration_id=declaration_id,
        issued_by_name=issued_by_name,
        valid_from=valid_from,
        valid_until=valid_until,
        notes=data.get("notes"),
    )
    db.session.add(agreement)
    db.session.commit()

    return {
        "message": "Agreement created",
        "agreement": {
            "id": agreement.id,
            "declaration_id": agreement.declaration_id,
            "client_name": declaration.client.name,
            "material_name": declaration.material_name,
            "issued_by_name": agreement.issued_by_name,
            "valid_from": agreement.valid_from.isoformat(),
            "valid_until": agreement.valid_until.isoformat(),
        }
    }, 201

@main.route("/eco-oil/agreements", methods=["GET"])
@admin_required
def list_agreements():
    agreements = AgreementDocument.query.order_by(AgreementDocument.issued_at.desc()).all()
    result = []
    for ag in agreements:
        result.append({
            "id": ag.id,
            "declaration_id": ag.declaration_id,
            "client_name": ag.declaration.client.name,
            "material_name": ag.declaration.material_name,
            "issued_by_name": ag.issued_by_name,
            "issued_at": ag.issued_at.isoformat(),
            "valid_from": ag.valid_from.isoformat(),
            "valid_until": ag.valid_until.isoformat(),
        })
    return {"agreements": result}, 200

@main.route("/eco-oil/agreements/<int:agreement_id>/pdf", methods=["GET"])
@admin_required
def get_agreement_pdf(agreement_id):
    agreement = AgreementDocument.query.get(agreement_id)
    if not agreement:
        return {"error": "Agreement not found"}, 404

    declaration = agreement.declaration
    client = declaration.client

    filepath = generate_agreement_pdf(agreement, declaration, client)

    from flask import send_file
    return send_file(filepath, as_attachment=True) 

@main.route("/eco-oil/disposal-certificates/<int:cert_id>/pdf", methods=["GET"])
@admin_required
def get_disposal_certificate_pdf(cert_id):
    cert = DisposalCertificate.query.get(cert_id)
    if not cert:
        return {"error": "Certificate not found"}, 404

    event = cert.disposal_event
    base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    client_folder = f"client_{event.client_id}" if event.client_id else "client_unknown"
    year = cert.issued_at.strftime("%Y")
    month = cert.issued_at.strftime("%m")
    pdf_path = os.path.join(base_dir, "output", "לקוחות", client_folder, "אישורים", year, month, f"אישור_פריקה_{event.certificate_number}.pdf")

    if not os.path.exists(pdf_path):
        pdf_path, pdf_error = generate_disposal_certificate_pdf(event, cert)
        if pdf_error:
            return {"error": pdf_error}, 500

    from flask import send_file
    return send_file(pdf_path, as_attachment=True)

@main.route("/eco-oil/clients/<int:client_id>/portal", methods=["GET"])
@jwt_required()
def eco_oil_client_portal(client_id):
    # תפקיד "הצהרות בלבד" (לימור 05/08) רואה רק הצהרה+הסכמה — לא אירועי פריקה
    if get_jwt().get("role") == "eco_oil_declaration_only":
        return {"error": "Forbidden"}, 403
    allowed = get_allowed_client_ids()
    if allowed is not None and client_id not in allowed:
        return {"error": "Forbidden"}, 403

    client = Client.query.get(client_id)
    if not client:
        return {"error": "Client not found"}, 404

    if client.division != "eco_oil":
        return {"error": "Wrong portal for this client's division"}, 403

    # הצהרות יצרן
    declarations = ProducerDeclaration.query.filter_by(client_id=client_id).all()
    declarations_data = []
    for d in declarations:
        declarations_data.append({
            "id": d.id,
            "material_name": d.material_name,
            "material_classification": d.material_classification,
            "producer_size": d.producer_size,
            "valid_from": d.valid_from.isoformat(),
            "valid_until": d.valid_until.isoformat(),
            "is_active": d.is_active,
        })

    # הסכמים
    agreements_data = []
    for d in declarations:
        for ag in d.agreement_documents:
            agreements_data.append({
                "id": ag.id,
                "declaration_id": ag.declaration_id,
                "material_name": d.material_name,
                "issued_by_name": ag.issued_by_name,
                "issued_at": ag.issued_at.isoformat(),
                "valid_from": ag.valid_from.isoformat(),
                "valid_until": ag.valid_until.isoformat(),
                "pdf_url": f"/eco-oil/agreements/{ag.id}/pdf",
            })

    # אירועי פריקה
    events = DisposalEvent.query.filter_by(client_id=client_id).all()
    events_data = []
    for e in events:
        events_data.append({
            "id": e.id,
            "certificate_number": e.certificate_number,
            "event_date": e.event_date.isoformat(),
            "material_classification": e.material_classification,
            "weight_net": e.weight_net,
            "billed_to": e.billed_to,
        })

    # אישורי פריקה — חסימת חברה (לימור 17/08) מסתירה אותם כאן גם כן,
    # כדי שלא ייווצר פתח עוקף. ההצהרות וההסכמות למעלה נשארות פתוחות.
    certs_data = []
    for e in ([] if client.docs_blocked else events):
        for cert in e.disposal_certificate:
            certs_data.append({
                "id": cert.id,
                "certificate_number": e.certificate_number,
                "issued_at": cert.issued_at.isoformat(),
                "verification_code": cert.verification_code,
                "pdf_url": f"/eco-oil/disposal-certificates/{cert.id}/pdf",
            })

    return {
        "client_id": client_id,
        "client_name": client.name,
        "declarations": declarations_data,
        "agreements": agreements_data,
        "disposal_events": events_data,
        "disposal_certificates": certs_data,
    }, 200

@main.route("/depot/clients/<int:client_id>/portal", methods=["GET"])
@jwt_required()
def depot_client_portal(client_id):
    allowed = get_allowed_client_ids()
    if allowed is not None and client_id not in allowed:
        return {"error": "Forbidden"}, 403

    client = Client.query.get(client_id)
    if not client:
        return {"error": "Client not found"}, 404

    if client.division != "eco_depot":
        return {"error": "Wrong portal for this client's division"}, 403

    # PreArrivals
    pre_arrivals = DepotPreArrival.query.filter_by(client_id=client_id).all()
    pre_arrivals_data = []
    for pa in pre_arrivals:
        pre_arrivals_data.append({
            "id": pa.id,
            "asset_identifier": pa.asset.identifier if pa.asset else None,
            "asset_type": pa.asset.asset_type if pa.asset else None,
            "msds_chemical_name": pa.msds_chemical_name,
            "requested_service": pa.requested_service,
            "status": pa.status,
        })

    # נכסים
    assets_data = []
    seen_assets = set()
    for pa in pre_arrivals:
        if pa.asset_id not in seen_assets:
            seen_assets.add(pa.asset_id)
            asset = pa.asset
            assets_data.append({
                "id": asset.id,
                "identifier": asset.identifier,
                "asset_type": asset.asset_type,
                "status": asset.status,
                "process_stage": asset.process_stage,
                "status_url": f"/assets/{asset.id}/status",
            })

    # תעודות שטיפה
    wash_certs_data = []
    for asset_id in seen_assets:
        cert = WashCertificate.query.filter_by(asset_id=asset_id).first()
        if cert:
            wash_certs_data.append({
                "id": cert.id,
                "asset_id": cert.asset_id,
                "asset_identifier": cert.asset.identifier,
                "issued_at": cert.issued_at.isoformat(),
                "issued_by_name": cert.issued_by_name,
                "status": cert.status,
                "pdf_url": f"/depot/assets/{cert.asset_id}/wash-certificate/pdf",
            })

    # מסמכי שחרור
    release_docs_data = []
    for asset_id in seen_assets:
        docs = ReleaseDocument.query.filter_by(asset_id=asset_id).all()
        for doc in docs:
            release_docs_data.append({
                "id": doc.id,
                "asset_identifier": doc.asset.identifier,
                "issued_at": doc.issued_at.isoformat(),
                "is_ready_for_pickup": doc.is_ready_for_pickup,
                "destination": doc.destination,
            })

    return {
        "client_id": client_id,
        "client_name": client.name,
        "pre_arrivals": pre_arrivals_data,
        "assets": assets_data,
        "wash_certificates": wash_certs_data,
        "release_documents": release_docs_data,
    }, 200

def _notify_office_declaration_submitted(client, producer, stream, created, submitted_by):
    """מייל התראה למשרד על הגשת הצהרת יצרן מהפורטל (לימור 30/07) —
    טבלה ממוסגרת RTL לפי כלל העיצוב; שולח דרך mailer (Resend/SMTP)."""
    from .db import User
    from .mailer import send_office_email

    submitter = db.session.get(User, submitted_by)
    submitter_email = submitter.email if submitter else "?"
    th = "border:1px solid #999;background:#e8f0ee;padding:6px 10px;text-align:right;"
    td = "border:1px solid #999;padding:6px 10px;text-align:right;"
    rows = "".join(
        f'<tr><td style="{td}">{d.material_name}</td>'
        f'<td style="{td}">{d.waste_stream_number}</td>'
        f'<td style="{td}">{d.annual_quantity_text}</td>'
        f'<td style="{td}">{d.packaging_type}</td>'
        f'<td style="{td}">{d.valid_until.strftime("%m/%Y")}</td></tr>'
        for d in created)
    permit = (producer.get("permit_number") or "").strip() or "—"
    html = f"""<div dir="rtl" style="font-family:Arial,sans-serif;">
<h2 style="color:#2C6E63;">הצהרת יצרן חדשה הוגשה בפורטל</h2>
<p><b>חברה (חשבון פורטל):</b> {client.name}<br>
<b>שם העסק בהצהרה:</b> {producer["business_name"].strip()}<br>
<b>כתובת / אתר:</b> {producer["address"].strip()}<br>
<b>ח.פ.:</b> {producer["business_id"].strip()} · <b>היתר רעלים:</b> {permit}<br>
<b>הוגש על ידי:</b> {submitter_email}<br>
<b>זרם:</b> {stream["label"]}</p>
<table style="border-collapse:collapse;">
<tr><th style="{th}">שם זרם</th><th style="{th}">מספר פסולת</th><th style="{th}">כמות שנתית</th><th style="{th}">אריזה</th><th style="{th}">תוקף עד</th></tr>
{rows}
</table>
<p>ההצהרה נשמרה במעמד "הוגשה" וממתינה לטיפולך: בדיקה → הפקה לחתימה → לאחר חתימה עדכון תוקף במסד.</p>
<p style="color:#777;">נשלח אוטומטית על ידי פורטל אקו-אויל.</p></div>"""
    send_office_email(
        subject=f"הצהרת יצרן חדשה בפורטל — {producer['business_name'].strip()}",
        html=html)


@main.route("/eco-oil/portal/declarations", methods=["POST"])
@jwt_required()
def submit_portal_declaration():
    """הגשת הצהרת יצרן מתוך הפורטל — נשמרת שורה לכל חומר, במעמד 'הוגשה'.

    כללי הקשיחות (אין לעקוף):
    - הערכים הקבועים (מאפיין עיקרי, H, או"ם, R, D) נקבעים כאן לפי הזרם,
      לעולם לא מהדפדפן.
    - כל ערך-בחירה חייב להופיע ברשימת ההיתר של הזרם (declaration_data).
    - היתר רעלים של העסק חובה רק אם באחד הכרטיסים נבחר "מעל 10 טון".
    - התוקף: שנתיים לפי חודש — עד סוף אותו חודש, שנתיים קדימה.
    - ההצהרה נשמרת is_active=False עד חתימה + אישור אקו-אויל.
    """
    claims = get_jwt()
    data = request.get_json(silent=True) or {}

    # מנהלת פותחת את הטופס לצפייה/הדרכה טלפונית (לימור 13/08) — אבל
    # "המילוי תמיד של הלקוח": הגשה בשם מנהלת חסומה במפורש.
    if claims.get("role") == "admin":
        return {"error": "מסך הניהול פותח את הטופס לצפייה והדרכה בלבד — ההגשה נעשית על ידי הלקוח מהחשבון שלו"}, 403

    # ─── זיהוי הלקוח ומגבלת גישה ───
    # משתמש רב-חברות (לימור 23/09, מקרה מונאר — גליל כימיקלים + אם.אי.
    # סולפונציה): עד היום כל הגשה נרשמה על החברה הראשית שלו, גם כשההצהרה
    # של החברה השנייה. עכשיו הטופס שואל "עבור איזו חברה" והבחירה חובה.
    from .db import User
    submitter = db.session.get(User, int(get_jwt_identity()))
    user_ids = submitter.allowed_client_ids() if submitter else []
    try:
        requested_cid = int(data.get("client_id")) if data.get("client_id") else None
    except (TypeError, ValueError):
        return {"error": "חברה לא תקינה"}, 400
    if requested_cid is None and len(user_ids) > 1 and not data.get("fix_id"):
        return {"error": "יש לבחור עבור איזו חברה ההצהרה"}, 400
    target_client_id = requested_cid or claims.get("client_id")
    if not target_client_id:
        return {"error": "לא זוהה לקוח עבור ההצהרה"}, 400
    allowed = get_allowed_client_ids()
    if allowed is not None and target_client_id not in allowed and target_client_id not in user_ids:
        return {"error": "אין הרשאה ללקוח זה"}, 403
    client = Client.query.get(target_client_id)
    if not client:
        return {"error": "הלקוח לא נמצא"}, 404
    if client.division != "eco_oil":
        return {"error": "הצהרת יצרן זמינה רק ללקוחות אקו-אויל"}, 403

    # ─── הזרם ───
    stream_key = data.get("stream")
    stream = STREAMS.get(stream_key)
    if not stream:
        return {"error": "יש לבחור סוג זרם (א׳ או ב׳)"}, 400

    # ─── פרטי יצרן הפסולת ───
    producer = data.get("producer") or {}
    # שם מלא = שני שדות חובה נפרדים (לימור 03/08): שם חלקי חסר תוקף משפטי
    required_producer = {
        "business_name": "שם העסק / המפעל",
        "business_id": "מספר ח.פ.",
        "address": "כתובת העסק",
        "email": "מייל למשלוח אישורים",
        "ceo_first_name": 'שם פרטי — מנכ"ל / אחראי היתר',
        "ceo_last_name": 'שם משפחה — מנכ"ל / אחראי היתר',
    }
    for key, label in required_producer.items():
        if not (producer.get(key) or "").strip():
            return {"error": f"חסר שדה חובה: {label}"}, 400
    email = producer["email"].strip()
    if "@" not in email[1:]:
        return {"error": "כתובת המייל אינה תקינה"}, 400

    # ─── כרטיסי החומרים ───
    materials = data.get("materials") or []
    if not materials:
        return {"error": "יש למלא לפחות כרטיס חומר אחד"}, 400

    list_fields = {
        "stream_name": ("שם זרם הפסולת", stream["streamName"]),
        "production_facility": ("מתקן הייצור", stream["facility"]),
        "waste_number": ("מספר הפסולת", stream["wasteNo"]),
        "y_code": ("קוד Y", stream["yCode"]),
        "annex8": ("סוג הפסולת (נספח VIII)", stream["annex8"]),
        "catalog": ('סיווג ע"פ קטלוג', stream["catalog"]),
        "quantity_band": ("כמות שנתית", QUANTITY_BANDS),
        "packaging": ("סוג האריזה", stream["pkg"]),
    }
    any_big = False
    for i, mat in enumerate(materials, start=1):
        for key, (label, options) in list_fields.items():
            value = (mat.get(key) or "").strip()
            if not value:
                return {"error": f"כרטיס {i}: חסר שדה חובה — {label}"}, 400
            if value not in options:
                return {"error": f"כרטיס {i}: הערך בשדה '{label}' אינו מהרשימה המותרת בהיתר"}, 400
        for key, label in (("treatment_type", "מתקן/סוג טיפול"), ("pollutant_type", "סוג מזהם")):
            if not (mat.get(key) or "").strip():
                return {"error": f"כרטיס {i}: חסר שדה חובה — {label}"}, 400
        if mat["quantity_band"] == "מעל 10 טון":
            any_big = True

    permit_number = (producer.get("permit_number") or "").strip()
    if any_big and not permit_number:
        return {"error": 'נבחר "מעל 10 טון" — חובה למלא מספר היתר רעלים של העסק'}, 400

    # ─── הגשה מחדש אחרי "החזרה לתיקון" (לימור 03/08): ההגשה החדשה מחליפה
    # את הישנה — הישנה נשמרת כהיסטוריה במעמד superseded ───
    fixed_decl = None
    fix_id = data.get("fix_id")
    if fix_id:
        fixed_decl = db.session.get(ProducerDeclaration, int(fix_id))
        if fixed_decl is None or fixed_decl.status != "needs_fix":
            return {"error": "ההצהרה לתיקון לא נמצאה או שאינה במעמד תיקון"}, 409
        if fixed_decl.client_id != target_client_id:
            # מוביל מתקן הצהרה של יצרן עקיף שלו (לימור 17/08): "מי שהגיש את
            # ההצהרה צריך להיות מסוגל גם לתקן". ההצהרה המתוקנת נשארת רשומה
            # על החברה המקורית — התיקון לא מעביר אותה למוביל.
            from .ecooil_docs import _expand_indirect

            # כולל החברות הנוספות של משתמש רב-חברות (23/09)
            if fixed_decl.client_id not in _expand_indirect([target_client_id] + user_ids):
                return {"error": "ההצהרה לתיקון לא נמצאה או שאינה במעמד תיקון"}, 409
            target_client_id = fixed_decl.client_id
            client = Client.query.get(target_client_id)
            if not client or client.division != "eco_oil":
                return {"error": "הלקוח לא נמצא"}, 404

    # ─── תוקף: שנתיים לפי חודש. מ-19/11/2026 (לימור): עד סוף החודש *שלפני* —
    # הצהרה מנובמבר 2026 בתוקף עד 31/10/2028, והפריקות נחסמות מה-1 בנובמבר
    # 2028 (decl_auto.block_start). עד אז נרשם "עד סוף אותו חודש" (30/11/2028),
    # וכך מודפס על 53 ההצהרות שאושרו לפני השינוי — הן לא משוכתבות. ───
    now = datetime.utcnow()
    until_year, until_month = now.year + 2, now.month - 1
    if until_month == 0:
        until_year, until_month = until_year - 1, 12
    last_day = monthrange(until_year, until_month)[1]
    valid_until = datetime(until_year, until_month, last_day, 23, 59, 59)

    submitted_by = int(get_jwt_identity())
    created = []
    for mat in materials:
        stream_name = mat["stream_name"].strip()
        declaration = ProducerDeclaration(
            client_id=target_client_id,
            # פרטי יצרן הפסולת
            producer_name=producer["business_name"].strip(),
            client_address=producer["address"].strip(),
            business_id=producer["business_id"].strip(),
            permit_number=permit_number or None,
            ceo_name=f'{producer["ceo_first_name"].strip()} {producer["ceo_last_name"].strip()}',
            client_email=email,
            producer_size="גדול" if mat["quantity_band"] == "מעל 10 טון" else "קטן",
            # פרטי זרם — בחירות הלקוח
            material_name=stream_name,
            material_classification=STREAM_NAME_TO_CLASSIFICATION.get(stream_name),
            waste_stream_number=mat["waste_number"].strip(),
            production_facility=mat["production_facility"].strip(),
            basel_y_code=mat["y_code"].strip(),
            basel_annexviii_code=mat["annex8"].strip(),
            european_catalog_code=mat["catalog"].strip(),
            treatment_facility_type=mat["treatment_type"].strip(),
            pollutant_type=mat["pollutant_type"].strip(),
            concentration_range=(mat.get("concentration_range") or "").strip() or None,
            annual_quantity_text=mat["quantity_band"],
            packaging_type=mat["packaging"],
            # ערכים קבועים — נגזרים מהזרם בשרת בלבד
            waste_main_characteristic=stream["characteristic"],
            basel_h_code=stream["H"],
            un_risk_group=stream["un"],
            basel_r_code=stream["R"],
            basel_d_code=stream["D"],
            # תוקף ומחזור חיים
            valid_from=now,
            valid_until=valid_until,
            is_active=False,
            status="submitted",
            submitted_by_user_id=submitted_by,
        )
        db.session.add(declaration)
        created.append(declaration)
    if fixed_decl is not None:
        fixed_decl.status = "superseded"
    db.session.commit()

    # התראה למשרד על כל הגשה (לימור 30/07) — כשל בשליחה לא מפיל את ההגשה.
    try:
        _notify_office_declaration_submitted(client, producer, stream, created, submitted_by)
    except Exception as exc:
        current_app.logger.error("declaration office notification failed: %s", exc)

    return {
        "message": "ההצהרה נקלטה",
        "declarations": [
            {
                "id": d.id,
                "material_name": d.material_name,
                "valid_until": d.valid_until.isoformat(),
                "status": d.status,
            }
            for d in created
        ],
    }, 201


@main.route("/eco-oil/producer-declarations", methods=["GET"])
@admin_required
def list_producer_declarations():
    declarations = ProducerDeclaration.query.order_by(ProducerDeclaration.issued_at.desc()).all()
    result = []
    for d in declarations:
        result.append({
            "id": d.id,
            "client_id": d.client_id,
            "client_name": d.client.name,
            "material_name": d.material_name,
            "material_classification": d.material_classification,
            "producer_size": d.producer_size,
            "valid_from": d.valid_from.isoformat(),
            "valid_until": d.valid_until.isoformat(),
            "is_active": d.is_active,
        })
    return {"producer_declarations": result}, 200              