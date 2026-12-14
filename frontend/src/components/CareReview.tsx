"use client";

import { useState } from "react";
import { careRequest } from "@/lib/session";

type Risk = { score: number; threshold: number; alert: boolean; reasons: string[] };
type Replay = {
  days: (Risk & { day: number; baseline: number; denied: number })[];
  metrics: Record<string, { tp: number; attacks: number; fp: number; benign: number }>;
};
type Scan = {
  new_alerts: number;
  actors: (Risk & { actor_public_id: string; actor_role: string })[];
};

export default function CareReview({ refresh }: { refresh: () => Promise<void> }) {
  const [demo, setDemo] = useState<Replay>();
  const [scan, setScan] = useState<Scan>();
  const [index, setIndex] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const day = demo?.days[index];

  async function run(action: "demo" | "analyze") {
    setBusy(true);
    setError("");
    setDemo(undefined);
    setScan(undefined);
    try {
      const result = await careRequest(action);
      if (action === "demo") {
        setIndex(0);
        setDemo(result);
      } else {
        setScan(result);
        await refresh();
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : "Unable to load CARE-MW.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="rounded-2xl border border-teal-200 bg-white p-5 space-y-4 text-sm text-slate-700">
      <div>
        <h2 className="text-lg font-bold text-slate-900">CARE-MW · Chart access review</h2>
        <p>Compare activity over 1 hour, 24 hours and 21 days. Repeated denials across unrelated patient charts raise the review score.</p>
      </div>
      <div className="flex flex-wrap gap-3">
        <a className="rounded-lg border border-teal-700 text-teal-800 px-4 py-2" href="/care-mw.html" target="_blank" rel="noopener noreferrer">Standalone replay ↗</a>
        <button disabled={busy} className="rounded-lg bg-teal-700 text-white px-4 py-2 disabled:opacity-50" onClick={() => run("demo")}>Open synthetic demo</button>
        <button disabled={busy} className="rounded-lg border border-slate-300 px-4 py-2 disabled:opacity-50" onClick={() => run("analyze")}>Scan live events and save alerts</button>
      </div>
      {busy && <p role="status">Loading review…</p>}
      {error && <p role="alert" className="text-rose-700">{error}</p>}
      {demo && day && (
        <div className="rounded-xl bg-slate-50 p-4 space-y-3">
          <p className="font-bold">Fictional doctor · Day {day.day} of {demo.days.length}</p>
          <p>The doctor opens an assigned chart daily and tries an unrelated chart every other day. The access policy denies each unrelated request. This replay saves no alerts.</p>
          <input className="w-full accent-teal-700" aria-label="Replay day" type="range" min={1} max={demo.days.length} value={index+1} onChange={e => setIndex(Number(e.target.value)-1)} />
          <button className="font-semibold text-teal-800 underline" onClick={() => setIndex(Math.max(0,demo.days.findIndex(d => d.alert)))}>Jump to first alert</button>
          <div aria-live="polite">
            <p className={day.alert ? "text-rose-700 font-bold" : "text-teal-800 font-bold"}>{day.alert ? "Review triggered" : "Below threshold"} · {day.score} points · Threshold {day.threshold}</p>
            <p>{day.denied} denied requests so far · Daily score {day.baseline.toFixed(2)}</p>
            <p>{day.reasons.join(" · ")}</p>
          </div>
          <table className="w-full text-left text-xs sm:text-sm">
            <caption className="text-left py-2 font-semibold">Separate synthetic evaluation across 50 histories</caption>
            <thead><tr><th>Method</th><th>Detected</th><th>False alerts</th></tr></thead>
            <tbody>{Object.entries(demo.metrics).map(([name,m]) => (
              <tr key={name} className={name === "CARE-MW" ? "font-bold text-teal-800" : ""}>
                <td className="py-1">{name}</td><td>{m.tp}/{m.attacks}</td><td>{m.fp}/{m.benign}</td>
              </tr>
            ))}</tbody>
          </table>
        </div>
      )}
      {scan && <div role="status">
        <p className="font-bold">Live review · {scan.actors.length} staff accounts scanned · {scan.new_alerts} new alerts</p>
        {scan.actors.filter(a => a.alert).map(a => <p key={a.actor_public_id}>{a.actor_role} {a.actor_public_id} · {a.score} points · {a.reasons.join(" · ")}</p>)}
      </div>}
    </section>
  );
}
