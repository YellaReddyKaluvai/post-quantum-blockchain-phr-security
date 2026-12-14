"""Signed peer exchanges and versioned per-role federation rounds."""

import secrets
import time
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from pymongo.errors import DuplicateKeyError

from app import ai_security as ai
from app import federated_classifier as fl
from app import federation as fed
from app import schemas as models
from app.mongo_clinical import public, store_dep
from app.mongo_detection import admin, labels, selected, windows
from app.mongo_store import utcnow
from app.security import decrypt_data_strict, encrypt_data

router = APIRouter(prefix="/api")
LOCAL = "Local Hospital"


def state(db):
    db.rounds.update_one(
        {"_id": "open"},
        {"$setOnInsert": dict(number=1, updates=[], revision=0)},
        upsert=True,
    )
    return db.rounds.find_one({"_id": "open"})


def active_updates(db, r):
    active = {p["_id"]: p["generation"] for p in db.peers.find({"is_active": True})}
    return [x for x in r["updates"] if active.get(x["peer"]) == x["generation"]]


@router.post("/admin/federated/peers")
def register(body: models.RegisterPeerRequest, s=admin, store=store_dep):
    name = body.node_name.strip()
    if len(name) < 3 or name.casefold() == LOCAL.casefold():
        raise HTTPException(400, "Invalid node name")
    secret = secrets.token_hex(32)
    pid = str(uuid4())
    try:
        store.db.peers.insert_one(
            dict(
                _id=pid,
                node_name=name,
                contact_url=body.contact_url,
                is_active=True,
                submissions=0,
                generation=1,
                payload=encrypt_data(secret),
                created_at=utcnow(),
            )
        )
    except DuplicateKeyError:
        raise HTTPException(409, "Peer already registered") from None
    return dict(peer_id=pid, node_name=name, shared_secret=secret, delivered_once=True)


@router.get("/admin/federated/peers")
def peers(s=admin, store=store_dep):
    rows = [public(p) for p in store.db.peers.find()]
    return dict(
        peers=rows,
        total=len(rows),
        active_contributors=sum(p["submissions"] > 0 for p in rows),
    )


@router.post("/admin/federated/peers/{pid}/{action}")
def manage(pid: str, action: str, s=admin, store=store_dep):
    if action not in ("rotate-secret", "activate", "deactivate"):
        raise HTTPException(400, "Unknown action")
    secret = secrets.token_hex(32)
    fields = (
        dict(payload=encrypt_data(secret), secret_rotated_at=utcnow())
        if action == "rotate-secret"
        else dict(is_active=action == "activate")
    )
    row = store.db.peers.find_one_and_update(
        {"_id": pid}, {"$set": fields, "$inc": {"generation": 1}}
    )
    if not row:
        raise HTTPException(404, "Unknown peer")
    store.db.rounds.update_one(
        {"_id": "open"}, {"$pull": {"updates": {"peer": pid}}, "$inc": {"revision": 1}}
    )
    if action == "rotate-secret":
        return dict(
            node_name=row["node_name"], shared_secret=secret, delivered_once=True
        )
    return fields


def peer(db, name):
    p = db.peers.find_one({"node_name": name, "is_active": True})
    if not p:
        raise HTTPException(403, "Unknown or inactive peer")
    return p, decrypt_data_strict(p["payload"])


@router.post("/federated/submit")
def submit(body: models.PeerSubmissionRequest, store=store_dep):
    db = store.db
    p, key = peer(db, body.node_name)
    if abs(
        time.time() - body.timestamp
    ) > fed.MAX_CLOCK_SKEW_SECONDS or not ai.verify_parameters_signature(
        body.node_name,
        body.round_number,
        body.sample_count,
        body.parameters,
        key,
        body.signature,
        body.timestamp,
    ):
        raise HTTPException(401, "Expired or invalid signature")
    if not ai.sane_parameters(body.parameters):
        raise HTTPException(422, "Invalid model parameters")
    if (
        body.timestamp <= p.get("last_timestamp", 0)
        or body.round_number != state(db)["number"]
    ):
        raise HTTPException(409, "Replay or closed round")
    item = dict(
        peer=p["_id"],
        generation=p["generation"],
        name=p["node_name"],
        samples=body.sample_count,
        parameters=body.parameters,
    )
    result = db.rounds.update_one(
        {"_id": "open", "number": body.round_number, "updates.peer": {"$ne": p["_id"]}},
        {"$push": {"updates": item}, "$inc": {"revision": 1}},
    )
    if not result.matched_count:
        raise HTTPException(409, "Already submitted or round closed")
    db.peers.update_one(
        {"_id": p["_id"]},
        {
            "$max": {"last_timestamp": body.timestamp},
            "$set": {"last_submission_at": utcnow()},
            "$inc": {"submissions": 1},
        },
    )
    return dict(
        status="accepted", round_number=body.round_number, node_name=p["node_name"]
    )


