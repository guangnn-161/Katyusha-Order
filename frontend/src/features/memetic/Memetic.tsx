import { Link, useSearchParams } from "react-router-dom";
import { useResearch } from "../../lib/store";
import { useEffect, useState } from "react";
import {
  combination, defaultForm, draft, MemeticClient, selectionForMarket,
  type Capabilities, type Catalog, type Combination, type FieldPair, type Form, type Preview, type Run,
} from "./model";
import { RunProgress } from "./RunProgress";
import type { Control, GrandOrderRunnerAction } from "./model";
import { styles } from "./styles";
import { ExecutionFacts, ExecutionScope } from "../ExecutionWorkspace";

const format = (value: number) => value.toLocaleString("vi-VN");
const seconds = () => Date.now() / 1000;
const isActive = (status: string) => ["READY", "RUNNING", "WAITING_AUTH", "PAUSED"].includes(status);
const problem = (error: unknown) => error instanceof Error ? error.message : "Không đọc được dữ liệu.";
const schedulerName: Record<string,string> = {
  enabled:"đã bật", missing:"chưa cài", disabled:"đã tắt", mismatch:"khác thư mục",
  simulated:"giả lập", unavailable:"chưa đọc được",
};
const runnerName: Record<string,string> = {
  connected: "Đã kết nối", external: "Runner ngoài Katyusha đang giữ quyền", ready: "Sẵn sàng", read_only: "Chỉ đọc",
};

type NumericProps = {
  label: string; value: number | null; onChange: (value: number) => void;
  min: number; max: number; hint?: string;
};

function Numeric({label,value,onChange,min,max,hint}: NumericProps) {
  return <label>{label}
    <input type="number" min={min} max={max} placeholder={hint} inputMode="numeric"
      value={value != null && Number.isFinite(value) ? value : ""}
      onChange={event => onChange(event.target.valueAsNumber)} />
  </label>;
}

function Options({values}: {values: (string | number)[]}) {
  return values.map(value => <option key={value} value={value}>{value}</option>);
}

function Estimate({plan}: {plan: Preview}) {
  const b = plan.budget;
  const parts: [string, number][] = [["Probe", b.probe_max], ["Ứng viên", b.candidate_max],
    ["Mutation", b.mutation_max], ["Bỏ term", b.pruning_max]];
  return <>
    <div className="mo-total"><strong>{format(b.alpha_max)}</strong> mô phỏng tối đa mỗi chu kỳ</div>
    <p className="mo-hint">Mỗi vòng tối đa {format(b.alpha_per_round)} sim. Lượt tại máy tính theo một lần tìm.</p>
    <div className="mo-bar" aria-hidden>{parts.map(([name, value]) =>
      <span key={name} style={{flex: value}} />)}</div>
    <dl className="mo-metrics">
      {parts.map(([name, value]) => <div key={name}><dt>{name}</dt><dd>{format(value)}</dd></div>)}
      <div><dt>Tính tại máy</dt><dd>{format(b.offline_evaluations)} lượt</dd></div>
      <div><dt>Tiến trình CPU</dt><dd>{b.workers}</dd></div>
      <div><dt>Dùng lại tối thiểu</dt><dd>{format(b.reuse_min)}</dd></div>
      <div><dt>Quota còn lại</dt><dd>{b.quota == null ? "Chưa rõ" : format(b.quota)}</dd></div>
    </dl>
    {[...plan.warnings, ...plan.exclusions].map((item,i) => <p key={i} className="mo-warning">{item}</p>)}
    <details><summary>Cấu hình sau kiểm tra</summary>
      <dl className="mo-metrics">
        {Object.entries(plan.effective_settings).map(([label, value]) =>
          <div key={label}><dt>{label}</dt><dd>{value == null ? "—" : typeof value === "object"
            ? JSON.stringify(value) : String(value)}</dd></div>)}
      </dl>
    </details>
  </>;
}

