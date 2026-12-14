"""MongoDB laboratory queue and authenticated medical documents."""

import json
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Response
from pymongo import ReturnDocument

from app import crypto_service as crypto
from app import schemas as models
from app.lab_catalog import (
    analytes_of,
    apply_computed,
    get_panel,
    interpretation_for,
    list_panels,
)
from app.mongo_care import find, role
from app.mongo_clinical import (
    authorize,
    doctor,
    entitled,
    identity,
    notify,
    patient,
    store_dep,
)
from app.mongo_store import utcnow
from app.report_pdf import build_report_pdf
from app.security import decrypt_data_strict, encrypt_data

router = APIRouter(prefix="/api")
lab = Depends(role("Lab Technician"))


def seal(raw, p, u):
    if not crypto.pqc_available():
        raise HTTPException(503, "Post-quantum services unavailable")
    if not p.get("mlkem_public_key") or not u.get("mldsa_private_key_encrypted"):
        raise HTTPException(409, "Missing encryption or signing keys")
    digest = crypto.sha256_hex(raw)
    kem, shared = crypto.encapsulate_aes_key(p["mlkem_public_key"])
    return dict(
        patient_version=p.get("key_version", 1),
        author_version=u.get("key_version", 1),
        document_hash=digest,
        kem=kem,
        signature=crypto.sign_document_hash(digest, u["mldsa_private_key_encrypted"]),
        **crypto.encrypt_document(raw, crypto.derive_aes_key(shared)),
    )


def key_at(u, version):
    if u.get("key_version", 1) == version:
        return u
    for old in u.get("key_history", []):
        if old["version"] == version and not old.get("revoked_at"):
            return old
    raise HTTPException(409, "Key unavailable or revoked")


def unseal(db, row):
    p = db.users.find_one({"_id": row["patient_id"]})
    u = db.users.find_one({"_id": row["author_id"]})
    box = row["sealed"]
    p = key_at(p, box.get("patient_version", 1))
    u = key_at(u, box.get("author_version", 1))
    try:
        shared = crypto.decapsulate_aes_key(
            box["kem"], p["mlkem_private_key_encrypted"]
        )
        raw = crypto.decrypt_document(
            box["ciphertext"], crypto.derive_aes_key(shared), box["nonce"], box["tag"]
        )
        digest = crypto.sha256_hex(raw)
        if digest != box["document_hash"] or not crypto.verify_mldsa_signature(
            digest, box["signature"], u["mldsa_public_key"]
        ):
            raise ValueError()
        return raw
    except (KeyError, ValueError, TypeError, RuntimeError):
        raise HTTPException(409, "Document integrity verification failed") from None


@router.get("/doctor/lab-panels")
def panels(s=doctor):
    return list_panels()


@router.get("/lab-tech/report-templates")
def templates(s=lab):
    return list_panels()


@router.get("/lab-tech/report-templates/{code}")
def template(code: str, s=lab):
    panel = get_panel(code)
    if not panel:
        raise HTTPException(404, "Unknown panel")
    return panel


def order_view(x):
    data = {k: v for k, v in x.items() if k not in ("_id", "report", "notes_enc")}
    if x.get("report"):
        data.update(report_id=x["report"]["id"], report_no=x["report"]["report_no"])
    return dict(
        id=x["_id"],
        clinical_notes=decrypt_data_strict(x["notes_enc"])
        if x.get("notes_enc")
        else None,
        **data,
    )


@router.post("/doctor/requests")
def order(body: models.CreateLabTestRequest, s=doctor, store=store_dep):
    db = store.db
    p = find(db, "Patient", body.patient_id)
    authorize(db, s, p["_id"])
    panel = get_panel(body.panel_code) if body.panel_code else None
    if (
        (body.panel_code and not panel)
        or (not panel and not body.test_name)
        or body.priority not in ("Routine", "Urgent", "Emergency")
    ):
        raise HTTPException(422, "Invalid investigation or priority")
    row = dict(
        _id=str(uuid4()),
        patient_id=p["_id"],
        patient_name=p["full_name"],
        patient_user_id=p["user_id"],
        doctor_id=s["user_id"],
        doctor_name=s["full_name"],
        doctor_user_id=s["public_user_id"],
        priority=body.priority,
        status="Pending",
        requested_date=utcnow(),
        notes_enc=encrypt_data(body.clinical_notes),
        panel_code=panel["code"] if panel else None,
        test_name=body.test_name or panel["name"],
    )
    db.lab_orders.insert_one(row)
    return order_view(row)


