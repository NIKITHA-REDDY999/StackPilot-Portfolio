"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { api, type DockerStatus, type HealthResponse } from "@/lib/api";
import type { ProjectListItem } from "@/lib/projects";
import type { Deployment } from "@/lib/deployments";
import { Trend, type Reading } from "../studio";
import { RefreshCw, Sparkles } from "lucide-react";

function ReadinessScale({ score }: { score: number }) {
  return <span className={score === 100 ? "score-scale full" : "score-scale"} aria-hidden="true">
    {Array.from({ length: 25 }, (_, index) =>
      <i key={index}><span style={{ width: Math.min(100, Math.max(0, (score - index * 4) * 25)) + "%" }} /></i>
    )}
  </span>;
}

function DeploymentStrip({ items }: { items: Deployment[] }) {
  if (!items.length) return null;
  // Represent only the displayed list. Summary totals can cover more history.
  const groups = new Map<string, number>();
  for (const item of items) {
    groups.set(item.status, (groups.get(item.status) ?? 0) + 1);
  }
  return <div className="deployment-strip" aria-hidden="true">
    {Array.from(groups, ([status, count]) =>
      <span key={status} data-state={status} title={`${count} ${status}`} style={{ flexGrow: count }}>
        {Array.from({ length: Math.min(50, count) }, (_, index) => <i key={index} />)}
      </span>
    )}
  </div>;
}