@router.get("/federated/round-state")
@router.get("/federated/global-model")
def pull(request: Request, store=store_dep):
    purpose = request.url.path.split("/")[-1]
    name, ts, sig = [
        request.headers.get("X-Federation-" + x, "")
        for x in ("Node", "Timestamp", "Signature")
    ]
    _, key = peer(store.db, name)
    if not fed.verify_request_signature(name, ts, purpose, key, sig):
        raise HTTPException(401, "Invalid signature")
    r = state(store.db)
    if not r.get("latest") and purpose == "global-model":
        raise HTTPException(404, "No completed model")
    result = dict(
        r.get("latest")
        or dict(
            round_number=0,
            parameters=None,
            real_nodes=0,
            contributing_nodes=0,
            total_samples=0,
        )
    )
    result["open_round"] = r["number"]
    result["signature"] = fed.model_signature(name, int(ts), result, key)
    return result


def fit(db, base):
    rows = windows(db, 168)
    if not rows:
        raise HTTPException(409, "No recent local activity to train on")
    examples = labels(db)
    clf = None
    if fl.trainable(examples):
        if fed.dp_epsilon() is not None:
            raise HTTPException(
                409,
                "Private classifier release requires a configured privacy accountant",
            )
        init = fl.Classifier.from_parameters(base) if fl.sane_classifier(base) else None
        clf = fl.privatize(fl.train(examples, init), init)[0].to_parameters()
    return len(rows), ai.role_parameters(ai.fit_role_baselines(rows), clf)


def save_model(db, model, source):
    evaluation = fed.evaluate_parameters(
        model["parameters"], windows(db, 168), labels(db)
    )
    doc = dict(
        _id=str(uuid4()),
        hub_url=source,
        hub_round=model["round_number"],
        parameters=model["parameters"],
        pulled_at=utcnow(),
        evaluation=evaluation,
        adopted=evaluation["adopt"],
        real_nodes=model["real_nodes"],
    )
    db.models.insert_one(doc)
    if doc["adopted"]:
        db.settings.update_one(
            {"_id": "active_model"}, {"$set": {"model_id": doc["_id"]}}, upsert=True
        )
    return public(doc)


@router.post("/admin/security/federated/round")
def run(s=admin, store=store_dep):
    db = store.db
    r = state(db)
    updates = active_updates(db, r)
    if len(updates) < fed.minimum_peers():
        raise HTTPException(409, "Waiting for fresh participant updates")
    previous = (r.get("latest") or {}).get("parameters", {}).get("classifier")
    samples, params = fit(db, previous)
    nodes = [(LOCAL, samples, params)] + [
        (u["name"], u["samples"], u["parameters"]) for u in updates
    ]
    report = {}
    agg = ai.federated_average_roles(nodes, report)
    classifiers = [
        (n, fl.Classifier.from_parameters(p["classifier"]))
        for n, _, p in nodes
        if fl.sane_classifier(p.get("classifier"))
    ]
    if len(classifiers) >= 2:
        clf, report["classifier"] = fl.aggregate(
            classifiers, (previous or {}).get("rounds", 0)
        )
        if clf:
            agg["classifier"] = clf.to_parameters()
    if not ai.sane_parameters(agg):
        raise HTTPException(409, "Aggregation failed validation")
    model = dict(
        round_number=r["number"],
        parameters=agg,
        real_nodes=len(nodes),
        contributing_nodes=len(nodes),
        total_samples=sum(n for _, n, _ in nodes),
        aggregation="FedAvg, per role",
    )
    summary = [dict(name=n, samples=c, simulated=False) for n, c, _ in nodes]
    if not db.rounds.update_one(
        {"_id": "open", "revision": r["revision"]},
        {
            "$inc": {"revision": 1, "number": 1},
            "$set": dict(
                updates=[], latest=model, nodes=summary, aggregation_report=report
            ),
        },
    ).matched_count:
        raise HTTPException(409, "Participants changed. Retry the round.")
    saved = save_model(db, model, LOCAL)
    return dict(
        **model,
        round=model["round_number"],
        nodes=summary,
        adopted=saved["adopted"],
        evaluation=saved["evaluation"],
    )