function Results({run,offline}: {run: Run; offline: boolean}) {
  const {results} = run;
  return <section className="mo-results">
    <header><h2>Kết quả vòng</h2><code>{run.run_id.slice(0,12)}</code></header>
    <p role="status">{[run.status,run.dataset,run.phase,run.reason].filter(Boolean).join(" · ")}
      {" · "}{results.length} bản ghi · <b>{new Set(results.filter(row => row.passed).map(row=>row.alpha_id)).size} PASS</b></p>
    {run.notes?.map((note,i) => <p className="mo-hint" key={i}>{note}</p>)}
    {results.length > 0 && <div className="mo-scroll" role="region" aria-label="Kết quả mô phỏng Memetic" tabIndex={0}><table><thead><tr>
      <th>Alpha</th><th>Pha</th><th className="numeric">Decay</th><th>Kiểm tra</th><th>Công thức</th>
    </tr></thead><tbody>{results.map((row,index) => <tr key={index}>
      <td>{row.alpha_id && !offline
        ? <a href={"https://platform.worldquantbrain.com/alpha/" + encodeURIComponent(row.alpha_id)}
             target="_blank" rel="noopener noreferrer">{row.alpha_id}</a>
        : row.alpha_id || "—"}</td><td>{row.phase}</td><td className="numeric">{row.decay ?? <span title="Không có dữ liệu decay" aria-label="Không có dữ liệu decay">—</span>}</td>
      <td>{row.passed ? <b>PASS</b> : row.status || "Đang chờ"}</td><td><code>{row.expression}</code></td>
    </tr>)}</tbody></table></div>}
  </section>;
}

