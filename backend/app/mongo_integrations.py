"""External delivery and signed document provenance for the MongoDB API."""

import json
import smtplib
from datetime import timedelta
from email.message import EmailMessage
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query

from app import anchor_service as anchor
from app import ipfs_replication
from app import storage_service as storage
from app.chain_client import get_chain_client
from app.config import get_settings
from app.mongo_care import active
from app.mongo_clinical import public, store_dep
from app.mongo_detection import admin
from app.mongo_store import utcnow
from app.security import decrypt_data_strict, encrypt_data

router = APIRouter(prefix="/api/admin")


def deliver(db, mid):
    row = db.mail.find_one_and_update(
        {"_id": mid, "sent_status": {"$in": ["PENDING", "FAILED"]}},
        {"$set": {"sent_status": "SENDING"}},
    )
    if not row:
        raise HTTPException(409, "Message unavailable or already sent")
    cfg = get_settings()
    try:
        if not all([cfg.SMTP_HOST, cfg.SMTP_USER, cfg.SMTP_PASSWORD]):
            raise RuntimeError("SMTP unavailable")
        msg = EmailMessage()
        msg["To"] = row["email_address"]
        msg["From"] = cfg.SMTP_USER
        msg["Subject"] = row["email_subject"]
        msg.set_content(decrypt_data_strict(row["payload"]))
        with smtplib.SMTP(cfg.SMTP_HOST, cfg.SMTP_PORT, timeout=15) as server:
            if cfg.SMTP_STARTTLS:
                server.starttls()
            server.login(cfg.SMTP_USER, cfg.SMTP_PASSWORD)
            server.send_message(msg)
        fields = dict(sent_status="SENT", sent_timestamp=utcnow(), error_message=None)
    except (OSError, ValueError, RuntimeError, smtplib.SMTPException):
        fields = dict(
            sent_status="FAILED", error_message="Check SMTP configuration and recipient"
        )
    db.mail.update_one({"_id": mid}, {"$set": fields})
    return fields["sent_status"] == "SENT"


def account_message(db, uid, approved):
    u = db.users.find_one({"_id": uid})
    mid = str(uuid4())
    text = (
        "Your registration was approved. Sign in using "
        + u["user_id"]
        + " and your registration password."
        if approved
        else "Your registration was declined. Contact the hospital administrator for details."
    )
    db.mail.insert_one(
        dict(
            _id=mid,
            user_id=uid,
            email_address=u["email"],
            notification_type="APPROVAL" if approved else "REJECTION",
            email_subject="QuantumCare registration decision",
            payload=encrypt_data(text),
            sent_status="PENDING",
            created_at=utcnow(),
        )
    )
    return deliver(db, mid)


@router.get("/users/{uid}/emails")
def emails(uid: str, s=admin, store=store_dep):
    return [
        dict(**public(r), email_content=decrypt_data_strict(r["payload"]))
        for r in store.db.mail.find({"user_id": uid})
    ]


@router.post("/emails/{mid}/resend")
def resend(mid: str, s=admin, store=store_dep):
    if not deliver(store.db, mid):
        raise HTTPException(502, "Email delivery failed")
    return dict(status="SENT", message="Email resent successfully")


@router.get("/audit-logs")
def logs(
    action: str | None = None,
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=100),
    s=admin,
    store=store_dep,
):
    steps = [{"$unwind": "$admin_events"}]
    if action:
        steps.append({"$match": {"admin_events.action": action}})
    steps.extend(
        [
            {"$sort": {"admin_events.created_at": -1}},
            {"$project": {"admin_events": 1, "user_id": 1}},
            {
                "$facet": {
                    "rows": [{"$skip": (page - 1) * per_page}, {"$limit": per_page}],
                    "count": [{"$count": "n"}],
                }
            },
        ]
    )
    result = next(store.db.users.aggregate(steps))
    total = result["count"][0]["n"] if result["count"] else 0
    return dict(
        logs=[
            dict(**x["admin_events"], target_public_user_id=x.get("user_id"))
            for x in result["rows"]
        ],
        total=total,
        page=page,
        per_page=per_page,
        total_pages=(total + per_page - 1) // per_page,
    )


@router.get("/care-team/suggestions")
def suggestions(days: int = Query(90, ge=1, le=365), s=admin, store=store_dep):
    db = store.db
    rows = db.observations.aggregate(
        [
            {"$match": {"created_at": {"$gte": utcnow() - timedelta(days=days)}}},
            {
                "$group": {
                    "_id": {"patient_id": "$patient_id", "nurse_id": "$nurse_id"},
                    "entries": {"$sum": 1},
                    "last_activity": {"$max": "$created_at"},
                }
            },
            {"$sort": {"last_activity": -1}},
        ]
    )
    output = []
    for row in rows:
        pair = row["_id"]
        if db.care_team.find_one(active(**pair)):
            continue
        n = db.users.find_one({"_id": pair["nurse_id"], "status": "Approved"})
        p = db.users.find_one({"_id": pair["patient_id"], "status": "Approved"})
        if p and n:
            output.append(
                dict(
                    **pair,
                    nurse_name=n["full_name"],
                    nurse_user_id=n["user_id"],
                    patient_name=p["full_name"],
                    patient_user_id=p["user_id"],
                    entries=row["entries"],
                    last_activity=row["last_activity"],
                )
            )
        if len(output) >= 200:
            break
    return output


