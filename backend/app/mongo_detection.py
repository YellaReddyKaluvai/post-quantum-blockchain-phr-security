"""Aggregate local activity into per-role features and reviewable security incidents."""

from collections import Counter, defaultdict
from datetime import timedelta
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query

from app import ai_security as ai
from app import federated_classifier as fl
from app import risk_engine
from app.mongo_care import role
from app.mongo_clinical import midnight, public, store_dep
from app.mongo_store import utcnow
from app.schemas import IncidentUpdateRequest

router = APIRouter(prefix="/api/admin/security")
admin = Depends(role("Administrator"))


def windows(db, hours=24):
    since = {"$gte": utcnow() - timedelta(hours=hours)}
    events = defaultdict(list)
    for collection, actor, key in [
        ("security_events", "actor_id", "event_type"),
        ("auth_logs", "user_id", "action"),
        ("emergency", "requester_id", None),
    ]:
        for row in db[collection].find({"created_at": since}):
            if row.get(actor):
                events[row[actor]].append(
                    (
                        row["created_at"],
                        row[key] if key else "EMERGENCY",
                        row.get("patient_id"),
                    )
                )
    result = []
    for u in db.users.find({"_id": {"$in": list(events)}}):
        rows = events[u["_id"]]
        counts = Counter(kind for _, kind, _ in rows)
        peak = max(Counter(t.strftime("%Y%m%d%H") for t, _, _ in rows).values())
        features = dict(
            records_accessed=counts["CHART_ACCESS"],
            distinct_patients=len({p for _, k, p in rows if k == "CHART_ACCESS"}),
            failed_logins=counts["LOGIN_FAILED"] + counts["LOGIN_MFA_FAILED"],
            access_denied=counts["ACCESS_DENIED"],
            off_hours_ratio=sum(
                not 7 <= t.astimezone(midnight().tzinfo).hour < 20 for t, _, _ in rows
            )
            / len(rows),
            emergency_declarations=counts["EMERGENCY"],
            peak_burst=peak,
        )
        result.append(ai.ActorWindow(u["_id"], u.get("user_id"), u["role"], features))
    return result


def labels(db, *, validation=False):
    return [
        (x["features"], int(x["verdict"] == "confirmed_threat"))
        for x in db.incidents.find(
            {
                "status": "Closed",
                "validation_only": True if validation else {"$ne": True},
                "verdict": {"$in": ["confirmed_threat", "false_positive"]},
            }
        ).limit(5000)
    ]


def selected(db):
    config = db.settings.find_one({"_id": "active_model"}) or {}
    return db.models.find_one({"_id": config.get("model_id")}) or {}


@router.post("/analyze")
def analyze(hours: int = Query(24, ge=1, le=720), s=admin, store=store_dep):
    db = store.db
    data = windows(db, hours)
    local = ai.fit_role_baselines(data)
    params = selected(db).get("parameters", {})
    clf = params.get("classifier")
    counts = Counter()
    for w in data:
        baseline = ai.baseline_for_role(params, w.actor_role) if params else None
        score, level, explanation = ai.score(w, baseline or local[w.actor_role])
        source = "federated" if baseline else "local"
        narrative = ai.narrate(level, explanation)
        if clf and fl.sane_classifier(clf):
            model = fl.Classifier.from_parameters(clf)
            prediction = 100 * fl.predict(model, w.features)
            if prediction > score:
                score = prediction
                level = risk_engine.level_for(score)
                source = "FEDERATED_CLASSIFIER"
                explanation = fl.explain(model, w.features)
                narrative = (
                    f"Federated threat classifier score {prediction:.2f} out of 100."
                )
        counts[level] += 1
        row = dict(
            _id=str(uuid4()),
            actor_id=w.actor_id,
            actor_public_id=w.actor_public_id,
            actor_role=w.actor_role,
            risk_score=score,
            risk_level=level,
            features=w.features,
            explanation=explanation,
            narrative=narrative,
            detection_source=source,
            created_at=utcnow(),
        )
        db.assessments.insert_one(row)
        if level != "LOW":
            event = dict(
                row,
                severity=level,
                title="Unusual account activity",
                summary=row["narrative"],
                response=ai.RESPONSE_BY_LEVEL[level],
                acknowledged_at=None,
            )
            db.alerts.insert_one(event)
            db.incidents.insert_one(
                dict(
                    event,
                    incident_ref="INC-" + row["_id"][:8],
                    status="Open",
                    event_type="ANOMALY",
                    affected_resource="Account activity",
                    audit_reference=row["_id"],
                )
            )
    return dict(
        actors_analyzed=len(data),
        analysed=len(data),
        peer_groups=sorted(local),
        risk_breakdown=dict(counts),
        window_hours=hours,
        care_mw=care_scan(s, store),
    )


