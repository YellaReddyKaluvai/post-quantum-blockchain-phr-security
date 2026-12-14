# QuantumCare MongoDB backend

When MONGODB_URI is present, app.main exports the MongoDB FastAPI application.
The legacy PostgreSQL application remains available for regression testing when
that variable is absent. The MongoDB application uses native PyMongo operations.
The original Python dependencies remain required because some shared validation
and cryptography modules also import the older SQL support code.

## Fresh database

Use a dedicated database and a private, stable 32-byte ENCRYPTION_KEY, SECRET_KEY
and CONSENT_LEDGER_KEY. Configure MONGODB_URI and MONGODB_DATABASE privately.
The application needs access to create indexes and manage its own collections.
Allow the API host's outbound IPs in Atlas. Keep the connection string out of
Git, browser code and logs.

From backend, install requirements.txt and liboqs 0.16 as in the Dockerfile.
For a new local database, run these commands with the environment already set.

    python seed_mongodb.py
    python seed_mongodb.py --apply
    uvicorn app.mongo_main:app --host 127.0.0.1 --port 8000

The initializer refuses a populated database. It creates 20 patients, five
doctors, five nurses, three technicians and one administrator. Passwords are
random and written once to private-demo-credentials/mongodb-users.csv. Protect
that file. Each account gets its own ML-KEM-768 and ML-DSA-65 keys. No medical
history or appointments are fabricated. The demo addresses use the reserved
.invalid domain and cannot receive real mail.

For hosted startup, seed_admin.py selects the MongoDB initializer when
MONGODB_URI is present. It accepts an already initialized database or a private
DEMO_ACCOUNT_HASHES JSON mapping of the 34 expected 2026 IDs to Argon2 hashes
for the first boot. The hosted initializer generates fresh keys using the host's
encryption key. It resumes a partial hosted initialization and never resets an
existing account. Remove the manifest after successful initialization.
A local credential file only works on a database initialized with those hashes.
Without a manifest, a fresh database creates only ADM-2026-000001 using ADMIN_EMAIL and a private ADMIN_PASSWORD of at least 12 characters. This never resets existing accounts. Choose the 34-account manifest before first boot if the full demo is needed.

## Verification

GET /api/health checks process liveness. GET /api/ready pings MongoDB.
Use a separate disposable MongoDB server for integration tests. The fixture
creates a randomly named quantumcare_test_* database and drops only that one.
Unset MONGODB_URI for the combined suite so the legacy contract comparison
loads the original app. Set MONGODB_TEST_URI for integration tests.

    python -m pip install -r requirements-test.txt
    MONGODB_TEST_URI=mongodb://127.0.0.1:27028 python -m pytest tests

The contract check compares paths and HTTP methods, not every request/response
field. Verify all five dashboards on the deployed frontend before cutover.
The integration suite exercises real MongoDB and, where available, real liboqs.
External SMTP, S3, IPFS, blockchain and multi-host federation require separate
service configuration. A locally generated anchor does not prove an on-chain
transaction. The MongoDB federation endpoints require fresh signed updates.
Classifier training requires labeled incidents. Configuring differential privacy
currently prevents classifier release until a privacy accountant is connected.
Security analysis and federation rounds are invoked through the admin API.
For optional recurring CARE-MW analysis see [CARE_MW.md](CARE_MW.md).
