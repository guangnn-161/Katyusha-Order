import { TransferToCampaign } from "../ops_center/campaigns/TransferToCampaign";
import { ActionDialog, ExecutionFacts, ExecutionScope } from "../ExecutionWorkspace";
import { WorkspaceHeading } from "../ReviewWorkspace";
import { useEffect, useState, useRef } from "react";
import { useNavigate } from "react-router-dom";
import { api } from "../../lib/api";
import { useResearch } from "../../lib/store";
import { usePersistentState } from "../../lib/persist";
import { useToast } from "../../lib/toast";
import "./forge.css";
import { NumberInput } from "../../lib/NumberInput";

type Any = any;

type PhaseKey = "planning" | "stage1" | "stage2" | "complete";

const BUDGET_PRESETS = [60, 120, 250, 500];
const OP_PRESETS = [2, 4, 6, 8];
const CONCURRENCY_PRESETS = [3, 4, 5, 6, 7, 8];

function phaseInfo(raw: string): { key: PhaseKey; title: string; detail: string } {
  const p = String(raw || "planning").toLowerCase();
  if (p === "complete" || p === "done") return { key: "complete", title: "Complete", detail: "Candidates ranked" };
  if (p.includes("stage2") || p.includes("robust")) return { key: "stage2", title: "Stage 2", detail: "Robustness validation" };
  if (p.includes("stage1") || p.includes("screen")) return { key: "stage1", title: "Stage 1", detail: "BRAIN screening" };
  return { key: "planning", title: "Planning", detail: "Building valid candidates" };
}

function pct(done: number, total: number) {
  if (!total) return 0;
  return Math.max(0, Math.min(100, (done / total) * 100));
}

