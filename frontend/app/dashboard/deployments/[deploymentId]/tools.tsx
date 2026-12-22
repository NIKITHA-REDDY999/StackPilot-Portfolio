"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import { api } from "@/lib/api";
import type { Deployment } from "@/lib/deployments";
import type { DiagnosisReport } from "@/lib/monitoring";

export function DeploymentTools({ deployment }: { deployment: Deployment }) {
  return <>
    <DiagnosisPanel key={deployment.id} id={deployment.id} />
    <details className="pilot-panel"><summary>Filter and export logs</summary><LogFilters id={deployment.id} /></details>
    <details className="pilot-panel"><summary>Deployment history and rollback</summary><History deployment={deployment} /></details>
  </>;
}

function DiagnosisPanel({ id }: { id: string }) {
  const [report, setReport] = useState<DiagnosisReport | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  async function load() {
    setBusy(true);
    setError("");
    setReport(null);
    try {
      const response = await api.deploymentDiagnosis(id);
      if (response.error) setError(response.error.message);
      else setReport(response.data);
    } catch {
      setError("The deployment check is unavailable. Try again.");
    } finally {
      setBusy(false);
    }
  }

  return <section className="pilot-panel" aria-busy={busy}>
    <header className="section-heading">
      <h2>Offline troubleshooting</h2>
      <button disabled={busy} onClick={() => void load()}>{busy ? "Checking…" : "Check deployment"}</button>
    </header>
    {error && <p role="alert" className="message error">{error}</p>}
    {report?.telemetry_notice && <p role="status">{report.telemetry_notice}</p>}
    {report && (report.diagnoses.length ? <ul>
      {report.diagnoses.map(issue => <li key={issue.category}>
        <h3>{issue.title}</h3>
        <p>{issue.severity} · {issue.confidence}</p>
        {issue.root_cause !== issue.title && <p>{issue.root_cause}</p>}
        <dl className="facts">
          <dt>Evidence</dt><dd>{issue.evidence}</dd>
          <dt>Suggested fix</dt><dd>{issue.recommendation}</dd>
          <dt>Next step</dt><dd>{issue.next_action}</dd>
        </dl>
      </li>)}
    </ul> : <p role="status">The available logs and measurements did not match a known issue.</p>)}
  </section>;
}

function LogFilters({ id }: { id: string }) {
  const [source, setSource] = useState("runtime");
  const [search, setSearch] = useState("");
  const [level, setLevel] = useState("all");
  const [since, setSince] = useState("");
  const [until, setUntil] = useState("");
  const [enabled, setEnabled] = useState(false);
  const [live, setLive] = useState(false);
  const [scroll, setScroll] = useState(true);
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  const [text, setText] = useState("");
  const ref = useRef<HTMLPreElement>(null);
  const filters = new URLSearchParams({ source, search, level });
  if (since) filters.set("since", String(Math.floor(new Date(since).getTime() / 1000)));
  if (until) filters.set("until", String(Math.floor(new Date(until).getTime() / 1000)));
  const query = filters.toString();
  useEffect(() => {
    if (!enabled) return;
    let active = true;
    let timer: ReturnType<typeof setTimeout>;
    async function read() {
      try {
        const response = await api.filteredLogs(id, query);
        if (active) { setText(response.data?.entries.map(entry => entry.text).join("\n") ?? ""); setError(response.error?.message ?? ""); }
      } catch { if (active) setError("Log output is unavailable."); }
      if (active && live) timer = setTimeout(read, 10000);
    }
    void read();
    return () => { active = false; clearTimeout(timer); };
  }, [enabled, id, query, live, revision]);
  useEffect(() => { if (scroll && ref.current) ref.current.scrollTop = ref.current.scrollHeight; }, [text, scroll]);
  return <div><div className="pilot-actions">
    <label>Source <select value={source} onChange={event => setSource(event.target.value)}><option value="runtime">Runtime</option><option value="build">Build</option></select></label>
    <label>Search <input maxLength={100} value={search} onChange={event => setSearch(event.target.value)} /></label>
    <label>Level <select value={level} onChange={event => setLevel(event.target.value)}>{["all", "warning", "error"].map(value => <option key={value}>{value}</option>)}</select></label>
    <label>Since <input type="datetime-local" value={since} onChange={event => setSince(event.target.value)} /></label>
    <label>Until <input type="datetime-local" value={until} onChange={event => setUntil(event.target.value)} /></label>
    <button onClick={() => { setEnabled(true); setRevision(n => n + 1); }}>Apply filters</button>
    <button onClick={() => { setEnabled(true); setLive(!live); }}>{live ? "Pause refresh" : "Resume refresh"}</button>
    <label><input type="checkbox" checked={scroll} onChange={event => setScroll(event.target.checked)} /> Auto-scroll</label>
    <button disabled={!text} onClick={() => void navigator.clipboard.writeText(window.getSelection()?.toString() || text).catch(() => setError("Clipboard unavailable."))}>Copy selection or results</button>
    <a href={`/api/v1/deployments/${id}/log-entries?${query}&export=true`}>Export sanitized logs</a>
  </div>
  {error && <p role="alert" className="message error">{error}</p>}
  <pre ref={ref} className="code-panel deployment-output" tabIndex={0} aria-label="Filtered logs">{text || (enabled ? "No matching log lines." : "Apply filters to view logs.")}</pre></div>;
}

function History({ deployment }: { deployment: Deployment }) {
  const router = useRouter();
  const [rows, setRows] = useState<Array<Deployment & { plan_version: number; plan_hash: string; source_snapshot: string | null }> | null>(null);
  const [confirm, setConfirm] = useState("");
  const [error, setError] = useState("");
  async function load() {
    try { const response = await api.deploymentHistory(deployment.id); setRows(response.data); setError(response.error?.message ?? ""); }
    catch { setError("Deployment history is unavailable."); }
  }
  async function rollback() {
    try {
      const response = await api.rollback(deployment.id, confirm);
      if (response.error) setError(response.error.message);
      else router.push(`/dashboard/deployments/${response.data.id}`);
    } catch { setError("The rollback request could not be completed."); }
    setConfirm("");
  }
  return <div><button onClick={() => void load()}>Load history</button>
    {error && <p role="alert" className="message error">{error}</p>}
    {rows && <ul>{rows.map(row => <li key={row.id}>
      <Link href={`/dashboard/deployments/${row.id}`}>{new Date(row.created_at).toLocaleString()}</Link> · {row.status} · Plan {row.plan_version} ({row.plan_hash.slice(0, 8)}) · Source {row.source_snapshot?.slice(0, 12) ?? "unavailable"} · Image {row.image_id?.slice(0, 19) ?? "unavailable"}
      {row.status === "stopped" && deployment.status === "running" && row.image_id && new Date(row.created_at) < new Date(deployment.created_at) && <button onClick={() => setConfirm(row.id)}>Review rollback</button>}
    </li>)}</ul>}
    {confirm && <div role="group" aria-label="Confirm rollback"><p>Switch to the verified older image? If it uses an older data copy, that copy becomes active. Your newer copy stays saved.</p><button onClick={() => void rollback()}>Confirm rollback</button><button onClick={() => setConfirm("")}>Cancel rollback</button></div>}
  </div>;
}
