"""Opt-in fictional hospital cohort. Only inserts new documents with reserved IDs."""

import json
import secrets
from datetime import timedelta
from uuid import uuid5, NAMESPACE_URL

from pymongo import UpdateOne, ReturnDocument
from app import crypto_service as crypto
from app.mongo_store import ROLE_PREFIXES, utcnow
from app.mongo_reports import (
    build_sealed_report,
    seal,
    get_panel,
    apply_computed,
    unseal,
)
from app.security import encrypt_data, decrypt_data_strict, hash_password
from app.zkp_service import issue_consent_token

BATCH = "qc-fictional-hospital-v1"
SIZES = {
    "Patient": 300,
    "Doctor": 30,
    "Nurse": 40,
    "Lab Technician": 10,
    "Administrator": 1,
}
EXPECTED = {
    "users": 381,
    "appointments": 1000,
    "records": 1600,
    "observations": 1600,
    "permissions": 400,
    "security_events": 5000,
    "care_team": 300,
    "lab_orders": 510,
    "documents": 200,
}
CASES = [
    ("Seasonal allergies", "Sneezing"),
    ("Routine follow-up", "No new concerns"),
    ("Tension headache", "Headache"),
    ("Mild dehydration", "Thirst"),
    ("Upper respiratory symptoms", "Cough"),
]


def key(group, i):
    return str(uuid5(NAMESPACE_URL, f"{BATCH}/{group}/{i}"))