export function AutoPilot() {
  const R = useResearch();
  const nav = useNavigate();
  const mounted = useRef(true);
  const pollEpoch = useRef(0);
  useEffect(() => { mounted.current=true; return () => { mounted.current=false; pollEpoch.current++; }; }, []);
  const [seed,setSeed] = usePersistentState("forge:seed",731);
  const [configBudget,setConfigBudget] = usePersistentState("forge:config-budget",0);
  const [holdout,setHoldout] = usePersistentState("forge:holdout:v3",3);
  const [verify,setVerify] = usePersistentState("forge:verify",false);
  const [aiReview,setAiReview] = usePersistentState("forge:ai-review",false);
  const [runId,setRunId] = usePersistentState("forge:run-id","");
  const [history,setHistory] = useState<Any[]>([]);
  const [ledger,setLedger] = useState<Any>(null);
  const [page,setPage] = useState(0);
  const [resultPage,setResultPage] = useState(0);
  const [filter,setFilter] = useState("");
  async function reloadHistory() { const d=await api.get<Any>("/forge/runs"); if(mounted.current)setHistory(d.runs||[]); }
  useEffect(()=>{void reloadHistory();},[]);
  useEffect(()=>{
    if(!runId) return;
    let alive=true;
    let timer: number | undefined;
    async function load(){
      try {
        const snapshot=await api.get<Any>(`/forge/runs/${runId}/result`);
        if(!alive) return;
        if(snapshot.result)setResult(snapshot.result);
        const d=await api.get<Any>(`/forge/runs/${runId}/ledger?offset=${page*50}&limit=50`);
        if(alive)setLedger(d);
      } finally {
        // Slow responses must not accumulate another pair of requests every four seconds.
        if(alive)timer=window.setTimeout(()=>void load().catch(()=>{}),4000);
      }
    }
    void load().catch(()=>{});
    return ()=>{alive=false;window.clearTimeout(timer);};
  },[runId,page]);
  async function resumeRun(id:string) {
    setBusy(true);setRunId(id);setPage(0);setResult(null);
    const d=await api.post<Any>(`/forge/runs/${id}/resume`);
    if(d.error){setBusy(false);return toastErr(d.error);}
    setJobId(d.job_id);void poll(d.job_id);
  }
  function handoff(expression:string) {
    if(R.transferStudy) return toast("Close Transfer mode before handing off this single-scope experiment.","warn");
    R.setCtx({...R.ctx,region:result?.region||R.ctx.region,universe:result?.universe||R.ctx.universe,delay:result?.delay??R.ctx.delay,instrument:result?.instrument||R.ctx.instrument});
    R.setPending([expression]);nav("/simulate");
  }
  const { toast, toastErr } = useToast();
  const [mode, setMode] = usePersistentState<"single" | "multi">("forge:mode", "single");
  const [budget, setBudget] = usePersistentState("forge:budget", 120);
  const [concurrency, setConcurrency] = usePersistentState("forge:concurrency", 3);
  const [maxOps, setMaxOps] = usePersistentState("forge:maxops", 6);
  const [jobId, setJobId] = usePersistentState("forge:job", "");
  const [job, setJob] = useState<Any>(null);
  const [result, setResult] = useState<Any>(null);
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<string>("");
  const [connectionError, setConnectionError] = useState("");
  const [stopping, setStopping] = useState(false);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [preview, setPreview] = useState<Any>(null);
  const previewEpoch = useRef(0);
  const [previewKey, setPreviewKey] = useState("");
  const [confirmation, setConfirmation] = useState("");
  const selectedDatasets = R.selDatasets;
  const selectedFields = R.selFields;

  const payload = {
    dataset_ids: selectedDatasets,
    region: R.ctx.region,
    delay: R.ctx.delay,
    universe: R.ctx.universe,
    instrument: R.ctx.instrument,
    mode,
    field_ids: selectedFields,
    candidate_budget: Math.max(12, Number(budget) || 120),
    concurrency: Math.max(3, Math.min(8, Number(concurrency) || 3)),
    max_operators: Math.max(1, Math.min(20, Number(maxOps) || 6)),
    seed, configuration_budget: configBudget, holdout_years: holdout, verify_finalists: verify, ai_review: aiReview,
  };
  const sourceKey = JSON.stringify([R.accountKey, R.ctx, selectedDatasets, selectedFields, mode]);
  const configKey = JSON.stringify([sourceKey, payload]);

  async function refreshPreview() {
    const epoch = ++previewEpoch.current;
    setPreview(null); setPreviewKey("");
    if (!selectedDatasets.length) { setPreviewLoading(false); return; }
    setPreviewLoading(true);
    const d = await api.post<Any>("/forge/preview", payload);
    if (!mounted.current || epoch !== previewEpoch.current) return;
    setPreviewLoading(false);
    if (!d.error) { setPreview(d); setPreviewKey(sourceKey); }
  }

  useEffect(() => { void refreshPreview(); }, [sourceKey]);
  useEffect(() => { if (jobId) void poll(jobId); }, []);

  async function start() {
    if (!selectedDatasets.length) return toast("Select at least one dataset first in Data Explorer.", "warn");
    setFailure("");
    setBusy(true);
    setResult(null);
    setJob(null);
    let freshSeed=crypto.getRandomValues(new Uint32Array(1))[0] & 0x7fffffff;
    if(freshSeed===seed)freshSeed=(freshSeed+1)&0x7fffffff;
    setSeed(freshSeed);
    const d = await api.post<Any>("/forge/run", {...payload,seed:freshSeed});
    if (d.error || !d.job_id) {
      setBusy(false);
      setFailure(String(d.error || "Could not start AutoPilot."));
      return toastErr(d.error || "Could not start AutoPilot.");
    }
    setJobId(d.job_id);setRunId(d.run_id);setPage(0);
    poll(d.job_id);
  }

  async function poll(id: string) {
    const epoch=++pollEpoch.current;
    while (mounted.current && epoch===pollEpoch.current) {
      const d = await api.getTimed<Any>(`/forge/jobs/${id}`, 15000);
      if(!mounted.current || epoch!==pollEpoch.current)return;
      if (d.error && !d.status) {
        setConnectionError(d.httpStatus === 404 ? "This job is no longer available. Select its saved experiment and Resume." : "Connection interrupted. Retrying job status; do not start a duplicate run.");
        if(d.httpStatus === 404){setBusy(false);setJobId("");void reloadHistory();break;}
        await new Promise(r=>setTimeout(r,3000));
        continue;
      }
      if(!mounted.current || epoch!==pollEpoch.current)return;
      setConnectionError("");
      setJob(d);
      const status = String(d.status || "");
      const active = d.active === true && ["running", "cancelling"].includes(status);
      setBusy(active);

      if (!active) {
        setJobId("");
        if (status === "done") {
          setResult(d.result);
          toast(`AutoPilot finished · ${d.result?.results?.length || 0} ranked candidates.`, "ok");
        } else if (["error", "failed"].includes(status)) {
          setFailure(String(d.error || "AutoPilot failed."));
          toastErr(d.error || "AutoPilot failed.");
        }
        void reloadHistory();
        break;
      }
      await new Promise((r) => setTimeout(r, 900));
    }
  }

  async function stop() {
    if (!jobId || stopping) return;
    setStopping(true);
    const d = await api.post<Any>(`/forge/jobs/${jobId}/cancel`);
    setStopping(false);
    if (d.error) return toastErr(d.error);
    if (!d.cancelled) {
      // The backend does not own a live worker anymore. Never leave stale local state
      // presenting this historical job as active.
      setBusy(false);
      setJobId("");
      setJob(null);
      return;
    }
    setJob((prev: Any) => prev ? { ...prev, status: "cancelling", active: true, message: "Stopping AutoPilot safely…" } : prev);
  }

  const live = job?.progress || {};
  const jobActive = job?.active === true && ["running", "cancelling"].includes(String(job?.status || ""));
  const interrupted = String(job?.status || "") === "interrupted";
  const phase = phaseInfo(live.phase || job?.autopilot_stage || job?.phase || (jobActive ? "planning" : result ? "complete" : "planning"));
  const done = Number(live.done ?? job?.done ?? 0);
  const total = Number(live.total ?? job?.total ?? 0);
  const rows = (result?.results || []).filter((r:Any)=>!filter || r.expression.toLowerCase().includes(filter.toLowerCase()));
  const activeStep = phase.key === "planning" ? 1 : phase.key === "stage1" ? 2 : phase.key === "stage2" ? 3 : 4;
  const canRun = !!selectedDatasets.length && previewKey === sourceKey && !!preview?.ready && !busy;

  return <div className="autopilot-page route-workspace">
    <header className="ap-head">
      <WorkspaceHeading title="AutoPilot" description="Chọn nguồn và trần nghiên cứu. Ca đã lưu tiếp tục theo cấu hình gốc." />
      <div className="ap-resume"><select aria-label="Saved experiment" value={runId} disabled={busy} onChange={e=>{setRunId(e.target.value);setPage(0);setResult(null);}}><option value="">Saved experiments</option>{history.map(h=><option key={h.id} value={h.id}>{h.request.region} D{h.request.delay} · {h.spent}/{h.budget} · {h.status}</option>)}</select><button className="btn ghost sm" disabled={busy||!runId||history.find(h=>h.id===runId)?.status==='done'} onClick={()=>resumeRun(runId)}>Resume</button></div>
      <div className={`ap-status ${busy ? "is-live" : ""}`}>
        <span className="ap-status-dot" />
        <div><b>{busy ? phase.title : result ? "Ca gần nhất đã hoàn tất" : "Thiết lập ca"}</b>
          <ExecutionScope scope={busy ? history.find(item => item.id === runId)?.request : R.ctx} />
        </div>
      </div>
    </header>

    {failure && <section className="ap-interrupted" role="alert"><div><b>AutoPilot stopped with an error</b><small>Experiment: {runId || "not created"} · Job: {job?.id || "not started"}</small><details open><summary>Failure details</summary><pre style={{whiteSpace:"pre-wrap",overflowWrap:"anywhere"}}>{failure}</pre></details><small>Share these details with Support. A failed job does not mean the whole application has stopped.</small></div><button className="btn ghost sm" onClick={()=>setFailure("")}>Dismiss</button></section>}
    {connectionError && <div role="status" className="muted">{connectionError}</div>}
    <div className="ap-two-pane"><aside className="ap-tools">
    <section className="ap-steps" aria-label="AutoPilot workflow">
      {["Prepare", "Screen", "Validate", "Rank"].map((label, i) => <div key={label} className={`ap-step ${activeStep === i + 1 ? "active" : ""} ${activeStep > i + 1 ? "done" : ""}`}><span>{i + 1}</span><b>{label}</b></div>)}
    </section>

    <section className="ap-workbench">
      <div className="ap-data-block">
        <div className="ap-section-head"><div><span>1 · DATA</span><b>Research universe</b></div><button className="btn ghost sm" disabled={busy} onClick={() => location.assign("/data")}>Change data</button></div>
        <div className="ap-data-grid">
          <div><span>DATASETS</span><b>{selectedDatasets.length || 0}</b><small>{selectedDatasets.length ? selectedDatasets.slice(0, 4).join(" · ") + (selectedDatasets.length > 4 ? ` · +${selectedDatasets.length - 4}` : "") : "Select in Data Explorer"}</small></div>
          <div><span>FIELDS AVAILABLE</span><b>{preview?.field_count ?? "—"}</b><small>{selectedFields.length ? `${selectedFields.length} explicitly selected` : "All local fields in selected datasets"}</small></div>
          <div><span>CONTEXT</span><b>{R.ctx.region} · D{R.ctx.delay}</b><small>{R.ctx.universe} · {R.ctx.instrument}</small></div>
        </div>
      </div>

      <div className="ap-controls">
        <div className="ap-control-group">
          <div className="ap-control-title"><span>2 · MODE</span><small>How fields may combine</small></div>
          <div className="ap-segment two">
            <button disabled={busy} className={mode === "single" ? "on" : ""} onClick={() => setMode("single")}><b>Single field</b><small>One primary field per alpha</small></button>
            <button disabled={busy} className={mode === "multi" ? "on" : ""} onClick={() => setMode("multi")}><b>Multi field</b><small>Typed cross-field formulas</small></button>
          </div>
        </div>

        <div className="ap-control-group">
          <div className="ap-control-title"><span>CANDIDATES</span><small>How broad the first search is</small></div>
          <div className="ap-button-row">{BUDGET_PRESETS.map(x => <button key={x} disabled={busy} className={Number(budget) === x ? "on" : ""} onClick={() => setBudget(x)}>{x}</button>)}<NumberInput aria-label="Custom candidate budget" min={12} max={1000} disabled={busy} value={budget} onChange={setBudget} /></div>
        </div>

        <div className="ap-control-group">
          <div className="ap-control-title"><span>MAX OPERATORS</span><small>Ceiling, not a required depth</small></div>
          <div className="ap-button-row">{OP_PRESETS.map(x => <button key={x} disabled={busy} className={Number(maxOps) === x ? "on" : ""} onClick={() => setMaxOps(x)}>{x}</button>)}<NumberInput aria-label="Custom max operators" min={1} max={20} disabled={busy} value={maxOps} onChange={setMaxOps} /></div>
        </div>

        <div className="ap-control-group">
          <div className="ap-control-title"><span>CONCURRENCY</span><small>Parallel BRAIN work</small></div>
          <div className="ap-button-row compact">{CONCURRENCY_PRESETS.map(x => <button key={x} disabled={busy} className={Number(concurrency) === x ? "on" : ""} onClick={() => setConcurrency(x)}>{x}</button>)}</div>
        </div>
      </div>

      <div className="ap-runbar">
        <div className="ap-run-summary"><b>{previewLoading ? "Checking research universe…" : preview?.ready ? "Ready to research" : selectedDatasets.length ? "Catalog fields required" : "Choose datasets first"}</b><span>{previewLoading ? "Validating local fields and BRAIN context." : preview?.ready ? `${preview.field_count} fields · up to ${budget} candidates · 1–${maxOps} operators` : "AutoPilot uses only locally cataloged fields and BRAIN-valid settings."}</span></div>
        {jobActive ? <button className="btn secondary ap-stop" disabled={stopping} onClick={stop}>{stopping || String(job?.status) === "cancelling" ? <><span className="spin" aria-hidden="true"/>Stopping safely…</> : "Stop safely"}</button> : null}
        <TransferToCampaign market={R.ctx} account={R.accountKey}
          disabled={!selectedDatasets.length && !selectedFields.length}
          source={{ kind: "AUTOPILOT", method: "LOCAL", fields: selectedFields, datasets: selectedDatasets, seed: Number(seed) }} />
        <button className="btn ap-run" disabled={!canRun} onClick={() => setConfirmation(configKey)}>
          {busy ? <><span className="spin" aria-hidden="true"/>{jobActive ? "AutoPilot đang chạy" : "Đang khởi động…"}</> : "Xem cấu hình AutoPilot"}</button>
      </div>
    </section>
    {confirmation && <ActionDialog title="Xác nhận chạy AutoPilot" blocked={!canRun || confirmation !== configKey}
      close={() => setConfirmation("")} confirm={() => { setConfirmation(""); void start(); }}>
      <ExecutionScope scope={R.ctx} />
      <ExecutionFacts facts={[
        ['Dataset', selectedDatasets.length], ['Field theo kiểm tra nguồn', preview?.field_count],
        ['Trần ứng viên', payload.candidate_budget], ['Trần cấu hình', configBudget || payload.candidate_budget * 2],
        ['Song song', payload.concurrency], ['Kiểm tra ứng viên cuối', verify ? 'Bật' : 'Tắt'],
      ]} />
      <p>Ca mới lấy seed mới khi xác nhận.</p>
      {confirmation !== configKey && <p role="status">Cấu hình đã đổi. Mở lại xác nhận trước khi chạy.</p>}
    </ActionDialog>}

    <details className="ap-details ap-protocol"><summary><span>Research protocol</span><small>Budget · validation · replay</small></summary>
      <div className="ap-protocol-grid">
        <label>Configuration budget<NumberInput min={0} max={10000} disabled={busy} value={configBudget} onChange={setConfigBudget}/><small>0 uses {Number(budget)*2} evaluations automatically.</small></label>
        <label>Finalist test period<select disabled={busy} value={holdout} onChange={e=>setHoldout(Number(e.target.value))}>{[0,1,2,3,4,5,6].map(n=><option key={n} value={n}>{n ? `${n} year${n>1?"s":""}` : "No test period"}</option>)}</select><small>Applied to finalist simulations; screening uses the full period.</small></label>
      </div>
      <div className="ap-protocol-switches">
        <label><input type="checkbox" disabled={busy} checked={verify} onChange={e=>setVerify(e.target.checked)}/><span><b>Fresh submission checks</b><small>Checks finalists only; additional BRAIN requests.</small></span></label>
        <label><input type="checkbox" disabled={busy} checked={aiReview} onChange={e=>setAiReview(e.target.checked)}/><span><b>AI finalist review</b><small>Optional commentary. AI can make mistakes.</small></span></label>
      </div>
      <div className="ap-seed-note"><span>New seed on every Start</span><code>Last start: {seed}</code><small>Resume keeps the experiment's seed and frozen settings. Export the experiment to reproduce it.</small></div>
      <p className="ap-protocol-cost">{budget} baseline candidates · {configBudget||Number(budget)*2} configuration slots. Retries and evidence requests are additional.</p>
    </details>
    {interrupted ? <section className="ap-interrupted"><div><span className="eyebrow">PREVIOUS RUN · INTERRUPTED</span><b>{job?.message || "The previous AutoPilot run is no longer active."}</b><small>Resume this experiment from Saved experiments when ready.</small></div><button className="btn ghost sm" onClick={() => setJob(null)}>Dismiss</button></section> : null}

    {jobActive ? <section className="ap-live">
      <div className="ap-live-top">
        <div><span className="eyebrow">LIVE RUN · {phase.title.toUpperCase()}</span><h2>{live.message || job?.message || "Preparing AutoPilot…"}</h2><p>{phase.detail}{live.engine_phase && live.engine_phase !== live.phase ? ` · engine: ${String(live.engine_phase).replace(/_/g, " ")}` : ""}</p></div>
        <div className="ap-live-count"><b>{done}</b><span>/ {total || "—"}</span></div>
      </div>
      <div className="ap-progress-track"><i style={{ width: `${pct(done, total)}%` }} /></div>
      <div className="ap-telemetry">
        <div><span>PROPOSALS</span><b>{live.proposal_count || "—"}</b></div>
        <div><span>VALIDATED</span><b>{live.validated_count || "—"}</b></div>
        <div><span>SURVIVORS</span><b>{live.survivor_count || "—"}</b></div>
        <div><span>ACTIVE</span><b>{live.worker_active || live.inflight_configs || 0}</b></div>
        <div><span>QUEUED</span><b>{live.queued_configs || 0}</b></div>
        <div><span>COMPLETED</span><b>{live.configs_succeeded || 0}</b></div>
        <div><span>CONTEXTS</span><b>{live.context_pairs_used || 0}{live.context_pairs_available ? ` / ${live.context_pairs_available}` : ""}</b></div>
      </div>
    </section> : null}

    </aside><main className="ap-evidence">
    <div className="ap-section-head"><b>Every candidate · {ledger?.total||0} proposals</b><input aria-label="Find candidate" placeholder="Find expression on this page" value={filter} onChange={e=>setFilter(e.target.value)}/></div>
    {runId?<><div className="ap-ledger-actions"><a className="btn ghost sm" href={`/api/forge/runs/${runId}/bundle`} download>Export experiment</a><button className="btn ghost sm" disabled={!page} onClick={()=>setPage(page-1)}>Previous</button><span>{page+1} / {Math.max(1,Math.ceil((ledger?.total||0)/50))}</span><button className="btn ghost sm" disabled={(page+1)*50>=(ledger?.total||0)} onClick={()=>setPage(page+1)}>Next</button></div>{(ledger?.items||[]).filter((r:Any)=>!filter||r.expr.toLowerCase().includes(filter.toLowerCase())).map((r:Any,i:number)=><article className="ap-ledger-row" key={i}><small>#{page*50+i+1} · {r.ok?'Valid':'Rejected'} · {r.source||'Typed generation'}</small><code>{r.expr}</code>{(r.evidence||[]).map((v:Any,j:number)=><small key={j}>{v.stage} · {v.universe} · {v.neutralization} · {v.test_period&&v.test_period!=="P0Y0M0D"?`Test ${v.test_period}`:"Full period"} · Sharpe {v.sharpe??"—"} · Fitness {v.fitness??"—"} · {v.passed?"Pass":"Review"}</small>)}<small>{(r.issues||[]).map((x:Any)=>x.message||x.code||String(x)).join(' · ')}</small><button className="btn ghost sm" disabled={!r.ok} onClick={()=>handoff(r.expr)}>Simulate</button></article>)}</>:<p>All generated expressions and rejection reasons appear here as the saved run progresses.</p>}
    {result ? <>
      {result.test_period_status&&<p className="ap-test-evidence">Test-period evidence: {result.test_period_status} · {result.test_period_configurations||0} configurations · {result.holdout_years||0} year(s).</p>}
      <p>{result.configurations_reserved}/{result.configuration_budget} configurations reserved · {result.reused||0} exact cached results reused. Many historical trials increase overfitting risk. Review test-period and BRAIN checks in Results before drawing conclusions.</p>
      {result.ai?<details className="ap-details"><summary>AI finalist review</summary><p>{result.ai.warning}</p>{result.ai.reviews?.map((r:Any)=><div key={r.expression}><code>{r.expression}</code><p>{r.review}</p></div>)}</details>:null}
      <section className="ap-summary">
        <div><span>GENERATED</span><b>{result.generated}</b></div><div><span>VALID</span><b>{result.validated}</b></div><div><span>FIELDS USED</span><b>{result.diversity?.unique_fields ?? "—"}</b></div><div><span>OPERATORS</span><b>{result.diversity?.unique_operators ?? "—"}</b></div><div><span>CONTEXTS USED</span><b>{result.diversity?.context_pairs_used_total ?? "—"}</b></div><div><span>SURVIVORS</span><b>{result.stage1_survivors}</b></div><div><span>FINAL RANKED</span><b>{rows.length}</b></div>
      </section>
      <section className="ap-results">
        <div className="ap-section-head"><div><span>RESULTS</span><b>Candidate evidence ledger</b></div><input aria-label="Filter results" placeholder="Filter expression" value={filter} onChange={e=>{setFilter(e.target.value);setResultPage(0);}}/></div>
        <div className="table-scroll table-scroll--bounded" role="region" aria-label="AutoPilot result evidence" tabIndex={0}><table><thead><tr><th className="numeric">#</th><th>Expression</th><th className="numeric">Robust</th><th className="numeric">Pass</th><th className="numeric">Sharpe</th><th className="numeric">Fitness</th><th className="numeric">Contexts</th><th>Evidence / action</th></tr></thead><tbody>{rows.slice(resultPage*50,resultPage*50+50).map((x: Any, i: number) => <tr key={i}><td className="numeric">{i + 1}</td><td><code>{x.expression}</code></td><td className="numeric"><b>{x.robust_score == null ? <span title="Robustness score unavailable" aria-label="Robustness score unavailable">—</span> : Number(x.robust_score).toFixed(3)}</b></td><td className="numeric">{x.pass_rate == null ? <span title="Pass rate unavailable" aria-label="Pass rate unavailable">—</span> : `${Math.round(Number(x.pass_rate) * 100)}%`}</td><td className="numeric">{x.mean_sharpe == null ? "—" : Number(x.mean_sharpe).toFixed(2)}</td><td className="numeric">{x.mean_fitness == null ? "—" : Number(x.mean_fitness).toFixed(2)}</td><td className="numeric">{x.contexts}</td><td>{x.evidence_level} · {x.pareto?"Complexity frontier":""}<small>{x.promotion_reason}</small><small>{x.correlation_known?"Numeric prod correlation available":"Prod correlation unknown"} · {x.holdout_available?"Test-period evidence available":"No test-period result"}</small><button className="btn ghost sm" onClick={()=>handoff(x.expression)}>Simulate</button>{x.inversion_candidate?<button className="btn ghost sm" onClick={()=>handoff(x.suggested_expression)}>Test negation</button>:null}</td></tr>)}</tbody></table></div><div className="ledger-pager"><button className="btn ghost sm" disabled={!resultPage} onClick={()=>setResultPage(resultPage-1)}>Previous</button> Page {resultPage+1} <button className="btn ghost sm" disabled={(resultPage+1)*50>=rows.length} onClick={()=>setResultPage(resultPage+1)}>Next</button></div>
      </section>
    </> : null}
    </main></div>
  </div>;
}
