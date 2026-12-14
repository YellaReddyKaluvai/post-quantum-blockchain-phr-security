"""Time-limited nurse assignments and encrypted bedside observations."""

import json
from datetime import timedelta
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException

from app.mongo_auth import current_session, get_store
from app.mongo_store import utcnow
from app.schemas import (
    CareTeamAssignRequest,
    CareTeamMember,
    CreateNursingNoteRequest,
    CreateVitalsRequest,
    NursePatientDetail,
)
from app.security import decrypt_data, decrypt_data_strict, encrypt_data

router = APIRouter(prefix="/api")


def role(name):
    def check(session=Depends(current_session)):
        if session["role"] != name:
            raise HTTPException(403, "Forbidden")
        return session

    return check


def find(db, kind, key):
    u = db.users.find_one(
        {"role": kind, "status": "Approved", "$or": [{"_id": key}, {"user_id": key}]}
    )
    if not u:
        raise HTTPException(404, "Active account not found")
    return u


def active(**fields):
    return dict(fields, ended_at=None, expires_at={"$gt": utcnow()})


def render(a):
    return CareTeamMember(
        **dict(a, id=a["_id"], reason=decrypt_data_strict(a["reason_enc"]))
    )


@router.post("/admin/care-team")
def assign(
    body: CareTeamAssignRequest,
    s=Depends(role("Administrator")),
    store=Depends(get_store),
):
    db = store.db
    if not body.patient_id:
        raise HTTPException(400, "Choose a patient")
    p = find(db, "Patient", body.patient_id)
    n = find(db, "Nurse", body.nurse_id)
    now = utcnow()
    a = dict(
        _id=str(uuid4()),
        patient_id=p["_id"],
        patient_user_id=p["user_id"],
        patient_name=p["full_name"],
        nurse_id=n["_id"],
        nurse_user_id=n["user_id"],
        nurse_name=n["full_name"],
        assigned_by=s["user_id"],
        assigned_by_role=s["role"],
        assigned_by_name=s["full_name"],
        reason_enc=encrypt_data(body.reason),
        created_at=now,
        expires_at=now + timedelta(hours=body.duration_hours or 72),
    )
    db.care_team.insert_one(a)
    return render(a)


@router.get("/admin/care-team")
def teams(q: str = "", s=Depends(role("Administrator")), store=Depends(get_store)):
    return [
        render(a)
        for a in store.db.care_team.find(active())
        if any(
            q.casefold() in a[k].casefold()
            for k in ("patient_name", "patient_user_id", "nurse_name", "nurse_user_id")
        )
    ]


@router.get("/patient/care-team")
def my_team(s=Depends(role("Patient")), store=Depends(get_store)):
    return [render(a) for a in store.db.care_team.find(active(patient_id=s["user_id"]))]


@router.post("/admin/care-team/{aid}/end")
def end(aid: str, s=Depends(role("Administrator")), store=Depends(get_store)):
    result = store.db.care_team.update_one(
        active(_id=aid), {"$set": {"ended_at": utcnow(), "ended_by": s["user_id"]}}
    )
    if not result.modified_count:
        raise HTTPException(404, "Active assignment not found")
    return {"message": "Assignment ended"}


def profile(p, a):
    return dict(
        id=p["_id"],
        user_id=p["user_id"],
        full_name=p["full_name"],
        gender=p["gender"],
        blood_group=decrypt_data(p.get("blood_group_encrypted")),
        status=p["status"],
        assigned_by_name=a["assigned_by_name"],
        assignment_expires_at=a["expires_at"],
        assignment_reason=decrypt_data_strict(a["reason_enc"]),
    )


@router.get("/nurse/patients")
@router.get("/nurse/patients/search")
def patients(q: str = "", s=Depends(role("Nurse")), store=Depends(get_store)):
    rows = {}
    for a in store.db.care_team.find(active(nurse_id=s["user_id"])):
        p = store.db.users.find_one(
            {"_id": a["patient_id"], "role": "Patient", "status": "Approved"}
        )
        if p and q.casefold() in (p["full_name"] + " " + p["user_id"]).casefold():
            rows[p["_id"]] = profile(p, a)
    return list(rows.values())


def access(db, s, pid):
    a = db.care_team.find_one(active(nurse_id=s["user_id"], patient_id=pid))
    db.security_events.insert_one(
        dict(
            actor_id=s["user_id"],
            patient_id=pid,
            created_at=utcnow(),
            event_type="CHART_ACCESS" if a else "ACCESS_DENIED",
            basis="assigned" if a else "unassigned",
        )
    )
    if not a:
        raise HTTPException(403, "Active care-team assignment required")
    return profile(find(db, "Patient", pid), a)


def history(db, pid, kind):
    rows = db.observations.find({"patient_id": pid, "kind": kind}).sort(
        "created_at", -1
    )
    return [json.loads(decrypt_data_strict(row["payload"])) for row in rows]


@router.get("/nurse/patients/{pid}", response_model=NursePatientDetail)
def chart(pid: str, s=Depends(role("Nurse")), store=Depends(get_store)):
    data = access(store.db, s, pid)
    from app.mongo_clinical import records

    return dict(
        profile=data,
        active_prescriptions=records(store.db, pid, "prescription"),
        vitals_history=history(store.db, pid, "vitals"),
        nursing_notes=history(store.db, pid, "notes"),
    )


def record(db, pid, s, body, kind):
    access(db, s, pid)
    now = utcnow()
    item = dict(
        body.model_dump(mode="json"), id=str(uuid4()), nurse_name=s["full_name"]
    )
    item["recorded_at" if kind == "vitals" else "created_at"] = now.isoformat()
    db.observations.insert_one(
        dict(
            _id=item["id"],
            patient_id=pid,
            nurse_id=s["user_id"],
            kind=kind,
            created_at=now,
            payload=encrypt_data(json.dumps(item)),
        )
    )
    return item


@router.post("/nurse/patients/{pid}/vitals")
def vitals(
    pid: str,
    body: CreateVitalsRequest,
    s=Depends(role("Nurse")),
    store=Depends(get_store),
):
    return record(store.db, pid, s, body, "vitals")


@router.post("/nurse/patients/{pid}/notes")
def notes(
    pid: str,
    body: CreateNursingNoteRequest,
    s=Depends(role("Nurse")),
    store=Depends(get_store),
):
    return record(store.db, pid, s, body, "notes")


@router.get("/patient/vitals")
def own_vitals(s=Depends(role("Patient")), store=Depends(get_store)):
    return history(store.db, s["user_id"], "vitals")
