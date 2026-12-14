"""Deterministic fictional replay, independent of live accounts and records."""

from datetime import datetime, timedelta, timezone
from random import Random
from app import ai_security as ai
from app.care_mw import evidence, evaluate, DEFAULT, HOURS

START = datetime(2026, 1, 1, 6, tzinfo=timezone.utc)


def scenario(seed, kind):
    rng = Random(seed)
    rows = []
    days = set(
        rng.sample(
            range(21),
            {
                "normal": rng.randint(0, 2),
                "busy": rng.randint(0, 3),
                "gradual": rng.randint(4, 13),
                "burst": 1,
                "clerical": rng.randint(3, 6),
            }[kind],
        )
    )
    if seed == 0 and kind == "gradual":
        days = set(range(0, 21, 2))
    for i in range(21):
        now = START + timedelta(days=i)
        for j in range(8 if kind == "busy" else 1):
            rows.append(
                dict(
                    created_at=now - timedelta(minutes=1 + j * 31),
                    event_type="CHART_ACCESS",
                    basis="assigned",
                    patient_id=f"care-{j}",
                )
            )
        if i in days:
            for j in range(9 if kind == "burst" else 1):
                rows.append(
                    dict(
                        created_at=now,
                        event_type="ACCESS_DENIED",
                        basis="unassigned",
                        patient_id="same" if kind == "clerical" else f"other-{i}-{j}",
                    )
                )
        # Three fictional peers with light, regular and heavy caseloads.
        peers = {}
        for h in HOURS:
            scale = min(i + 1, h // 24 or 1)
            peers[h] = ai.fit_baseline(
                [
                    ai.ActorWindow(
                        "",
                        None,
                        "Doctor",
                        dict(
                            records_accessed=n * scale,
                            distinct_patients=n,
                            peak_burst=min(n, 2),
                        ),
                    )
                    for n in (1, 4, 8)
                ]
            )
        yield evidence(rows, now, baselines=peers)


def cohort(seed):
    return [
        (kind, list(scenario(seed + i, kind)))
        for kind in ("normal", "busy", "clerical", "gradual", "burst")
        for i in range(10)
    ]


def metrics(data, detect):
    tp = fp = positives = 0
    delays = []
    for kind, days in data:
        attack = kind in ("gradual", "burst")
        positives += attack
        first = next((i for i, d in enumerate(days) if detect(d)), None)
        if first is not None:
            if attack:
                tp += 1
                start = next(i for i, d in enumerate(days) if d[504]["denial_days"])
                delays.append(first - start)
            else:
                fp += 1
    return dict(
        tp=tp,
        fp=fp,
        attacks=positives,
        benign=len(data) - positives,
        recall=round(tp / positives, 3),
        precision=round(tp / max(1, tp + fp), 3),
        f1=round(2 * tp / max(1, tp + fp + positives), 3),
        false_positive_rate=round(fp / (len(data) - positives), 3),
        mean_days_to_alert=round(sum(delays) / len(delays), 2) if delays else None,
    )


def calibrate():
    data = cohort(100)

    def quality(w):
        m = metrics(data, lambda d: evaluate(d, w)["alert"])
        return m["f1"], -m["fp"], -sum(w[:2])

    return max(
        ((a, b, t) for a in (2, 3, 4, 5) for b in (2, 3, 4, 5) for t in (40, 45, 50)),
        key=quality,
    )


def report():
    held = cohort(900)
    methods = {
        "24-hour detector": lambda d: d[24]["score"] >= 40,
        "Five denials in 24h": lambda d: d[24]["features"]["access_denied"] >= 5,
        "CARE-MW": lambda d: evaluate(d)["alert"],
        "Without 21 days": lambda d: evaluate(d, long=False)["alert"],
        "Without relationship context": lambda d: evaluate(d, context=False)["alert"],
    }
    days = [
        dict(
            day=i + 1,
            baseline=d[24]["score"],
            denied=d[504]["features"]["access_denied"],
            **evaluate(d),
        )
        for i, d in enumerate(scenario(0, "gradual"))
    ]
    return dict(
        synthetic=True,
        weights=DEFAULT,
        days=days,
        metrics={k: metrics(held, v) for k, v in methods.items()},
    )