@router.get("/doctor/requests")
def my_orders(s=doctor, store=store_dep):
    return [
        order_view(x)
        for x in store.db.lab_orders.find({"doctor_id": s["user_id"]})
        if entitled(store.db, s["user_id"], x["patient_id"])
    ]


@router.get("/lab-tech/requests")
def queue(s=lab, store=store_dep):
    return [
        order_view(x)
        for x in store.db.lab_orders.find(
            {"accepted_by": {"$in": [None, s["user_id"]]}}
        )
    ]


@router.get("/lab-tech/requests/{rid}")
def lookup(rid: str, s=lab, store=store_dep):
    row = store.db.lab_orders.find_one(
        {"_id": rid, "accepted_by": {"$in": [None, s["user_id"]]}}
    )
    if not row:
        raise HTTPException(404, "Request unavailable")
    return order_view(row)


@router.post("/lab-tech/requests/{rid}/status")
def advance(rid: str, payload: dict, s=lab, store=store_dep):
    state = payload.get("status")
    if state not in ("Accepted", "In Progress"):
        raise HTTPException(400, "Invalid transition")
    query = {
        "_id": rid,
        "status": "Pending" if state == "Accepted" else "Accepted",
        "accepted_by": None if state == "Accepted" else s["user_id"],
    }
    row = store.db.lab_orders.find_one_and_update(
        query,
        {
            "$set": dict(
                status=state,
                accepted_by=s["user_id"],
                **({"accepted_at": utcnow()} if state == "Accepted" else {}),
            )
        },
        return_document=ReturnDocument.AFTER,
    )
    if not row:
        raise HTTPException(409, "Request already advanced or assigned elsewhere")
    return order_view(row)


@router.post("/lab-tech/reports/create")
def finalize(body: models.CreateStructuredLabReportRequest, s=lab, store=store_dep):
    db = store.db
    query = {
        "_id": body.request_id,
        "accepted_by": s["user_id"],
        "status": {"$in": ["Accepted", "In Progress"]},
    }
    row = db.lab_orders.find_one(query)
    panel = template(body.panel_code, s)
    if (
        not row
        or row.get("panel_code") not in (None, panel["code"])
        or body.patient_id not in (None, row["patient_id"])
    ):
        raise HTTPException(409, "Choose your accepted request and its matching panel")
    keys = {a["key"] for a in analytes_of(panel)}
    keys.update(
        f["key"]
        for section in panel.get("sections", [])
        for f in section.get("fields", [])
    )
    keys.update(m["key"] for m in panel.get("measurements", []))
    values = {
        k: v
        for k, v in body.values.items()
        if k in keys and isinstance(v, (str, int, float)) and str(v).strip()
    }
    if not values:
        raise HTTPException(422, "No panel results provided")
    values = apply_computed(panel["code"], values)
    p = find(db, "Patient", row["patient_id"])
    u = find(db, "Lab Technician", s["user_id"])
    now = utcnow()
    seq = db.counters.find_one_and_update(
        {"_id": f"lab-{now.year}"},
        {"$inc": {"value": 1}},
        upsert=True,
        return_document=True,
    )["value"]
    report = build_sealed_report(
        row, panel, values, p, u, now, seq, body.collected_at, body.remarks
    )
    number = report["report_no"]
    if not db.lab_orders.update_one(
        query, {"$set": dict(report=report, status="Completed")}
    ).matched_count:
        raise HTTPException(409, "Request already finalized")
    from app.mongo_integrations import archive

    report.update(archive(db, report, "lab", s["public_user_id"]))
    notify(db, p["_id"], "Laboratory report available", number)
    notify(db, row["doctor_id"], "Laboratory report available", number)
    return dict(
        **report_view(report), report_id=report["id"], notified=["Patient", "Doctor"]
    )