@router.get("/admin/security/federated/status")
def status(s=admin, store=store_dep):
    r = state(store.db)
    m = r.get("latest", {})
    used = selected(store.db)
    pending = len(active_updates(store.db, r))
    return dict(
        require_fresh_updates=True,
        ready_for_round=pending >= fed.minimum_peers(),
        rounds_completed=r["number"] - 1,
        latest_round=m.get("round_number"),
        open_round=r["number"],
        real_nodes=m.get("real_nodes", 0),
        simulated_nodes=0,
        nodes=r.get("nodes", []),
        global_model=m.get("parameters"),
        pending_peer_submissions=pending,
        required_peer_submissions=fed.minimum_peers(),
        detection_baseline=f"Round {used['hub_round']}" if used else "local",
        aggregation="FedAvg, per role",
        status="LIVE_FEDERATION" if m or used else "NOT_YET_RUN",
        aggregation_report=r.get("aggregation_report"),
    )


@router.get("/admin/federated/models")
def listing(s=admin, store=store_dep):
    current = selected(store.db)
    return {
        "models": [
            dict(**public(r), active=r["_id"] == current.get("_id"))
            for r in store.db.models.find().sort("pulled_at", -1)
        ]
    }


@router.post("/admin/federated/models/{mid}/activate")
def activate(mid: str, s=admin, store=store_dep):
    if not store.db.models.find_one({"_id": mid, "adopted": True}):
        raise HTTPException(409, "Model has not passed evaluation")
    store.db.settings.update_one(
        {"_id": "active_model"}, {"$set": {"model_id": mid}}, upsert=True
    )
    return {"status": "success"}


@router.post("/admin/federated/models/deactivate")
def deactivate(s=admin, store=store_dep):
    store.db.settings.delete_one({"_id": "active_model"})
    return {"status": "success"}


@router.get("/admin/federated/classifier")
def classifier(s=admin, store=store_dep):
    db = store.db
    data = labels(db)
    held = labels(db, validation=True)
    positives = sum(y for _, y in data)
    local = fl.train(data) if fl.trainable(data) else None
    current = selected(db)
    latest = db.models.find_one({}, sort=[("pulled_at", -1)]) or {}

    def extract(row):
        raw = (row.get("parameters") or {}).get("classifier")
        return fl.Classifier.from_parameters(raw) if fl.sane_classifier(raw) else None

    active = extract(current)
    candidate = extract(latest)

    def metrics(model):
        return fl.evaluate(model, held) if model and held else None

    label = (
        f"Federated round {current['hub_round']}" if active else "Role anomaly scores"
    )
    return dict(
        training_examples=len(data),
        trainable=local is not None,
        classifier=active.to_parameters() if active else None,
        labels=dict(total=len(data), threats=positives, benign=len(data) - positives),
        needs=dict(labels=fl.MIN_TRAINING_LABELS, per_class=fl.MIN_PER_CLASS),
        local_fit=fl.evaluate(local, data) if local else None,
        in_use=dict(
            label=label,
            rounds=active.rounds,
            nodes=active.nodes,
            samples=active.samples,
        )
        if active
        else None,
        privacy=dict(
            clip=fl.DEFAULT_CLIP,
            dp_epsilon=None,
            note="Classifier release paused pending privacy accounting."
            if fed.dp_epsilon() is not None
            else "No differential privacy noise applied.",
        ),
        validation=dict(
            available=bool(held),
            examples=len(held),
            training_examples=len(data),
            local=metrics(local),
            candidate=metrics(candidate),
            candidate_round=latest.get("hub_round"),
            in_use=metrics(active),
            model=label,
            note="Reserved incident labels stay local and are excluded from training."
            if held
            else "Reserve labeled incidents when closing them to compare models here.",
        ),
    )


def config(db):
    env = fed.settings()
    if env["source"] == "environment":
        return env
    row = db.settings.find_one({"_id": "participation"})
    if row:
        return dict(
            hub_url=row["hub_url"],
            node_name=row["node_name"],
            secret=decrypt_data_strict(row["payload"]),
            source="database",
        )
    return dict(hub_url=None, node_name=None, secret=None, source=None)


