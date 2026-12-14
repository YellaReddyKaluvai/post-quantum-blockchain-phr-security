"""MongoDB appointments, patient permissions and encrypted chart entries."""

import json
from datetime import date, datetime, timedelta
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from pymongo.errors import DuplicateKeyError

from app import schemas as models
from app.appointments import RescheduleRequest, clinic_zone, validate_future
from app.mongo_auth import enforce_throttle, get_store
from app.mongo_care import find, history, role
from app.mongo_store import utcnow
from app.security import decrypt_data_strict, encrypt_data, verify_password

router = APIRouter(prefix="/api")
patient = Depends(role("Patient"))
doctor = Depends(role("Doctor"))
store_dep = Depends(get_store)
roles = {
    "patient": "Patient",
    "doctor": "Doctor",
    "nurse": "Nurse",
    "lab-tech": "Lab Technician",
}


def identity(u):
    return dict(
        id=u["_id"],
        **{
            k: u.get(k)
            for k in (
                "full_name",
                "user_id",
                "gender",
                "role",
                "status",
                "specialization",
            )
        },
    )


def profile(u):
    return dict(
        **identity(u),
        email=u["email"],
        created_at=u["created_at"],
        approved_at=u.get("approved_at"),
        date_of_birth=decrypt_data_strict(u["date_of_birth_encrypted"])
        if u.get("date_of_birth_encrypted")
        else None,
        blood_group=decrypt_data_strict(u["blood_group_encrypted"])
        if u.get("blood_group_encrypted")
        else None,
    )


def public(row):
    return {
        ("id" if k == "_id" else k): v
        for k, v in row.items()
        if k not in ("locks", "payload")
    }


def notify(db, uid, title, body):
    db.notifications.insert_one(
        dict(
            _id=str(uuid4()),
            owner=uid,
            title=title,
            payload=encrypt_data(body),
            notification_type="Clinical",
            created_at=utcnow(),
            read_at=None,
        )
    )


def messages(db, uid):
    return [
        dict(**public(x), body=decrypt_data_strict(x["payload"]))
        for x in db.notifications.find({"owner": uid}).sort("created_at", -1)
    ]


def portal_routes(prefix, name):
    auth = Depends(role(name))
    sub = APIRouter(prefix="/" + prefix)

    @sub.get("/profile", name=prefix + "_profile")
    def account(s=auth, store=store_dep):
        return profile(find(store.db, name, s["user_id"]))

    @sub.get("/notifications", name=prefix + "_notifications")
    def inbox(s=auth, store=store_dep):
        return messages(store.db, s["user_id"])

    @sub.post("/notifications/{nid}/read", name=prefix + "_read")
    def read(nid: str, s=auth, store=store_dep):
        if not store.db.notifications.update_one(
            {"owner": s["user_id"], "_id": nid}, {"$set": {"read_at": utcnow()}}
        ).matched_count:
            raise HTTPException(404, "Notification missing")
        return {"status": "success"}

    @sub.post("/notifications/clear", name=prefix + "_clear")
    def clear(s=auth, store=store_dep):
        store.db.notifications.delete_many({"owner": s["user_id"]})
        return {"status": "success"}

    router.include_router(sub)


for prefix, name in roles.items():
    portal_routes(prefix, name)


@router.get("/patient/doctors")
def doctors(s=patient, store=store_dep):
    return [
        identity(u)
        for u in store.db.users.find({"role": "Doctor", "status": "Approved"})
    ]


def lock_keys(pid, did, start):
    # A unique multikey index reserves every occupied minute for both people
    # in the same write, including overlapping slots across midnight.
    return [
        f"{uid}:{(start + timedelta(minutes=i)).isoformat()}"
        for uid in (pid, did)
        for i in range(30)
    ]


def slot_fields(pid, did, body):
    clock = validate_future(body.appointment_date, body.appointment_time)
    start = datetime.combine(body.appointment_date, clock, clinic_zone())
    return dict(
        appointment_date=body.appointment_date.isoformat(),
        appointment_time=clock.strftime("%H:%M"),
        locks=lock_keys(pid, did, start),
        status="Pending",
    )


