# CARE-MW guide demo

Consent-Aware Risk Evaluation across Multiple Windows helps administrators spot repeated attempts to open unrelated charts. The project contribution is combining time windows with care relationships. Establishing research novelty would require a literature comparison.

## Show the guide

From backend, run `PYTHONPATH=. python demo/care_replay.py` in the project environment. Open QuantumCare-CARE-MW.html offline. Select **Play replay**, then **Jump to first alert**.

> This fictional doctor opens an assigned chart every day. Every other day, they also try to open an unrelated chart. The access policy refuses each attempt immediately. A daily check sees very little activity, but by day 11 we have six different unrelated patients across six days. CARE-MW connects those events and raises an administrator review. The administrator can inspect the reasons before taking action.

The strongest role-relative score is 30.61. Six distinct unrelated patients add 12 points and five additional denial days add 10. The total is 52.61, above the 45-point threshold. The score is a review priority, not a probability of misconduct.

## Calculation and evidence

The backend reads security events, authentication logs and emergency declarations from MongoDB. Each 1-hour, 24-hour and 21-day window measures chart reads, distinct patients, login failures, denials, off-hours activity, emergency declarations and peak hourly activity. A window needs three active samples for that role to calculate its baseline. Smaller groups rely on context and repetition alone.

Add the following to the strongest window score and cap the result at 100.

- Two points per distinct patient with an unassigned or revoked denial in 21 days, capped at 35.
- Two points for each clinic day with a denial after the first such day, capped at 40.

Scores from 45 trigger review and scores from 70 are high risk. The MongoDB scan uses the existing role anomaly scorer. It does not require a federated model. Coverage depends on the events recorded by each portal.

## Run with MongoDB

- With an administrator session, GET `/api/admin/security/care-mw/demo` returns the fictional replay without writing patient data.
- POST `/api/admin/security/care-mw/analyze` scans live events. The existing admin security analysis also invokes it. Each flagged snapshot produces an assessment, alert and incident. Rescanning unchanged evidence preserves acknowledgement.
- To run periodically, set `CARE_MW_INTERVAL_MINUTES=15` on one API worker and restart. Each enabled worker scans at startup and waits 15 minutes after each scan. Zero disables automatic scans. With the variable unset, a running process checks for new events every five seconds and refreshes rolling windows about every 15 minutes.

## Evaluation limits

The simulation uses synthetic peers and 50 calibration histories. On 50 separate fictional histories generated with the same scenario rules, CARE-MW flagged 18 of 20 suspicious histories and 0 of 30 benign ones. The daily anomaly baseline flagged 10 of 20. The small simulation cannot establish real hospital performance. Test on representative events before relying on the thresholds.

## Review and evaluate an incident

In Admin > AI Security, open an incident and choose Close with resolution. Record the investigation result. A confirmed threat or false positive becomes a local training example by default. Select **Reserve this incident for local evaluation only** before closing to exclude that label from training and model selection. Closed verdicts are final. Inconclusive reviews contribute to neither set.

The classifier needs at least six training examples with at least two of each class. The dashboard compares a locally fitted model, the most recently evaluated global candidate and the active classifier on the same reserved examples. An absent metric can mean there is no eligible model or its denominator is zero. Scores on a small, manually selected sample do not estimate deployment performance. The partition separates incident labels only. Related events from the same staff member can still occur in both sets, and operational role baselines continue to use event logs.
