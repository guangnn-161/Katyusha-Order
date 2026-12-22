/** Typed form and request lifecycle for the Regular campaign screen. */
export type Combination = "legacy" | "neworder";
export type Market = { region: string; delay: number; universes: string[]; neutralizations: string[] };
type Selection = { region: string; delay: number; universe: string };
export type Catalog = Selection & {
  markets: Market[];
  datasets: { id: string; pyramid: number | null }[];
  fields: { dataset_id: string; field_id: string; type: string }[];
  operators: string[]; exclusions: string[]; catalog_revision: string;
};
export type FieldPair = [string, string];
export const defaultForm = {
  mode: "finite" as "finite" | "continuous", rounds: 1,
  region: "USA", delay: 1, universe: "TOP3000", neutralization: "INDUSTRY",
  pyramid: null as number | null, require_pyramid_check: false,
  datasets: [] as string[], field_scope: [] as FieldPair[],
  combination_mode: "legacy" as Combination, template_set: "legacy", mixed_datasets: false,
  windows: "5, 10, 22, 44, 88, 176", backfill_window: 22 as number | null,
  smoothing_window: null as number | null,
  probes: 100, probe_batch_size: 10, concurrency: 4, search_seeds: 1,
  search_budget_per_seed: 20_000, search_max_workers: 3,
  mutations_enabled: false, mutation_probability: 0.30, pruning_enabled: false,
};
export type Form = typeof defaultForm;

export function combination(form: Form, mode: Combination): Form {
  return {...form, combination_mode: mode, search_seeds: mode === "legacy" ? 1 : 3,
    mixed_datasets: mode === "neworder" && form.mixed_datasets};
}

export function draft(form: Form, catalog: Catalog) {
  const market = catalog.markets.find(m => m.region === form.region && m.delay === form.delay);
  if (!market?.universes.includes(form.universe) || !market.neutralizations.includes(form.neutralization)
      || form.region !== catalog.region || form.delay !== catalog.delay || form.universe !== catalog.universe)
    throw new Error("Chọn thị trường và trung hòa theo danh mục hiện tại.");
  if (form.datasets.some(id => !catalog.datasets.some(d => d.id === id &&
        (form.pyramid == null || form.pyramid === d.pyramid)))
      || form.field_scope.some(([d,f]) => !form.datasets.includes(d) ||
          !catalog.fields.some(row => row.dataset_id === d && row.field_id === f)))
    throw new Error("Kiểm tra lại dataset và field vừa chọn.");
  if (form.mixed_datasets && form.combination_mode !== "neworder")
    throw new Error("Chọn Neworder để ghép nguồn.");
  const integer = (n: number, min: number, max: number) => Number.isInteger(n) && min <= n && n <= max;
  if (!integer(form.rounds,1,15) || !["finite","continuous"].includes(form.mode))
    throw new Error("Chọn từ 1 đến 15 vòng mỗi chu kỳ.");
  const windows = form.windows.split(",").map(part => /^\d+$/.test(part.trim()) ? Number(part) : NaN);
  if (windows.length > form.probes || new Set(windows).size !== windows.length ||
      windows.some(n => !integer(n,2,365)) ||
      [form.backfill_window, form.smoothing_window].some(n => n != null && !integer(n,2,365)))
    throw new Error("Window phải là số nguyên từ 2 đến 365, không trùng và không vượt số probe.");
  if (!integer(form.probes,6,100) || !integer(form.probe_batch_size,1,10) || !integer(form.concurrency,1,4))
    throw new Error("Cần 6–100 probe, batch 1–10 và 1–4 nhóm.");
  if (!integer(form.search_seeds,1,8) || !integer(form.search_budget_per_seed,1000,60000)
      || !integer(form.search_max_workers,1,4) || form.search_seeds * form.search_budget_per_seed > 180_000)
    throw new Error("Chọn 1–8 seed, 1.000–60.000 lượt mỗi seed, tối đa 180.000 lượt và 1–4 tiến trình.");
  if (!(form.mutation_probability >= 0 && form.mutation_probability <= 1))
    throw new Error("Xác suất mutation phải từ 0 đến 100%.");
  return {...form, windows, catalog_revision: catalog.catalog_revision,
          candidate_limit: 20};
}

