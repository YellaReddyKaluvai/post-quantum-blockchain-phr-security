"""Single-use recovery and authentication factors stored with the MongoDB account."""

import base64
import secrets
from datetime import timedelta
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request

from app import account_security as auth
from app.mongo_auth import current_session, enforce_throttle, get_store, verify_mfa
from app.mongo_store import utcnow
from app.schemas import StepUpRequest
from app.security import (
    decrypt_data_strict,
    encrypt_data,
    hash_password,
    verify_password,
)

router = APIRouter(prefix="/api/auth")
session = Depends(current_session)
storage = Depends(get_store)


def owner(store, s, body):
    enforce_throttle(store, "account-security", s["user_id"])
    u = store.db.users.find_one({"_id": s["user_id"]})
    if (
        not u
        or not verify_password(body.password, u["password_hash"])
        or not verify_mfa(store, u, body.otp)
    ):
        raise HTTPException(403, "Password or authentication code incorrect")
    return u


def replace_password(store, u, password, **conditions):
    query = dict(
        _id=u["_id"], password_hash=u["password_hash"], status="Approved", **conditions
    )
    result = store.db.users.update_one(
        query,
        {
            "$set": {"password_hash": hash_password(password)},
            "$inc": {"auth_version": 1},
            "$unset": {
                "reset_hash": "",
                "reset_until": "",
                "mfa_pending_encrypted": "",
            },
        },
    )
    if not result.matched_count:
        raise HTTPException(409, "Account changed or reset expired")
    store.db.sessions.update_many({"user_id": u["_id"]}, {"$set": {"is_active": False}})
    store.record_auth("PASSWORD_CHANGED", u)
    return {"message": "Password changed. Sign in again."}


@router.post("/password/change")
def change(body: auth.PasswordChange, s=session, store=storage):
    return replace_password(store, owner(store, s, body), body.new_password)


@router.post("/password/forgot")
def forgot(body: auth.RecoveryRequest, request: Request, store=storage):
    enforce_throttle(
        store, "recovery:ip", request.client.host if request.client else "unknown", 100
    )
    enforce_throttle(store, "recovery", str(body.email), 3)
    token = secrets.token_urlsafe(32)
    digest = auth.token_digest(token)
    u = store.db.users.find_one_and_update(
        {"email_normalized": str(body.email).lower(), "status": "Approved"},
        {"$set": dict(reset_hash=digest, reset_until=utcnow() + timedelta(minutes=15))},
    )
    if u:
        try:
            auth.send_reset_email(u["email"], token)
        except Exception:
            store.db.users.update_one(
                {"_id": u["_id"], "reset_hash": digest},
                {"$unset": {"reset_hash": "", "reset_until": ""}},
            )
            store.record_auth("RESET_DELIVERY_FAILED", u)
    return {
        "message": "If eligible, a reset link will be sent. Contact your administrator if it does not arrive."
    }


@router.post("/password/reset")
def reset(body: auth.PasswordReset, request: Request, store=storage):
    enforce_throttle(
        store, "reset:ip", request.client.host if request.client else "unknown", 100
    )
    digest = auth.token_digest(body.token)
    enforce_throttle(store, "reset", digest)
    u = store.db.users.find_one(
        {"status": "Approved", "reset_hash": digest, "reset_until": {"$gt": utcnow()}}
    )
    if not u:
        raise HTTPException(400, "Reset link invalid or expired")
    if not verify_mfa(store, u, body.otp):
        raise HTTPException(403, "Authentication code required")
    return replace_password(
        store, u, body.new_password, reset_hash=digest, reset_until={"$gt": utcnow()}
    )


@router.get("/security")
def status(s=session, store=storage):
    u = store.db.users.find_one({"_id": s["user_id"]})
    return dict(
        mfa_enabled=bool(u.get("mfa_secret_encrypted")),
        recovery_codes_remaining=len(u.get("mfa_recovery_hashes", [])),
    )


