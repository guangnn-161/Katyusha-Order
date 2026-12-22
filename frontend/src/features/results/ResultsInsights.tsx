import { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { api } from "../../lib/api";
import { AlphaCell } from "../../lib/AlphaCell";
import { useToast } from "../../lib/toast";
import { useResearch } from "../../lib/store";
import type { LabInput } from "../generate/researchDraft";

// Learning loop panels: the morning report since the last visit, what the evidence says this week,
// and a correlation-aware submission shortlist. All read-only summaries of the user's own results.
const VISIT_KEY = "ace2:results:last-visit";
const pct = (x: any) => `${Math.round(100 * Number(x || 0))}%`;
const n2 = (x: any) => (x == null || x === "" ? "—" : Number(x).toFixed(2));

export function ResultsInsights({ onCheck, busy }: { onCheck: (ids: string[]) => void; busy: string }) {
  const R = useResearch();
  const nav = useNavigate();
  const { toast } = useToast();
  const [tab, setTab] = useState<"" | "report" | "learned" | "shortlist">("");
  const [since] = useState(() => { try { return Number(localStorage.getItem(VISIT_KEY) || 0); } catch { return 0; } });
  const [report, setReport] = useState<any>(null), [learned, setLearned] = useState<any>(null), [short, setShort] = useState<any>(null);
  const [days, setDays] = useState(7);

  useEffect(() => {
    if (since) api.get<any>(`/insights/report?since=${since}`).then((d) => { if (!d.error) { setReport(d); if (d.simulations) setTab((t) => t || "report"); } });
    const mark = () => { try { localStorage.setItem(VISIT_KEY, String(Date.now() / 1000)); } catch { /* optional */ } };
    return mark;   // mark the visit when leaving, so the report covers everything since the last time it was read
  }, [since]);
  useEffect(() => { if (tab === "learned") api.get<any>(`/insights/learned?days=${days}`).then((d) => !d.error && setLearned(d)); }, [tab, days]);
  useEffect(() => { if (tab === "shortlist") api.get<any>("/insights/shortlist?n=25").then((d) => !d.error && setShort(d)); }, [tab, busy]);

  function sendToLab(text: string) {
    toast("Hypothesis loaded into Alpha Lab.", "ok");
    nav("/generate", { state: { labInput: {
      account: R.accountKey, market: R.ctx, source: "Results Insights", prompt: text,
    } satisfies LabInput } });
  }

  const tabs: [typeof tab, string][] = [["report", since ? `Since last visit${report?.simulations ? ` · ${report.simulations}` : ""}` : "Since last visit"], ["learned", "What we learned"], ["shortlist", "Submission shortlist"]];
  return <div className="ra-insights">
    <div className="ra-chips">{tabs.map(([id, label]) => <button key={id} className={tab === id ? "on" : ""} onClick={() => setTab(tab === id ? "" : id)}>{label}</button>)}</div>
    {tab === "report" ? <div className="ra-panel">{!since ? <span className="mut">This is your first visit; the next one will summarise everything that ran in between (overnight queues included).</span>
      : !report ? <span className="mut">Loading…</span>
      : <>
        <b>{report.simulations} simulation{report.simulations === 1 ? "" : "s"} since {new Date(since * 1000).toLocaleString()} · {report.passed} passed ({pct(report.pass_rate)}) · {report.invert_leads} invert lead{report.invert_leads === 1 ? "" : "s"}</b>
        {report.common_failures?.length ? <span className="mut">Most common failures: {report.common_failures.map((f: any) => `${f.reason} ×${f.count}`).join(" · ")}</span> : null}
        {report.is_test_failures?.length ? <span className="mut">Failed IS tests per measured result · {report.is_test_failures.map((f: any) => `${f.failed} failed on ${f.count} results`).join(" · ")}</span> : null}
        <Top rows={report.top} />
      </>}</div> : null}
    {tab === "learned" ? <div className="ra-panel">{!learned ? <span className="mut">Loading…</span> : <>
      <div className="ra-panel-head"><b>Last {learned.days} days: {learned.this_period.simulations} simulations, {pct(learned.this_period.pass_rate)} pass rate</b>
        <span className="mut">previous {learned.days} days: {learned.previous_period.simulations}, {pct(learned.previous_period.pass_rate)}</span>
        <select value={days} onChange={(e) => setDays(Number(e.target.value))}><option value={7}>7 days</option><option value={14}>14 days</option><option value={30}>30 days</option></select></div>
      <div className="ra-learn-grid">
        <div><h4>Operators working</h4>{learned.operators_working.length ? learned.operators_working.map((o: any) => <div key={o.op}><code>{o.op}</code> <span className="good">{o.lift.toFixed(1)}×</span> <small>{pct(o.pass_rate)} of {o.n}</small></div>) : <small className="mut">Needs at least 5 results per operator.</small>}</div>
        <div><h4>Operators not working</h4>{learned.operators_not_working.length ? learned.operators_not_working.map((o: any) => <div key={o.op}><code>{o.op}</code> <span className="bad">{o.lift.toFixed(1)}×</span> <small>{pct(o.pass_rate)} of {o.n}</small></div>) : <small className="mut">Nothing clearly underperforming.</small>}</div>
        <div><h4>Fields working</h4>{learned.fields_working.length ? learned.fields_working.map((f: any) => <div key={f.field_id}><code>{f.field_id}</code> <small>{f.passes}/{f.n} passed</small></div>) : <small className="mut">Not enough field evidence yet.</small>}</div>
        <div><h4>Best settings</h4>{learned.best_settings.length ? learned.best_settings.map((s: any) => <div key={`${s.region}${s.delay}`}>{s.region} D{s.delay}: <b>{s.universe} / {s.neutralization}</b> <small>{pct(s.pass_rate)} vs {pct(s.baseline)} · {s.evidence} runs</small></div>) : <small className="mut">No results in this period.</small>}</div>
      </div>
      <h4>Next hypotheses</h4>
      {learned.next_hypotheses.length ? learned.next_hypotheses.map((h: string, i: number) => <div key={i} className="ra-hyp"><span>{h}</span><button className="btn sm" onClick={() => sendToLab(h)}>Send to Alpha Lab →</button></div>) : <small className="mut">Run more simulations to generate hypotheses.</small>}
      <small className="mut">{learned.notice} Alpha Lab, AutoPilot and Template Studio already lean on the operators that are working.</small>
    </>}</div> : null}
    {tab === "shortlist" ? <div className="ra-panel">{!short ? <span className="mut">Loading…</span> : <>
      <div className="ra-panel-head"><b>{short.shortlist.length} of {short.candidates} passing alphas, one per idea, ranked by quality × uniqueness</b>
        {short.shortlist.some((s: any) => s.needs_evidence) ? <button className="btn sm" disabled={!!busy} onClick={() => onCheck(short.shortlist.filter((s: any) => s.needs_evidence).map((s: any) => s.alpha_id))}>{busy === "evidence" ? <><span className="spin" />Checking…</> : `Check evidence (${short.shortlist.filter((s: any) => s.needs_evidence).length} unknown)`}</button> : null}</div>
      {short.shortlist.length ? <table className="ra-short"><thead><tr><th>#</th><th>Alpha</th><th>Sharpe</th><th>Fitness</th><th>Self corr</th><th>Quality</th><th>Uniqueness</th><th>Score</th></tr></thead><tbody>
        {short.shortlist.map((s: any, i: number) => <tr key={s.alpha_id}><td>{i + 1}</td><td><b>{s.alpha_id}</b> <small>{s.region} D{s.delay} · {s.universe}</small><AlphaCell expr={s.expression} max={60} /></td><td>{n2(s.sharpe)}</td><td>{n2(s.fitness)}</td><td className={s.self_corr == null ? "warn" : s.self_corr > .7 ? "bad" : "good"}>{s.self_corr == null ? "unknown" : n2(s.self_corr)}</td><td>{n2(s.quality)}</td><td>{s.uniqueness == null ? "—" : n2(s.uniqueness)}</td><td><b>{n2(s.score)}</b></td></tr>)}
      </tbody></table> : <small className="mut">No passing alphas yet.</small>}
      <small className="mut">{short.notice}</small>
    </>}</div> : null}
  </div>;
}

function Top({ rows }: { rows: any[] }) {
  if (!rows?.length) return null;
  return <div className="ra-top">{rows.map((r) => <div key={r.alpha_id || r.expression}><b className={r.passed ? "good" : r.invert ? "warn" : ""}>{n2(r.sharpe)}</b> <small>{r.alpha_id} · {r.region} D{r.delay}</small><AlphaCell expr={r.expression} max={70} /></div>)}</div>;
}