export default function DashboardPage() {
  const [projects, setProjects] = useState<ProjectListItem[] | null>(null);
  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [docker, setDocker] = useState<DockerStatus | null>(null);
  const [errors, setErrors] = useState<string[]>([]);
  const [deployments, setDeployments] = useState<Deployment[] | null>(null);
  const [summary, setSummary] = useState<{ running: number; failed: number; successful: number } | null>(null);
  const [refresh, update] = useState(0);
  const [selection, select] = useState("");
  const [record, recordSet] = useState<{id:string; points:Reading[]; health:string}|null>(null);
  const target = selection || deployments?.find(d=>d.status==="running")?.id || deployments?.[0]?.id;
  const current = record?.id===target ? record : null;
  const total = summary ? summary.successful + summary.failed : 0;

  useEffect(()=>{
    if(!target) return;
    let active=true;
    async function read(id:string){
      try{
        const {data}=await api.monitoringHistory(id,"15m");
        if(active) recordSet({id,points:data?.points.map(p=>({time:p.sampled_at,cpu:p.cpu_percent??null,memory:p.memory_percent??null}))??[],
          health:data?.sample?.health??"Unknown"});
      }catch{if(active) recordSet(null)}
    }
    void read(target);
    const interval=setInterval(()=>{if(!document.hidden)void read(target)},30000);
    return ()=>{active=false;clearInterval(interval)}
  },[target,refresh]);

  useEffect(() => {
    let active = true;
    function report(message: string) { if (active) setErrors((current) => [...current, message]); }
    api.projects().then(({ data, error }) => {
      if (error) report("Projects could not be loaded.");
      else if (active) setProjects(data);
    }).catch(() => report("Projects could not be loaded."));
    api.health().then(({ data, error }) => {
      if (error) report("System health could not be loaded.");
      else if (active) setHealth(data);
    }).catch(() => report("System health could not be loaded."));
    api.dockerStatus().then(({ data, error }) => {
      if (error) report("Docker status could not be loaded.");
      else if (active) setDocker(data);
    }).catch(() => report("Docker status could not be loaded."));
    api.deployments().then(async ({ data, error }) => {
      if (error) throw new Error(error.message);
      if (active) setDeployments(data);
      const counts = await api.deploymentSummary();
      if (counts.error) throw new Error(counts.error.message);
      if (active) setSummary(counts.data);
    }).catch(() => report("Deployment history could not be loaded."));
    return () => { active = false; };
  }, [refresh]);

  return <main className="workspace-page overview">
    <header className="page-heading"><div><h1>Overview</h1><p>Review your projects and check your local StackPilot services.</p></div>
      <div className="row wrap"><button aria-label="Refresh overview" onClick={()=>{setErrors([]);update(n=>n+1)}}><RefreshCw size={16}/></button>
      <Link className="button-link" href="/dashboard/assistant"><Sparkles size={16}/>Ask AI</Link>
      <Link className="primary button-link" href="/dashboard/projects?import=1">Import project</Link></div>
    </header>
    {errors.length > 0 && <p className="message error" role="alert">{errors.join(" ")}</p>}
    <section className="overview-grid" aria-label="Workspace summary">
      <article className="pilot-panel statistic"><h2>Projects</h2><strong>{projects?.length ?? "—"}</strong><p>Active in this workspace</p></article>
      <article className="pilot-panel statistic"><h2>Analyzed</h2><strong>{projects?.filter((p) => p.latest_analysis).length ?? "—"}</strong><p>With a readiness report</p></article>
      <article className="pilot-panel statistic"><h2>Review-ready plans</h2><strong>{projects?.filter((p) => p.latest_plan_status === "ready").length ?? "—"}</strong><p>Latest plan can be reviewed</p></article>
    </section>
    <section className="deployment-summary">
      <h2>{deployments?.length ?? "—"} deployment records</h2>
      {deployments && <DeploymentStrip items={deployments} />}
      <span><strong>{summary?.running ?? "—"}</strong> running</span>
      <span><strong>{summary?.failed ?? "—"}</strong> failed</span>
      <span><strong>{deployments?.filter(d => ["stopped", "exited"].includes(d.status)).length ?? "—"}</strong> stopped in list</span>
      <span><strong>{total && summary ? Math.round(summary.successful / total * 100) + "%" : "—"}</strong> success among known outcomes</span>
    </section>
      <section className="pilot-panel readiness"><header className="section-heading"><h2>Project readiness</h2><Link href="/dashboard/projects">View projects</Link></header>
        {projects === null ? <p>{errors.length ? "Project data unavailable." : "Loading projects…"}</p>
          : projects.length === 0 ? <div className="empty-panel"><h3>No projects imported yet</h3><p>Authorize a source folder and import your first project to get a readiness report.</p></div>
          : <ul className="readiness-list">{projects.slice(0, 6).map((project) => <li key={project.id}>
            <div><Link href={`/dashboard/projects/${project.id}`}>{project.name}</Link><p>{project.latest_analysis?.framework ?? project.latest_analysis?.language ?? "Analysis pending"}</p></div>
            {project.latest_analysis?.score != null && <ReadinessScale score={project.latest_analysis.score} />}
            <span className="status-label">{project.latest_analysis?.score == null ? "Unscored" : `${project.latest_analysis.score}/100`}</span>
          </li>)}</ul>}
      </section>
    <section className="pilot-panel recent">
      <header className="section-heading"><h2>Recent deployments</h2><Link href="/dashboard/deployments">View deployments</Link></header>
      {deployments === null ? <p>Loading deployments…</p> : deployments.length === 0 ? <p>No deployments yet.</p>
        : <ul className="readiness-list">{deployments.slice(0, 4).map((item) => <li key={item.id}>
          <Link href={`/dashboard/deployments/${item.id}`}>{item.project_name}</Link><small>{new Date(item.created_at).toLocaleString()}</small><span className="status-label" data-state={item.status}>{item.status}</span>
        </li>)}</ul>}
    </section>
    {target&&<section className="pilot-panel resources"><header className="section-heading"><h2>Resource usage</h2></header><div className="row wrap"><select aria-label="Metrics deployment" value={target} onChange={e=>select(e.target.value)}>
      {deployments?.map(d=><option key={d.id} value={d.id}>{d.project_name} · {d.id.slice(0,8)}</option>)}</select>
      <span>Last 15 minutes · Latest health: {current?.health??"Unavailable"}</span></div>
      <div className="split"><Trend points={current?.points??[]} field="cpu"/><Trend points={current?.points??[]} field="memory"/></div></section>}
      <section className="pilot-panel system"><header className="section-heading"><h2>System health</h2><Link href="/dashboard/settings">Details</Link></header>
        <dl className="facts"><dt>FastAPI</dt><dd>{health?.api === "ok" ? "Connected" : health ? "Unavailable" : "Unknown"}</dd>
          <dt>SQLite</dt><dd>{health?.database === "ok" ? "Connected" : health ? "Unavailable" : "Unknown"}</dd>
          <dt>Docker Engine</dt><dd>{docker?.status === "available" ? `Available · ${docker.version}` : docker?.status === "not_installed" ? "Not detected" : docker ? "Unavailable" : "Unknown"}</dd>
        </dl>
        <p className="muted">Last observed · {summary?.running ?? "—"} running, {summary?.successful ?? "—"} successful, {summary?.failed ?? "—"} failed.</p>
      </section>
  </main>;
}
