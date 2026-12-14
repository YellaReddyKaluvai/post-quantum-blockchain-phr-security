from datetime import timedelta
from app.care_demo import START, calibrate, report
from app.care_mw import DEFAULT, evidence, evaluate


def test_context_and_window_boundaries():
    def event(days, basis="unassigned"):
        return dict(
            created_at=START - timedelta(days=days),
            patient_id=str(days),
            event_type="ACCESS_DENIED",
            basis=basis,
        )

    rows = [event(i) for i in range(22)] + [event(-1)]
    data = evidence(rows, START)
    assert data[504]["denial_days"] == 21
    assert data[24]["denial_days"] == 1
    assert evaluate(data)["alert"]
    assert not evaluate(data, long=False)["alert"]
    assert not evaluate(evidence([event(0)] * 20, START))["alert"]
    normal = [dict(event(i, "emergency"), event_type="CHART_ACCESS") for i in range(21)]
    assert evaluate(evidence(normal, START))["score"] == 0


def test_tuning_and_replay():
    assert calibrate() == DEFAULT
    result = report()
    assert not result["days"][0]["alert"]
    assert result["days"][-1]["alert"]
    assert result["metrics"]["CARE-MW"]["attacks"] == 20


def test_periodic_review_retries_and_stops(monkeypatch):
    import asyncio
    from app import mongo_main

    calls = []

    def scan(db):
        calls.append(db)
        if len(calls) == 1:
            raise RuntimeError("transient")

    async def check():
        async def wait(seconds):
            assert seconds == 300
            if len(calls) == 2:
                raise asyncio.CancelledError

        monkeypatch.setattr(mongo_main, "run_care_scan", scan)
        monkeypatch.setattr(asyncio, "sleep", wait)
        task = asyncio.create_task(mongo_main.monitor_care("test", 5))
        await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()
        assert calls == ["test", "test"]

    asyncio.run(check())