def build_sealed_report(row, panel, values, p, u, now, seq, collected_at, remarks):
    number = f"LR-{now.year}-{seq:06d}"
    accession = f"ACC-{now.year}-{seq:06d}"
    raw = build_report_pdf(
        panel=panel,
        values=values,
        patient=identity(p),
        doctor=dict(display=row["doctor_name"], user_id=row["doctor_user_id"]),
        technician=identity(u),
        report_no=number,
        accession=accession,
        collected_at=collected_at or row["requested_date"],
        reported_at=now,
        remarks=remarks,
        interpretation=interpretation_for(panel["code"], values, p["gender"]),
        signature_algorithm=crypto.ML_DSA_ALG,
        kem_algorithm=crypto.ML_KEM_ALG,
    )
    return dict(
        id=str(uuid4()),
        report_no=number,
        accession=accession,
        panel_code=panel["code"],
        patient_id=p["_id"],
        author_id=u["_id"],
        sealed=seal(raw, p, u),
        upload_date=now,
        uploaded_by_name=u["full_name"],
        results_enc=encrypt_data(json.dumps(values)),
        report_name=panel["name"],
        report_type=panel["code"],
        patient_user_id=p["user_id"],
        patient_name=p["full_name"],
        status="Completed",
        signature_algorithm=crypto.ML_DSA_ALG,
        kem_algorithm=crypto.ML_KEM_ALG,
    )


def report_view(r):
    return dict(
        **{k: v for k, v in r.items() if k not in ("sealed", "results_enc")},
        report_id_public=r["report_no"],
        document_hash=r["sealed"]["document_hash"],
        findings=decrypt_data_strict(r["results_enc"]),
    )


def report_routes(path, auth, field):
    def permitted(db, s, rid=None):
        query = {field: s["user_id"], "report": {"$exists": True}}
        if rid:
            query["report.id"] = rid
        for row in db.lab_orders.find(query):
            if field != "doctor_id" or entitled(db, s["user_id"], row["patient_id"]):
                yield row["report"]

    def one(db, s, rid):
        r = next(permitted(db, s, rid), None)
        if not r:
            raise HTTPException(404, "Report unavailable")
        return r

    @router.get(path, name=field + "_reports")
    def reports(s=auth, store=store_dep):
        return [report_view(x) for x in permitted(store.db, s)]

    @router.get(path + "/{rid}", name=field + "_report")
    def detail(rid: str, s=auth, store=store_dep):
        return report_view(one(store.db, s, rid))

    @router.get(path + "/{rid}/download", name=field + "_pdf")
    def download(rid: str, s=auth, store=store_dep):
        r = one(store.db, s, rid)
        return Response(
            unseal(store.db, r),
            media_type="application/pdf",
            headers={"Cache-Control": "no-store"},
        )

    @router.get(path + "/{rid}/verify", name=field + "_verify")
    def verify(rid: str, s=auth, store=store_dep):
        r = one(store.db, s, rid)
        unseal(store.db, r)
        return models.ReportVerification(
            report_id=rid,
            report_no=r["report_no"],
            document_hash=r["sealed"]["document_hash"],
            hash_matches=True,
            signature_valid=True,
            verified_at=utcnow(),
            signed_by=r["uploaded_by_name"],
            detail="PDF digest and signature verified locally",
            signature_algorithm=crypto.ML_DSA_ALG,
            kem_algorithm=crypto.ML_KEM_ALG,
        )


report_routes("/patient/lab-reports", patient, "patient_id")
report_routes("/doctor/reports", doctor, "doctor_id")
report_routes("/lab-tech/reports", lab, "accepted_by")