@router.get("/patient/doctors/{did}/slots")
def slots(did: str, day: date, s=patient, store=store_dep):
    d = find(store.db, "Doctor", did)
    zone = clinic_zone()
    times = []
    for i in range(16):
        start = datetime.combine(day, datetime.min.time(), zone) + timedelta(
            minutes=540 + i * 30
        )
        if start > datetime.now(zone) and not store.db.appointments.find_one(
            {"locks": {"$in": lock_keys(s["user_id"], d["_id"], start)}}
        ):
            times.append(start.strftime("%H:%M"))
    return dict(timezone=str(zone), duration_minutes=30, slots=times)


@router.post("/patient/appointments")
def book(body: models.CreateAppointmentRequest, s=patient, store=store_dep):
    db = store.db
    d = find(db, "Doctor", body.doctor_id)
    row = dict(
        _id=str(uuid4()),
        patient_id=s["user_id"],
        patient_name=s["full_name"],
        patient_user_id=s["public_user_id"],
        doctor_id=d["_id"],
        doctor_name=d["full_name"],
        department=body.department,
        created_at=utcnow(),
        payload=encrypt_data(body.notes or ""),
        **slot_fields(s["user_id"], d["_id"], body),
    )
    try:
        db.appointments.insert_one(row)
    except DuplicateKeyError:
        raise HTTPException(409, "Appointment overlaps an existing booking") from None
    notify(db, d["_id"], "New appointment", s["full_name"])
    return dict(
        **public(row), appointment_id=row["_id"], message="Appointment requested"
    )


def bookings(db, query):
    return [
        dict(
            **public(x),
            notes=decrypt_data_strict(x["payload"]) if x["payload"] else None,
        )
        for x in db.appointments.find(query).sort(
            [("appointment_date", 1), ("appointment_time", 1)]
        )
    ]


@router.get("/doctor/appointments")
def schedule(s=doctor, store=store_dep):
    return bookings(store.db, {"doctor_id": s["user_id"]})


@router.get("/patient/appointments")
def mine(s=patient, store=store_dep):
    return bookings(store.db, {"patient_id": s["user_id"]})


@router.post("/patient/appointments/{aid}/reschedule")
def reschedule(aid: str, body: RescheduleRequest, s=patient, store=store_dep):
    query = {
        "_id": aid,
        "patient_id": s["user_id"],
        "status": {"$in": ["Pending", "Confirmed", "Scheduled"]},
    }
    row = store.db.appointments.find_one(query)
    if not row:
        raise HTTPException(404, "No active appointment")
    try:
        result = store.db.appointments.update_one(
            query, {"$set": slot_fields(s["user_id"], row["doctor_id"], body)}
        )
    except DuplicateKeyError:
        raise HTTPException(409, "Appointment overlaps an existing booking") from None
    if not result.matched_count:
        raise HTTPException(409, "Appointment changed")
    return {"status": "Pending"}


@router.post("/doctor/appointments/{aid}/{action}")
def change(aid: str, action: str, s=doctor, store=store_dep):
    transitions = {
        "accept": (["Pending", "Scheduled"], "Confirmed"),
        "complete": (["Scheduled", "Confirmed"], "Completed"),
        "cancel": (["Pending", "Scheduled", "Confirmed"], "Cancelled"),
    }
    if action not in transitions:
        raise HTTPException(400, "Invalid action")
    allowed, state = transitions[action]
    owner = "doctor_id" if s["role"] == "Doctor" else "patient_id"
    update = {"$set": {"status": state}}
    if state != "Confirmed":
        update["$unset"] = {"locks": ""}
    row = store.db.appointments.find_one_and_update(
        {"_id": aid, owner: s["user_id"], "status": {"$in": allowed}}, update
    )
    if not row:
        raise HTTPException(409, "No matching active appointment")
    notify(
        store.db,
        row["patient_id" if owner == "doctor_id" else "doctor_id"],
        "Appointment update",
        state,
    )
    return {"status": state}


@router.post("/patient/appointments/{aid}/cancel")
def cancel(aid: str, s=patient, store=store_dep):
    return change(aid, "cancel", s, store)


def access_basis(db, did, pid):
    if db.emergency.find_one(
        dict(
            requester_id=did,
            patient_id=pid,
            expires_at={"$gt": utcnow()},
            status="Granted",
        )
    ):
        return "emergency"
    grant = db.permissions.find_one(dict(doctor_id=did, patient_id=pid))
    if grant:
        from app import consent_ledger

        if grant["status"] != "Authorized":
            return "revoked"
        if (
            consent_ledger.verify(
                None, patient_id=pid, doctor_id=did, db_authorized=True
            )
            == consent_ledger.MISMATCH
        ):
            return "mismatch"
        return "consent"
    if db.appointments.find_one(
        dict(doctor_id=did, patient_id=pid, status={"$in": ["Confirmed", "Completed"]})
    ):
        return "assigned"
    return "unassigned"


