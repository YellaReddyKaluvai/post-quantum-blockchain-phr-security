"""Run against a disposable MongoDB: MONGODB_TEST_URI=mongodb://127.0.0.1:27028.

Only randomly named quantumcare_test_* databases are created and removed.
"""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pymongo import MongoClient

from app.account_security import totp
from app.mongo_auth import get_store, router
from app.mongo_store import ROLE_PREFIXES, AccountStore, ensure_indexes, utcnow
from app.security import create_session_token, encrypt_data, hash_password


@pytest.fixture
def setup():
    uri = os.getenv("MONGODB_TEST_URI")
    if not uri:
        pytest.skip("Set MONGODB_TEST_URI to a disposable MongoDB server")
    client = MongoClient(uri, tz_aware=True, serverSelectionTimeoutMS=3000)
    name = "quantumcare_test_" + uuid4().hex
    db = client[name]
    ensure_indexes(db)
    store = AccountStore(db)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_store] = lambda: store
    try:
        with TestClient(app) as http:
            yield store, http
    finally:
        client.drop_database(name)
        client.close()


def make_user(store, role="Patient"):
    uid = store.next_user_id(role)
    return store.create_user(
        dict(
            user_id=uid,
            full_name="Fictional Test User",
            gender="Other",
            email=uid.lower() + "@example.invalid",
            role=role,
            status="Approved",
            password_hash=hash_password("test-only-password-123"),
        )
    )


