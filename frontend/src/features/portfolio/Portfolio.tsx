import { useEffect, useRef, useState, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { api } from "../../lib/api";
import { useToast } from "../../lib/toast";
import { WorkspaceHeading } from "../ReviewWorkspace";
import { buildDossierUrl } from "../results/dossierModel.mjs";
import "./portfolio.css";

interface Corr {
  alpha_ids: string[]; threshold: number; days: number;
  matrix: (number | null)[][]; correlated_pairs: { a: string; b: string; correlation: number }[];
  clusters: string[][]; best_set: string[]; missing: string[];
}
interface ProdRow { alpha_id: string; value: number | null; result: string; submittable: boolean; error?: string; }
interface Prod { threshold: number; results: ProdRow[]; submittable: string[]; n_submittable: number; }
type Tab = "builder" | "evolution" | "submission" | "meta";

export function Portfolio() {
  const { toast, toastErr } = useToast();
  const [tab, setTab] = useState<Tab>("builder");
  const [ids, setIds] = useState("");
  const [threshold, setThreshold] = useState(0.7);
  const [busy, setBusy] = useState(false);
  const [prog, setProg] = useState("");
  const [c, setC] = useState<Corr | null>(null);
  const [pc, setPc] = useState<Prod | null>(null);
  const [pcBusy, setPcBusy] = useState(false);
  const [pareto, setPareto] = useState<any>(null);
  const [portfolioRun, setPortfolioRun] = useState<any>(null);
  const [metaAlpha, setMetaAlpha] = useState<any>(null);
  const [p9Busy, setP9Busy] = useState("");
  const [maxMembers, setMaxMembers] = useState(5);
  const [generations, setGenerations] = useState(12);
  const [population, setPopulation] = useState(40);
  const [seed, setSeed] = useState(17);
  const [metaMode, setMetaMode] = useState("rank_blend");
  const [minRobustness, setMinRobustness] = useState(0);
  const [minDatasets, setMinDatasets] = useState(0);
  const jobRef = useRef("");

  useEffect(() => {
    const imported=sessionStorage.getItem("ace2:portfolio-import");
    if(imported){
      sessionStorage.removeItem("ace2:portfolio-import");
      try{const rows=JSON.parse(imported);if(Array.isArray(rows)&&rows.length){setIds(rows.map(String).join("\n"));return}}catch{}
    }
    api.get<{ alpha_ids: string[] }>("/analytics/passed").then((d) => {
      if (d.alpha_ids?.length) setIds(d.alpha_ids.join("\n"));
    });
  }, []);

  const list = ids.split(/\s+/).map((s) => s.trim()).filter(Boolean);
  const corr4 = (v: number | null) => v == null ? "—" : Number(v).toFixed(4);

  async function checkProd() {
    if (!list.length) return toast("Add at least one alpha id.", "warn");
    setPcBusy(true); setPc(null); setProg("Checking production correlation…");
    const start = await api.post<any>("/analytics/prodcorr", { alpha_ids: list, threshold });
    if (start.error || !start.job_id) { setPcBusy(false); return toastErr(start.error || "could not start"); }
    let s: any = {};
    for (;;) { s = await api.get(`/analytics/jobs/${start.job_id}`); if (s.message) setProg(s.message); if (s.status !== "running") break; await new Promise((r) => setTimeout(r, 1500)); }
    setPcBusy(false); setProg("");
    if (s.status !== "done") return toastErr(s.error || s.status);
    setPc(s.result);
    toast(`${s.result?.n_submittable ?? 0}/${list.length} pass the prod-corr gate.`, "ok");
  }

  async function runCorrelation() {
    if (list.length < 2) return toast("Give at least two alpha ids for diversification.", "warn");
    setBusy(true); setC(null); setProg("Starting correlation analysis…");
    const start = await api.post<{ job_id: string; error?: string }>("/analytics/correlation", { alpha_ids: list, threshold });
    if (start.error || !start.job_id) { setBusy(false); return toastErr(start.error || "could not start"); }
    jobRef.current = start.job_id;
    let s: any = {};
    for (;;) { s = await api.get(`/analytics/jobs/${start.job_id}`); if (s.message) setProg(s.message); if (s.status !== "running") break; await new Promise((r) => setTimeout(r, 1400)); }
    setBusy(false); setProg("");
    if (s.status !== "done") return toastErr(s.error || s.status);
    setC(s.result); toast(`Largest mutually-uncorrelated group: ${s.result?.best_set?.length ?? 0}.`, "ok");
  }

  async function runPareto() {
    if (list.length < 2) return toast("Give at least two alpha ids.", "warn");
    setP9Busy("pareto");
    try { const out = await api.post<any>("/portfolio/pareto", { alpha_ids: list }); if (out.error) throw new Error(out.error); setPareto(out); }
    catch (e: any) { toastErr(e?.message || String(e)); } finally { setP9Busy(""); }
  }

  async function runPortfolio(kind: "build" | "evolve") {
    if (list.length < 2) return toast("Give at least two alpha ids.", "warn");
    setP9Busy(kind); setPortfolioRun(null); setProg(kind === "build" ? "Building diversified set…" : "Starting Portfolio Evolution…");
    try {
      const payload: any = { alpha_ids: list, threshold, years: 4, max_members: maxMembers, min_robustness_evidence: minRobustness, min_unique_datasets: minDatasets };
      if (kind === "evolve") Object.assign(payload, { population, generations, seed });
      const start = await api.post<any>(`/portfolio/${kind}`, payload);
      if (!start.job_id) throw new Error(start.error || "could not start portfolio job");
      let st: any = {};
      for (;;) { st = await api.get(`/portfolio/jobs/${start.job_id}`); if (st.message) setProg(st.message); if (st.status !== "running") break; await new Promise((r) => setTimeout(r, 1200)); }
      if (st.status !== "done") throw new Error(st.error || st.status);
      setPortfolioRun(st.result); toast(kind === "build" ? "Diversified set built." : "Portfolio Evolution complete.", "ok");
    } catch (e: any) { toastErr(e?.message || String(e)); } finally { setP9Busy(""); setProg(""); }
  }

  async function makeMeta() {
    if (list.length < 2) return toast("Give at least two alpha ids.", "warn");
    setP9Busy("meta");
    try {
      const out = await api.post<any>("/portfolio/meta-alpha", { alpha_ids: list.slice(0, metaMode === "rank_spread" ? 2 : 6), mode: metaMode });
      if (out.error) throw new Error(out.error);
      setMetaAlpha(out); toast("Meta-alpha proposal created. It is not simulated yet.", "ok");
    } catch (e: any) { toastErr(e?.message || String(e)); } finally { setP9Busy(""); }
  }

  return <div className="portfolio-page route-workspace">
    <WorkspaceHeading title="Portfolio Lab" description="Chọn tập alpha, so tương quan và đọc bằng chứng của danh mục."
      actions={<div className="portfolio-title-stats"><span><b>{list.length}</b> alpha</span>
        <span>Ngưỡng corr <b>{threshold.toFixed(2)}</b></span></div>} />

    <section className="portfolio-universe">
      <div className="portfolio-step"><i>1</i><span><b>Select the alpha universe</b><small>Metric-passing alphas are prefilled. Edit the list when you want to compare a smaller research family.</small></span></div>
      <textarea value={ids} onChange={(e) => setIds(e.target.value)} placeholder="One BRAIN alpha id per line"/>
      <div className="portfolio-universe-side">
        <label className="fld"><span>Correlation threshold</span><input type="number" step="0.01" min={0} max={1} value={threshold}
          onChange={event => setThreshold(Number.isFinite(event.target.valueAsNumber) ? event.target.valueAsNumber : 0.7)} /></label>
        <div className="portfolio-loaded"><span>Ready for analysis</span><b>{list.length >= 2 ? `${list.length} alphas` : "Need 2+ alphas"}</b><small>All portfolio tools use this same explicit universe.</small></div>
      </div>
    </section>

    <nav className="portfolio-tabs" aria-label="Portfolio Lab workflows">
      <button className={tab === "builder" ? "on" : ""} onClick={() => setTab("builder")}><i>2A</i><span><b>Build portfolio</b><small>Pareto + diversified set</small></span></button>
      <button className={tab === "evolution" ? "on" : ""} onClick={() => setTab("evolution")}><i>2B</i><span><b>Evolve portfolios</b><small>Search portfolio genomes</small></span></button>
      <button className={tab === "submission" ? "on" : ""} onClick={() => setTab("submission")}><i>2C</i><span><b>Submission checks</b><small>Prod-corr + mutual correlation</small></span></button>
      <button className={tab === "meta" ? "on" : ""} onClick={() => setTab("meta")}><i>2D</i><span><b>Meta-alpha</b><small>Explicit derived proposal</small></span></button>
    </nav>

    <section className="portfolio-workspace">
      <aside className="portfolio-controls">
        {tab === "builder" ? <>
          <div className="portfolio-step compact"><i>2</i><span><b>Define constraints</b><small>These are hard feasibility constraints. Pareto objectives remain separate.</small></span></div>
          <div className="portfolio-control-grid">
            <label className="fld"><span>Max members</span><input type="number" min={2} max={10} value={maxMembers} onChange={(e) => setMaxMembers(+e.target.value || 5)}/></label>
            <label className="fld"><span>Min unique datasets</span><input type="number" min={0} max={10} value={minDatasets} onChange={(e) => setMinDatasets(Math.max(0, +e.target.value || 0))}/></label>
            <label className="fld wide"><span>Minimum robustness evidence</span><input type="number" min={0} max={1} step={0.1} value={minRobustness} onChange={(e) => setMinRobustness(Math.max(0, Math.min(1, +e.target.value || 0)))}/></label>
          </div>
          <div className="portfolio-action-stack">
            <button className="btn ghost" onClick={runPareto} disabled={!!p9Busy}>{p9Busy === "pareto" ? <><span className="spin"/> Analyzing frontier…</> : "Inspect Pareto frontier"}</button>
            <button className="btn" onClick={() => runPortfolio("build")} disabled={!!p9Busy}>{p9Busy === "build" ? <><span className="spin"/> {prog || "Building…"}</> : "Build diversified set →"}</button>
          </div>
          <div className="portfolio-help"><b>What happens?</b><p>ACE filters infeasible sets, measures aligned PnL correlation, then exposes the non-dominated choices instead of hiding everything in one score.</p></div>
        </> : null}

        {tab === "evolution" ? <>
          <div className="portfolio-step compact"><i>2</i><span><b>Configure the search</b><small>Evolve member sets and weights while preserving Pareto trade-offs.</small></span></div>
          <div className="portfolio-control-grid">
            <label className="fld"><span>Max members</span><input type="number" min={2} max={10} value={maxMembers} onChange={(e) => setMaxMembers(+e.target.value || 5)}/></label>
            <label className="fld"><span>Population</span><input type="number" min={8} max={200} value={population} onChange={(e) => setPopulation(+e.target.value || 40)}/></label>
            <label className="fld"><span>Generations</span><input type="number" min={1} max={100} value={generations} onChange={(e) => setGenerations(+e.target.value || 12)}/></label>
            <label className="fld"><span>Seed</span><input type="number" value={seed} onChange={(e) => setSeed(+e.target.value || 17)}/></label>
            <label className="fld"><span>Min datasets</span><input type="number" min={0} max={10} value={minDatasets} onChange={(e) => setMinDatasets(Math.max(0, +e.target.value || 0))}/></label>
            <label className="fld"><span>Robustness evidence</span><input type="number" min={0} max={1} step={0.1} value={minRobustness} onChange={(e) => setMinRobustness(Math.max(0, Math.min(1, +e.target.value || 0)))}/></label>
          </div>
          <button className="btn" onClick={() => runPortfolio("evolve")} disabled={!!p9Busy}>{p9Busy === "evolve" ? <><span className="spin"/> {prog || "Evolving…"}</> : "Run Portfolio Evolution →"}</button>
          <div className="portfolio-help"><b>Evidence boundary</b><p>Weighted individual Sharpe is never relabeled as portfolio Sharpe. Combined-PnL metrics appear only when aligned PnL is actually measured.</p></div>
        </> : null}

        {tab === "submission" ? <>
          <div className="portfolio-step compact"><i>2</i><span><b>Check two different things</b><small>Production correlation is the per-alpha submission gate. Candidate correlation is only a diversification view.</small></span></div>
          <button className="btn" onClick={checkProd} disabled={pcBusy}>{pcBusy ? <><span className="spin"/> {prog || "Checking…"}</> : "Check production correlation"}</button>
          <button className="btn ghost" onClick={runCorrelation} disabled={busy}>{busy ? <><span className="spin"/> {prog || "Measuring…"}</> : "Measure candidate diversification"}</button>
          <div className="portfolio-help"><b>Submission is always one alpha at a time.</b><p>The diversified group is research guidance; it is not a group submission verdict.</p></div>
        </> : null}

        {tab === "meta" ? <>
          <div className="portfolio-step compact"><i>2</i><span><b>Create an auditable derived proposal</b><small>The source alpha dependencies remain frozen and traceable.</small></span></div>
          <label className="fld"><span>Meta-alpha mode</span><select value={metaMode} onChange={(e) => setMetaMode(e.target.value)}><option value="rank_blend">Rank blend · up to 6 sources</option><option value="rank_spread">Rank spread · first 2 sources</option></select></label>
          <button className="btn" onClick={makeMeta} disabled={!!p9Busy}>{p9Busy === "meta" ? <><span className="spin"/> Creating…</> : "Create proposal →"}</button>
          <div className="portfolio-help"><b>Not simulated yet.</b><p>A meta-alpha proposal has lineage, but it must still pass ordinary validation and BRAIN simulation before ACE can make performance claims.</p></div>
        </> : null}
      </aside>

      <main className="portfolio-results">
        <div className="portfolio-results-head"><div><span className="eyebrow">RESULTS</span><b>{tab === "builder" ? "Pareto & diversified portfolio" : tab === "evolution" ? "Portfolio Evolution" : tab === "submission" ? "Submission & diversification checks" : "Meta-alpha proposal"}</b></div>{prog ? <span className="portfolio-progress"><span className="spin"/>{prog}</span> : null}</div>

        {tab === "builder" ? <BuilderResults pareto={pareto} portfolioRun={portfolioRun}/> : null}
        {tab === "evolution" ? <EvolutionResults portfolioRun={portfolioRun}/> : null}
        {tab === "submission" ? <SubmissionResults pc={pc} c={c} threshold={threshold} corr4={corr4}/> : null}
        {tab === "meta" ? <MetaResults metaAlpha={metaAlpha}/> : null}
      </main>
    </section>
  </div>;
}

function EmptyState({ title, children }: { title: string; children: ReactNode }) {
  return <div className="portfolio-empty"><i>◇</i><b>{title}</b><p>{children}</p></div>;
}

function BuilderResults({ pareto, portfolioRun }: { pareto: any; portfolioRun: any }) {
  if (!pareto && !portfolioRun) return <EmptyState title="Build from measured evidence">Inspect the Pareto frontier first, then build a diversified set when the trade-offs look sensible.</EmptyState>;
  return <div className="portfolio-result-scroll">
    {pareto ? <section className="portfolio-result-card"><header><div><span>PARETO FRONTIER</span><b>{pareto.frontier?.length ?? 0} non-dominated alphas</b></div></header><p>Dimensions: {(pareto.dimensions || []).map((x: any) => `${x.name} ${x.direction === "max" ? "↑" : "↓"}`).join(" · ") || "insufficient common evidence"}</p><div className="portfolio-chip-list">{(pareto.frontier || []).map((x: string) => <code key={x}>{x}</code>)}</div><small>{pareto.note}</small></section> : null}
    {portfolioRun ? <PortfolioRunCard portfolioRun={portfolioRun}/> : null}
  </div>;
}

function EvolutionResults({ portfolioRun }: { portfolioRun: any }) {
  if (!portfolioRun) return <EmptyState title="Evolve portfolio genomes">Configure the search on the left. ACE will archive every unique genome so you can inspect how the member set changed over generations.</EmptyState>;
  return <div className="portfolio-result-scroll"><PortfolioRunCard portfolioRun={portfolioRun}/></div>;
}

function PortfolioRunCard({ portfolioRun }: { portfolioRun: any }) {
  const selected = portfolioRun.selected;
  return <section className="portfolio-result-card primary"><header><div><span>{selected ? "SELECTED DIVERSIFIED SET" : "PORTFOLIO EVOLUTION"}</span><b>{selected ? `${selected.members?.length ?? 0} members` : `${portfolioRun.frontier?.length ?? 0} Pareto genomes`}</b></div>{portfolioRun.run_id ? <button className="text-action" onClick={() => window.location.assign(`/graph?portfolio=${portfolioRun.run_id}`)}>Open lineage →</button> : null}</header>
    {selected ? <div className="selected-portfolio"><div className="portfolio-chip-list">{(selected.members || []).map((m: string, i: number) => <code key={m}>{m}<small>{Number(selected.weights?.[i] ?? 0).toFixed(3)}</small></code>)}</div><div className="objective-grid"><span><b>{selected.objectives?.weighted_fitness?.toFixed?.(3) ?? "—"}</b><small>weighted fitness</small></span><span><b>{selected.objectives?.weighted_abs_correlation?.toFixed?.(3) ?? "—"}</b><small>|corr|</small></span><span><b>{selected.objectives?.dataset_diversity?.toFixed?.(3) ?? "—"}</b><small>dataset diversity</small></span><span><b>{selected.objectives?.robustness_evidence_fraction?.toFixed?.(3) ?? "—"}</b><small>robustness evidence</small></span></div></div> : null}
    {portfolioRun.combined_pnl_backtest ? <div className="pnl-proof"><span>MEASURED COMBINED PNL</span>{portfolioRun.combined_pnl_backtest.available ? <div className="objective-grid"><span><b>{portfolioRun.combined_pnl_backtest.pnl_implied_sharpe?.toFixed?.(4) ?? "—"}</b><small>PnL-implied Sharpe</small></span><span><b>{portfolioRun.combined_pnl_backtest.combined_cumulative_pnl?.toFixed?.(4) ?? "—"}</b><small>cumulative PnL</small></span><span><b>{portfolioRun.combined_pnl_backtest.max_drawdown?.toFixed?.(4) ?? "—"}</b><small>max drawdown</small></span><span><b>{portfolioRun.combined_pnl_backtest.observations ?? 0}</b><small>observations</small></span></div> : <p>{portfolioRun.combined_pnl_backtest.reason}</p>}</div> : null}
    {(portfolioRun.frontier || []).length ? <details><summary>Inspect Pareto genomes ({portfolioRun.frontier.length})</summary><div className="genome-list">{(portfolioRun.frontier || []).slice(0,12).map((g: any) => <div key={g.genome_hash}><code>{(g.members || []).join(" + ")}</code><span>fit {g.objectives?.weighted_fitness?.toFixed?.(3) ?? "—"} · |corr| {g.objectives?.weighted_abs_correlation?.toFixed?.(3) ?? "—"} · DNA {g.objectives?.structural_diversity?.toFixed?.(3) ?? "—"}</span></div>)}</div></details> : null}
    <small>{portfolioRun.note}</small>
  </section>;
}

function SubmissionResults({ pc, c, threshold, corr4 }: { pc: Prod | null; c: Corr | null; threshold: number; corr4: (v: number | null) => string }) {
  if (!pc && !c) return <EmptyState title="Two checks, two meanings">Run production correlation to test the submission gate. Run candidate correlation to understand diversification among your own alphas.</EmptyState>;
  return <div className="portfolio-result-scroll">
    {pc ? <section className="portfolio-result-card">
      <WorkspaceHeading level={2} title="Production correlation" description={`${pc.n_submittable}/${pc.results.length} đạt ngưỡng`} />
      <div className="table-scroll table-scroll--bounded portfolio-table" role="region" aria-label="Production correlation results" tabIndex={0}>
        <table><thead><tr><th scope="col">Trạng thái</th><th scope="col">Alpha</th><th scope="col">Prod Corr</th><th scope="col">Bằng chứng</th></tr></thead>
          <tbody>{pc.results.map(row => <tr key={row.alpha_id}>
            <td className={row.submittable ? "good" : row.value == null ? "mut" : "bad"}>
              {row.submittable ? "Đạt" : row.value == null ? "Thiếu số liệu" : row.result}</td>
            <th scope="row"><Link to={buildDossierUrl(row.alpha_id)}>{row.alpha_id}</Link></th>
            <td>{corr4(row.value)}</td>
            <td>{row.submittable ? "Dưới ngưỡng" : row.error || (row.value == null ? "Chưa có kết quả xác minh" : `Ngưỡng ${threshold.toFixed(4)}`)}</td>
          </tr>)}</tbody>
        </table>
      </div>
    </section> : null}
    {c ? <section className="portfolio-result-card"><header><div><span>CANDIDATE DIVERSIFICATION</span><b>Best mutually-uncorrelated set · {c.best_set.length}</b></div></header><div className="portfolio-chip-list">{c.best_set.map(id => <code key={id}>{id}</code>)}</div>{c.alpha_ids.length <= 12 ? <div className="corr-matrix table-scroll table-scroll--bounded portfolio-table" role="region" aria-label="Candidate correlation matrix" tabIndex={0}><table><thead><tr><th></th>{c.alpha_ids.map(id => <th scope="col" key={id}>{id}</th>)}</tr></thead><tbody>{c.matrix.map((row,i) => <tr key={i}><th scope="row">{c.alpha_ids[i]}</th>{row.map((v,j) => <td key={j} className={v != null && Math.abs(v) >= c.threshold ? "hot" : ""}>{corr4(v)}</td>)}</tr>)}</tbody></table></div> : <p>Matrix hidden because the selected universe is wide. The best set above is the primary takeaway.</p>}</section> : null}
  </div>;
}

function MetaResults({ metaAlpha }: { metaAlpha: any }) {
  if (!metaAlpha) return <EmptyState title="Create an explicit derived proposal">Choose a mode and create a proposal. ACE will preserve every source dependency and keep the result marked unsimulated.</EmptyState>;
  return <section className="portfolio-result-card primary"><header><div><span>META-ALPHA PROPOSAL</span><b>{metaAlpha.id}</b></div></header><pre className="meta-expression">{metaAlpha.expression}</pre><div className="portfolio-chip-list">{(metaAlpha.dependencies || []).map((x: any) => <code key={x.alpha_id}>{x.alpha_id}</code>)}</div><small>{metaAlpha.note}</small></section>;
}