@router.post("/mfa/setup")
def setup(body: auth.Credentials, s=session, store=storage):
    u = owner(store, s, body)
    secret = base64.b32encode(secrets.token_bytes(20)).decode()
    if not store.db.users.update_one(
        {
            "_id": u["_id"],
            "mfa_secret_encrypted": None,
            "password_hash": u["password_hash"],
        },
        {
            "$set": dict(
                mfa_pending_encrypted=encrypt_data(secret),
                mfa_pending_until=utcnow() + timedelta(minutes=10),
            )
        },
    ).matched_count:
        raise HTTPException(409, "MFA already enabled or account changed")
    return dict(
        secret=secret,
        uri="otpauth://totp/"
        + quote("QuantumCare:" + u["user_id"])
        + "?secret="
        + secret
        + "&issuer=QuantumCare",
    )


def update_mfa(store, s, u, fields, **conditions):
    result = store.db.users.update_one(
        dict(_id=u["_id"], password_hash=u["password_hash"], **conditions),
        {
            "$set": fields,
            "$unset": {
                "mfa_pending_encrypted": "",
                "mfa_pending_until": "",
                "reset_hash": "",
                "reset_until": "",
            },
            "$inc": {"auth_version": 1},
        },
    )
    if not result.matched_count:
        raise HTTPException(409, "Start a new MFA setup")
    store.db.sessions.update_one(
        {"jti": s["jti"], "user_id": u["_id"]}, {"$inc": {"auth_version": 1}}
    )
    store.db.sessions.update_many(
        {"user_id": u["_id"], "jti": {"$ne": s["jti"]}}, {"$set": {"is_active": False}}
    )
    store.record_auth(
        "MFA_ENABLED" if fields["mfa_secret_encrypted"] else "MFA_DISABLED", u
    )


@router.post("/mfa/confirm")
def confirm(body: auth.MfaConfirmation, s=session, store=storage):
    enforce_throttle(store, "account-security", s["user_id"])
    u = store.db.users.find_one(
        {
            "_id": s["user_id"],
            "mfa_pending_until": {"$gt": utcnow()},
            "mfa_pending_encrypted": {"$type": "string"},
        }
    )
    if not u:
        raise HTTPException(409, "Start a new MFA setup")
    secret = u["mfa_pending_encrypted"]
    counter = auth.match_totp(decrypt_data_strict(secret), body.code)
    if counter is None:
        raise HTTPException(400, "Authentication code incorrect")
    codes = [secrets.token_hex(10) for _ in range(10)]
    update_mfa(
        store,
        s,
        u,
        dict(
            mfa_secret_encrypted=secret,
            mfa_last_counter=counter,
            mfa_recovery_hashes=[auth.token_digest(c) for c in codes],
        ),
        mfa_pending_encrypted=secret,
        mfa_secret_encrypted=None,
    )
    return dict(recovery_codes=codes, message="Save these single-use codes securely.")


@router.post("/mfa/disable")
def disable(body: auth.Credentials, s=session, store=storage):
    u = owner(store, s, body)
    if not u.get("mfa_secret_encrypted"):
        raise HTTPException(409, "MFA is disabled")
    update_mfa(
        store,
        s,
        u,
        dict(mfa_secret_encrypted=None, mfa_last_counter=None, mfa_recovery_hashes=[]),
        mfa_secret_encrypted=u["mfa_secret_encrypted"],
    )
    return {"message": "MFA disabled."}


@router.post("/step-up")
def step_up(body: StepUpRequest, s=session, store=storage):
    enforce_throttle(store, "step-up", s["user_id"])
    u = store.db.users.find_one({"_id": s["user_id"]})
    if not verify_password(body.password, u["password_hash"]):
        raise HTTPException(403, "Password incorrect")
    from app.risk_engine import policy

    minutes = policy()["step_up_minutes"]
    store.db.sessions.update_one(
        {"jti": s["jti"]},
        {"$set": {"verified_until": utcnow() + timedelta(minutes=minutes)}},
    )
    store.record_auth("STEP_UP_VERIFIED", u)
    return dict(status="verified", valid_for_minutes=minutes)


