"""Run on the PostgreSQL host. No connection details are persisted."""

import getpass
import json
import re
import sys
from collections import Counter
from decimal import Decimal
from datetime import date
from urllib.parse import urlsplit

import psycopg
from psycopg.rows import dict_row
from psycopg import sql
from pymongo import MongoClient
from bson import BSON

try:
    from .columns import encrypt_data, decrypt_data_strict, looks_encrypted
except ImportError:
    from columns import encrypt_data, decrypt_data_strict, looks_encrypted

NATIVE = {
    "diagnoses": (
        "diagnosis",
        "title description symptoms doctor_notes recommended_tests visit_date",
    ),
    "prescriptions": (
        "prescription",
        "medicine_name dosage frequency duration instructions prescribed_date",
    ),
    "doctorconsultations": (
        "consultation",
        "consultation_date symptoms diagnosis_summary doctor_notes",
    ),
    "patientvitals": (
        "vitals",
        "temperature_celsius blood_pressure_systolic blood_pressure_diastolic heart_rate spo2 respiratory_rate weight_kg height_cm notes",
    ),
    "nursingnotes": ("notes", "note_type content"),
}
ARCHIVE = (
    "labreports",
    "labtestrequests",
    "imagingreports",
    "medicaldocuments",
    "medicationadministration",
    "appointments",
)
ROLES = {"Doctor": "DOC", "Patient": "PAT", "Nurse": "NUR", "Lab Technician": "LAB"}
SOURCE = "quantumcare-postgres-v1"


def value(v, key):
    if isinstance(v, str) and looks_encrypted(v):
        return decrypt_data_strict(v, key)
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, date):
        return v.isoformat()
    return v


def read(pg):
    pg.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
    tables = {
        r["tablename"]
        for r in pg.execute("SELECT tablename FROM pg_tables WHERE schemaname='public'")
    }
    result = {}
    for name in ("users", *NATIVE, "securityevents", *ARCHIVE):
        if name not in tables:
            print("Missing source table", name)
            continue
        if name in ARCHIVE:
            query = sql.SQL("SELECT id, to_jsonb(t)::text AS body FROM public.{} t")
        else:
            query = sql.SQL("SELECT * FROM public.{}")
        rows = pg.execute(query.format(sql.Identifier(name))).fetchall()
        result[name] = rows
        print(name, len(rows))
    if not result.get("users"):
        raise ValueError("source")
    return result


def prepare(data, old, new):
    people = {}
    plan = []

    def add(collection, doc):
        doc["migration_source"] = SOURCE
        if len(BSON.encode(doc)) >= 16 * 1024 * 1024:
            raise ValueError("oversized")
        plan.append((collection, doc))

    for u in data["users"]:
        role = str(u["role"])
        if role not in ROLES or u["status"] != "Approved":
            continue
        uid = u["user_id"]
        if not re.fullmatch(ROLES[role] + r"-\d{4}-\d{6}", uid or "") or not u[
            "password_hash"
        ].startswith("$argon2"):
            raise ValueError("identity")
        row = dict(
            _id=str(u["id"]),
            user_id=uid,
            role=role,
            email=u["email"],
            email_normalized=u["email"].strip().lower(),
            full_name=u["full_name"],
            gender=u["gender"],
            status="Disabled",
            auth_version=0,
            specialization=u.get("specialization"),
            password_hash=u["password_hash"],
            created_at=u["created_at"],
            approved_at=u.get("approved_at"),
            mfa_last_counter=u.get("mfa_last_counter"),
        )
        for k in ("mlkem_public_key", "mldsa_public_key"):
            row[k] = u.get(k)
        for k in (
            "date_of_birth_encrypted",
            "blood_group_encrypted",
            "mlkem_private_key_encrypted",
            "mldsa_private_key_encrypted",
            "mfa_secret_encrypted",
        ):
            if u.get(k):
                clear = decrypt_data_strict(u[k], old)
                if k == "date_of_birth_encrypted":
                    date.fromisoformat(clear)
                row[k] = encrypt_data(clear, new)
        people[row["_id"]] = row
        add("users", row)
    for table, (kind, fields) in NATIVE.items():
        nursing = kind in ("vitals", "notes")
        staff = "nurse" if nursing else "doctor"
        stamp = "recorded_at" if kind == "vitals" else "created_at"
        for r in data.get(table, []):
            pid = str(r["patient_id"])
            if people.get(pid, {}).get("role") != "Patient":
                raise ValueError("unmatched patient")
            actor = str(r[staff + "_id"]) if r.get(staff + "_id") else None
            if actor and people.get(actor, {}).get("role") != staff.title():
                raise ValueError("unmatched staff")
            item = {k: value(r.get(k), old) for k in fields.split()}
            item.update(
                id=str(r["id"]),
                **{
                    staff + "_name": people.get(actor, {}).get("full_name"),
                    stamp: r[stamp].isoformat(),
                },
            )
            add(
                "observations" if nursing else "records",
                dict(
                    _id=item["id"],
                    patient_id=pid,
                    kind=kind,
                    created_at=r[stamp],
                    payload=encrypt_data(json.dumps(item), new),
                    **{staff + "_id": actor},
                ),
            )
    for table in ARCHIVE:
        for r in data.get(table, []):
            add(
                "legacy_archive",
                dict(
                    _id=table + "-" + str(r["id"]),
                    table=table,
                    payload=encrypt_data(r["body"], new),
                ),
            )
    for r in data.get("securityevents", []):
        actor = str(r["actor_id"])
        if actor not in people:
            continue
        kind = {"RECORD_ACCESS": "CHART_ACCESS", "EMERGENCY_ACCESS": "EMERGENCY"}.get(
            r["event_type"], r["event_type"]
        )
        pid = r.get("subject_patient_id")
        add(
            "security_events",
            dict(
                _id=str(r["id"]),
                actor_id=actor,
                patient_id=str(pid) if pid else None,
                created_at=r["occurred_at"],
                event_type=kind,
                basis="legacy_unknown",
            ),
        )
    return plan