@router.post("/doctor/reports/{rid}/review")
def review(rid: str, s=doctor, store=store_dep):
    query = {"report.id": rid, "doctor_id": s["user_id"]}
    row = store.db.lab_orders.find_one(query)
    if not row:
        raise HTTPException(404, "Report missing")
    authorize(store.db, s, row["patient_id"])
    unseal(store.db, row["report"])
    if store.db.lab_orders.update_one(
        dict(query, **{"report.reviewed_at": None}),
        {"$set": {"report.reviewed_at": utcnow(), "report.status": "Reviewed"}},
    ).matched_count:
        notify(
            store.db, row["patient_id"], "Report reviewed", row["report"]["report_no"]
        )
    return {"status": "Reviewed"}


@router.get("/lab-tech/patients/search")
def search(q: str, s=lab, store=store_dep):
    return [
        identity(u)
        for u in store.db.users.find(
            {"role": "Patient", "status": "Approved", "user_id": q.upper()}
        )
    ]


def save_document(db, body, s, kind):
    p = find(db, "Patient", body.patient_id)
    if kind == "documents":
        authorize(db, s, p["_id"])
    u = find(db, s["role"], s["user_id"])
    data = body.model_dump(mode="json")
    raw = json.dumps(data, ensure_ascii=False).encode()
    if len(raw) > 10_000_000:
        raise HTTPException(413, "Document too large")
    row = dict(
        _id=str(uuid4()),
        kind=kind,
        patient_id=p["_id"],
        patient_name=p["full_name"],
        patient_user_id=p["user_id"],
        author_id=u["_id"],
        doctor_name=u["full_name"] if kind == "documents" else None,
        created_at=utcnow(),
        sealed=seal(raw, p, u),
    )
    db.documents.insert_one(row)
    from app.mongo_integrations import archive

    row.update(archive(db, row, kind, s["public_user_id"]))
    notify(db, p["_id"], "New medical document", s["full_name"])
    return metadata(row, data)


def metadata(row, data):
    result = {
        k: v
        for k, v in data.items()
        if k not in ("content", "image_data", "patient_id")
    }
    return dict(
        **result,
        id=row["_id"],
        patient_name=row["patient_name"],
        patient_user_id=row["patient_user_id"],
        doctor_name=row["doctor_name"],
        upload_date=row["created_at"],
        created_at=row["created_at"],
        has_image=bool(data.get("image_data")),
        document_hash=row["sealed"]["document_hash"],
        kem_algorithm=crypto.ML_KEM_ALG,
        signature_algorithm=crypto.ML_DSA_ALG,
    )


@router.post("/doctor/documents")
def document(body: models.CreateDocumentRequest, s=doctor, store=store_dep):
    return save_document(store.db, body, s, "documents")


@router.post("/lab-tech/imaging/upload")
def imaging(body: models.CreateImagingReportRequest, s=lab, store=store_dep):
    return save_document(store.db, body, s, "imaging")


def document_routes(prefix, kind, auth):
    path = "/" + prefix + "/" + kind

    def query(s):
        filt = {"kind": kind}
        if prefix == "patient":
            filt["patient_id"] = s["user_id"]
        elif prefix == "lab-tech" or kind == "documents":
            filt["author_id"] = s["user_id"]
        return filt

    @router.get(path, name=prefix + "_" + kind)
    def listing(s=auth, store=store_dep):
        return [
            metadata(r, json.loads(unseal(store.db, r)))
            for r in store.db.documents.find(query(s))
            if prefix != "doctor" or entitled(store.db, s["user_id"], r["patient_id"])
        ]

    @router.get(
        path + "/{rid}/" + ("image" if kind == "imaging" else "content"),
        name=prefix + "_" + kind + "_read",
    )
    def read(rid: str, s=auth, store=store_dep):
        row = store.db.documents.find_one(dict(query(s), _id=rid))
        if not row:
            raise HTTPException(404, "Document unavailable")
        if prefix == "doctor":
            authorize(store.db, s, row["patient_id"])
        key = "image_data" if kind == "imaging" else "content"
        data = json.loads(unseal(store.db, row))
        if not data.get(key):
            raise HTTPException(404, "Attachment unavailable")
        return {key: data[key], "encrypted": True}


document_routes("patient", "documents", patient)
document_routes("doctor", "documents", doctor)
document_routes("doctor", "imaging", doctor)
document_routes("patient", "imaging", patient)
document_routes("lab-tech", "imaging", lab)