def reserve(db, collection, name, count):
    state = db.initialization.find_one({"_id": BATCH})
    field = "range_" + name
    if field not in state:
        last = db[collection].find_one_and_update(
            {"_id": name},
            {"$inc": {"value": count}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )["value"]
        db.initialization.update_one(
            {"_id": BATCH, field: {"$exists": False}},
            {"$set": {field: last - count + 1}},
        )
        state = db.initialization.find_one({"_id": BATCH})
    return state[field]


def write(db, name, rows):
    ops = []
    for row in rows:
        oid = row.pop("_id")
        ops.append(
            UpdateOne(
                {"_id": oid, "seed_batch": BATCH},
                {"$setOnInsert": dict(row, synthetic=True)},
                upsert=True,
            )
        )
        if len(ops) == 100:
            db[name].bulk_write(ops)
            ops = []
    if ops:
        db[name].bulk_write(ops)


def users(db, now):
    groups = {}
    # No account can log in until an administrator sets its individual password.
    unusable = hash_password(secrets.token_urlsafe(48))
    for role, count in SIZES.items():
        prefix = ROLE_PREFIXES[role]
        base = reserve(db, "user_id_sequences", prefix + "-" + str(now.year), count)
        pending = []
        for i in range(count):
            uid = f"{prefix}-{now.year}-{base + i:06d}"
            email = uid.lower() + "@fictional.invalid"
            kp, ks = crypto.generate_mlkem_keypair()
            dp, ds = crypto.generate_mldsa_keypair()
            pending.append(
                dict(
                    _id=key(role, i),
                    user_id=uid,
                    role=role,
                    full_name=f"Fictional {role} {i + 1:03d}",
                    gender=["Female", "Male"][i % 2],
                    status="Disabled" if role == "Administrator" else "Approved",
                    email=email,
                    email_normalized=email,
                    password_hash=unusable,
                    initial_password_pending=True,
                    auth_version=0,
                    date_of_birth_encrypted=encrypt_data(
                        f"{1960 + i % 40}-{i % 12 + 1:02d}-{i % 27 + 1:02d}"
                    ),
                    blood_group_encrypted=encrypt_data(["A+", "O+", "B+", "AB+"][i % 4])
                    if role == "Patient"
                    else None,
                    specialization="General Medicine" if role == "Doctor" else None,
                    mlkem_public_key=kp,
                    mlkem_private_key_encrypted=ks,
                    mldsa_public_key=dp,
                    mldsa_private_key_encrypted=ds,
                    created_at=now - timedelta(days=180),
                    approved_at=now - timedelta(days=179),
                )
            )
        write(db, "users", pending)
        groups[role] = list(
            db.users.find({"seed_batch": BATCH, "role": role}).sort("user_id", 1)
        )
        if len(groups[role]) != count:
            raise RuntimeError("Unexpected cohort size")
    return groups


def seed(db):
    initial = db.initialization.find_one_and_update(
        {"_id": BATCH},
        {"$setOnInsert": {"at": utcnow(), "state": "started"}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    if initial["state"] == "complete":
        return initial["counts"]
    now = initial["at"]
    if not crypto.pqc_available() or not db.users.find_one(
        {"role": "Administrator", "status": "Approved"}
    ):
        raise RuntimeError("Hospital initialization prerequisites missing")
    g = users(db, now)
    patients, doctors, nurses, techs = [
        g[r] for r in ("Patient", "Doctor", "Nurse", "Lab Technician")
    ]
    print("QC cohort accounts verified", flush=True)

    def team(i):
        p = patients[i % 300]
        return p, doctors[i % 30], nurses[(i % 300) % 40]

    def visit(i):
        return (
            now.replace(hour=5, minute=0, second=0, microsecond=0)
            - timedelta(days=100 - 30 * (i // 300))
            + timedelta(minutes=30 * ((i % 300) // 30))
        )

    def pair(p, d):
        return dict(
            patient_id=p["_id"],
            patient_name=p["full_name"],
            patient_user_id=p["user_id"],
            doctor_id=d["_id"],
            doctor_name=d["full_name"],
        )

    def clinical():
        for i in range(1000):
            p, d, n = team(i)
            at = visit(i)
            yield dict(
                _id=key("visit", i),
                **pair(p, d),
                created_at=at - timedelta(days=1),
                appointment_date=at.date().isoformat(),
                appointment_time=at.strftime("%H:%M"),
                status="Completed",
                department="General Medicine",
                payload=encrypt_data("Fictional outpatient visit"),
            )

    write(db, "appointments", clinical())

    def care():
        for i in range(300):
            p, d, n = team(i)
            yield dict(
                _id=key("team", i),
                patient_id=p["_id"],
                patient_user_id=p["user_id"],
                patient_name=p["full_name"],
                nurse_id=n["_id"],
                nurse_user_id=n["user_id"],
                nurse_name=n["full_name"],
                assigned_by=d["_id"],
                assigned_by_role="Doctor",
                assigned_by_name=d["full_name"],
                reason_enc=encrypt_data("Fictional ward assignment"),
                created_at=now - timedelta(days=120),
                expires_at=now + timedelta(days=30),
            )

    write(db, "care_team", care())

    def grants():
        for i in range(400):
            p, d, _ = team(i)
            if i >= 300:
                d = doctors[(i + 1) % 30]
            token, commitment = issue_consent_token()
            yield dict(
                _id=key("grant", i),
                patient_id=p["_id"],
                doctor_id=d["_id"],
                status="Authorized",
                commitment=commitment,
                token_enc=encrypt_data(token),
                revoked_at=None,
                history=[dict(status="Authorized", at=now - timedelta(days=121))],
            )

    write(db, "permissions", grants())

    def entries(nursing):
        for i in range(1000 if nursing else 800):
            p, d, n = team(i)
            at = visit(i)
            title, symptoms = CASES[(i + i // 300) % len(CASES)]
            if nursing:
                items = {
                    "vitals": dict(
                        temperature_celsius=round(36.4 + i % 7 / 10, 1),
                        heart_rate=66 + i % 21,
                        spo2=96 + i % 4,
                        blood_pressure_systolic=110 + i % 16,
                        blood_pressure_diastolic=70 + i % 11,
                        recorded_at=at.isoformat(),
                    )
                }
                if i < 600:
                    items["notes"] = dict(
                        note_type="Observation",
                        content="Fictional observation — " + symptoms,
                    )
            else:
                items = {
                    "diagnosis": dict(
                        title=title,
                        symptoms=symptoms,
                        description="Fictional case",
                        visit_date=at.date().isoformat(),
                    ),
                    "prescription": dict(
                        medicine_name="Training placeholder " + str(i % 5 + 1),
                        dosage="Simulation only",
                        frequency="N/A",
                        duration="N/A",
                        instructions="Fictional record. Do not administer.",
                        prescribed_date=at.date().isoformat(),
                    ),
                }
            for kind, item in items.items():
                item["id"] = key(kind, i)
                if kind != "vitals":
                    item["created_at"] = at.isoformat()
                who, person = ("nurse", n) if nursing else ("doctor", d)
                item[who + "_name"] = person["full_name"]
                yield dict(
                    _id=item["id"],
                    kind=kind,
                    patient_id=p["_id"],
                    created_at=at,
                    payload=encrypt_data(json.dumps(item)),
                    **{who + "_id": person["_id"]},
                )

    write(db, "records", entries(False))
    write(db, "observations", entries(True))
    print("QC cohort clinical entries inserted", flush=True)
    base = reserve(db, "counters", f"lab-{now.year}", 500)
    panel = get_panel("CBC")

    def labs():
        for i in range(510):
            p, d, _ = team(i)
            tech = techs[i % 10]
            row = dict(
                _id=key("lab", i),
                **pair(p, d),
                doctor_user_id=d["user_id"],
                priority="Routine",
                panel_code="CBC",
                test_name=panel["name"],
                requested_date=now if i >= 500 else visit(i),
                notes_enc=encrypt_data("Fictional investigation"),
                status="Pending",
            )
            if i < 500:
                values = apply_computed(
                    "CBC",
                    dict(
                        hemoglobin=round(12.1 + i % 30 / 10, 1),
                        rbc_count=4.7,
                        hematocrit=41,
                        wbc_count=5700 + i % 35 * 50,
                    ),
                )
                report = build_sealed_report(
                    row,
                    panel,
                    values,
                    p,
                    tech,
                    visit(i) + timedelta(hours=3),
                    base + i,
                    None,
                    "Fictional training report",
                )
                report.update(id=key("report", i), synthetic=True)
                row.update(status="Completed", accepted_by=tech["_id"], report=report)
            yield row

    write(db, "lab_orders", labs())

    def imaging():
        for i in range(200):
            p, _, _ = team(i)
            t = techs[i % 10]
            data = dict(
                patient_id=p["_id"],
                scan_region="Chest",
                exam_type="X-Ray",
                findings="Fictional study, no image attached.",
                impression="Training only",
            )
            yield dict(
                _id=key("imaging", i),
                kind="imaging",
                patient_id=p["_id"],
                patient_name=p["full_name"],
                patient_user_id=p["user_id"],
                author_id=t["_id"],
                doctor_name=None,
                created_at=visit(i),
                sealed=seal(json.dumps(data).encode(), p, t),
            )

    write(db, "documents", imaging())

    def events():
        for i in range(5000):
            p, d, n = team(i)
            denied = i < 12
            if denied:
                p = patients[i + 1]
                d = doctors[0]
            actor = d if denied or (i // 300) % 2 == 0 else n
            at = (
                now - timedelta(days=i + 1)
                if denied
                else now - timedelta(minutes=1 + 5 * i)
            )
            yield dict(
                _id=key("activity", i),
                actor_id=actor["_id"],
                patient_id=p["_id"],
                created_at=at,
                basis="unassigned" if denied else "assigned",
                event_type="ACCESS_DENIED" if denied else "CHART_ACCESS",
            )

    write(db, "security_events", events())
    counts = {
        name: db[name].count_documents({"seed_batch": BATCH}) for name in EXPECTED
    }
    if counts != EXPECTED:
        raise RuntimeError("Cohort verification failed")
    if not unseal(
        db, db.lab_orders.find_one({"_id": key("lab", 0)})["report"]
    ).startswith(b"%PDF"):
        raise RuntimeError("Report verification failed")
    if json.loads(
        decrypt_data_strict(
            db.records.find_one({"_id": key("diagnosis", 0)})["payload"]
        )
    )["id"] != key("diagnosis", 0):
        raise RuntimeError("Clinical record verification failed")
    db.initialization.update_one(
        {"_id": BATCH},
        {"$set": {"state": "complete", "counts": counts, "completed_at": utcnow()}},
    )
    return counts