export type Control = "pause" | "resume" | "stop_new" | "stop_after_round" | "handoff";
export type Counts = {
  cycle?: number; accepted: number; reused: number; pending: number; timed_out: number; passed: number;
  reserved: number; late: number; closed_rounds: number;
};
export type Run = {
  control_revision: number; state: string; owner: string; controller: string; origin: string; mode: string;
  rounds: number; ordinal: number; cycle: number; cycle_ordinal: number; owner_health: string;
  updated: number; observed_at: number; due: number; stop?: { kind: string; target_ordinal: number; effective_at?: number };
  progress?: {
    cycles: Counts[]; total: Counts; run_slots: number; account_slots: number; coverage_skips: number;
    phases: Record<string,[number,number]>; batches: Record<string,[number,number]>;
    seeds: {seed:number;done:number;budget:number}[];
    per_phase: Record<string,{queued:number;accepted:number;reused:number;reserved:number}>;
  };
  run_id: string; status: string; reason?: string; notes?: string[]; phase: string; dataset: string; completed: number;
  results: { alpha_id: string; expression: string; decay: number; phase: string; status: string; passed: boolean }[];
};
export type GrandOrderRunnerAction = "pause" | "resume";
export type GrandOrderRunnerState = {
  occupied: boolean; pause_requested: boolean; can_pause: boolean; can_resume: boolean;
};
export type Capabilities = {
  owner: string;
  auto_recovery: boolean; restart_limited: boolean; scheduler:string; offline: boolean; can_run: boolean; can_read: boolean; runner: string; run: Run | null;
  grand_order_runner?: GrandOrderRunnerState;
};
export type Preview = {
  preview_id: string; digest: string; expires_at: number; effective_settings: Record<string,unknown>;
  warnings: string[]; exclusions: string[];
  budget: {
    alpha_per_round: number; alpha_max: number; probe_max: number; candidate_max: number;
    mutation_max: number; pruning_max: number; offline_evaluations: number;
    workers: number; reuse_min: number; quota: number | null;
  };
};

export class MemeticClient {
  private revision = 0;
  private poll = 0;
  private sealed: Preview | null = null;
  private request: typeof fetch;
  private clock: () => number;

  constructor(request: typeof fetch = fetch, clock = () => Date.now()/1000) {
    this.request = (...args) => request(...args);
    this.clock = clock;
  }

  private async api<T>(path: string, payload?: object): Promise<T> {
    let response: Response;
    try {
      response = await this.request("/api/memetic/" + path, {
        credentials: "same-origin", cache: "no-store",
        ...(payload && {
          method: "POST", body: JSON.stringify(payload),
          headers: {"Content-Type":"application/json", "X-Memetic-Request":"1"},
        }),
      });
    } catch {
      throw new Error("Mất kết nối với Katyusha.");
    }
    if (response.status === 401) {
      this.invalidate();
      this.poll++;
      throw new Error("Hết phiên Katyusha. Đăng nhập lại đúng tài khoản để tiếp tục.");
    }
    const result = await response.json().catch(() => null);
    if (!response.ok || !result)
      throw new Error(result?.message || "Katyusha chưa trả dữ liệu hợp lệ.");
    return result;
  }

  saveDraft(input: object) { return this.api<RegularDraft>("drafts",input); }
  async openDraft(id:string, owner:string, target:DraftRef["target"]) {
    const data = await this.api<RegularDraft>("drafts/"+encodeURIComponent(id));
    if (data.owner!==owner || data.target!==target || data.draft_id!==id)
      throw new Error("Bản nháp không thuộc phiên hoặc màn hình này.");
    return data;
  }
  results(filters: Scope, cursor=0) {
    const query = new URLSearchParams({...filters,cursor:String(cursor),limit:"25"});
    return this.api<ResultPage>("results?"+query);
  }
  result(key:string) { return this.api<RegularResult>("results/"+encodeURIComponent(key)); }
  checkPreview(filters: Scope) { return this.api<CheckPreview>("rechecks/preview",{filters}); }
  confirmChecks({preview_id,digest}: CheckPreview) { return this.api<CheckJob>("rechecks",{preview_id,digest}); }
  checkStatus() { return this.api<CheckJob>("rechecks/current"); }
  commandChecks(id:string, action:"pause"|"resume") {
    return this.api<CheckJob>("rechecks/"+encodeURIComponent(id)+"/commands",{command_id:crypto.randomUUID(),action});
  }

  capabilities() { return this.api<Capabilities>("capabilities"); }
  grandOrderRunner(owner: string, action: GrandOrderRunnerAction) {
    return this.api<GrandOrderRunnerState>("runner/grand-order",{owner,action});
  }
  runs(cursor = 0) {
    return this.api<{runs:Run[]; next_cursor: number|null}>("runs" + (cursor ? "?cursor="+cursor : ""));
  }

  async run(id: string) {
    const poll = ++this.poll;
    const result = await this.api<Run>("runs/" + encodeURIComponent(id));
    return poll === this.poll && result.run_id === id ? result : null;
  }

  command(run: Run, action: Control, command_id = crypto.randomUUID()) {
    this.poll++;
    return this.api<{control_revision:number}>("runs/" + encodeURIComponent(run.run_id) + "/commands", {
      action, command_id, control_revision:run.control_revision, ...(action === "handoff" && {confirmed:true}),
    });
  }