@router.get("/policy")
def policy(s=admin):
    return risk_engine.policy()


@router.get("/stats")
def stats(s=admin, store=store_dep):
    db = store.db
    keys = db.users.count_documents(
        {
            "mlkem_public_key": {"$type": "string"},
            "mldsa_public_key": {"$type": "string"},
        }
    )
    return dict(
        failed_login_attempts_24h=db.auth_logs.count_documents(
            {
                "action": "LOGIN_FAILED",
                "created_at": {"$gte": utcnow() - timedelta(days=1)},
            }
        ),
        disabled_accounts=db.users.count_documents({"status": "Disabled"}),
        active_sessions=db.sessions.count_documents(
            {"is_active": True, "expires_at": {"$gt": utcnow()}}
        ),
        total_pqc_keypairs=keys * 2,
        active_crypto_identities=keys,
    )


def listing(path, name):
    @router.get("/" + path, name=name)
    def read(
        page: int = Query(1, ge=1),
        per_page: int = Query(20, ge=1, le=100),
        level: str | None = None,
        s=admin,
        store=store_dep,
    ):
        collection = store.db[name]
        query = {"risk_level": level} if name == "assessments" and level else {}
        rows = (
            collection.find(query)
            .sort("created_at", -1)
            .skip((page - 1) * per_page)
            .limit(per_page)
        )
        items = [public(x) for x in rows]
        for item in items:
            if name == "alerts":
                item["acknowledged"] = bool(item.get("acknowledged_at"))
                item["source"] = item.get("detection_source")
            elif name == "incidents" and isinstance(item.get("explanation"), list):
                item["explanation"] = item.get("narrative") or item.get("summary")
        return {
            name: items,
            "total": collection.count_documents(query),
            "page": page,
            "per_page": per_page,
        }


listing("risk-assessments", "assessments")
listing("alerts", "alerts")
listing("incidents", "incidents")


@router.post("/alerts/{aid}/acknowledge")
def acknowledge(aid: str, s=admin, store=store_dep):
    if not store.db.alerts.update_one(
        {"_id": aid, "acknowledged_at": None},
        {"$set": dict(acknowledged_at=utcnow(), acknowledged_by=s["user_id"])},
    ).matched_count:
        raise HTTPException(409, "Alert missing or acknowledged")
    return {"status": "acknowledged"}


class ReviewRequest(IncidentUpdateRequest):
    validation_only: bool = False


@router.post("/incidents/{iid}")
def resolve(iid: str, body: ReviewRequest, s=admin, store=store_dep):
    if body.validation_only and (
        body.status != "Closed"
        or body.verdict not in ("confirmed_threat", "false_positive")
    ):
        raise HTTPException(
            422, "Validation requires a closed incident with a definitive verdict"
        )
    update = dict(**body.model_dump(), updated_at=utcnow())
    if body.status == "Closed":
        update.update(closed_at=utcnow(), resolved_by=s["public_user_id"])
    if not store.db.incidents.update_one(
        {"_id": iid, "status": {"$ne": "Closed"}}, {"$set": update}
    ).matched_count:
        raise HTTPException(409, "Incident missing or closed")
    return update


def gate(db, s, emergency=False):
    policy = risk_engine.policy()
    data = windows(db, policy["window_hours"])
    actor = next((w for w in data if w.actor_id == s["user_id"]), None)
    if not actor:
        return
    params = selected(db).get("parameters") or {}
    baseline, source, count = risk_engine.select_baseline(
        s["role"], ai.fit_role_baselines(data), params, policy["min_peers"]
    )
    raw = params.get("classifier")
    model = fl.Classifier.from_parameters(raw) if fl.sane_classifier(raw) else None
    decision = risk_engine.assess(
        actor, baseline, source, count, model, "federated" if model else None
    )
    action = risk_engine.decide(decision.level, emergency)
    if action == "block":
        raise HTTPException(403, "Security policy blocked this request")
    if action == "verify" and not db.sessions.find_one(
        {"jti": s["jti"], "user_id": s["user_id"], "verified_until": {"$gt": utcnow()}}
    ):
        raise HTTPException(428, "Please verify your password to continue")


