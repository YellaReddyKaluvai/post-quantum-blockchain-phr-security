"""Native MongoDB account/session persistence for the backend conversion.

This module is deliberately independent of the legacy SQL connection. Deploying
it alone does not switch the clinical API to MongoDB.
"""

import hashlib
import os
from datetime import datetime, timezone
from functools import lru_cache
from uuid import uuid4

from pymongo import MongoClient, ReturnDocument

ROLE_PREFIXES = {
    "Patient": "PAT",
    "Doctor": "DOC",
    "Nurse": "NUR",
    "Lab Technician": "LAB",
    "Administrator": "ADM",
}


def utcnow():
    return datetime.now(timezone.utc)


@lru_cache(maxsize=1)
def mongo_client():
    uri = os.environ.get("MONGODB_URI", "").strip()
    if not uri:
        raise RuntimeError("MONGODB_URI is required")
    return MongoClient(
        uri,
        tz_aware=True,
        serverSelectionTimeoutMS=10000,
        connectTimeoutMS=10000,
        appname="QuantumCare",
    )


def mongo_database():
    name = os.environ.get("MONGODB_DATABASE", "").strip()
    if not name:
        raise RuntimeError("MONGODB_DATABASE is required")
    return mongo_client()[name]


def ensure_indexes(db):
    for name in ("security_events", "auth_logs", "emergency"):
        db[name].create_index("created_at")
    # Pending registrations have no public identifier yet. A partial unique
    # index permits multiple pending accounts, unlike a plain unique index.
    db.users.create_index(
        "user_id", unique=True, partialFilterExpression={"user_id": {"$type": "string"}}
    )
    db.peers.create_index("node_name", unique=True)
    db.challenges.create_index("expires_at", expireAfterSeconds=0)
    db.appointments.create_index("locks", unique=True, sparse=True)
    db.permissions.create_index([("patient_id", 1), ("doctor_id", 1)], unique=True)
    db.users.create_index("email_normalized", unique=True)
    db.users.create_index([("role", 1), ("status", 1)])
    db.sessions.create_index("jti", unique=True)
    db.sessions.create_index("token_hash", unique=True)
    db.sessions.create_index("expires_at", expireAfterSeconds=0)
    db.sessions.create_index([("user_id", 1), ("is_active", 1)])
    db.auth_logs.create_index([("user_id", 1), ("created_at", -1)])
    db.auth_rate_limits.create_index("expires_at", expireAfterSeconds=0)


class AccountStore:
    def __init__(self, db):
        self.db = db

    def next_user_id(self, role, year=None):
        prefix = ROLE_PREFIXES[role]
        year = year if year is not None else utcnow().year
        sequence = self.db.user_id_sequences.find_one_and_update(
            {"_id": f"{prefix}-{year}"},
            {"$inc": {"value": 1}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        return f"{prefix}-{year}-{sequence['value']:06d}"

    def create_user(self, document):
        doc = dict(document)
        if doc.get("role") not in ROLE_PREFIXES:
            raise ValueError("Unknown user role")
        if doc.get("status") not in {"Pending", "Approved", "Rejected", "Disabled"}:
            raise ValueError("Unknown user status")
        if not doc.get("password_hash", "").startswith("$argon2"):
            raise ValueError("An Argon2 password hash is required")
        if doc["status"] == "Approved" and not doc.get("user_id"):
            raise ValueError("Approved users require a public user ID")
        doc.setdefault("_id", str(uuid4()))
        doc.setdefault("created_at", utcnow())
        doc.setdefault("auth_version", 0)
        doc["email_normalized"] = doc["email"].strip().lower()
        self.db.users.insert_one(doc)
        return doc

    def by_public_id(self, public_id):
        return self.db.users.find_one({"user_id": public_id})

    def record_auth(self, action, user=None):
        self.db.auth_logs.insert_one(
            {
                "_id": str(uuid4()),
                "action": action,
                "created_at": utcnow(),
                "user_id": user["_id"] if user else None,
                "public_user_id": user.get("user_id") if user else None,
            }
        )

    def create_session(self, user, token, jti, expires_at):
        # auth_version prevents sessions minted concurrently with a password
        # change from remaining valid, even if insertion happens after revocation.
        self.db.sessions.insert_one(
            {
                "_id": str(uuid4()),
                "user_id": user["_id"],
                "role": user["role"],
                "auth_version": user.get("auth_version", 0),
                "token_hash": hashlib.sha256(token.encode()).hexdigest(),
                "jti": jti,
                "created_at": utcnow(),
                "expires_at": expires_at,
                "is_active": True,
            }
        )

    def session_state(self, user_id, jti, role=None):
        user = self.db.users.find_one({"_id": user_id})
        if not user:
            return True, None
        # TTL deletion is asynchronous. Always enforce expiry in the query.
        session = self.db.sessions.find_one(
            {
                "user_id": user_id,
                "jti": jti,
                "is_active": True,
                "expires_at": {"$gt": utcnow()},
                "auth_version": user.get("auth_version", 0),
                "role": user["role"],
            }
        )
        revoked = session is None or (role is not None and role != user["role"])
        return revoked, user["status"]

    def revoke_session(self, user_id, jti):
        self.db.sessions.update_one(
            {"user_id": user_id, "jti": jti}, {"$set": {"is_active": False}}
        )

    def change_password(self, user_id, password_hash):
        if not password_hash.startswith("$argon2"):
            raise ValueError("An Argon2 password hash is required")
        result = self.db.users.update_one(
            {"_id": user_id},
            {"$set": {"password_hash": password_hash}, "$inc": {"auth_version": 1}},
        )
        if not result.matched_count:
            raise ValueError("User does not exist")
        self.db.sessions.update_many(
            {"user_id": user_id}, {"$set": {"is_active": False}}
        )

    def consume_recovery_code(self, user_id, code):
        # One atomic document update: simultaneous submissions cannot both pass.
        digest = hashlib.sha256(code.encode()).hexdigest()
        result = self.db.users.update_one(
            {"_id": user_id, "mfa_recovery_hashes": digest},
            {"$pull": {"mfa_recovery_hashes": digest}},
        )
        return bool(result.modified_count)

    def consume_totp_counter(self, user_id, counter):
        result = self.db.users.update_one(
            {
                "_id": user_id,
                "$or": [
                    {"mfa_last_counter": {"$lt": counter}},
                    {"mfa_last_counter": None},
                ],
            },
            {"$set": {"mfa_last_counter": counter}},
        )
        return bool(result.modified_count)

    def throttle(self, scope, identity, limit=10, seconds=900):
        """Return retry seconds or zero; atomic fixed-window counter per identity.

        MongoDB aggregation updates use server time, so multiple API workers
        agree on the window. Expired rows need not await the TTL monitor.
        """
        key = hashlib.sha256(f"{scope}:{identity.strip().lower()}".encode()).hexdigest()
        expired = {
            "$lte": [
                {"$ifNull": ["$expires_at", datetime(1970, 1, 1, tzinfo=timezone.utc)]},
                "$$NOW",
            ]
        }
        row = self.db.auth_rate_limits.find_one_and_update(
            {"_id": key},
            [
                {
                    "$set": {
                        "attempts": {"$cond": [expired, 1, {"$add": ["$attempts", 1]}]},
                        "expires_at": {
                            "$cond": [
                                expired,
                                {"$add": ["$$NOW", seconds * 1000]},
                                "$expires_at",
                            ]
                        },
                    }
                }
            ],
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        if row["attempts"] <= limit:
            return 0
        return max(1, int((row["expires_at"] - utcnow()).total_seconds()) + 1)