def entitled(db, did, pid):
    return access_basis(db, did, pid) in ("assigned", "consent", "emergency")


def authorize(db, s, pid):
    from app.mongo_detection import gate

    basis = access_basis(db, s["user_id"], pid)
    result = "ACCESS_DENIED"
    try:
        if basis not in ("assigned", "consent", "emergency"):
            raise HTTPException(403, "Patient authorization required")
        gate(db, s, emergency=basis == "emergency")
        user = find(db, "Patient", pid)
        result = "CHART_ACCESS"
        return user
    finally:
        db.security_events.insert_one(
            dict(
                actor_id=s["user_id"],
                patient_id=pid,
                created_at=utcnow(),
                event_type=result,
                basis=basis,
            )
        )


def request_view(x):
    return dict(
        **public(x), request_id=x["_id"], purpose=decrypt_data_strict(x["payload"])
    )


@router.post("/doctor/access-requests")
def request_access(body: models.CreateAccessRequest, s=doctor, store=store_dep):
    p = find(store.db, "Patient", body.patient_id)
    row = dict(
        _id=str(uuid4()),
        doctor_id=s["user_id"],
        doctor_name=s["full_name"],
        doctor_user_id=s["public_user_id"],
        patient_id=p["_id"],
        patient_name=p["full_name"],
        patient_user_id=p["user_id"],
        created_at=utcnow(),
        requested_resource=body.requested_resource,
        status="Pending",
        payload=encrypt_data(body.purpose),
    )
    store.db.access_requests.insert_one(row)
    notify(store.db, p["_id"], "Access requested", s["full_name"])
    return dict(
        **request_view(row), request=request_view(row), message="Access requested"
    )


@router.get("/doctor/access-requests")
def outgoing(s=doctor, store=store_dep):
    return [
        request_view(x)
        for x in store.db.access_requests.find({"doctor_id": s["user_id"]})
    ]


@router.get("/patient/access-requests")
def incoming(s=patient, store=store_dep):
    return [
        request_view(x)
        for x in store.db.access_requests.find({"patient_id": s["user_id"]})
    ]


def permission(db, pid, did, state):
    from app.zkp_service import issue_consent_token

    token, commitment = issue_consent_token() if state == "Authorized" else (None, None)
    db.permissions.update_one(
        {"patient_id": pid, "doctor_id": did},
        {
            "$set": dict(
                status=state,
                commitment=commitment,
                token_enc=encrypt_data(token),
                revoked_at=utcnow() if state == "Revoked" else None,
            ),
            "$push": {"history": dict(status=state, at=utcnow())},
        },
        upsert=True,
    )

    from app import consent_ledger
    from app.chain_client import get_chain_client

    client = get_chain_client()
    if client:
        try:
            receipt = client.update_consent(
                consent_ledger.party_ref(pid),
                consent_ledger.party_ref(did),
                state == "Authorized",
            )
        except Exception:
            return
        if receipt.get("status") == 1:
            db.permissions.update_one(
                {"patient_id": pid, "doctor_id": did, "status": state},
                {"$set": {"onchain_tx_hash": receipt["tx_hash"]}},
            )
            with consent_ledger._cache_lock:
                consent_ledger._cache.pop((pid, did), None)


def decide(
    rid: str,
    action: str,
    body: models.AccessRequestDecision | None = None,
    s=patient,
    store=store_dep,
):
    if action not in ("approve", "reject"):
        raise HTTPException(400, "Invalid decision")
    state = "Approved" if action == "approve" else "Rejected"
    row = store.db.access_requests.find_one_and_update(
        {"_id": rid, "patient_id": s["user_id"], "status": "Pending"},
        {
            "$set": dict(
                status=state,
                decided_at=utcnow(),
                decision_note_enc=encrypt_data(body.note) if body else None,
            )
        },
    )
    if not row:
        raise HTTPException(409, "No matching pending request")
    if action == "approve":
        permission(store.db, s["user_id"], row["doctor_id"], "Authorized")
    notify(store.db, row["doctor_id"], "Access decision", state)
    return {"status": state}