def migrate(db, plan, new, apply=False):
    admin = db.users.find_one({"role": "Administrator", "status": "Approved"})
    if not admin:
        raise ValueError("target")
    date.fromisoformat(decrypt_data_strict(admin["date_of_birth_encrypted"], new))
    todo = []
    for name, row in plan:
        existing = db[name].find_one({"_id": row["_id"]})
        if existing:
            if existing.get("migration_source") != SOURCE:
                raise ValueError("conflict")
            if name == "users":
                if any(
                    existing.get(k) != row.get(k)
                    for k in ("email_normalized", "role", "user_id")
                ):
                    raise ValueError("identity mismatch")
            elif "payload" in row:
                if existing.get("patient_id") != row.get(
                    "patient_id"
                ) or decrypt_data_strict(
                    existing["payload"], new
                ) != decrypt_data_strict(row["payload"], new):
                    raise ValueError("changed record")
            continue
        if name == "users" and db.users.find_one(
            {
                "$or": [
                    {"user_id": row["user_id"]},
                    {"email_normalized": row["email_normalized"]},
                ]
            }
        ):
            raise ValueError("conflict")
        todo.append((name, row))
    print(
        "New rows by collection",
        dict(Counter(n for n, _ in todo)),
        "Already present",
        len(plan) - len(todo),
    )
    if not apply or not todo:
        return len(todo)

    def write(session):
        for name, row in todo:
            if name == "users":
                prefix, num = row["user_id"].rsplit("-", 1)
                db.user_id_sequences.update_one(
                    {"_id": prefix},
                    {"$max": {"value": int(num)}},
                    upsert=True,
                    session=session,
                )
            db[name].insert_one(row, session=session)
        for name in set(n for n, _ in todo):
            ids = [r["_id"] for n, r in todo if n == name]
            if db[name].count_documents(
                {"_id": {"$in": ids}, "migration_source": SOURCE}, session=session
            ) != len(ids):
                raise ValueError("verification")

    with db.client.start_session() as session:
        session.with_transaction(write)
    return len(todo)


def main():
    with psycopg.connect(
        host="127.0.0.1",
        port=int(input("Local PostgreSQL port [5432] ") or "5432"),
        dbname=input("Database [pqc_hospital] ") or "pqc_hospital",
        user=input("Local PostgreSQL user [postgres] ") or "postgres",
        password=getpass.getpass("PostgreSQL password: "),
        row_factory=dict_row,
    ) as pg:
        data = read(pg)
    if input("Type PREVIEW to check against Atlas, or Enter to stop: ") != "PREVIEW":
        return
    old = getpass.getpass("Original local backend ENCRYPTION_KEY: ")
    new = getpass.getpass("Render backend ENCRYPTION_KEY: ")
    uri = getpass.getpass("Atlas MONGODB_URI: ")
    parsed = urlsplit(uri)
    if (
        not old
        or not new
        or parsed.scheme != "mongodb+srv"
        or not (parsed.hostname or "").endswith(".mongodb.net")
    ):
        raise ValueError("configuration")
    name = input("Render MONGODB_DATABASE [quantumcare] ") or "quantumcare"
    plan = prepare(data, old, new)
    with MongoClient(
        uri, tls=True, tz_aware=True, serverSelectionTimeoutMS=12000
    ) as client:
        db = client[name]
        if (
            migrate(db, plan, new)
            and input("Type IMPORT to insert into " + name + " or Enter to cancel: ")
            == "IMPORT"
        ):
            migrate(db, plan, new, True)
            if migrate(db, plan, new):
                raise ValueError("verification")
            print("Import verified. Review disabled accounts before enabling them.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(
            "Stopped:",
            type(exc).__name__,
            str(exc)
            if type(exc) is ValueError
            and str(exc)
            in {
                "source",
                "identity",
                "target",
                "conflict",
                "unmatched patient",
                "unmatched staff",
                "oversized",
                "verification",
                "changed record",
                "configuration",
                "identity mismatch",
            }
            else "Check connection, credentials and encryption keys. Re-run preview before retrying.",
        )
        sys.exit(1)
