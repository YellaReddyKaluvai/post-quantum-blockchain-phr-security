"""MongoDB API entry point. Run with uvicorn app.mongo_main:app."""

import asyncio
import logging
import os
import re
from contextlib import asynccontextmanager
from math import ceil
from uuid import uuid4

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pymongo.errors import PyMongoError

from app.config import get_settings
from app.crypto_service import (
    generate_mldsa_keypair,
    generate_mlkem_keypair,
    pqc_available,
)
from app.mongo_accounts import router as accounts_router
from app.mongo_auth import current_session, get_store, router
from app.mongo_care import router as care_router
from app.mongo_clinical import router as clinical_router
from app.mongo_detection import router as detection_router, run_care_scan
from app.mongo_federation import router as federation_router
from app.mongo_integrations import account_message
from app.mongo_integrations import router as services_router
from app.mongo_reports import router as reports_router
from app.mongo_store import ensure_indexes, mongo_database, utcnow
from app.rbac import is_role_allowed_for_dashboard
from app.schemas import DashboardStats, RejectRequest, UserDetail
from app.security import decrypt_data


def scan_if_changed(db, previous):
    # Capture cursors before scanning so a concurrent insert triggers another scan.
    cursor = tuple(
        (db[name].find_one({}, {"_id": 1}, sort=[("created_at", -1)]) or {}).get("_id")
        for name in ("security_events", "auth_logs", "emergency")
    )
    if cursor != previous:
        run_care_scan(db)
    return cursor


async def monitor_care(db, minutes):
    cursor = None
    ticks = 0
    while True:
        try:
            if minutes is None:
                cursor = await asyncio.to_thread(
                    scan_if_changed, db, None if ticks % 180 == 0 else cursor
                )
                ticks += 1
            else:
                await asyncio.to_thread(run_care_scan, db)
        except Exception as exc:
            logging.getLogger(__name__).error(
                "CARE-MW scan failed (%s)", type(exc).__name__
            )
        await asyncio.sleep(5 if minutes is None else minutes * 60)


@asynccontextmanager
async def lifespan(app):
    db = mongo_database()
    ensure_indexes(db)
    if not db.users.find_one({"role": "Administrator", "status": "Approved"}):
        raise RuntimeError(
            "Initialize the MongoDB administrator before serving requests"
        )
    minutes = (
        int(os.environ["CARE_MW_INTERVAL_MINUTES"])
        if "CARE_MW_INTERVAL_MINUTES" in os.environ
        else None
    )
    if minutes is not None and minutes < 0:
        raise ValueError("CARE_MW_INTERVAL_MINUTES must be nonnegative")
    task = asyncio.create_task(monitor_care(db, minutes)) if minutes != 0 else None
    try:
        yield
    finally:
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


app = FastAPI(title="QuantumCare MongoDB", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    allow_origins=[
        s.strip().rstrip("/")
        for s in get_settings().CORS_ORIGINS.split(",")
        if s.strip() and s.strip() != "*"
    ],
)
app.include_router(care_router)
app.include_router(clinical_router)
app.include_router(reports_router)
app.include_router(accounts_router)
app.include_router(detection_router)
app.include_router(federation_router)
app.include_router(services_router)
app.include_router(router)


@app.exception_handler(PyMongoError)
def unavailable(request, exc):
    return JSONResponse({"detail": "Database unavailable"}, status_code=503)


@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.get("/api/ready")
def ready(store=Depends(get_store)):
    store.db.command("ping")
    return {"status": "ready"}


@app.get("/api/dashboard/{dashboard_role}")
def dashboard(dashboard_role: str, session=Depends(current_session)):
    if not is_role_allowed_for_dashboard(session["role"], dashboard_role.lower()):
        raise HTTPException(403, "Forbidden")
    return dict(status="success", dashboard_role=dashboard_role, session=session)


def admin(session=Depends(current_session)):
    if session["role"] != "Administrator":
        raise HTTPException(403, "Administrator access required")
    return session


@app.get("/api/admin/dashboard/stats", response_model=DashboardStats)
def stats(session=Depends(admin), store=Depends(get_store)):
    db = store.db
    count = db.users.count_documents
    return dict(
        total_users=count({}),
        total_patients=count({"role": "Patient"}),
        total_doctors=count({"role": "Doctor"}),
        total_nurses=count({"role": "Nurse"}),
        total_lab_technicians=count({"role": "Lab Technician"}),
        pending_requests=count({"status": "Pending"}),
        approved_users=count({"status": "Approved"}),
        rejected_users=count({"status": "Rejected"}),
        disabled_users=count({"status": "Disabled"}),
        active_sessions=db.sessions.count_documents(
            {"expires_at": {"$gt": utcnow()}, "is_active": True}
        ),
        pqc_keys_generated=count(
            {
                "mlkem_public_key": {"$type": "string"},
                "mldsa_public_key": {"$type": "string"},
            }
        ),
    )


def summary(u):
    return dict(
        id=u["_id"],
        initial_password_pending=bool(
            u.get("initial_password_pending") and u["role"] != "Administrator"
        ),
        has_mlkem_keys=bool(u.get("mlkem_public_key")),
        has_mldsa_keys=bool(u.get("mldsa_public_key")),
        **{
            k: u.get(k)
            for k in (
                "user_id",
                "full_name",
                "email",
                "role",
                "gender",
                "status",
                "created_at",
            )
        },
    )