@router.get("/patient/consent")
def consent(s=patient, store=store_dep):
    db = store.db
    pid = s["user_id"]
    ids = set(db.permissions.distinct("doctor_id", {"patient_id": pid}))
    ids.update(
        db.appointments.distinct(
            "doctor_id",
            {"patient_id": pid, "status": {"$in": ["Confirmed", "Completed"]}},
        )
    )
    result = []
    for d in db.users.find({"_id": {"$in": list(ids)}}):
        g = db.permissions.find_one({"patient_id": pid, "doctor_id": d["_id"]}) or {}
        result.append(
            dict(
                doctor_id=d["_id"],
                doctor_name=d["full_name"],
                doctor_user_id=d["user_id"],
                relationship="Patient consent" if g else "Appointment",
                status=g.get("status", "Authorized"),
                revoked_at=g.get("revoked_at"),
            )
        )
    return result


def set_consent(did: str, action: str, s=patient, store=store_dep):
    if action not in ("grant", "revoke") or not any(
        x["doctor_id"] == did for x in consent(s, store)
    ):
        raise HTTPException(404, "Unknown relationship or action")
    state = "Authorized" if action == "grant" else "Revoked"
    permission(store.db, s["user_id"], did, state)
    return {"status": state}


@router.get("/doctor/patients")
@router.get("/doctor/patients/search")
def patients(q: str = "", s=doctor, store=store_dep):
    return [
        identity(p)
        for p in store.db.users.find({"status": "Approved", "role": "Patient"})
        if q.casefold() in (p["full_name"] + " " + p["user_id"]).casefold()
        and (entitled(store.db, s["user_id"], p["_id"]) or q.upper() == p["user_id"])
    ]


def records(db, pid, kind):
    return [
        json.loads(decrypt_data_strict(x["payload"]))
        for x in db.records.find({"patient_id": pid, "kind": kind}).sort(
            "created_at", -1
        )
    ]


@router.get("/doctor/patients/{pid}")
def chart(pid: str, s=doctor, store=store_dep):
    db = store.db
    p = authorize(db, s, pid)
    return dict(
        profile=profile(p),
        diagnoses=records(db, pid, "diagnosis"),
        prescriptions=records(db, pid, "prescription"),
        consultations=records(db, pid, "consultation"),
        vitals=history(db, pid, "vitals"),
        nursing_notes=history(db, pid, "notes"),
    )


def record_routes(kind, path, schema):
    @router.post("/doctor/patients/{pid}/" + kind, name="add_" + kind)
    def add(pid: str, body: schema, s=doctor, store=store_dep):
        authorize(store.db, s, pid)
        now = utcnow()
        item = dict(
            **body.model_dump(mode="json"),
            id=str(uuid4()),
            doctor_name=s["full_name"],
            created_at=now.isoformat(),
        )
        store.db.records.insert_one(
            dict(
                _id=item["id"],
                patient_id=pid,
                doctor_id=s["user_id"],
                kind=kind,
                created_at=now,
                payload=encrypt_data(json.dumps(item)),
            )
        )
        notify(store.db, pid, "New " + kind, s["full_name"])
        return item

    @router.get("/patient/" + path, name="my_" + kind)
    def own(s=patient, store=store_dep):
        return records(store.db, s["user_id"], kind)


record_routes("diagnosis", "medical-records", models.CreateDiagnosisRequest)
record_routes("prescription", "prescriptions", models.CreatePrescriptionRequest)
record_routes("consultation", "consultations", models.CreateConsultationRequest)


@router.get("/patient/medical-records/{rid}")
def diagnosis(rid: str, s=patient, store=store_dep):
    row = store.db.records.find_one(
        {"_id": rid, "patient_id": s["user_id"], "kind": "diagnosis"}
    )
    if not row:
        raise HTTPException(404, "Record missing")
    return json.loads(decrypt_data_strict(row["payload"]))