@router.get("/admin/federated/participation")
def participation(s=admin, store=store_dep):
    cfg = config(store.db)
    ready = bool(cfg.pop("secret"))
    return dict(
        **cfg,
        configured=ready,
        secret_set=ready,
        transport_warning=fed.transport_warning(cfg["hub_url"]),
    )


@router.put("/admin/federated/participation")
def join(body: models.FederationParticipationRequest, s=admin, store=store_dep):
    from urllib.parse import urlsplit

    url = body.hub_url.rstrip("/")
    parsed = urlsplit(url)
    if (
        not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or fed.transport_warning(url)
    ):
        raise HTTPException(400, "Use an HTTPS hub URL or local development server")
    if config(store.db)["source"] == "environment":
        raise HTTPException(409, "Environment configuration takes priority")
    store.db.settings.replace_one(
        {"_id": "participation"},
        dict(
            hub_url=url,
            node_name=body.node_name,
            payload=encrypt_data(body.shared_secret),
            updated_at=utcnow(),
        ),
        upsert=True,
    )
    return participation(s, store)


@router.delete("/admin/federated/participation")
def leave(s=admin, store=store_dep):
    if config(store.db)["source"] == "environment":
        raise HTTPException(409, "Environment configuration takes priority")
    store.db.settings.delete_one({"_id": "participation"})
    deactivate(s, store)
    return {"status": "success"}


def exchange(cfg, purpose, body=None):
    import httpx

    name = cfg["node_name"]
    if not name:
        raise HTTPException(409, "Join a federation first")
    ts = int(time.time())
    headers = {
        "X-Federation-Node": name,
        "X-Federation-Timestamp": str(ts),
        "X-Federation-Signature": fed.request_signature(
            name, ts, purpose, cfg["secret"]
        ),
    }
    try:
        r = httpx.request(
            "POST" if body else "GET",
            cfg["hub_url"] + "/api/federated/" + purpose,
            headers=headers,
            json=body,
            timeout=25,
            follow_redirects=False,
        )
        r.raise_for_status()
        result = r.json()
    except httpx.HTTPStatusError as exc:
        raise HTTPException(
            409 if exc.response.status_code == 409 else 502, "Hub rejected request"
        ) from None
    except (httpx.HTTPError, ValueError):
        raise HTTPException(502, "Federation hub unavailable") from None
    if not body:
        if not isinstance(result, dict) or not fed.verify_model_signature(
            name, ts, result, cfg["secret"]
        ):
            raise HTTPException(502, "Invalid hub signature")
        if result.get("round_number") != 0 and not ai.sane_parameters(
            result.get("parameters")
        ):
            raise HTTPException(502, "Invalid global parameters")
    return result


@router.post("/admin/federated/hub/submit")
def train_submit(s=admin, store=store_dep):
    cfg = config(store.db)
    model = exchange(cfg, "round-state")
    count, params = fit(store.db, (model.get("parameters") or {}).get("classifier"))
    ts = int(time.time())
    signature = ai.parameters_signature(
        cfg["node_name"], model["open_round"], count, params, cfg["secret"], ts
    )
    receipt = exchange(
        cfg,
        "submit",
        dict(
            node_name=cfg["node_name"],
            round_number=model["open_round"],
            sample_count=count,
            parameters=params,
            signature=signature,
            timestamp=ts,
        ),
    )

    trained = params.get("classifier")
    return dict(
        **receipt,
        roles=sorted(params["roles"]),
        classifier=dict(
            trained=bool(trained),
            labels=trained["samples"] if trained else 0,
            note=""
            if trained
            else "More labeled incidents are needed for classifier training.",
        ),
    )


@router.post("/admin/federated/hub/pull")
def evaluate(s=admin, store=store_dep):
    cfg = config(store.db)
    model = exchange(cfg, "global-model")
    if model.get("real_nodes", 0) < 2:
        raise HTTPException(409, "Insufficient participants")
    saved = save_model(store.db, model, cfg["hub_url"])
    outcome = (
        "activated" if saved["adopted"] else "kept inactive after local evaluation"
    )
    return dict(**saved, note=f"Hub round {saved['hub_round']} was {outcome}.")


@router.post("/admin/federated/peers/{pid}/rotate-secret")
def rotate_peer(pid: str, s=admin, store=store_dep):
    return manage(pid, "rotate-secret", s, store)
