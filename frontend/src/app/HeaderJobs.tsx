import { RegularJob, useRegularJob } from "./RegularJob";
import { useEffect, useRef, useState } from "react";
import { cancelJob, useRecentJobs } from "../lib/jobs";
import { useToast } from "../lib/toast";
import { Link } from "react-router-dom";
import { ActionDialog, executionTime } from "../features/ExecutionWorkspace";
import "./headerjobs.css";

interface Job { id: string; kind: string; status: string; message: string; total: number; done: number; }

const LABEL: Record<string, string> = {
  generate: "Generation", simulate: "Simulation", research: "Research", strategy: "Strategy Atlas",
  super: "SuperAlpha", super_suggest: "Super suggest", super_sim: "Super sim", selection: "Selection preview",
  rewrite: "Master prompt", "push-prompt": "Save prompt", "knowledge-judge": "AI verify",
  "knowledge-xregion": "Cross-region", "cross-region-sweep": "Cross-region sweep", "batch-queue": "Batch queue",
  "walk-forward": "Walk-forward", "prod-corr": "Prod-corr", correlation: "Correlation",
  "account-research-sync": "Account Metrics Sync", "my-alphas-sync": "My Alphas Sync", "catalog-sync": "Data Catalog Sync",
  evolve: "Evolution Study", evolution: "Evolution Study",
};
const WORDS: Record<string,string> = { ai:"AI", api:"API", llm:"LLM", pnl:"PnL", prod:"Production", corr:"Correlation", d0:"D0", d1:"D1" };
const label = (k: string) => LABEL[k] || String(k || "background-job")
  .trim().split(/[\s_-]+/).filter(Boolean)
  .map((word) => WORDS[word.toLowerCase()] || `${word.charAt(0).toUpperCase()}${word.slice(1).toLowerCase()}`)
  .join(" ");

// The tray observes the existing job feeds and opens automatically when work starts.
export function HeaderJobs() {
  const { toast, toastErr } = useToast();
  const { jobs, ready } = useRecentJobs(40);
  const [open, setOpen] = useState(false);
  const [stopId, setStopId] = useState("");
  const prev = useRef<Record<string, string>>({});
  const seeded = useRef(false);
  const trigger = useRef<HTMLButtonElement>(null);
  const panel = useRef<HTMLElement>(null);
  const userClosed = useRef(false);

  useEffect(() => {
    const list = jobs as Job[];
    if (seeded.current) {
      for (const job of list) {
        if (prev.current[job.id] === "running" && job.status !== "running") {
          if (job.status === "done") toast("✓ " + label(job.kind) + " finished.", "ok");
          else if (job.status === "error") toastErr(label(job.kind) + " failed.");
        }
      }
    }
    prev.current = Object.fromEntries(list.map((job) => [job.id, job.status]));
    seeded.current = true;
  }, [jobs]);

  const regular = useRegularJob();
  const running = jobs.filter((job) => job.status === "running");
  const stopping = running.find(job => job.id === stopId);
  const runningCount = Number(!!regular) + running.length;

  useEffect(() => {
    if (runningCount > 0) {
      if (!userClosed.current) setOpen(true);
    } else {
      userClosed.current = false;
      if (!panel.current?.contains(document.activeElement)) setOpen(false);
    }
  }, [runningCount]);

  function close() {
    userClosed.current = true;
    setOpen(false);
    trigger.current?.focus();
  }

  async function cancel(id: string) {
    const result = await cancelJob(id);
    if (result.error) toastErr(result.error);
    else if (result.cancelled) toast("Stopping job…", "warn");
  }

  return (
    <div className="hjobs" onKeyDown={(event) => {
      if (event.target instanceof HTMLElement && event.target.closest("dialog")) return;
      if (open && event.key === "Escape") {
        event.preventDefault();
        close();
      }
    }}>
      <button ref={trigger} type="button" className="shell-control hjobs-btn"
        onClick={() => { userClosed.current = open; setOpen(!open); }}
        aria-expanded={open} aria-controls={open ? "header-jobs-panel" : undefined}
        aria-label={"Jobs, " + runningCount + " running"}>
        Jobs <strong>{runningCount}</strong>
      </button>
      {open && (
        <section ref={panel} id="header-jobs-panel" className="hjobs-pop" aria-labelledby="header-jobs-title">
          <div className="hjobs-pophead">
            <h2 id="header-jobs-title">Tác vụ đang chạy · {runningCount}</h2>
            <button type="button" className="icon-btn" onClick={close} aria-label="Close jobs">×</button>
          </div>
          <div className="hjobs-list">
            {regular && <RegularJob job={regular} />}
            {!runningCount && <p className="hjobs-item mut">{ready ? "Chưa thấy tác vụ đang chạy." : "Chưa đọc được danh sách tác vụ."}</p>}
            {running.map((job) => (
              <div key={job.id} className="hjobs-item">
                <div className="hjobs-itemhead">
                  <strong>{label(job.kind)}</strong>
                  <button type="button" className="hjobs-stop" onClick={() => setStopId(job.id)}
                    aria-label={"Dừng " + label(job.kind)}>Dừng</button>
                </div>
                <div className="hjobs-msg">
                  {job.message || "Đang xử lý"}{(job.total ?? 0) > 0 && <> · <span className="numeric">{job.done ?? "—"}/{job.total}</span></>}
                </div>
                <small className="hjobs-msg"><code>{job.id}</code> · Tạo {executionTime(job.created)}</small>
                {(job.total ?? 0) > 0 && <progress max={job.total} value={job.done ?? 0} aria-label={label(job.kind) + " progress"} />}
              </div>
            ))}
            <Link to="/ops-center" className="hjobs-item" onClick={close}>Mở Trung tâm tác vụ</Link>
          </div>
        </section>
      )}
      {stopId && <ActionDialog title="Xác nhận dừng tác vụ" blocked={!stopping}
        close={() => setStopId("")} confirm={() => { setStopId(""); void cancel(stopId); }}>
        <p>{stopping ? label(stopping.kind) : "Tác vụ đã đổi trạng thái."} · <code>{stopId}</code></p>
        <p>Yêu cầu dừng được gửi cho đúng tác vụ này.</p>
      </ActionDialog>}
    </div>
  );
}
