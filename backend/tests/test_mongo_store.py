"""Repository contract checks; Atlas integration remains a separate check."""

import hashlib
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest

mongomock = pytest.importorskip("mongomock")
from pymongo.errors import DuplicateKeyError

from app.mongo_store import AccountStore, ensure_indexes, utcnow


@pytest.fixture
def store():
    db = mongomock.MongoClient(tz_aware=True).quantumcare
    ensure_indexes(db)
    return AccountStore(db)


def user(store, **overrides):
    doc = dict(
        role="Patient",
        status="Approved",
        user_id=store.next_user_id("Patient"),
        email="patient@example.invalid",
        password_hash="$argon2id$test-only",
    )
    doc.update(overrides)
    return store.create_user(doc)


def add_session(store, account, jti="session", expiry=None):
    store.create_session(
        account, jti + "-token", jti, expiry or utcnow() + timedelta(minutes=5)
    )


def test_duplicate_email_case_is_refused(store):
    user(store)
    with pytest.raises(DuplicateKeyError):
        user(store, email=" PATIENT@EXAMPLE.INVALID ")


def test_pending_accounts_can_coexist_without_public_ids(store):
    for i in range(2):
        doc = dict(
            role="Doctor",
            status="Pending",
            email=f"{i}@example.invalid",
            password_hash="$argon2id$test-only",
        )
        store.create_user(doc)
    assert store.db.users.count_documents({}) == 2


def test_ids_unique_under_concurrent_allocation(store):
    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(pool.map(lambda _: store.next_user_id("Nurse", 2026), range(100)))
    assert len(set(ids)) == 100
    assert "NUR-2026-000100" in ids


def test_unknown_session_is_refused(store):
    account = user(store)
    assert store.session_state(account["_id"], "unknown") == (True, "Approved")


def test_logout_revokes_only_owned_session(store):
    account = user(store)
    add_session(store, account)
    store.revoke_session("someone-else", "session")
    assert store.session_state(account["_id"], "session") == (False, "Approved")
    store.revoke_session(account["_id"], "session")
    assert store.session_state(account["_id"], "session") == (True, "Approved")


def test_expired_session_and_disabled_account(store):
    account = user(store)
    add_session(store, account, expiry=utcnow() - timedelta(seconds=1))
    assert store.session_state(account["_id"], "session")[0]
    add_session(store, account, "active")
    store.db.users.update_one({"_id": account["_id"]}, {"$set": {"status": "Disabled"}})
    assert store.session_state(account["_id"], "active")[1] == "Disabled"


def test_password_change_invalidates_late_session_insert(store):
    account = user(store)
    store.change_password(account["_id"], "$argon2id$new-test-only")
    add_session(store, account)  # login started before the password change
    assert store.session_state(account["_id"], "session")[0]


def test_role_change_invalidates_old_session(store):
    account = user(store)
    add_session(store, account)
    store.db.users.update_one({"_id": account["_id"]}, {"$set": {"role": "Doctor"}})
    assert store.session_state(account["_id"], "session", "Patient")[0]


def test_recovery_code_and_totp_are_single_use(store):
    account = user(store, mfa_recovery_hashes=[hashlib.sha256(b"recovery").hexdigest()])
    assert store.consume_recovery_code(account["_id"], "recovery")
    assert not store.consume_recovery_code(account["_id"], "recovery")
    assert store.consume_totp_counter(account["_id"], 100)
    assert not store.consume_totp_counter(account["_id"], 100)
    assert not store.consume_totp_counter(account["_id"], 99)
    assert store.consume_totp_counter(account["_id"], 101)


def test_plaintext_password_refused(store):
    with pytest.raises(ValueError, match="Argon2"):
        user(store, password_hash="plaintext-password")