@pytest.mark.parametrize("role", list(ROLE_PREFIXES))
def test_login_me_logout_all_roles(setup, role):
    store, http = setup
    user = make_user(store, role)
    r = http.post(
        "/api/login",
        json={"user_id": user["user_id"], "password": "test-only-password-123"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["role"] == role
    assert "HttpOnly" in r.headers["set-cookie"]
    token = r.json()["access_token"]
    assert http.get("/api/auth/me").status_code == 200
    assert http.post("/api/logout").status_code == 403  # cookie CSRF protection
    assert (
        http.post(
            "/api/logout", headers={"X-Requested-With": "QuantumCare"}
        ).status_code
        == 200
    )
    assert (
        http.get(
            "/api/auth/me", headers={"Authorization": "Bearer " + token}
        ).status_code
        == 401
    )


def test_rate_limit_concurrency_and_expired_window(setup):
    store, _ = setup
    with ThreadPoolExecutor(max_workers=8) as pool:
        result = list(
            pool.map(lambda _: store.throttle("test", "identity", limit=10), range(20))
        )
    assert sum(r == 0 for r in result) == 10
    assert all(r > 0 for r in result if r != 0)
    store.db.auth_rate_limits.update_many(
        {}, {"$set": {"expires_at": utcnow() - timedelta(seconds=1)}}
    )
    assert store.throttle("test", "identity") == 0


def test_login_429_contains_retry_after(setup):
    _, http = setup
    for _ in range(10):
        assert (
            http.post(
                "/api/login", json={"user_id": "missing", "password": "wrong"}
            ).status_code
            == 401
        )
    r = http.post("/api/login", json={"user_id": "missing", "password": "wrong"})
    assert r.status_code == 429
    assert int(r.headers["retry-after"]) > 0


def test_registration_stays_pending_and_admin_is_refused(setup):
    store, http = setup
    body = dict(
        full_name="Test Patient",
        email="demo@example.com",
        password="test-password",
        confirm_password="test-password",
        role="Patient",
        gender="Other",
        date_of_birth="1990-01-01",
    )
    assert http.post("/api/register", json=body).status_code == 200
    doc = store.db.users.find_one({})
    assert doc["status"] == "Pending"
    assert doc["date_of_birth_encrypted"].startswith("gcm2:")
    assert http.post("/api/register", json=body).status_code == 400
    body.update(email="admin@example.com", role="Administrator")
    assert http.post("/api/register", json=body).status_code == 422


def test_mfa_replay_and_disabled_account(setup):
    import time

    store, http = setup
    user = make_user(store)
    secret = "JBSWY3DPEHPK3PXP"
    store.db.users.update_one(
        {"_id": user["_id"]}, {"$set": {"mfa_secret_encrypted": encrypt_data(secret)}}
    )
    body = {"user_id": user["user_id"], "password": "test-only-password-123"}
    assert http.post("/api/login", json=body).status_code == 401
    body["otp"] = totp(secret, int(time.time()) // 30)
    assert http.post("/api/login", json=body).status_code == 200
    assert http.post("/api/login", json=body).status_code == 401
    store.db.users.update_one({"_id": user["_id"]}, {"$set": {"status": "Disabled"}})
    assert http.get("/api/auth/me").status_code == 401


def test_unregistered_but_signed_token_is_refused(setup):
    store, http = setup
    user = make_user(store)
    token, _ = create_session_token({"user_id": user["_id"], "role": user["role"]})
    assert (
        http.get(
            "/api/auth/me", headers={"Authorization": "Bearer " + token}
        ).status_code
        == 401
    )


def test_care_team_boundaries(setup):
    from app.mongo_care import router as care

    store, http = setup
    http.app.include_router(care)
    accounts = [
        make_user(store, role)
        for role in ("Administrator", "Nurse", "Patient", "Nurse")
    ]

    def login_as(index):
        result = http.post(
            "/api/login",
            json={
                "user_id": accounts[index]["user_id"],
                "password": "test-only-password-123",
            },
        )
        assert result.status_code == 200
        http.headers["X-Requested-With"] = "QuantumCare"

    login_as(0)
    pid = accounts[2]["_id"]
    url = "/api/nurse/patients/" + pid
    assignment = http.post(
        "/api/admin/care-team",
        json=dict(
            patient_id=pid,
            nurse_id=accounts[1]["_id"],
            reason="Monitor patient during day shift",
        ),
    ).json()
    login_as(3)
    assert http.get(url).status_code == 403
    login_as(1)
    assert http.post(url + "/vitals", json={"heart_rate": 75}).status_code == 200
    assert (
        http.post(url + "/notes", json={"content": "Private handover"}).status_code
        == 200
    )
    assert http.get(url).json()["nursing_notes"][0]["content"] == "Private handover"
    assert "Private handover" not in str(
        store.db.observations.find_one({"kind": "notes"})
    )
    login_as(2)
    assert http.get("/api/patient/vitals").json()[0]["heart_rate"] == 75
    assert "Private handover" not in http.get("/api/patient/vitals").text
    login_as(0)
    assert (
        http.post("/api/admin/care-team/" + assignment["id"] + "/end").status_code
        == 200
    )
    login_as(1)
    assert http.get(url).status_code == 403
    assert http.post(url + "/vitals", json={"heart_rate": 76}).status_code == 403


def test_booking_consent_and_encrypted_chart(setup):
    from app.mongo_clinical import router as clinical

    store, http = setup
    http.app.include_router(clinical)
    p, d, other = [make_user(store, r) for r in ("Patient", "Doctor", "Patient")]

    def login(u):
        r = http.post(
            "/api/login",
            json=dict(user_id=u["user_id"], password="test-only-password-123"),
        )
        assert r.status_code == 200
        http.headers["X-Requested-With"] = "QuantumCare"

    login(p)
    day = (utcnow() + timedelta(days=3)).date().isoformat()
    booking = dict(
        appointment_date=day,
        appointment_time="10:00",
        department="General",
        doctor_id=d["_id"],
    )
    aid = http.post("/api/patient/appointments", json=booking).json()["id"]
    login(other)
    assert (
        http.post(
            "/api/patient/appointments", json=dict(booking, appointment_time="10:15")
        ).status_code
        == 409
    )
    login(d)
    url = "/api/doctor/patients/" + p["_id"]
    assert http.get(url).status_code == 403
    assert http.post("/api/doctor/appointments/" + aid + "/accept").status_code == 200
    body = dict(title="Confidential diagnosis", visit_date=day)
    assert http.post(url + "/diagnosis", json=body).status_code == 200
    assert "Confidential diagnosis" not in str(store.db.records.find_one({}))
    login(p)
    assert http.get("/api/patient/medical-records").json()[0]["title"] == body["title"]
    assert http.post("/api/patient/consent/" + d["_id"] + "/revoke").status_code == 200
    login(d)
    assert http.get(url).status_code == 403
    assert http.post(url + "/diagnosis", json=body).status_code == 403


def test_lab_finalization_and_integrity(setup):
    from app import crypto_service as crypto
    from app.mongo_reports import router as reports

    if not crypto.pqc_available():
        pytest.skip("Requires liboqs")
    store, http = setup
    http.app.include_router(reports)
    p, d, t, other = [
        make_user(store, r)
        for r in ("Patient", "Doctor", "Lab Technician", "Lab Technician")
    ]
    kp, ks = crypto.generate_mlkem_keypair()
    dp, ds = crypto.generate_mldsa_keypair()
    store.db.users.update_one(
        {"_id": p["_id"]},
        {"$set": dict(mlkem_public_key=kp, mlkem_private_key_encrypted=ks)},
    )
    store.db.users.update_one(
        {"_id": t["_id"]},
        {"$set": dict(mldsa_public_key=dp, mldsa_private_key_encrypted=ds)},
    )
    store.db.permissions.insert_one(
        dict(doctor_id=d["_id"], patient_id=p["_id"], status="Authorized")
    )

    def login(u):
        assert (
            http.post(
                "/api/login",
                json=dict(user_id=u["user_id"], password="test-only-password-123"),
            ).status_code
            == 200
        )
        http.headers["X-Requested-With"] = "QuantumCare"

    login(d)
    result = http.post(
        "/api/doctor/requests", json=dict(patient_id=p["_id"], panel_code="CBC")
    )
    assert result.status_code == 200, result.text
    rid = result.json()["id"]
    login(t)
    assert (
        http.post(
            "/api/lab-tech/requests/" + rid + "/status", json={"status": "Accepted"}
        ).status_code
        == 200
    )
    body = dict(request_id=rid, panel_code="CBC", values=dict(hemoglobin=13))
    url = "/api/lab-tech/reports/create"
    login(other)
    assert http.post(url, json=body).status_code == 409
    login(t)
    result = http.post(url, json=body)
    assert result.status_code == 200, result.text
    assert http.post(url, json=body).status_code == 409
    login(p)
    url = "/api/patient/lab-reports/" + result.json()["report_id"]
    assert http.get(url + "/download").content.startswith(b"%PDF")
    assert http.get(url + "/verify").json()["signature_valid"]
    store.db.lab_orders.update_one(
        {"_id": rid}, {"$set": {"report.sealed.document_hash": "invalid"}}
    )
    assert http.get(url + "/download").status_code == 409


def test_signed_round_and_duplicate_submission(setup):
    import time

    from app import ai_security as ai
    from app import federation as fed
    from app.mongo_federation import router as hub

    store, http = setup
    http.app.include_router(hub)
    u = make_user(store, "Administrator")
    assert (
        http.post(
            "/api/login",
            json=dict(user_id=u["user_id"], password="test-only-password-123"),
        ).status_code
        == 200
    )
    http.headers["X-Requested-With"] = "QuantumCare"
    node = "hospital-a"
    key = http.post("/api/admin/federated/peers", json=dict(node_name=node)).json()[
        "shared_secret"
    ]
    params = ai.role_parameters(
        ai.fit_role_baselines([ai.ActorWindow("test", "demo", "Administrator", {})])
    )
    ts = int(time.time())
    body = dict(
        node_name=node,
        round_number=1,
        sample_count=1,
        parameters=params,
        timestamp=ts,
        signature=ai.parameters_signature(node, 1, 1, params, key, ts),
    )
    url = "/api/federated/submit"
    assert http.post(url, json=dict(body, signature="0" * 64)).status_code == 401
    r = http.post(url, json=body)
    assert r.status_code == 200, r.text
    assert http.post(url, json=body).status_code == 409
    r = http.post("/api/admin/security/federated/round")
    assert r.status_code == 200, r.text
    assert r.json()["real_nodes"] == 2
    assert http.post("/api/admin/security/federated/round").status_code == 409
    headers = {
        "X-Federation-Node": node,
        "X-Federation-Timestamp": str(ts),
        "X-Federation-Signature": fed.request_signature(node, ts, "global-model", key),
    }
    model = http.get("/api/federated/global-model", headers=headers).json()
    assert model["open_round"] == 2 and fed.verify_model_signature(node, ts, model, key)


def test_mongo_contract():
    import re

    from app.main import app as original
    from app.mongo_main import app as mongo

    def routes(app):
        return {
            (verb, re.sub(r"{[^}]+}", "{}", path))
            for path, ops in app.openapi()["paths"].items()
            for verb in ops
        }

    assert not routes(original) - routes(mongo)


def test_mongo_mfa_reset_and_revocation(setup, monkeypatch):
    import time

    from app import account_security
    from app.mongo_accounts import router as accounts

    store, http = setup
    http.app.include_router(accounts)
    account = make_user(store)
    store.db.users.update_one(
        {"_id": account["_id"]},
        {
            "$set": {
                "email": "sample@example.com",
                "email_normalized": "sample@example.com",
            }
        },
    )
    body = dict(user_id=account["user_id"], password="test-only-password-123")
    assert http.post("/api/login", json=body).status_code == 200
    http.headers["X-Requested-With"] = "QuantumCare"
    secret = http.post("/api/auth/mfa/setup", json=body).json()["secret"]
    codes = http.post(
        "/api/auth/mfa/confirm", json={"code": totp(secret, int(time.time()) // 30)}
    ).json()["recovery_codes"]
    assert http.get("/api/auth/security").json()["mfa_enabled"]
    received = []
    monkeypatch.setattr(
        account_security,
        "send_reset_email",
        lambda address, token: received.append(token),
    )
    http.post("/api/auth/password/forgot", json={"email": "sample@example.com"})
    data = dict(token=received[0], new_password="another-test-password", otp=codes[0])
    assert http.post("/api/auth/password/reset", json=data).status_code == 200
    assert http.get("/api/auth/me").status_code == 401
    assert http.post("/api/auth/password/reset", json=data).status_code == 400
    body.update(password=data["new_password"], otp=codes[0])
    assert http.post("/api/login", json=body).status_code == 401
    assert http.post("/api/login", json=dict(body, otp=codes[1])).status_code == 200


def test_token_collection_and_proof_replay(setup):
    from app import zkp_service
    from app.mongo_clinical import router as clinical

    store, http = setup
    http.app.include_router(clinical)
    p = make_user(store)
    d = make_user(store, "Doctor")

    def login(u):
        assert (
            http.post(
                "/api/login",
                json=dict(user_id=u["user_id"], password="test-only-password-123"),
            ).status_code
            == 200
        )
        http.headers["X-Requested-With"] = "QuantumCare"

    login(d)
    rid = http.post(
        "/api/doctor/access-requests",
        json=dict(
            patient_id=p["_id"], purpose="Review previous treatment before consultation"
        ),
    ).json()["request_id"]
    login(p)
    assert (
        http.post("/api/patient/access-requests/" + rid + "/approve").status_code == 200
    )
    login(d)
    url = "/api/doctor/consent-token/" + p["_id"]
    token = http.get(url).json()["consent_token"]
    assert http.get(url).status_code == 409
    item = http.post(
        "/api/doctor/zkp/challenge", params={"patient_id": p["_id"]}
    ).json()
    proof = zkp_service.prove(token, item["challenge"], item["context"])
    proof["challenge"] = item["challenge"]
    url = "/api/doctor/zkp/verify"
    assert http.post(url, json=proof).json()["verified"]
    assert http.post(url, json=proof).status_code == 409


def test_historical_keys_preserve_then_revoke_document(setup):
    from app import crypto_service as crypto
    from app.mongo_accounts import router as accounts
    from app.mongo_reports import router as reports

    if not crypto.pqc_available():
        pytest.skip("Requires liboqs")
    store, http = setup
    http.app.include_router(accounts)
    http.app.include_router(reports)
    p, d = [make_user(store, r) for r in ("Patient", "Doctor")]
    for u in (p, d):
        kp, ks = crypto.generate_mlkem_keypair()
        dp, ds = crypto.generate_mldsa_keypair()
        store.db.users.update_one(
            {"_id": u["_id"]},
            {
                "$set": dict(
                    mlkem_public_key=kp,
                    mlkem_private_key_encrypted=ks,
                    mldsa_public_key=dp,
                    mldsa_private_key_encrypted=ds,
                )
            },
        )
    store.db.permissions.insert_one(
        dict(doctor_id=d["_id"], patient_id=p["_id"], status="Authorized")
    )
    password = "test-only-password-123"

    def login(u):
        assert (
            http.post(
                "/api/login", json=dict(user_id=u["user_id"], password=password)
            ).status_code
            == 200
        )
        http.headers["X-Requested-With"] = "QuantumCare"

    login(d)
    row = http.post(
        "/api/doctor/documents",
        json=dict(
            patient_id=p["_id"],
            document_name="Visit",
            document_type="Other",
            content="Private text",
        ),
    ).json()
    assert (
        http.post("/api/auth/keys/rotate", json=dict(password=password)).status_code
        == 200
    )
    login(p)
    url = "/api/patient/documents/" + row["id"] + "/content"
    assert (
        http.post("/api/auth/keys/rotate", json=dict(password=password)).status_code
        == 200
    )
    assert http.get(url).json()["content"] == "Private text"
    assert (
        http.post(
            "/api/auth/keys/revoke", json=dict(password=password, version=1)
        ).status_code
        == 200
    )
    assert http.get(url).status_code == 409


def test_care_live_review(setup, monkeypatch):
    from app import mongo_clinical as clinical, mongo_detection as detection

    store, http = setup
    http.app.include_router(clinical.router)
    http.app.include_router(detection.router)
    db = store.db
    doc = make_user(store, "Doctor")
    admin = make_user(store, "Administrator")
    patients = [make_user(store) for _ in range(13)]
    db.appointments.insert_one(
        dict(patient_id=patients[0]["_id"], doctor_id=doc["_id"], status="Confirmed")
    )

    def login(u):
        assert (
            http.post(
                "/api/login",
                json=dict(user_id=u["user_id"], password="test-only-password-123"),
            ).status_code
            == 200
        )
        http.headers["X-Requested-With"] = "QuantumCare"

    login(doc)
    url = "/api/admin/security/care-mw/analyze"
    assert http.post(url).status_code == 403
    assert http.get("/api/doctor/patients/" + patients[0]["_id"]).status_code == 200
    now = utcnow()
    for i, p in enumerate(patients[1:]):
        monkeypatch.setattr(clinical, "utcnow", lambda: now - timedelta(days=12 - i))
        response = http.get("/api/doctor/patients/" + p["_id"])
        assert response.status_code == 403 and "profile" not in response.text
    assert db.security_events.count_documents({"basis": "unassigned"}) == 12
    login(admin)
    result = http.post(url).json()
    assert result["new_alerts"] == 1
    ref = result["actors"][0]["audit_reference"]
    assert (
        http.post("/api/admin/security/alerts/" + ref + "/acknowledge").status_code
        == 200
    )
    assert http.post(url).json()["new_alerts"] == 0
    assert db.alerts.find_one({"_id": ref})["acknowledged_at"]
    assert db.incidents.count_documents({"audit_reference": ref}) == 1
    base = "/api/admin/security/"
    alert = http.get(base + "alerts").json()["alerts"][0]
    assert alert["acknowledged"] and alert["source"] == "CARE-MW"
    incident = http.get(base + "incidents").json()["incidents"][0]
    assert isinstance(incident["explanation"], str)
    assert http.get(base + "risk-assessments?level=LOW").json()["total"] == 0
    assert http.get(base + "care-mw/demo").json()["synthetic"]
    from app.mongo_main import scan_if_changed

    cursor = scan_if_changed(db, None)
    assert scan_if_changed(db, cursor) == cursor
    live = http.get(base + "care-mw/live").json()
    assert live["flagged"] == 1 and len(live["events"]) == 5
    assert all("patient_id" not in event for event in live["events"])
    assert live["patients"] == 13


def test_render_admin_bootstrap(setup, monkeypatch):
    from types import SimpleNamespace
    from seed_mongodb import bootstrap, pqc_available

    if not pqc_available():
        pytest.skip("requires real PQC")
    store, http = setup
    monkeypatch.setattr("app.mongo_store.mongo_database", lambda: store.db)
    monkeypatch.delenv("DEMO_ACCOUNT_HASHES", raising=False)
    cfg = SimpleNamespace(
        ADMIN_PASSWORD="",
        ADMIN_EMAIL="demo@example.invalid",
        ENCRYPTION_KEY=uuid4().hex,
    )
    monkeypatch.setattr("app.config.get_settings", lambda: cfg)
    with pytest.raises(RuntimeError, match="ADMIN_PASSWORD"):
        bootstrap()
    password = cfg.ADMIN_PASSWORD = uuid4().hex
    bootstrap()
    cfg.ADMIN_PASSWORD = uuid4().hex
    bootstrap()
    assert store.db.users.count_documents({}) == 1
    assert store.db.users.find_one()["role"] == "Administrator"
    assert (
        http.post(
            "/api/login", json={"user_id": "ADM-2026-000001", "password": password}
        ).status_code
        == 200
    )


def test_review_training_and_validation_are_separate(setup, monkeypatch):
    from app import mongo_detection as detection, mongo_federation as federation

    store, http = setup
    http.app.include_router(detection.router)
    http.app.include_router(federation.router)
    admin = make_user(store, "Administrator")
    assert (
        http.post(
            "/api/login",
            json=dict(user_id=admin["user_id"], password="test-only-password-123"),
        ).status_code
        == 200
    )
    http.headers["X-Requested-With"] = "QuantumCare"
    for i in range(8):
        store.db.incidents.insert_one(
            dict(_id=str(i), status="Open", features={"access_denied": i})
        )
        path = f"/api/admin/security/incidents/{i}"
        review = dict(
            status="Closed",
            resolution="Reviewed by investigator",
            validation_only=i >= 6,
            verdict="confirmed_threat" if i % 2 else "false_positive",
        )
        if i == 6:
            assert (
                http.post(path, json=dict(review, verdict="inconclusive")).status_code
                == 422
            )
        assert http.post(path, json=review).status_code == 200
        assert (
            http.post(path, json=dict(review, validation_only=False)).status_code == 409
        )
    report = http.get("/api/admin/federated/classifier").json()
    assert report["labels"] == {"total": 6, "threats": 3, "benign": 3}
    assert report["validation"]["local"]["examples"] == 2
    assert report["local_fit"]["examples"] == 6
    assert {f["access_denied"] for f, y in detection.labels(store.db)} == set(range(6))
    monkeypatch.setattr(
        federation,
        "config",
        lambda db: dict(
            node_name="hospital-a",
            secret=uuid4().hex,
            hub_url="https://example.invalid",
        ),
    )

    def exchange(cfg, purpose, body=None):
        if purpose == "round-state":
            return dict(open_round=1)
        assert purpose == "submit"
        assert body["parameters"]["classifier"]["samples"] == 6
        return dict(status="accepted", round_number=1)

    monkeypatch.setattr(federation, "exchange", exchange)
    receipt = http.post("/api/admin/federated/hub/submit").json()
    assert receipt["classifier"]["trained"] and receipt["roles"]


def test_hospital_cohort_and_provisioning(setup):
    from app import (
        hospital_seed as h,
        mongo_accounts,
        mongo_care,
        mongo_clinical,
        mongo_reports,
    )
    from app.mongo_detection import run_care_scan

    if not h.crypto.pqc_available():
        pytest.skip("real liboqs required")
    store, http = setup
    db = store.db
    for module in (mongo_accounts, mongo_care, mongo_clinical, mongo_reports):
        http.app.include_router(module.router)
    admin = make_user(store, "Administrator")
    assert h.seed(db) == h.seed(db) == h.EXPECTED
    assert db.users.count_documents({}) == 382
    assert (
        db.users.find_one({"_id": admin["_id"]})["password_hash"]
        == admin["password_hash"]
    )
    assert db.lab_orders.count_documents({"report": {"$exists": True}}) == 500
    assert db.lab_orders.count_documents({"status": "Pending"}) == 10
    assert db.permissions.count_documents({"status": "Authorized"}) == 400
    assert run_care_scan(db)["new_alerts"] > 0
    http.headers["X-Requested-With"] = "QuantumCare"

    def login(u, pw):
        r = http.post("/api/login", json={"user_id": u["user_id"], "password": pw})
        assert r.status_code == 200, r.text

    pw = "test-only-password-123"
    login(admin, pw)
    base = "/api/auth/fictional/"
    accounts = {}
    for role in h.SIZES:
        uid = h.key(role, 1 if role != "Administrator" else 0)
        u = db.users.find_one({"_id": uid})
        password = uuid4().hex
        body = dict(password=pw, new_password=password)
        url = base + uid + "/initial-password"
        r = http.post(url, json=body)
        if role == "Administrator":
            assert r.status_code == 409
            continue
        assert r.status_code == 200, r.text
        assert http.post(url, json=body).status_code == 409
        accounts[role] = (u, password)
    patient = accounts["Patient"][0]["_id"]
    login(*accounts["Patient"])
    assert http.get("/api/patient/lab-reports").json()
    login(*accounts["Doctor"])
    chart = http.get("/api/doctor/patients/" + patient)
    assert chart.status_code == 200, chart.text
    assert chart.json()["diagnoses"]
    login(*accounts["Nurse"])
    response = http.get("/api/nurse/patients/" + patient)
    assert response.status_code == 200, response.text
    assert response.json()["vitals_history"]
    login(*accounts["Lab Technician"])
    assert (
        http.post(base + admin["_id"] + "/initial-password", json=body).status_code
        == 403
    )