@router.get("/care-mw/demo")
def care_demo(s=admin):
    from app.care_demo import report

    return report()


@router.post("/care-mw/analyze")
def care_scan(s=admin, store=store_dep):
    return run_care_scan(store.db)


def run_care_scan(db):
    """Store one review item per actor and evidence snapshot, even across workers."""
    import hashlib
    import json
    from app.care_mw import scan

    now = utcnow()
    rows = list(scan(db, now))
    created = 0
    for row in rows:
        if not row["alert"]:
            continue
        snapshot = json.dumps(row, sort_keys=True, default=str)
        key = "care-" + hashlib.sha256(snapshot.encode()).hexdigest()
        row["audit_reference"] = key
        item = dict(
            actor_id=row["actor_id"],
            actor_public_id=row["actor_public_id"],
            actor_role=row["actor_role"],
            created_at=now,
            risk_score=row["score"],
            risk_level=row["level"],
            detection_source="CARE-MW",
            features=row["windows"]["24"]["features"],
            care_windows=row["windows"],
            explanation=[dict(label=x) for x in row["reasons"]],
            narrative="; ".join(row["reasons"]),
            audit_reference=key,
            event_type="CUMULATIVE_ACCESS_RISK",
            affected_resource="Chart access",
            severity=row["level"],
            title="CARE-MW access review",
            summary="; ".join(row["reasons"]),
            response="REVIEW",
            acknowledged_at=None,
        )
        db.assessments.update_one({"_id": key}, {"$setOnInsert": item}, upsert=True)
        result = db.alerts.update_one({"_id": key}, {"$setOnInsert": item}, upsert=True)
        created += int(result.upserted_id is not None)
        db.incidents.update_one(
            {"_id": key},
            {"$setOnInsert": dict(item, incident_ref=key[:17], status="Open")},
            upsert=True,
        )
    summary = dict(
        scanned_at=now,
        staff=len(rows),
        flagged=sum(r["alert"] for r in rows),
        latest_event=max((r["latest_event"] for r in rows), default=None),
    )
    db.settings.update_one({"_id": "care_latest"}, {"$set": summary}, upsert=True)
    return dict(algorithm="CARE-MW", new_alerts=created, actors=rows)


@router.get("/care-mw/live")
def live_review(s=admin, store=store_dep):
    import os

    db = store.db
    summary = db.settings.find_one({"_id": "care_latest"}, {"_id": 0}) or {}
    interval = os.getenv("CARE_MW_INTERVAL_MINUTES")
    recent = list(
        db.security_events.find(
            {"event_type": {"$in": ["CHART_ACCESS", "ACCESS_DENIED"]}},
            {
                "actor_id": 1,
                "created_at": 1,
                "basis": 1,
                "event_type": 1,
                "synthetic": 1,
            },
        )
        .sort("created_at", -1)
        .limit(5)
    )
    staff = {
        u["_id"]: u.get("user_id")
        for u in db.users.find(
            {"_id": {"$in": [e["actor_id"] for e in recent]}}, {"user_id": 1}
        )
    }
    for e in recent:
        e.pop("_id", None)
        e["staff_id"] = staff.get(e.pop("actor_id"))
    return dict(
        **summary,
        interval_seconds=5 if interval is None else int(interval) * 60,
        events=recent,
        records=db.records.count_documents({}) + db.observations.count_documents({}),
        archived=db.legacy_archive.count_documents({}),
        imported=db.records.count_documents(
            {"migration_source": "quantumcare-postgres-v1"}
        )
        + db.observations.count_documents(
            {"migration_source": "quantumcare-postgres-v1"}
        ),
        patients=db.users.count_documents({"role": "Patient"}),
        reports=db.lab_orders.count_documents({"report": {"$type": "object"}}),
    )
