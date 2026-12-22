import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import type { Run } from "../features/memetic/model";

type Job = Pick<Run,"run_id"|"status"|"cycle"|"cycle_ordinal"|"dataset">;

export function useRegularJob() {
  const [job,setJob]=useState<Job|null>(null);
  useEffect(()=>{
    let alive=true, timer=0;
    const poll=async()=>{
      try {
        const response=await fetch("/api/memetic/jobs",{cache:"no-store",credentials:"same-origin"});
        const data=response.ok ? await response.json() : null;
        if (alive) setJob(data?.run ?? null);
      } catch { if (alive) setJob(null); }
      if (alive) timer=window.setTimeout(poll,5000);
    };
    void poll();
    return ()=>{alive=false;window.clearTimeout(timer)};
  },[]);
  return job;
}

export function RegularJob({job}:{job:Job}) {
  const id=encodeURIComponent(job.run_id);
  return <div className="hjobs-item">
    <div className="hjobs-itemhead">
      <Link to={"/memetic?run="+id}>Memetic · {job.run_id.slice(0,12)}</Link>
      <Link to={"/results?source=memetic&run_id="+id}>Results</Link>
    </div>
    <div className="hjobs-msg">{job.status} · Chu kỳ {job.cycle} · Vòng {job.cycle_ordinal} · {job.dataset}</div>
  </div>;
}