def detail(u):
    return dict(
        **summary(u),
        date_of_birth=decrypt_data(u.get("date_of_birth_encrypted")),
        blood_group=decrypt_data(u.get("blood_group_encrypted")),
        specialization=u.get("specialization"),
        approved_at=u.get("approved_at"),
        rejection_reason=u.get("rejection_reason"),
    )


@app.get("/api/admin/users")
def users(
    role: str | None = None,
    status: str | None = None,
    search: str | None = Query(None, max_length=100),
    page: int = Query(1, ge=1),
    per_page: int = Query(10, ge=1, le=100),
    session=Depends(admin),
    store=Depends(get_store),
):
    query = {k: v for k, v in [("role", role), ("status", status)] if v}
    if search:
        query["$or"] = [
            {k: re.compile(re.escape(search), re.I)}
            for k in ("user_id", "full_name", "email")
        ]
    total = store.db.users.count_documents(query)
    rows = (
        store.db.users.find(query)
        .sort([("created_at", -1), ("_id", 1)])
        .skip((page - 1) * per_page)
        .limit(per_page)
    )
    return dict(
        users=[summary(u) for u in rows],
        total=total,
        page=page,
        per_page=per_page,
        total_pages=ceil(total / per_page),
    )


@app.get("/api/admin/users/{uid}", response_model=UserDetail)
def user_detail(uid: str, session=Depends(admin), store=Depends(get_store)):
    u = store.db.users.find_one({"_id": uid})
    if not u:
        raise HTTPException(404, "User not found")
    return detail(u)


@app.get("/api/admin/registrations/pending")
def pending(session=Depends(admin), store=Depends(get_store)):
    return [
        detail(u)
        for u in store.db.users.find({"status": "Pending"}).sort("created_at", -1)
    ]


@app.get("/api/admin/registrations")
def registrations(session=Depends(admin), store=Depends(get_store)):
    return [detail(u) for u in store.db.users.find().sort("created_at", -1)]


def transition(store, session, uid, expected, status, action, **fields):
    # Keep the audit event and status change atomic in one document.
    event = dict(
        id=str(uuid4()),
        admin_user_id=session["public_user_id"],
        action=action,
        created_at=utcnow(),
    )
    update = {
        "$set": dict(status=status, **fields),
        "$push": {"admin_events": event},
        "$inc": {"auth_version": 1},
    }
    previous = store.db.users.find_one_and_update(
        {"_id": uid, "status": expected}, update
    )
    if not previous:
        raise HTTPException(409, "Account missing or status already changed")
    if status == "Disabled":
        store.db.sessions.update_many({"user_id": uid}, {"$set": {"is_active": False}})


@app.get("/api/admin/dashboard/recent-activity")
def recent(session=Depends(admin), store=Depends(get_store)):
    rows = store.db.users.aggregate(
        [
            {"$unwind": "$admin_events"},
            {"$sort": {"admin_events.created_at": -1}},
            {"$limit": 20},
            {"$project": {"admin_events": 1, "user_id": 1}},
        ]
    )
    return [
        dict(**u["admin_events"], target_public_user_id=u.get("user_id")) for u in rows
    ]


@app.post("/api/admin/registrations/{uid}/approve")
def approve(uid: str, session=Depends(admin), store=Depends(get_store)):
    user = store.db.users.find_one({"_id": uid, "status": "Pending"})
    if not user or user["role"] == "Administrator":
        raise HTTPException(409, "No eligible pending registration")
    if not pqc_available():
        raise HTTPException(503, "Post-quantum key generation unavailable")
    kp, ks = generate_mlkem_keypair()
    dp, ds = generate_mldsa_keypair()
    public = store.next_user_id(user["role"])
    transition(
        store,
        session,
        uid,
        "Pending",
        "Approved",
        "REGISTRATION_APPROVED",
        user_id=public,
        approved_at=utcnow(),
        approved_by=session["user_id"],
        mlkem_public_key=kp,
        mlkem_private_key_encrypted=ks,
        mldsa_public_key=dp,
        mldsa_private_key_encrypted=ds,
    )
    return dict(
        message="Account approved.",
        user_id=public,
        email_sent=account_message(store.db, uid, True),
    )


@app.post("/api/admin/registrations/{uid}/reject")
def reject(
    uid: str,
    body: RejectRequest = RejectRequest(),
    session=Depends(admin),
    store=Depends(get_store),
):
    transition(
        store,
        session,
        uid,
        "Pending",
        "Rejected",
        "REGISTRATION_REJECTED",
        rejection_reason=body.reason,
    )
    return dict(
        message="Registration rejected.",
        email_sent=account_message(store.db, uid, False),
    )


@app.post("/api/admin/users/{uid}/disable")
def disable(uid: str, session=Depends(admin), store=Depends(get_store)):
    if uid == session["user_id"]:
        raise HTTPException(400, "Cannot disable your own account")
    transition(store, session, uid, "Approved", "Disabled", "USER_DISABLED")
    return {"message": "User account has been disabled"}


@app.post("/api/admin/users/{uid}/enable")
def enable(uid: str, session=Depends(admin), store=Depends(get_store)):
    transition(store, session, uid, "Disabled", "Approved", "USER_ENABLED")
    return {"message": "User account has been enabled"}