from app import crypto_service as crypto
from app.pqc_keys import RevokeRequest, RotationRequest


@router.get("/keys")
def keys(s=session, store=storage):
    u = store.db.users.find_one({"_id": s["user_id"]})
    return [
        dict(
            version=u.get("key_version", 1),
            created_at=u.get("key_created_at", u["created_at"]),
            current=True,
            revoked_at=None,
        )
    ] + [
        dict(
            version=k["version"],
            created_at=k["created_at"],
            current=False,
            revoked_at=k.get("revoked_at"),
        )
        for k in reversed(u.get("key_history", []))
    ]


@router.post("/keys/rotate")
def rotate(body: RotationRequest, s=session, store=storage):
    u = owner(store, s, body)
    if not crypto.pqc_available():
        raise HTTPException(503, "Post-quantum library unavailable")
    kp, ks = crypto.generate_mlkem_keypair()
    dp, ds = crypto.generate_mldsa_keypair()
    version = u.get("key_version", 1)
    old = dict(
        version=version,
        created_at=u.get("key_created_at", u["created_at"]),
        mlkem_private_key_encrypted=u["mlkem_private_key_encrypted"],
        mldsa_public_key=u["mldsa_public_key"],
        revoked_at=utcnow() if body.revoke_previous else None,
    )
    result = store.db.users.update_one(
        {
            "_id": u["_id"],
            "key_version": u.get("key_version"),
            "password_hash": u["password_hash"],
        },
        {
            "$push": {"key_history": old},
            "$set": dict(
                key_version=version + 1,
                key_created_at=utcnow(),
                mlkem_public_key=kp,
                mlkem_private_key_encrypted=ks,
                mldsa_public_key=dp,
                mldsa_private_key_encrypted=ds,
            ),
        },
    )
    if not result.matched_count:
        raise HTTPException(409, "Account changed")
    store.record_auth("PQC_KEYS_ROTATED", u)
    return dict(version=version + 1, message="New keys active")


@router.post("/keys/revoke")
def revoke(body: RevokeRequest, s=session, store=storage):
    u = owner(store, s, body)
    result = store.db.users.update_one(
        {
            "_id": u["_id"],
            "key_history": {
                "$elemMatch": {"version": body.version, "revoked_at": None}
            },
        },
        {"$set": {"key_history.$.revoked_at": utcnow()}},
    )
    if not result.matched_count:
        raise HTTPException(409, "Choose an unrevoked historical version")
    store.record_auth("PQC_KEYS_REVOKED", u)
    return dict(version=body.version, message="Historical keys revoked")


@router.post("/fictional/{uid}/initial-password")
def provision_fictional(uid: str, body: auth.PasswordChange, s=session, store=storage):
    """Allow a verified administrator to initialize an unused synthetic account once."""
    from app.hospital_seed import BATCH

    if s["role"] != "Administrator":
        raise HTTPException(403, "Administrator access required")
    owner(store, s, body)
    if body.new_password == body.password or len(body.new_password.strip()) < 12:
        raise HTTPException(422, "Use a different password with at least 12 characters")
    query = dict(
        _id=uid,
        seed_batch=BATCH,
        synthetic=True,
        initial_password_pending=True,
        role={"$in": ["Doctor", "Patient", "Lab Technician", "Nurse"]},
        status="Approved",
    )
    result = store.db.users.update_one(
        query,
        {
            "$set": {
                "password_hash": hash_password(body.new_password),
                "initial_password_pending": False,
                "initialized_at": utcnow(),
                "initialized_by": s["user_id"],
            },
            "$inc": {"auth_version": 1},
        },
    )
    if not result.matched_count:
        raise HTTPException(409, "Account is not awaiting initial setup")
    return {"initialized": True}