@router.post("/doctor/emergency-access")
def emergency(body: models.EmergencyAccessRequest, s=doctor, store=store_dep):
    db = store.db
    enforce_throttle(store, "emergency", s["user_id"])
    d = find(db, "Doctor", s["user_id"])
    if not verify_password(body.password, d["password_hash"]):
        raise HTTPException(403, "Password incorrect")
    p = find(db, "Patient", body.patient_id)
    now = utcnow()
    row = dict(
        _id=str(uuid4()),
        patient_id=p["_id"],
        patient_name=p["full_name"],
        patient_user_id=p["user_id"],
        requester_id=d["_id"],
        requester_name=d["full_name"],
        requester_user_id=d["user_id"],
        created_at=now,
        expires_at=now + timedelta(hours=body.duration_hours),
        status="Granted",
        payload=encrypt_data(body.reason),
    )
    from hashlib import sha256

    from app import consent_ledger

    row["blockchain_tx_hash"] = consent_ledger.emergency(
        doctor_id=d["_id"],
        patient_id=p["_id"],
        resource_hash=sha256(row["_id"].encode()).hexdigest(),
    )
    db.emergency.insert_one(row)
    notify(
        db,
        p["_id"],
        "Emergency access declared",
        d["full_name"] + " declared emergency access. " + body.reason,
    )
    return emergency_view(row)


def emergency_view(row):
    return dict(
        **public(row),
        reason=decrypt_data_strict(row["payload"]),
        is_active=row["expires_at"] > utcnow(),
    )


@router.get("/doctor/emergency-access")
def my_emergencies(s=doctor, store=store_dep):
    return [
        emergency_view(r)
        for r in store.db.emergency.find({"requester_id": s["user_id"]})
    ]


@router.get("/admin/emergency-access")
def emergencies(s=Depends(role("Administrator")), store=store_dep):
    return [emergency_view(r) for r in store.db.emergency.find().sort("created_at", -1)]


@router.get("/patient/security")
def security(s=patient, store=store_dep):
    uid = s["user_id"]
    db = store.db
    u = find(db, "Patient", uid)
    log = (
        db.auth_logs.find_one(
            {"user_id": uid, "action": "LOGIN_SUCCESS"}, sort=[("created_at", -1)]
        )
        or {}
    )
    return dict(
        last_login=log.get("created_at"),
        account_created=u["created_at"],
        active_sessions=db.sessions.count_documents(
            {"user_id": uid, "is_active": True, "expires_at": {"$gt": utcnow()}}
        ),
        pqc_protection_enabled=bool(
            u.get("mlkem_public_key") and u.get("mldsa_public_key")
        ),
    )


@router.get("/patient/dashboard/summary", response_model=models.PatientDashboardSummary)
def patient_summary(s=patient, store=store_dep):
    db = store.db
    uid = s["user_id"]
    p = profile(find(db, "Patient", uid))
    diagnoses = records(db, uid, "diagnosis")
    rx = records(db, uid, "prescription")
    visits = mine(s, store)
    day = datetime.now(clinic_zone()).date().isoformat()
    upcoming = next(
        (
            a
            for a in visits
            if a["appointment_date"] >= day and a["status"] in ("Pending", "Confirmed")
        ),
        {},
    )
    previous = next((a for a in reversed(visits) if a["status"] == "Completed"), {})
    latest = (
        db.lab_orders.find_one(
            {"patient_id": uid, "status": "Completed"},
            sort=[("report.upload_date", -1)],
        )
        or {}
    )
    report = latest.get("report", {})
    return dict(
        full_name=p["full_name"],
        patient_info=dict(
            name=p["full_name"],
            user_id=p["user_id"],
            blood_group=p["blood_group"],
            assigned_doctor=upcoming.get("doctor_name"),
        ),
        medical_summary=dict(
            latest_diagnosis=diagnoses[0]["title"] if diagnoses else None,
            latest_prescription=rx[0]["medicine_name"] if rx else None,
        ),
        reports_summary=dict(
            total=db.lab_orders.count_documents(
                {"patient_id": uid, "status": "Completed"}
            ),
            pending=db.lab_orders.count_documents(
                {"patient_id": uid, "status": {"$ne": "Completed"}}
            ),
            latest_report=report.get("report_name"),
            latest_report_date=report.get("upload_date"),
        ),
        appointments_summary=dict(
            upcoming_date=upcoming.get("appointment_date"),
            upcoming_time=upcoming.get("appointment_time"),
            upcoming_doctor=upcoming.get("doctor_name"),
            upcoming_department=upcoming.get("department"),
            previous_visit_date=previous.get("appointment_date"),
            previous_doctor=previous.get("doctor_name"),
        ),
        recent_activities=[
            dict(title=m["title"], description=m["body"], created_at=m["created_at"])
            for m in messages(db, uid)[:10]
        ],
    )


def midnight():
    return datetime.now(clinic_zone()).replace(
        hour=0, minute=0, second=0, microsecond=0
    )


