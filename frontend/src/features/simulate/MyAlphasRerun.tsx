import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { startSimulation } from "./simulationRequest";
import { waitForJob, type AceJob } from "../../lib/jobs";
import { useWorkspaceStorage } from "../../lib/persist";
import { WorkspaceHeading } from "../ReviewWorkspace";

export const myAlphasRerunRoute = "/simulate?from=my-alphas";
export const myAlphasRerunKey = (account: string) => "ace2:my-alphas-sim-handoff:" + account;

export type RerunGroup = {
  label: string;
  expressions: string[];
  alpha_ids: string[];
  settings: {
    instrument: string;
    region: string;
    delay: number;
    universes: string[];
    neutralizations: string[];
    decay: number;
    truncation: number;
    pasteurization: string;
    unit_handling: string;
    nan_handling: string;
    max_trade: string;
    test_period: string;
  };
};

type RerunHandoff = { queue: RerunGroup[]; jobId?: string };
type BatchResult = { label: string; simulated?: number; passed?: number; error?: string; skipped?: string };

export function MyAlphasRerun({ account }: { account: string }) {
  const storageKey = myAlphasRerunKey(account);
  const workspace = useWorkspaceStorage();
  const [handoff, setHandoff] = useState<RerunHandoff | null>(() => {
    try {
      const value = JSON.parse(sessionStorage.getItem(storageKey) || "null");
      return value?.queue?.length ? value : null;
    } catch { return null; }
  });
  function readPolicy() {
    try { return JSON.parse(workspace.read("sim:cache-policy") || '"fresh"'); }
    catch { return "cache_only"; }
  }
  const cachePolicy = readPolicy();
  const [job, setJob] = useState<AceJob>();
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState("");
  const submitting = useRef(false);
  const jobId = handoff?.jobId;

  useEffect(() => {
    if (!jobId) return;
    const controller = new AbortController();
    void waitForJob(jobId, { signal: controller.signal, onUpdate: setJob, stopOnLookupError: true })
      .then(setJob)
      .catch(() => { if (!controller.signal.aborted) setError("Không đọc được trạng thái ca Rerun."); });
    return () => controller.abort();
  }, [jobId]);

  async function start() {
    if (!handoff || jobId || submitting.current) return;
    submitting.current = true;
    setStarting(true);
    setError("");
    const readLimit = (name: string, fallback: number) => {
      const value = Number(workspace.read(name));
      return Number.isInteger(value) && value > 0 ? value : fallback;
    };
    try {
      const result = await startSimulation("/simulate/batch", account, {
        cache_policy: cachePolicy === "cache_only" ? "cache_only" : readPolicy(),
        ...handoff.queue[0].settings,
        batches: handoff.queue,
        concurrency: readLimit("sim:conc", 3),
        limit_of_multi: readLimit("sim:multi", 10),
        tag: localStorage.getItem("ace2-tag") || "",
        winner_tag: localStorage.getItem("ace2-winnertag") || "",
      });
      if (result.error || !result.job_id) {
        setError(result.error || "Không tạo được ca Rerun.");
        return;
      }
      const accepted = { ...handoff, jobId: result.job_id };
      setHandoff(accepted);
      sessionStorage.setItem(storageKey, JSON.stringify(accepted));
      window.dispatchEvent(new CustomEvent("ace-job-started", { detail: result.job_id }));
    } catch {
      setError("Không lưu được trạng thái Rerun trong phiên trình duyệt.");
    } finally {
      setStarting(false);
      submitting.current = false;
    }
  }

  const batches: BatchResult[] = job?.result?.batches || [];
  return <div className="route-workspace">
    <WorkspaceHeading title="My Alphas Rerun" description="Xem lại các nhóm theo thị trường và cấu hình gốc của alpha."
      actions={<Link className="btn ghost sm" to="/simulate">Về bản nháp Simulation</Link>} />
    {!handoff ? <p role="status">Chưa có alpha để chạy lại. <Link to="/my-alphas">Mở My Alphas</Link></p> :
      <section className="panel" style={{ padding: 16 }}>
        <p>Bản nháp và Batch Queue của Simulation được giữ riêng. Cache · {cachePolicy}</p>
        {handoff.queue.map((group, index) => <details key={index} open={handoff.queue.length === 1}>
          <summary>{group.label} · {group.expressions.length} công thức · Kỳ thử {group.settings.test_period}</summary>
          <ul>{group.expressions.map((expression, i) => <li key={i}><code>{group.alpha_ids[i]} · {expression}</code></li>)}</ul>
        </details>)}
        <button type="button" className="btn sm" disabled={starting || !!jobId} onClick={() => void start()}>
          {starting ? "Đang giao ca…" : "Chạy lại các alpha đã chọn"}
        </button>
        {jobId && <p role={job?.error ? "alert" : "status"}>
          Ca {jobId} · {job?.error || job?.message || job?.status || "Đang chờ trạng thái"}
        </p>}
        {error && <p role="alert">{error}</p>}
        {batches.length > 0 && <ul aria-label="Kết quả Rerun">
          {batches.map((batch, index) => <li key={index}>
            {batch.label} · {batch.error || batch.skipped || ("PASS " + (batch.passed ?? 0) + "/" + (batch.simulated ?? 0))}
          </li>)}
        </ul>}
      </section>}
  </div>;
}
