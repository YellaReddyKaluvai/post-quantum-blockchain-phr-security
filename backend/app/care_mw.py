"""CARE-MW v1. Scores advise reviewers and never grant chart access."""

from collections import Counter, defaultdict
from datetime import timedelta
from app import ai_security as ai
from app.appointments import clinic_zone

HOURS = (1, 24, 504)
DEFAULT = (2, 2, 45)


def features(rows):
    zone = clinic_zone()
    counts = Counter(r["event_type"] for r in rows)
    return dict(
        records_accessed=counts["CHART_ACCESS"],
        distinct_patients=len(
            {
                r["patient_id"]
                for r in rows
                if r["event_type"] == "CHART_ACCESS" and r.get("patient_id")
            }
        ),
        failed_logins=counts["LOGIN_FAILED"] + counts["LOGIN_MFA_FAILED"],
        access_denied=counts["ACCESS_DENIED"],
        off_hours_ratio=sum(
            not 7 <= r["created_at"].astimezone(zone).hour < 20 for r in rows
        )
        / max(1, len(rows)),
        emergency_declarations=counts["EMERGENCY"],
        peak_burst=max(
            Counter(r["created_at"].strftime("%Y%m%d%H") for r in rows).values(),
            default=0,
        ),
    )


def evidence(events, now, role="Doctor", baselines=None):
    rows = [r for r in events if now - timedelta(hours=504) < r["created_at"] <= now]
    scores = {}
    zone = clinic_zone()
    for h in HOURS:
        subset = [r for r in rows if r["created_at"] > now - timedelta(hours=h)]
        denied = [r for r in subset if r["event_type"] == "ACCESS_DENIED"]
        missing = [r for r in denied if r.get("basis") in ("unassigned", "revoked")]
        window = ai.ActorWindow("", None, role, features(subset))
        baseline = (baselines or {}).get(h)
        score, _, reasons = ai.score(window, baseline) if baseline else (0, None, [])
        scores[h] = dict(
            score=score,
            features=window.features,
            signals=reasons[:3],
            role_samples=baseline.sample_count if baseline else 0,
            unrelated=len({r["patient_id"] for r in missing if r.get("patient_id")}),
            denial_days=len({r["created_at"].astimezone(zone).date() for r in denied}),
            contexts=dict(
                Counter(
                    r.get("basis", "unknown")
                    for r in subset
                    if r["event_type"] in ("ACCESS_DENIED", "CHART_ACCESS")
                )
            ),
        )
    return scores


def evaluate(scores, weights=DEFAULT, long=True, context=True):
    per_patient, per_day, threshold = weights
    hours = HOURS if long else HOURS[:2]
    peak = max(hours, key=lambda h: scores[h]["score"])
    last = scores[hours[-1]]
    relationship = min(35, per_patient * last["unrelated"]) if context else 0
    repetition = min(40, per_day * max(0, last["denial_days"] - 1))
    risk = round(min(100, scores[peak]["score"] + relationship + repetition), 2)
    reasons = [f"{x['label']} ({peak}h)" for x in scores[peak]["signals"]]
    if relationship:
        reasons.insert(
            0, f"{last['unrelated']} unrelated or revoked patient IDs (+{relationship})"
        )
    if repetition:
        reasons.insert(
            0, f"Denials on {last['denial_days']} clinic days (+{repetition})"
        )
    return dict(
        score=risk,
        threshold=threshold,
        alert=risk >= threshold,
        peak_hours=peak,
        level="HIGH" if risk >= 70 else "MEDIUM" if risk >= threshold else "LOW",
        reasons=reasons,
        context_points=relationship,
        repetition_points=repetition,
    )


def scan(db, now):
    start = now - timedelta(hours=504)
    grouped = defaultdict(list)
    for collection, actor, key in [
        ("security_events", "actor_id", "event_type"),
        ("auth_logs", "user_id", "action"),
        ("emergency", "requester_id", None),
    ]:
        for row in db[collection].find(
            {"created_at": {"$gt": start, "$lte": now}},
            {
                actor: 1,
                "created_at": 1,
                "basis": 1,
                "patient_id": 1,
                **({key: 1} if key else {}),
            },
        ):
            if row.get(actor):
                row["event_type"] = row[key] if key else "EMERGENCY"
                grouped[row[actor]].append(row)
    users = list(
        db.users.find({"_id": {"$in": list(grouped)}}, {"role": 1, "user_id": 1})
    )
    baselines = {}
    for h in HOURS:
        windows = []
        for u in users:
            rows = [
                r
                for r in grouped[u["_id"]]
                if r["created_at"] > now - timedelta(hours=h)
            ]
            if rows:
                windows.append(
                    ai.ActorWindow(
                        u["_id"], u.get("user_id"), u["role"], features(rows)
                    )
                )
        baselines[h] = ai.fit_role_baselines(windows)
    for u in users:
        if u["role"] not in ("Doctor", "Nurse", "Lab Technician"):
            continue
        rows = grouped[u["_id"]]
        peers = {
            h: b[u["role"]]
            for h, b in baselines.items()
            if u["role"] in b and b[u["role"]].sample_count >= 3
        }
        scores = evidence(rows, now, u["role"], peers)
        yield dict(
            actor_id=u["_id"],
            actor_public_id=u.get("user_id"),
            actor_role=u["role"],
            windows={str(h): v for h, v in scores.items()},
            latest_event=max(r["created_at"] for r in rows),
            **evaluate(scores),
        )