@router.get("/doctor/dashboard/summary")
def doctor_summary(s=doctor, store=store_dep):
    db = store.db
    uid = s["user_id"]
    return dict(
        total_assigned_patients=len(patients("", s, store)),
        todays_appointments=db.appointments.count_documents(
            {
                "doctor_id": uid,
                "appointment_date": midnight().date().isoformat(),
                "status": {"$ne": "Cancelled"},
            }
        ),
        recent_diagnoses=db.records.count_documents(
            {
                "doctor_id": uid,
                "kind": "diagnosis",
                "created_at": {"$gte": utcnow() - timedelta(days=7)},
            }
        ),
        pending_reports=db.lab_orders.count_documents(
            {"doctor_id": uid, "status": "Completed", "report.reviewed_at": None}
        ),
        recent_activities=messages(db, uid)[:10],
    )


@router.get("/nurse/dashboard/summary")
def nurse_summary(s=Depends(role("Nurse")), store=store_dep):
    db = store.db
    query = {"nurse_id": s["user_id"], "created_at": {"$gte": midnight()}}
    return dict(
        patients_attended_today=len(db.observations.distinct("patient_id", query)),
        vitals_recorded_today=db.observations.count_documents(
            dict(query, kind="vitals")
        ),
        notes_added_today=db.observations.count_documents(dict(query, kind="notes")),
        medications_administered_today=db.observations.count_documents(
            dict(query, kind="medication", status="Administered")
        ),
        recent_activities=messages(db, s["user_id"])[:10],
    )


@router.get("/lab-tech/dashboard/summary")
def lab_summary(s=Depends(role("Lab Technician")), store=store_dep):
    uid = s["user_id"]
    count = store.db.lab_orders.count_documents
    return dict(
        tests_assigned_today=count(
            {"accepted_by": uid, "accepted_at": {"$gte": midnight()}}
        ),
        reports_generated_today=count(
            {"accepted_by": uid, "report.upload_date": {"$gte": midnight()}}
        ),
        pending_test_requests=count({"status": "Pending"}),
        reports_shared=count({"accepted_by": uid, "status": "Completed"}),
        reports_awaiting_review=count(
            {"accepted_by": uid, "status": "Completed", "report.reviewed_at": None}
        ),
        recent_activities=messages(store.db, uid)[:10],
    )


@router.post("/nurse/patients/{pid}/medications/{rx}/administer")
def administer(
    pid: str,
    rx: str,
    body: models.CreateMedicationAdministrationRequest,
    s=Depends(role("Nurse")),
    store=store_dep,
):
    from app.mongo_care import access

    access(store.db, s, pid)
    item = next(
        (r for r in records(store.db, pid, "prescription") if r["id"] == rx), None
    )
    if not item:
        raise HTTPException(404, "Prescription unavailable")
    now = utcnow()
    result = dict(
        id=str(uuid4()),
        prescription_id=rx,
        medicine_name=item["medicine_name"],
        dosage=item["dosage"],
        frequency=item["frequency"],
        nurse_name=s["full_name"],
        administered_at=now.isoformat(),
        **body.model_dump(),
    )
    store.db.observations.insert_one(
        dict(
            _id=result["id"],
            patient_id=pid,
            nurse_id=s["user_id"],
            kind="medication",
            status=body.status,
            created_at=now,
            payload=encrypt_data(json.dumps(result)),
        )
    )
    return result


def adherence(db, pid):
    rows = history(db, pid, "medication")
    counts = {
        k.lower(): sum(r["status"] == k for r in rows)
        for k in ("Administered", "Refused", "Held", "Missed")
    }
    return dict(
        rounds=rows,
        summary=dict(
            **counts,
            total_rounds=len(rows),
            needs_attention=bool(counts["refused"] + counts["missed"]),
            adherence_percent=round(100 * counts["administered"] / len(rows), 1)
            if rows
            else None,
        ),
    )


@router.get("/patient/adherence")
def own_adherence(s=patient, store=store_dep):
    return adherence(store.db, s["user_id"])


@router.get("/doctor/patients/{pid}/adherence")
def patient_adherence(pid: str, s=doctor, store=store_dep):
    authorize(store.db, s, pid)
    return adherence(store.db, pid)


@router.get("/doctor/nurses")
def nurses(s=doctor, store=store_dep):
    return [
        identity(n)
        for n in store.db.users.find({"role": "Nurse", "status": "Approved"})
    ]