  invalidate() {
    this.sealed = null;
    return ++this.revision;
  }

  private async latest<T>(pending: Promise<T>) {
    const revision = this.invalidate();
    try {
      const value = await pending;
      return this.revision === revision ? value : null;
    } catch (error) {
      if (this.revision === revision) throw error;
      return null;
    }
  }

  catalog(selection: Partial<Selection> & {datasets?: string[]} = {}) {
    const query = new URLSearchParams();
    for (const name of ["region","delay","universe"] as const)
      if (selection[name] != null) query.set(name, String(selection[name]));
    if (selection.datasets?.length) query.set("datasets", selection.datasets.join(","));
    return this.latest(this.api<Catalog>("catalog" + (query.size ? "?" + query : "")));
  }

  async preview(plan: ReturnType<typeof draft>) {
    const result = await this.latest(this.api<Preview>("previews", plan));
    if (result) this.sealed = result;
    return result;
  }

  async confirm() {
    const seal = this.sealed;
    this.invalidate();
    if (!seal || !(seal.expires_at > this.clock())) throw new Error("Cần xem trước lại cấu hình.");
    return this.api<{run_id:string; status:string; duplicate:boolean}>("runs", {
      preview_id: seal.preview_id, digest: seal.digest, request_id: crypto.randomUUID(),
    });
  }
}

export type DraftRef = {draft_id:string; owner:string; target:"memetic"|"simulation"|"evolution"};
type Settings = {decay:number; nanHandling:string; neutralization:string; pasteurization:string;
  truncation:number; testPeriod?:string; maxTrade?:string; unitHandling?:string; instrumentType?:string};
export type RegularDraft = DraftRef & {
  source:string; revision:number; parent_ids:string[]; market:Selection; datasets:string[]; fields:FieldPair[];
  expressions:string[]; settings:Settings; conflicts:string[];
};
export type Scope = Record<string,string>;
export type CheckPreview = {preview_id:string; digest:string; sorted_alpha_ids:string[]; expires_at:number};
export type CheckJob = {id:string;status:string; total:number; attempts:number; checked:number;
  with_values:number;missing:number;due:number;note:string;counts:Record<string,number>};
export type RegularResult = {
  key:string; owner:string; alpha_id:string|null; alpha_url:string|null; run_id:string|null; worker_id:string;
  phase:string; profile:string; group_id:string; payload_key:string; date:string; method:string; origin:string;
  expression:string; settings:Settings; market:Selection; fields:FieldPair[]; sources:string[]; terms:unknown[];
  lineage:Record<string,unknown>; H:number|null; estimates:unknown; measurements:Record<string,number|null>;
  checks:Record<string,{result:string; value?:number}>; notes:string[]; fallback?:string; verdict:string;
  pass_recorded:boolean; submitted:boolean; pending_reason:string; late:boolean; reused:boolean; status:string;
  eligible:boolean; recheck?:string; pnl?:[string,number][];
};
export type ResultPage = {items:RegularResult[];total:number;unique_ids:number;runs:number;passed:number;
  submitted:number;next_cursor:number|null};

export function draftConflicts(data:RegularDraft, market:Selection) {
  const issues = new Set(data.conflicts.filter(x=>!(data.target==="evolution" && x.startsWith("Evolution hiện chỉ nhận 1–2 field."))));
  if (data.market.region!==market.region || data.market.delay!==market.delay || data.market.universe!==market.universe)
    issues.add("Thị trường đang mở khác thị trường của bản nháp.");
  if (data.target==="evolution" && data.fields.length>4)
    issues.add("Evolution nhận tối đa 4 field. Giữ nguyên công thức nhiều field để xem.");
  if (data.target!=="memetic") {
    const s=data.settings;
    if (s.decay==null || !s.nanHandling || !s.neutralization || s.truncation==null || !s.pasteurization ||
        (s.instrumentType && s.instrumentType!=="EQUITY") || (s.unitHandling && s.unitHandling!=="VERIFY"))
      issues.add("Thiếu cấu hình nguồn hoặc chế độ xử lý đơn vị không tương thích.");
    const probeDraft = data.source==="probe" && data.target==="evolution";
    const limit = probeDraft ? 4 : 1;
    if (!data.expressions.length || data.expressions.length>limit || data.expressions.some(expr=>!expr.trim() || /[\r\n]/.test(expr)))
      issues.add(probeDraft ? "Chọn 1–4 term, mỗi công thức một dòng." :
        "Cần một biểu thức một dòng để tránh tách thành nhiều alpha.");
  }
  return Array.from(issues);
}

export function selectionForMarket(form:Form,region:string,delay:number,universe=form.universe):Form {
  return {...form,region,delay,universe,datasets:[],field_scope:[],pyramid:null,require_pyramid_check:false};
}