def archive(db, doc, kind, actor):
    raw = json.dumps(doc["sealed"], sort_keys=True).encode()
    did = doc.get("id") or doc["_id"]
    payload = dict(
        document_id=did,
        document_hash=doc["sealed"]["document_hash"],
        action="DOCUMENT_CREATED",
        actor_public_id=actor,
    )
    receipt = anchor._submit_to_chain(payload)
    fields = dict(
        anchored_on=receipt["network"] if receipt else anchor.ANCHOR_LOCAL,
        blockchain_tx_hash=receipt["tx_hash"] if receipt else None,
        s3_key=None,
        ipfs_cid=None,
    )
    db.anchors.insert_one(
        dict(_id=did, **payload, document_type=kind, created_at=utcnow(), **fields)
    )
    if storage.is_s3_configured():
        try:
            fields["s3_key"] = storage.upload_to_aws_s3(raw, did + ".enc")[0]
        except storage.StorageError:
            pass
    if storage.is_ipfs_configured():
        try:
            fields["ipfs_cid"] = storage.pin_to_ipfs(raw, did + ".enc")
        except storage.IPFSError:
            pass
    db.anchors.update_one({"_id": did}, {"$set": fields})
    persist(db, did, kind, fields)
    return fields


def persist(db, did, kind, fields):
    if kind == "lab":
        db.lab_orders.update_one(
            {"report.id": did}, {"$set": {"report." + k: v for k, v in fields.items()}}
        )
    else:
        db.documents.update_one({"_id": did}, {"$set": fields})


@router.get("/storage/status")
def storage_status(s=admin, store=store_dep):
    info = storage.storage_status()
    total = store.db.lab_orders.count_documents({"report": {"$exists": True}})
    copied = store.db.lab_orders.count_documents({"report.s3_key": {"$type": "string"}})
    return dict(
        **info,
        reports_total=total,
        reports_with_cloud_copy=copied,
        reports_without_cloud_copy=total - copied,
    )


@router.get("/blockchain/status")
def chain(s=admin, store=store_dep):
    cfg = get_settings()
    client = get_chain_client()
    db = store.db
    total = db.anchors.count_documents({})
    local = db.anchors.count_documents({"anchored_on": anchor.ANCHOR_LOCAL})
    result = dict(
        enabled=cfg.BLOCKCHAIN_ENABLED,
        connected=False,
        network=cfg.BLOCKCHAIN_NETWORK_NAME,
        chain_id=cfg.BLOCKCHAIN_CHAIN_ID,
        contract_address=cfg.BLOCKCHAIN_CONTRACT_ADDRESS,
        explorer_url=cfg.BLOCKCHAIN_EXPLORER_URL,
        anchors=dict(
            total=total,
            on_chain=total - local,
            simulated=local,
            anchored_late=db.anchors.count_documents(
                {"reanchored_at": {"$exists": True}}
            ),
        ),
        recent=[
            dict(**public(x), tx_hash=x.get("blockchain_tx_hash"))
            for x in db.anchors.find().sort("created_at", -1).limit(10)
        ],
    )
    if client:
        try:
            result.update(
                connected=True,
                onchain_audit_entries=client.audit_trail_count(),
                latest_block=client.web3.eth.block_number,
            )
        except Exception:
            result["connected"] = False
    return result


@router.post("/blockchain/reanchor")
def reanchor(s=admin, store=store_dep):
    db = store.db
    count = 0
    for row in db.anchors.find({"anchored_on": anchor.ANCHOR_LOCAL}).limit(200):
        receipt = anchor._submit_to_chain(row)
        if not receipt:
            break
        fields = dict(
            anchored_on=receipt["network"], blockchain_tx_hash=receipt["tx_hash"]
        )
        db.anchors.update_one(
            {"_id": row["_id"]}, {"$set": dict(**fields, reanchored_at=utcnow())}
        )
        persist(db, row["_id"], row["document_type"], fields)
        count += 1
    return dict(
        reanchored=count,
        remaining=db.anchors.count_documents({"anchored_on": anchor.ANCHOR_LOCAL}),
    )


@router.get("/ipfs/status")
def ipfs(s=admin, store=store_dep):
    rows = list(store.db.replicas.find({}, {"_id": 0}))
    info = storage.ipfs_status()
    info["replication"] = ipfs_replication.summarise(
        rows,
        ipfs_replication.targets(),
        set(store.db.anchors.distinct("ipfs_cid")) - {None},
    )
    return info


@router.post("/ipfs/replication/sync")
def sync(s=admin, store=store_dep):
    if not ipfs_replication.is_configured():
        raise HTTPException(409, "No replication targets configured")
    count = 0
    for row in store.db.anchors.find({"ipfs_cid": {"$type": "string"}}).limit(200):
        for result in ipfs_replication.replicate(row["ipfs_cid"], row["_id"]):
            store.db.replicas.replace_one(
                {"cid": result["cid"], "target": result["target"]}, result, upsert=True
            )
            count += 1
    return dict(processed=count)
