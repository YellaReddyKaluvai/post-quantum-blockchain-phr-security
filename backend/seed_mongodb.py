"""Initialize a fresh MongoDB demo database and approved fictional role accounts.
Set MONGODB_URI and MONGODB_DATABASE privately. Existing databases are refused.
Use with the MongoDB API entry point.
"""

import argparse
import csv
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from pymongo import MongoClient

from app.crypto_service import (
    generate_mldsa_keypair,
    generate_mlkem_keypair,
    pqc_available,
)
from app.mongo_store import AccountStore, ensure_indexes
from app.security import encrypt_data, hash_password

ROLES = {
    "Patient": ("PAT", 20),
    "Doctor": ("DOC", 5),
    "Nurse": ("NUR", 5),
    "Lab Technician": ("LAB", 3),
    "Administrator": ("ADM", 1),
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument(
        "--credentials", default="private-demo-credentials/mongodb-users.csv"
    )
    args = parser.parse_args()
    if not args.apply:
        print(
            "Preview: 20 patients, 5 doctors, 5 nurses, 3 lab technicians, 1 administrator."
        )
        print(
            "Set MONGODB_URI and MONGODB_DATABASE; use --apply to create a fresh demo database."
        )
        return
    uri = os.environ.get("MONGODB_URI")
    name = os.environ.get("MONGODB_DATABASE")
    if not uri or not name:
        raise SystemExit("MONGODB_URI and MONGODB_DATABASE are required.")
    if not pqc_available():
        raise SystemExit(
            "Real ML-KEM-768 and ML-DSA-65 support is required before initialization."
        )
    key = os.environ.get("ENCRYPTION_KEY", "")
    if len(key.encode("utf-8")) != 32 or key == "0123456789abcdef0123456789abcdef":
        raise SystemExit(
            "Set a private 32-byte ENCRYPTION_KEY shared with the API before initialization."
        )
    path = Path(args.credentials)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with MongoClient(uri, serverSelectionTimeoutMS=10000, tz_aware=True) as client:
        client.admin.command("ping")
        db = client[name]
        if db.list_collection_names():
            raise SystemExit(
                "Database is not empty. Refusing to replace existing data."
            )
        # Exclusive creation of both the credential file and initialization lock.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", newline="") as output:
            db.create_collection("initialization")
            db.initialization.insert_one({"_id": "initial", "status": "in_progress"})
            ensure_indexes(db)
            store = AccountStore(db)
            writer = csv.DictWriter(
                output, fieldnames=["user_id", "role", "email", "password"]
            )
            writer.writeheader()
            now = datetime.now(timezone.utc)
            for role, (prefix, count) in ROLES.items():
                for i in range(1, count + 1):
                    uid = store.next_user_id(role, now.year)
                    password = secrets.token_urlsafe(24)
                    kem_pub, kem_priv = generate_mlkem_keypair()
                    dsa_pub, dsa_priv = generate_mldsa_keypair()
                    email = f"{uid.lower()}@quantumcare-demo.invalid"
                    # Save credentials before insertion, allowing recovery if insertion fails.
                    writer.writerow(
                        dict(user_id=uid, role=role, email=email, password=password)
                    )
                    output.flush()
                    os.fsync(output.fileno())
                    store.create_user(
                        {
                            "_id": str(uuid4()),
                            "user_id": uid,
                            "role": role,
                            "full_name": f"Fictional {role} {i}",
                            "email": email,
                            "password_hash": hash_password(password),
                            "status": "Approved",
                            "gender": "Other",
                            "date_of_birth_encrypted": encrypt_data("1990-01-01"),
                            "mlkem_public_key": kem_pub,
                            "mlkem_private_key_encrypted": kem_priv,
                            "mldsa_public_key": dsa_pub,
                            "mldsa_private_key_encrypted": dsa_priv,
                            "created_at": now,
                            "approved_at": now,
                            "synthetic": True,
                        }
                    )
            db.initialization.update_one(
                {"_id": "initial"}, {"$set": {"status": "complete"}}
            )
    print(f"Created 34 fictional accounts. Private credentials: {path}")


if __name__ == "__main__":
    main()


def bootstrap():
    """Initialize a fresh hosted database once, without rotating existing passwords."""
    import json

    from argon2 import extract_parameters
    from pymongo.errors import DuplicateKeyError

    from app.config import get_settings
    from app.mongo_store import mongo_database

    db = mongo_database()
    db.command("ping")
    ensure_indexes(db)
    if db.initialization.find_one({"_id": "initial", "status": "complete"}):
        return
    if db.users.find_one({}) and not db.initialization.find_one(
        {"_id": "initial", "source": "hosted"}
    ):
        raise RuntimeError(
            "Database already contains unmanaged accounts. Refusing demo initialization."
        )
    cfg = get_settings()
    manifest = os.environ.get("DEMO_ACCOUNT_HASHES")
    roles = ROLES if manifest else {"Administrator": ROLES["Administrator"]}
    if manifest:
        hashes = json.loads(manifest)
    else:
        from app.config import _PUBLIC_ADMIN_PASSWORDS

        password = cfg.ADMIN_PASSWORD
        if len(password.strip()) < 12 or password.strip() in _PUBLIC_ADMIN_PASSWORDS:
            raise RuntimeError(
                "Fresh MongoDB requires a private ADMIN_PASSWORD of at least 12 characters."
            )
        hashes = {"ADM-2026-000001": hash_password(password)}
    expected = {
        f"{prefix}-2026-{i:06d}": role
        for role, (prefix, count) in roles.items()
        for i in range(1, count + 1)
    }
    if set(hashes) != set(expected) or not pqc_available():
        raise RuntimeError(
            "Fresh database needs the private demo hash manifest and real PQC support."
        )
    for value in hashes.values():
        extract_parameters(value)
    if (
        len(cfg.ENCRYPTION_KEY.encode()) < 32
        or cfg.ENCRYPTION_KEY == "0123456789abcdef0123456789abcdef"
    ):
        raise RuntimeError("Configure a private encryption key before seeding.")
    db.initialization.update_one(
        {"_id": "initial", "source": "hosted"},
        {"$setOnInsert": {"status": "in_progress"}},
        upsert=True,
    )
    now = datetime.now(timezone.utc)
    for uid, role in expected.items():
        if db.users.find_one({"user_id": uid}):
            continue
        kp, ks = generate_mlkem_keypair()
        dp, ds = generate_mldsa_keypair()
        index = int(uid.split("-")[-1])
        email = (
            uid.lower() + "@quantumcare-demo.invalid"
            if manifest
            else cfg.ADMIN_EMAIL.strip().lower()
        )
        row = dict(
            _id=str(uuid4()),
            user_id=uid,
            role=role,
            full_name=f"Fictional {role} {index}",
            email=email,
            email_normalized=email,
            password_hash=hashes[uid],
            auth_version=0,
            status="Approved",
            gender="Other",
            date_of_birth_encrypted=encrypt_data("1990-01-01"),
            specialization="General Medicine" if role == "Doctor" else None,
            mlkem_public_key=kp,
            mlkem_private_key_encrypted=ks,
            mldsa_public_key=dp,
            mldsa_private_key_encrypted=ds,
            created_at=now,
            approved_at=now,
            synthetic=True,
        )
        try:
            db.users.insert_one(row)
        except DuplicateKeyError:
            if not db.users.find_one({"user_id": uid, "synthetic": True}):
                raise
    for prefix, count in roles.values():
        db.user_id_sequences.update_one(
            {"_id": prefix + "-2026"}, {"$max": {"value": count}}, upsert=True
        )
    db.initialization.update_one({"_id": "initial"}, {"$set": {"status": "complete"}})