@router.get("/doctor/patients/{pid}/care-team")
def team(pid: str, s=doctor, store=store_dep):
    from app.mongo_care import active, render

    authorize(store.db, s, pid)
    return [render(a) for a in store.db.care_team.find(active(patient_id=pid))]


@router.post("/doctor/patients/{pid}/care-team")
def assign_nurse(
    pid: str, body: models.CareTeamAssignRequest, s=doctor, store=store_dep
):
    from app.mongo_care import assign

    authorize(store.db, s, pid)
    return assign(body.model_copy(update={"patient_id": pid}), s, store)


@router.post("/doctor/patients/{pid}/care-team/{aid}/end")
def end_assignment(pid: str, aid: str, s=doctor, store=store_dep):
    from app.mongo_care import end

    authorize(store.db, s, pid)
    if not store.db.care_team.find_one(
        {"_id": aid, "patient_id": pid, "assigned_by": s["user_id"]}
    ):
        raise HTTPException(403, "Assignment unavailable")
    return end(aid, s, store)


@router.get("/doctor/consent-token/{pid}")
def token(pid: str, s=doctor, store=store_dep):
    from app import zkp_service as zkp

    row = store.db.permissions.find_one_and_update(
        {
            "doctor_id": s["user_id"],
            "patient_id": pid,
            "status": "Authorized",
            "token_enc": {"$type": "string"},
        },
        {"$unset": {"token_enc": ""}},
    )
    if not row:
        raise HTTPException(409, "No uncollected token available")
    return dict(
        consent_token=decrypt_data_strict(row["token_enc"]),
        commitment=row["commitment"],
        scheme=zkp.scheme_of(row["commitment"]),
        post_quantum_secure=zkp.is_post_quantum(row["commitment"]),
        delivered_once=True,
    )


@router.post("/doctor/zkp/challenge")
def challenge(patient_id: str, s=doctor, store=store_dep):
    from app import zkp_service as zkp

    row = store.db.permissions.find_one(
        {"doctor_id": s["user_id"], "patient_id": patient_id, "status": "Authorized"}
    )
    if not row or not row.get("commitment"):
        raise HTTPException(404, "Consent unavailable")
    nonce = zkp.make_challenge()
    store.db.challenges.insert_one(
        dict(
            _id=nonce,
            doctor_id=s["user_id"],
            patient_id=patient_id,
            commitment=row["commitment"],
            expires_at=utcnow() + timedelta(minutes=5),
        )
    )
    return dict(
        challenge=nonce,
        expires_in_seconds=300,
        context="consent:" + patient_id,
        scheme=zkp.scheme_of(row["commitment"]),
    )


@router.post("/doctor/zkp/verify")
def proof(body: models.ZkpProofRequest, s=doctor, store=store_dep):
    from app import zkp_service as zkp

    ch = store.db.challenges.find_one_and_delete(
        {
            "_id": body.challenge,
            "doctor_id": s["user_id"],
            "expires_at": {"$gt": utcnow()},
        }
    )
    if not ch:
        raise HTTPException(409, "Challenge unavailable")
    if not store.db.permissions.find_one(
        {
            "doctor_id": s["user_id"],
            "patient_id": ch["patient_id"],
            "commitment": ch["commitment"],
            "status": "Authorized",
        }
    ):
        raise HTTPException(403, "Consent changed")
    ok = zkp.verify(
        ch["commitment"], body.as_proof(), body.challenge, "consent:" + ch["patient_id"]
    )
    return dict(
        verified=ok,
        scheme=zkp.scheme_of(ch["commitment"]),
        post_quantum_secure=zkp.is_post_quantum(ch["commitment"]),
    )


@router.post("/patient/access-requests/{rid}/approve")
def approve_request(
    rid: str,
    body: models.AccessRequestDecision | None = None,
    s=patient,
    store=store_dep,
):
    return decide(rid, "approve", body, s, store)


@router.post("/patient/access-requests/{rid}/reject")
def reject_request(
    rid: str,
    body: models.AccessRequestDecision | None = None,
    s=patient,
    store=store_dep,
):
    return decide(rid, "reject", body, s, store)


@router.post("/patient/consent/{did}/grant")
def grant(did: str, s=patient, store=store_dep):
    return set_consent(did, "grant", s, store)


@router.post("/patient/consent/{did}/revoke")
def revoke(did: str, s=patient, store=store_dep):
    return set_consent(did, "revoke", s, store)
