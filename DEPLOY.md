# Deploy QuantumCare: Vercel + Render

The hosted demonstration uses one public Vercel frontend URL, a Render Docker
API and MongoDB Atlas. The backend is **Python/FastAPI**, not Node.js.

- Frontend: <https://post-quantum-blockchain-phr-securit.vercel.app>
- API health: <https://quantumcare-api.onrender.com/api/health>
- Local setup: [INSTALL.md](INSTALL.md)

## 1. Provision the database

Use an empty Atlas database named `quantumcare`. Allow the API service's
outbound addresses in Atlas and set the connection string privately. Follow
[the MongoDB setup guide](backend/MONGODB_MIGRATION.md) to initialize the accounts.
No legacy medical records are copied.

## 2. Create the Render API

Connect this repository and use:

| Setting | Value |
|---|---|
| Branch | `main` |
| Runtime | Docker |
| Dockerfile | `./backend/Dockerfile` |
| Docker context | `./backend` |
| Health check | `/api/health` |
| Region | Near the Atlas cluster |

The image compiles liboqs 0.16.0 and checks ML-KEM-768 / ML-DSA-65 availability.
The first build takes several minutes; later builds reuse cached layers.

Set these environment variables privately in Render:

| Variable | Value or rule |
|---|---|
| `MONGODB_URI` | Private Atlas connection string |
| `MONGODB_DATABASE` | quantumcare |
| `DEMO_ACCOUNT_HASHES` | Private first-boot manifest for hosted demo initialization |
| `SECRET_KEY` | Stable random secret, at least 32 characters |
| `ENCRYPTION_KEY` | Stable secret of exactly 32 characters; preserve for existing data |
| `CONSENT_LEDGER_KEY` | Stable independent random secret; preserve existing ledger references |
| `ADMIN_EMAIL` | Initial administrator's email |
| `ADMIN_PASSWORD` | Private random password of at least 12 characters |
| `CORS_ORIGINS` | Exact HTTPS frontend origin |
| `SESSION_COOKIE_SECURE` | `true` |
| `SESSION_COOKIE_SAMESITE` | `lax` for the frontend proxy setup |
| `BLOCKCHAIN_ENABLED` | `false` for the baseline without a hosted chain |
| `IPFS_API_URL` | Empty without an IPFS node |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_S3_BUCKET` | Empty without S3 |
| `SMTP_HOST` | Empty without a mail server |

For a fresh database, create the first administrator before serving requests.
The current service uses this **Render Docker Command** (Render's field format;
not a shell command to paste into your terminal):

```text
/bin/sh -c python seed_admin.py && exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}
```

The MongoDB initializer preserves accounts on restart. Login uses the public user ID.
The legacy PostgreSQL administrator variables do not set MongoDB passwords.

## 3. Connect the existing Vercel project

Use the repository's `frontend` directory as the Next.js project root. For an
existing frontend, update that project rather than creating another one.

Set **Production** environment variables:

```dotenv
BACKEND_ORIGIN=https://quantumcare-api.onrender.com
NEXT_PUBLIC_BACKEND_URL=
```

Substitute your API URL for a different deployment. The second variable must
be explicitly empty: leaving it absent falls back to localhost in the client.
Redeploy after setting either value. `next.config.ts` builds the `/api/:path*`
rewrite, and public environment values are compiled into the browser bundle.

Users visit the frontend URL only. Browser requests and session cookies stay
on that origin; Vercel forwards API traffic to Render. Keep database and
cryptographic secrets exclusively on the backend.

## 4. Verify before handing over

```sh
curl --fail https://quantumcare-api.onrender.com/api/health
curl --fail https://quantumcare-api.onrender.com/api/ready
curl --fail https://post-quantum-blockchain-phr-securit.vercel.app/api/health
```

`/api/health` reports process liveness. `/api/ready` returns
`{"status":"ready"}` only after the database responds, or HTTP 503 when
the database is unavailable. A green liveness response alone does not prove
database access.
Verify administrator login, dashboard data, Secure/HttpOnly session cookies,
logout and rejection of unauthenticated administrator API requests. Register
and approve a fictional patient, then verify its login too. Review service logs
for database, schema or cryptography errors.

## Optional capabilities and limits

| Capability | Hosted baseline |
|---|---|
| Post-quantum libraries and MongoDB | Verify readiness and a signed report after deployment |
| Real blockchain anchoring | Disabled; local-simulated anchors are not on-chain proof |
| IPFS publishing | Not configured; a CID alone is not a pinned copy |
| S3 secondary copies | Check the live Admin → Security → Cloud Storage card; bucket contents alone do not prove this API is connected. The database copy remains authoritative |
| SMTP delivery | Not configured; do not rely on approval emails |

Real blockchain operation needs a reachable EVM RPC, chain ID, deployed
`PHR_Security` contract and funded private signer. The backend-only image does
include a source-checked `PHR_Security` ABI and bytecode bundle, so a contract
can be deployed from the image or from a trusted workstation without changing
the Docker build context. Before enabling hosted anchoring, provision a
dedicated Sepolia signer, fund it with testnet ETH, deploy the contract using
`backend/deploy_contract.py`, and set the stable RPC URL, chain ID, contract
address and signer key privately on the Render API. Check Admin → Security →
Blockchain Anchoring after redeployment, then use its late-anchoring action for
older local anchors. Never use the public Anvil development key on a real
network. See the blockchain section of the
[README](README.md) and the [architecture guide](docs/1_Architecture_Proof.md).

For hosted IPFS, create a Pinata account and an API key with file-upload
permission, then set `IPFS_PINATA_JWT` and the account's HTTPS
`IPFS_PINATA_GATEWAY_URL` privately on the Render API. Leave `IPFS_API_URL`
empty in this mode. New reports upload ciphertext directly to public IPFS;
the gateway is used to recover ciphertext if the database and S3 copies are
unavailable. Verify Admin → Security → IPFS shows Pinata connected and retrieve
a newly created report through the gateway. A CID generated before a provider
was connected is only a local fingerprint; it is not an already-pinned object.
The local Kubo mode remains available with `IPFS_API_URL`; do not expose Kubo's
unauthenticated API directly to the public internet.

The existing Vercel/Render deployment does not inherit changes made to the
separate `render.yaml` Blueprint automatically. Set hosted integration values
on the existing `quantumcare-api` service, then verify them through the live
administrator status cards. Each federation node needs its own database. A local round does not update
the hosted database unless authenticated peers submit through the hub.

## Existing all-Render blueprint

`render.yaml` describes a separate three-service layout and would also create
a Render frontend. It is not the configuration used by the existing Vercel
site. Review it before reuse, including secrets, secure cookies, administrator
setup and the frontend's **build-time** backend origin. A runtime-only
`BACKEND_ORIGIN` change cannot repair an already-compiled Next.js rewrite.

The [local installation guide](INSTALL.md) deliberately runs the frontend on
the host so its proxy destination is set before compilation. The all-Render
blueprint and all-container frontend path were not revalidated during the
Vercel deployment. Do not run the demo dataset generator over production data.

## Provider references

- [Render Docker services and command format](https://render.com/docs/docker)
- [Atlas connections](https://www.mongodb.com/docs/atlas/connect-to-cluster/)
- [Vercel rewrites](https://vercel.com/docs/rewrites)
