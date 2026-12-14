"""MongoDB authentication router.

The application-wide database cutover must include clinical/security routes;
this router can be exercised independently without falling back to PostgreSQL.
"""

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pymongo.errors import DuplicateKeyError

from app.account_security import match_totp
from app.config import get_settings
from app.mongo_store import AccountStore, mongo_database
from app.rbac import get_permissions_for_role
from app.schemas import (
    LoginRequest,
    LoginResponse,
    RegistrationRequest,
    RegistrationResponse,
)
from app.security import (
    CSRF_HEADER,
    CSRF_HEADER_VALUE,
    SAFE_METHODS,
    SESSION_COOKIE_NAME,
    create_session_token,
    decrypt_data,
    encrypt_data,
    hash_password,
    verify_password,
    verify_session_token,
)

router = APIRouter(tags=["MongoDB authentication"])


def get_store():
    return AccountStore(mongo_database())


def enforce_throttle(store, scope, identity, limit=10):
    retry = store.throttle(scope, identity, limit=limit)
    if retry:
        raise HTTPException(
            429,
            "Too many attempts. Please try again later.",
            headers={"Retry-After": str(retry)},
        )


def verify_mfa(store, user, code):
    if not user.get("mfa_secret_encrypted"):
        return True
    code = (code or "").strip()
    counter = match_totp(
        decrypt_data(user["mfa_secret_encrypted"]),
        code,
        user.get("mfa_last_counter") or -1,
    )
    if counter is not None and store.consume_totp_counter(user["_id"], counter):
        return True
    return store.consume_recovery_code(user["_id"], code)


def current_session(request: Request, store=Depends(get_store)):
    authorization = request.headers.get("authorization", "")
    scheme, _, bearer = authorization.partition(" ")
    token = (
        bearer
        if scheme.lower() == "bearer"
        else request.cookies.get(SESSION_COOKIE_NAME)
    )
    if not token:
        raise HTTPException(401, "Authentication required.")
    if (
        scheme.lower() != "bearer"
        and request.method not in SAFE_METHODS
        and request.headers.get(CSRF_HEADER) != CSRF_HEADER_VALUE
    ):
        raise HTTPException(
            403, "Cross-site request refused (missing X-Requested-With header)."
        )
    payload = verify_session_token(token)
    revoked, status = store.session_state(
        payload.get("user_id"), payload.get("jti"), payload.get("role")
    )
    if revoked or status != "Approved":
        raise HTTPException(401, "This session has ended. Please sign in again.")
    payload["permissions"] = list(get_permissions_for_role(payload["role"]))
    return payload


@router.post("/api/register", response_model=RegistrationResponse)
def register(body: RegistrationRequest, request: Request, store=Depends(get_store)):
    enforce_throttle(
        store,
        "registration:ip",
        request.client.host if request.client else "unknown",
        20,
    )
    if body.password != body.confirm_password:
        raise HTTPException(400, "Passwords do not match")
    try:
        store.create_user(
            {
                "full_name": body.full_name,
                "email": str(body.email),
                "password_hash": hash_password(body.password),
                "role": body.role,
                "gender": body.gender,
                "date_of_birth_encrypted": encrypt_data(body.date_of_birth),
                "blood_group_encrypted": encrypt_data(body.blood_group)
                if body.blood_group
                else None,
                "specialization": body.specialization,
                "status": "Pending",
            }
        )
    except DuplicateKeyError:
        raise HTTPException(400, "Email already registered") from None
    from app.email_service import send_admin_notification

    send_admin_notification(
        dict(full_name=body.full_name, email=str(body.email), role=body.role)
    )
    return {"message": "Registration submitted successfully. Pending admin approval."}


@router.post("/api/login", response_model=LoginResponse)
def login(
    body: LoginRequest, response: Response, request: Request, store=Depends(get_store)
):
    enforce_throttle(
        store, "login:ip", request.client.host if request.client else "unknown", 100
    )
    enforce_throttle(store, "login", body.user_id)
    user = store.by_public_id(body.user_id)
    if (
        not user
        or user.get("initial_password_pending")
        or not verify_password(body.password, user["password_hash"])
    ):
        store.record_auth("LOGIN_FAILED", user)
        raise HTTPException(401, "Invalid User ID or Password.")
    if user["status"] != "Approved":
        raise HTTPException(
            403, "Your account is not approved for access. Contact administrator."
        )
    if not verify_mfa(store, user, body.otp):
        store.record_auth("LOGIN_MFA_FAILED", user)
        raise HTTPException(
            401, "Authenticator or recovery code required or incorrect."
        )
    payload = {
        "user_id": user["_id"],
        "public_user_id": user["user_id"],
        "role": user["role"],
        "email": user["email"],
        "full_name": user["full_name"],
    }
    token, expires = create_session_token(payload)
    store.create_session(user, token, verify_session_token(token)["jti"], expires)
    store.record_auth("LOGIN_SUCCESS", user)
    settings = get_settings()
    samesite = settings.SESSION_COOKIE_SAMESITE
    if samesite not in ("lax", "strict", "none"):
        samesite = "lax"
    response.set_cookie(
        SESSION_COOKIE_NAME,
        token,
        httponly=True,
        path="/",
        secure=settings.SESSION_COOKIE_SECURE or samesite == "none",
        samesite=samesite,
        max_age=settings.access_token_minutes * 60,
    )
    return dict(
        payload,
        access_token=token,
        permissions=list(get_permissions_for_role(user["role"])),
    )


@router.get("/api/auth/me")
def me(session=Depends(current_session)):
    return session


@router.post("/api/logout")
def logout(
    response: Response, session=Depends(current_session), store=Depends(get_store)
):
    store.revoke_session(session["user_id"], session["jti"])
    store.record_auth(
        "LOGOUT", {"_id": session["user_id"], "user_id": session["public_user_id"]}
    )
    response.delete_cookie(SESSION_COOKIE_NAME, path="/")
    return {"status": "success"}