export function Memetic() {
  const [client] = useState(() => new MemeticClient());
  const [cap, setCap] = useState<Capabilities | null>(null);
  const [catalog, setCatalog] = useState<Catalog | null>(null);
  const [form, setForm] = useState(defaultForm);
  const [plan, setPlan] = useState<Preview | null>(null);
  const [run, setRun] = useState<Run | null>(null);
  const [history, setHistory] = useState<Run[]>([]);
  const R = useResearch();
  const incoming = R.regularDraft?.target==="memetic" ? R.regularDraft : null;
  const [params,setParams] = useSearchParams();
  const selected = params.get("run") || "";
  const setSelected = (run:string) => setParams(run ? {run} : {},{replace:true});
  const [lost,setLost]=useState<string[]>([]);
  const [fromExplorer,setFromExplorer]=useState("");
  const [watch, setWatch] = useState("");
  const [refresh, setRefresh] = useState(0);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [now, setNow] = useState(seconds);
  const [sourceFilter, setSourceFilter] = useState("");
  const [runnerConfirmation, setRunnerConfirmation] = useState<GrandOrderRunnerAction | null>(null);
  const grandOrder = cap?.grand_order_runner;
  const activeRun = !!cap?.run && isActive(cap.run.status);
  const waitingForRelease = !!grandOrder?.pause_requested && grandOrder.occupied && !activeRun;

  useEffect(() => {
    if (!waitingForRelease) return;
    let active = true;
    let attempts = 0;
    let timer: number;
    const poll = async () => {
      try {
        const info = await client.capabilities();
        if (!active) return;
        setCap(current => current?.owner === info.owner ? info : current);
        if (!info.grand_order_runner?.occupied || !info.grand_order_runner.pause_requested) return;
      } catch {
        return; // Manual refresh can recover a disconnected session.
      }
      if (++attempts < 15) timer = window.setTimeout(poll, 3000);
    };
    timer = window.setTimeout(poll, 3000);
    return () => { active = false; window.clearTimeout(timer); };
  }, [client, waitingForRelease, cap?.owner]);

  useEffect(() => {
    let active = true;
    Promise.all([client.capabilities(),client.runs()]).then(async ([info, page]) => {
      if (!active) return;
      setCap(info);
      setHistory(page.runs);
      const item = selected ? page.runs.find(r=>r.run_id===selected) ?? await client.run(selected) : info.run;
      if (!active) return;
      if (item && !page.runs.some(r=>r.run_id===item.run_id)) setHistory([item,...page.runs]);
      if (!item || isActive(item.status)) {
        setRun(item);
        setWatch(item?.run_id ?? "");
      } else {
        setWatch("");
        const detail = await client.run(item.run_id);
        if (active && detail) setRun(detail);
      }
    }).catch(reason => { if (active) setError(problem(reason)); });
    return () => { active = false; client.invalidate(); };
  }, [client, refresh, selected]);

  useEffect(() => {
    if (!incoming || !cap?.can_run || watch) return;
    let alive=true;
    setBusy("catalog");
    setPlan(null);
    const open=async()=>{
      if (cap.owner!==incoming!.owner) throw new Error("Bản nháp không thuộc tài khoản hiện tại.");
      const d=await client.openDraft(incoming!.draft_id,cap.owner,"memetic");
      if (!alive) return;
      const base=await client.catalog(d.market);
      if (!alive || !base) return;
      const datasets=d.datasets.filter(key=>base.datasets.some(ds=>ds.id===key));
      const data=datasets.length ? await client.catalog({...d.market,datasets}) : base;
      if (!alive || !data) return;
      if (data.region!==d.market.region || data.delay!==d.market.delay || data.universe!==d.market.universe)
        throw new Error("Thị trường của bản nháp không còn khả dụng.");
      const fields=d.fields.filter(([ds,f])=>datasets.includes(ds) && data.fields.some(row=>row.dataset_id===ds && row.field_id===f));
      setLost([...d.datasets.filter(ds=>!datasets.includes(ds)), ...d.fields.filter(p=>!fields.includes(p)).map(p=>p.join("/"))]);
      const options=data.markets.find(m=>m.region===data.region && m.delay===data.delay)?.neutralizations || [];
      setForm({...defaultForm,...d.market,datasets,field_scope:fields,neutralization:options.includes("INDUSTRY")?"INDUSTRY":options[0]||""});
      setFromExplorer("Data Explorer · "+datasets.length+" dataset · "+fields.length+" field đã chọn");
      setCatalog(data);
      setError("");
      R.setRegularDraft(null);
    };
    void open().catch(e=>{if(alive) setError(problem(e))}).finally(()=>{if(alive) setBusy("")});
    return ()=>{alive=false;client.invalidate();setBusy("")};
  },[cap,incoming,watch,client]);

  useEffect(() => {
    if (!plan) return;
    const tick = window.setInterval(() => setNow(seconds()), 1000);
    return () => window.clearInterval(tick);
  }, [plan]);

  useEffect(() => {
    if (!watch) return;
    let active = true;
    let timer = 0;
    async function poll() {
      try {
        const result = await client.run(watch);
        if (!active) return;
        if (!result) {
          timer = window.setTimeout(poll, 1000);
          return;
        }
        setError(previous=>previous.includes("Đang kết nối lại") ? "" : previous);
        setRun(result);
        setHistory(items=>items.map(item=>item.run_id === result.run_id ? result : item));
        if (isActive(result.status)) timer = window.setTimeout(poll, 2000);
        else {
          setSelected(result.run_id);
          setWatch("");
          setRefresh(n => n + 1);
        }
      } catch (reason) {
        if (active) {
          setError(problem(reason) + " Đang kết nối lại theo mã ca.");
          if (problem(reason).includes("phiên")) {
            setRun(null); setHistory([]); setCap(null); setPlan(null); setCatalog(null);
            setWatch(""); setSelected(""); setError(problem(reason)+" Sau khi đăng nhập, chọn Cập nhật trạng thái.");
            return;
          }
          timer = window.setTimeout(poll, 5000);
        }
      }
    }
    void poll();
    return () => { active = false; window.clearTimeout(timer); };
  }, [client, watch, refresh]);

  function edit(changes: Partial<Form>) {
    client.invalidate();
    setPlan(null);
    setError("");
    setForm(current => ({...current,...changes}));
  }

  function reload() {
    edit({});
    setRunnerConfirmation(null);
    setLost([]);
    setFromExplorer("");
    setForm(defaultForm);
    setSelected("");
    setRun(null);
    setWatch("");
    setCatalog(null);
    setCap(null);
    setRefresh(n => n + 1);
  }

  async function refreshCatalog() {
    setBusy("catalog");
    setPlan(null);
    setError("");
    try {
      const {region,delay,universe}=form;
      const base=await client.catalog({region,delay,universe});
      if(!base)return;
      const datasets=form.datasets.filter(key=>base.datasets.some(d=>d.id===key &&
        (form.pyramid==null || form.pyramid===d.pyramid)));
      const data=datasets.length?await client.catalog({region,delay,universe,datasets}):base;
      if(!data)return;
      const fields=form.field_scope.filter(([ds,id])=>datasets.includes(ds) &&
        data.fields.some(f=>f.dataset_id===ds && f.field_id===id));
      const invalid=[...form.datasets.filter(ds=>!datasets.includes(ds)),
        ...form.field_scope.filter(pair=>!fields.includes(pair)).map(p=>p.join("/"))];
      const options=data.markets.find(m=>m.region===region && m.delay===delay)?.neutralizations || [];
      if(!options.includes(form.neutralization))invalid.push(form.neutralization);
      setLost(prev=>[...new Set([...prev,...invalid])]);
      setCatalog(data);
      setFromExplorer("");
      setForm({...form,datasets,field_scope:fields,neutralization:options.includes(form.neutralization)?form.neutralization:options[0]||""});
    }catch(e){setError(problem(e))}finally{setBusy("")}
  }

  async function load(selection?: Form) {
    setBusy("catalog");
    setError("");
    setPlan(null);
    try {
      const data = await client.catalog(selection);
      if (!data) return;
      const {region,delay,universe} = data;
      const market = data.markets.find(row => row.region === region && row.delay === delay);
      const source = selection ?? defaultForm;
      const neutralization = market?.neutralizations.includes(source.neutralization)
        ? source.neutralization : market?.neutralizations[0] ?? "";
      setForm({...source,region,delay,universe,neutralization});
      setCatalog(data);
      setSourceFilter("");
    } catch (reason) {
      setError(problem(reason));
    } finally { setBusy(""); }
  }

  function chooseMarket(region: string, delay?: number, universe?: string) {
    const next = catalog?.markets.find(m => m.region === region && (delay == null || m.delay === delay));
    if (!next) return;
    if(form.datasets.length) setLost(form.field_scope.length?form.field_scope.map(p=>p.join("/")):form.datasets);
    setFromExplorer("");
    void load(selectionForMarket(form,region,next.delay,universe ?? next.universes[0]));
  }

  function chooseDataset(id: string, selected: boolean) {
    const datasets = selected ? [...form.datasets, id] : form.datasets.filter(key => key !== id);
    void load({...form, datasets, field_scope: form.field_scope.filter(([key]) => datasets.includes(key))});
  }

  function chooseField(dataset: string, field: string, selected: boolean) {
    const pair: FieldPair = [dataset, field];
    edit({field_scope: selected ? [...form.field_scope, pair] :
      form.field_scope.filter(([d,f]) => d !== dataset || f !== field)});
  }

  async function preview() {
    if (!catalog) return;
    setError("");
    setBusy("preview");
    setPlan(null);
    try {
      const result = await client.preview(draft(form, catalog));
      if (result) { setNow(seconds()); setPlan(result); }
    } catch (reason) { setError(problem(reason)); }
    finally { setBusy(""); }
  }

  async function confirm() {
    if (busy || !plan || !cap?.can_run || watch) return;
    setBusy("confirm");
    setPlan(null);
    setError("");
    try {
      const start = await client.confirm();
      setRun(null);
      setWatch(start.run_id);
      setSelected(start.run_id);
    } catch (reason) {
      setCap(null);
      setError(problem(reason) + " Cập nhật trạng thái để kiểm tra ca đã nhận.");
    } finally { setBusy(""); }
  }

  async function command(action: Control) {
    if (!run || busy) return;
    setBusy("command");
    setError("");
    try {
      await client.command(run,action);
    } catch (reason) {
      setError(problem(reason)+" Đọc lại lệnh đã lưu trước khi thử lại.");
    } finally {
      setRefresh(n=>n+1);
      setBusy("");
    }
  }

  async function commandRunner(action: GrandOrderRunnerAction) {
    if (busy || !cap) return;
    setBusy("runner");
    setError("");
    setRunnerConfirmation(null);
    try {
      await client.grandOrderRunner(cap.owner, action);
    } catch (reason) {
      setError(problem(reason));
    } finally {
      setRefresh(n => n + 1);
      setBusy("");
    }
  }

  const locked = !!busy || !!watch || !cap?.can_run;
  const market = catalog?.markets.find(m => m.region === form.region && m.delay === form.delay);
  const datasets = catalog?.datasets.filter(d => form.pyramid == null || d.pyramid === form.pyramid) ?? [];
  const remaining = plan ? Math.max(0, Math.ceil(plan.expires_at - now)) : 0;
  const budget = form.search_seeds * form.search_budget_per_seed;

  return <div className="mo-screen">
    <style>{styles}</style>
    <header className="mo-title">
      <div><h1>Memetic</h1><p>Thiết lập tìm kiếm Regular và theo dõi số lượt theo từng vòng.</p></div>
      <div className="mo-state">
        {cap && <span>{cap.offline ? "OFFLINE" : "BRAIN"} · {runnerName[cap.runner] ?? cap.runner}</span>}
        <Link to={"/results?source=memetic"+(run?"&run_id="+encodeURIComponent(run.run_id):"")}>Results · Memetic</Link>
        <button type="button" disabled={!!busy} onClick={reload}>Cập nhật trạng thái</button>
      </div>
    </header>
    {error && <p role="alert" className="mo-warning">{error}</p>}
    {incoming && <p className="mo-hint">Đang giữ bản nháp Data Explorer. Cần quyền lập ca để mở.
      <button type="button" onClick={()=>R.setRegularDraft(null)}>Đóng bản nháp</button></p>}
    {fromExplorer && <p role="status">{fromExplorer}</p>}
    {!!lost.length && <section className="mo-warning" role="alert">
      Đã bỏ các lựa chọn không còn hợp lệ · {lost.join(", ")}. Nếu không chọn field, ca dùng toàn bộ field hợp lệ.
      <button type="button" onClick={()=>setLost([])}>Xác nhận phạm vi hiện tại</button>
    </section>}
    {cap?.offline && <p className="mo-hint">Đang dùng dữ liệu thử. Mô phỏng và kết quả đều được tạo tại máy.</p>}
    {cap && <p className="mo-hint">Giám sát runner khi Katyusha đang mở · {cap.auto_recovery ? "Bật" : "Tắt"}
      {" · "}Lịch Grand Order trên Windows · {schedulerName[cap.scheduler] ?? "Chưa xác định"}</p>}
    {cap?.auto_recovery && grandOrder && (grandOrder.occupied || grandOrder.pause_requested) && <section className="mo-intro">
      <h2>Runner Grand Order</h2>
      <p role="status">
        {grandOrder.pause_requested
          ? waitingForRelease ? "Đã lưu lệnh dừng. Đang chờ runner nhả quyền." : "Đã tạm dừng khởi động Grand Order."
          : grandOrder.can_pause ? "Runner đang rảnh nhưng vẫn giữ quyền mô phỏng. Dừng runner để lập ca ở Katyusha."
          : "Tài khoản còn ca hoạt động. Hãy kết thúc ca trước khi dừng runner."}
      </p>
      {runnerConfirmation ? <>
        <p>{runnerConfirmation === "pause"
          ? "Dừng runner Grand Order và tạm ngừng tự khởi động trên Windows? Lịch sử và biên nhận vẫn được lưu."
          : "Cho phép Grand Order khởi động lại theo lịch Windows?"}</p>
        <div className="mo-state">
          <button type="button" disabled={!!busy || (runnerConfirmation === "pause" ? !grandOrder.can_pause : !grandOrder.can_resume)}
            onClick={() => void commandRunner(runnerConfirmation)}>Xác nhận</button>
          <button type="button" onClick={() => setRunnerConfirmation(null)}>Quay lại</button>
        </div>
      </> : <>
        {grandOrder.can_pause && <button type="button" disabled={!!busy}
          onClick={() => setRunnerConfirmation("pause")}>Dừng runner Grand Order</button>}
        {grandOrder.can_resume && <button type="button" disabled={!!busy}
          onClick={() => setRunnerConfirmation("resume")}>Cho phép Grand Order chạy lại</button>}
      </>}
    </section>}
    {cap?.restart_limited && <p className="mo-warning">Đã đạt giới hạn mở lại trong 10 phút. Giữ nguyên ca đã lưu.</p>}
    {!cap && !error && <p role="status">Đang kiểm tra runner…</p>}
    {cap && !cap.can_run && !watch && (!cap.auto_recovery || !grandOrder?.occupied) &&
      <p role="status">Chế độ chỉ đọc. Kiểm tra quyền chạy Memetic hoặc ca đang giữ quyền.</p>}
    {cap?.can_run && !watch && !catalog && !incoming &&
      <section className="mo-intro">
        <h2>Lập ca Regular</h2>
        <p>Tải danh mục của phiên hiện tại để chọn thị trường, dataset và field trước khi tính ngân sách.</p>
        <button type="button" className="mo-main" disabled={locked} onClick={() => void load()}>
          {busy ? "Đang tải…" : "Tải danh mục"}
        </button>
      </section>}
    {catalog && cap && !watch && <div className="mo-layout">
      <fieldset disabled={locked} className="mo-form">
        <legend>Cấu hình ca</legend>
        <section>
          <h2>Chế độ chạy</h2>
          <div className="mo-grid">
            <label>Chế độ<select value={form.mode} onChange={e=>edit({mode:e.target.value as Form["mode"]})}>
              <option value="finite">Hữu hạn</option><option value="continuous">Liên tục</option>
            </select></label>
            <Numeric label="Vòng mỗi chu kỳ" min={1} max={15} value={form.rounds} onChange={rounds=>edit({rounds})}/>
          </div>
          {form.mode==="continuous" && <p className="mo-warning">Tự lặp với cùng cấu hình cho đến khi dừng. Đóng tab chỉ ngừng theo dõi.</p>}
        </section>
        <section>
          <h2>Thị trường</h2>
          <div className="mo-grid">
            <label>Region<select value={form.region} onChange={e => chooseMarket(e.target.value)}>
              <Options values={[...new Set(catalog.markets.map(m => m.region))]} /></select></label>
            <label>Delay<select value={form.delay} onChange={e => chooseMarket(form.region, Number(e.target.value))}>
              <Options values={catalog.markets.filter(m => m.region === form.region).map(m => m.delay)} /></select></label>
            <label>Universe<select value={form.universe} onChange={e => chooseMarket(form.region,form.delay,e.target.value)}>
              <Options values={market?.universes ?? []} /></select></label>
            <label>Trung hòa<select value={form.neutralization} onChange={e => edit({neutralization:e.target.value})}>
              <Options values={market?.neutralizations ?? []} /></select></label>
          </div>
        </section>
        <section>
          <header><h2>Nguồn dữ liệu</h2>
            <button type="button" onClick={()=>void refreshCatalog()}>Làm mới danh mục</button>
            <small>{busy === "catalog" ? "Đang tải…" : form.datasets.length + " dataset đã chọn"}</small></header>
          <div className="mo-grid">
            <label>Pyramid<select value={form.pyramid ?? ""} onChange={e => {
              const pyramid = e.target.value ? Number(e.target.value) : null;
              if(form.datasets.length)setLost(form.field_scope.length?form.field_scope.map(p=>p.join("/")):form.datasets);
              setFromExplorer("");
              void load({...form,pyramid,require_pyramid_check:pyramid != null && form.require_pyramid_check,
                datasets:[],field_scope:[]});
            }}>
              <option value="">Tất cả</option>
              <Options values={[...new Set(catalog.datasets.flatMap(d => d.pyramid == null ? [] : [d.pyramid]))].sort((a,b) => a-b)} />
            </select></label>
            <label className="mo-check"><input type="checkbox" disabled={form.pyramid == null}
              checked={form.require_pyramid_check} onChange={e => edit({require_pyramid_check:e.target.checked})} />Kiểm tra Pyramid</label>
            <label>Tìm dataset<input type="search" placeholder="Tên hoặc ID" value={sourceFilter}
              onChange={e => setSourceFilter(e.target.value)} /></label>
          </div>
          <p className="mo-hint">{form.datasets.join(" → ") || "Bỏ trống để xét tất cả dataset hợp lệ."}</p>
          <div className="mo-list">{datasets.filter(row => row.id.toLowerCase().includes(sourceFilter.trim().toLowerCase()))
            .map(row => <label key={row.id} className="mo-check">
              <input type="checkbox" checked={form.datasets.includes(row.id)}
                onChange={e => chooseDataset(row.id,e.target.checked)} />{row.id}
            </label>)}</div>
          {form.datasets.length > 0 && <details><summary>Field · {form.field_scope.length || "Tất cả"}</summary>
            <div className="mo-list">{catalog.fields.filter(row => form.datasets.includes(row.dataset_id)).map(row =>
              <label key={JSON.stringify([row.dataset_id,row.field_id])} className="mo-check">
                <input type="checkbox" checked={form.field_scope.some(([d,f]) => d === row.dataset_id && f === row.field_id)}
                  onChange={e => chooseField(row.dataset_id,row.field_id,e.target.checked)} />
                {row.dataset_id} / {row.field_id} · {row.type}
              </label>)}</div>
          </details>}
          <details><summary>{catalog.operators.length} operator Regular</summary>
            <code>{catalog.operators.join(", ")}</code></details>
          {catalog.exclusions.map((message,i) => <p key={i} className="mo-warning">{message}</p>)}
        </section>
        <section>
          <h2>Công thức</h2>
          <div className="mo-grid">
            <label>Ghép term<select value={form.combination_mode}
              onChange={e => edit(combination(form,e.target.value as Combination))}>
              <option value="legacy">Memetic cũ</option><option value="neworder">Neworder</option>
            </select></label>
            <label>Mẫu<select value={form.template_set} onChange={e => edit({template_set:e.target.value})}>
              <Options values={["legacy","numeric_v1","dune"]} /></select></label>
            <label className="mo-check"><input type="checkbox" disabled={form.combination_mode === "legacy"}
              checked={form.mixed_datasets} onChange={e => edit({mixed_datasets:e.target.checked})} />Ghép hai nguồn</label>
          </div>
          <div className="mo-grid">
            <label>Window (ngày)<input value={form.windows} onChange={e => edit({windows:e.target.value})} /></label>
            <Numeric label="Backfill" min={2} max={365} hint="Theo tín hiệu" value={form.backfill_window}
              onChange={value => edit({backfill_window:Number.isNaN(value) ? null : value})} />
            <Numeric label="Smoothing" min={2} max={365} hint="Tắt" value={form.smoothing_window}
              onChange={value => edit({smoothing_window:Number.isNaN(value) ? null : value})} />
          </div>
        </section>
        <section>
          <h2>Ngân sách và CPU</h2>
          <div className="mo-grid">
            <Numeric label="Probe" min={6} max={100} value={form.probes} onChange={probes => edit({probes})} />
            <Numeric label="Batch probe" min={1} max={10} value={form.probe_batch_size}
              onChange={probe_batch_size => edit({probe_batch_size})} />
            <Numeric label="Nhóm song song" min={1} max={4} value={form.concurrency} onChange={concurrency => edit({concurrency})} />
          </div>
          <div className="mo-grid">
            <Numeric label="Seed" min={1} max={8} value={form.search_seeds} onChange={search_seeds => edit({search_seeds})} />
            <Numeric label="Lượt / seed" min={1000} max={60000} value={form.search_budget_per_seed}
              onChange={search_budget_per_seed => edit({search_budget_per_seed})} />
            <Numeric label="Trần tiến trình" min={1} max={4} value={form.search_max_workers}
              onChange={search_max_workers => edit({search_max_workers})} />
          </div>
          <p className="mo-hint">Tối đa 180.000 lượt tại máy. Chọn tối đa 20 ứng viên, chia nhóm tối đa 10 alpha.</p>
        </section>
        <section>
          <h2>Biến thể</h2>
          <div className="mo-grid">
            <label className="mo-check"><input type="checkbox" checked={form.mutations_enabled}
              onChange={e => edit({mutations_enabled:e.target.checked})} />Mutation</label>
            {form.mutations_enabled && <Numeric label="Xác suất (%)" min={0} max={100}
              value={Number((form.mutation_probability * 100).toFixed(3))}
              onChange={percent => edit({mutation_probability:percent/100})} />}
            <label className="mo-check"><input type="checkbox" checked={form.pruning_enabled}
              onChange={e => edit({pruning_enabled:e.target.checked})} />Bỏ từng term</label>
          </div>
        </section>
      </fieldset>
      <aside className="mo-side">
        <header><h2>Dự toán</h2><small>{form.rounds} vòng · {form.mode==="continuous"?"Liên tục":"Hữu hạn"}</small></header>
        <ExecutionScope scope={form} />
        <ExecutionFacts facts={[
          ["Vòng mỗi chu kỳ", form.rounds], ["Seed × lượt mỗi seed", form.search_seeds + " × " + format(form.search_budget_per_seed)],
          ["Batch probe", form.probe_batch_size], ["Nhóm song song", form.concurrency],
        ]} />
        {plan ? <Estimate plan={plan} /> : <>
          <div className="mo-total"><strong>{Number.isFinite(budget) ? format(budget) : "—"}</strong> lượt tại máy</div>
          <p className="mo-hint">Xem trước để kiểm tra cấu hình và số mô phỏng tối đa. Bước này chưa gửi mô phỏng.</p>
        </>}
        {plan && <p role="status">{remaining ? "Còn " + remaining + " giây để xác nhận." : "Dự toán hết hạn. Hãy xem trước lại."}</p>}
        {error && <p className="mo-warning">{error}</p>}
        <button type="button" disabled={locked || !!lost.length || !!incoming} className={plan && remaining ? "" : "mo-main"} onClick={() => void preview()}>
          {busy === "preview" ? "Đang kiểm tra…" : "Xem trước"}</button>
        {plan && <button type="button" disabled={locked || !remaining} className="mo-main" onClick={() => void confirm()}>
          {cap.offline ? "Xác nhận chạy offline" : "Xác nhận chạy trên BRAIN"}</button>}
        {busy === "confirm" && <p role="status">Đang giao ca…</p>}
      </aside>
    </div>}
    {history.length > 0 && <label>Ca gần đây
      <select disabled={!!busy} value={run?.run_id ?? ""} onChange={event=>{
        setWatch(""); setRun(null); setSelected(event.target.value); setError("");
      }}>
        {history.map(r=><option key={r.run_id} value={r.run_id}>{r.run_id.slice(0,12)} · {r.status} · {r.completed} vòng</option>)}
      </select>
    </label>}
    {run && <>
      <RunProgress key={run.run_id} run={run} busy={!!busy} canControl={!!cap?.auto_recovery} send={command}/>
      {run.results.length>0 && <Results run={run} offline={!!cap?.offline} />}
    </>}
  </div>;
}

export default Memetic;
