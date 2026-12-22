"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { api } from "@/lib/api";
import type { History, Incident, Notifications, Overview, Sample, Window } from "@/lib/monitoring";

const windows: Window[] = ["5m", "15m", "1h", "24h", "7d"];
const chartFields: Array<{ key: keyof Sample; title: string; unit: string; scale?: number }> = [
  { key: "cpu_percent", title: "CPU usage", unit: "%" },
  { key: "memory_bytes", title: "Memory usage", unit: " MiB", scale: 1024 ** 2 },
  { key: "network_rx_bytes", title: "Network received", unit: " KiB", scale: 1024 },
  { key: "network_tx_bytes", title: "Network sent", unit: " KiB", scale: 1024 },
  { key: "response_ms", title: "HTTP or TCP response time", unit: " ms" },
];

function measured(n: number | null | undefined, unit: string, scale = 1) {
  return n == null ? "Unavailable" : `${(n / scale).toLocaleString(undefined, { maximumFractionDigits: 2 })}${unit}`;
}

function stamp(seconds: number | null | undefined) {
  return seconds == null ? "Unavailable" : new Date(seconds * 1000).toLocaleString();
}

export function MonitoringPanel({ deploymentId }: { deploymentId: string }) {
  const [range, setRange] = useState<Window>("15m");
  const [record, setRecord] = useState<History | null>(null);
  const [error, setError] = useState("");
  const [checkedAt, setCheckedAt] = useState(0);
  const [saved, setSaved] = useState(false);
  const [showSettings, setShowSettings] = useState(false);
  useEffect(() => {
    let active = true;
    let timer: ReturnType<typeof setTimeout>;
    async function read() {
      try {
        const response = await api.monitoringHistory(deploymentId, range);
        if (active) {
          setError(response.error?.message ?? "");
          if (response.data) setRecord(response.data);
        }
      } catch {
        if (active) setError("Monitoring is unavailable.");
      }
      if (active) {
        setCheckedAt(Date.now() / 1000);
        timer = setTimeout(read, 10000);
      }
    }
    void read();
    return () => { active = false; clearTimeout(timer); };
  }, [deploymentId, range]);
  const stale = record?.sampled_at != null && checkedAt - record.sampled_at > Math.max(60, record.settings.interval * 3);
  return <section className="pilot-panel">
    <header className="section-heading"><h2>Monitoring</h2><label>Range <select value={range} onChange={e => setRange(e.target.value as Window)}>{windows.map(value => <option key={value}>{value}</option>)}</select></label></header>
    {error && <p role="alert" className="message error">{error}</p>}
    <dl className="facts"><dt>Health</dt><dd>{record?.sample?.health ?? "Unknown"}{stale ? " · stale sample" : ""}</dd>
      <dt>Last sampled</dt><dd>{stamp(record?.sampled_at)}</dd><dt>HTTP status</dt><dd>{record?.sample?.http_status ?? "Unavailable"}</dd>
      <dt>Last success</dt><dd>{stamp(record?.sample?.last_success_at)}</dd><dt>Last failure</dt><dd>{stamp(record?.sample?.last_failure_at)}</dd>
      <dt>Docker state</dt><dd>{record?.sample?.state ?? "Unknown"}</dd><dt>Docker health</dt><dd>{record?.sample?.docker_health ?? "Unavailable"}</dd>
      <dt>Uptime</dt><dd>{measured(record?.sample?.uptime_seconds, " s")}</dd><dt>Restarts</dt><dd>{record?.sample?.restart_count ?? "Unavailable"}</dd>
      <dt>Last exit code</dt><dd>{record?.sample?.exit_code ?? "Unavailable"}</dd><dt>Out of memory</dt><dd>{record?.sample?.oom_killed == null ? "Unavailable" : record.sample.oom_killed ? "Yes" : "No"}</dd>
      <dt>Memory limit</dt><dd>{measured(record?.sample?.memory_limit_bytes, " MiB", 1024 ** 2)}</dd>
      <dt>Disk read / write</dt><dd>{measured(record?.sample?.disk_read_bytes, " KiB", 1024)} / {measured(record?.sample?.disk_write_bytes, " KiB", 1024)}</dd></dl>
    {record?.points.length ? <div className="observability-grid">{chartFields.map(({ key, title, unit, scale }) => {
      const points = record.points.map(point => ({ x: point.sampled_at, y: point[key] })).filter((point): point is { x: number; y: number } => typeof point.y === "number");
      const max = Math.max(1, ...points.map(point => point.y));
      const first = record.points[0].sampled_at;
      const span = Math.max(1, record.points[record.points.length - 1].sampled_at - first);
      const stats = record.statistics[key];
      return <figure key={key} className="observability-tile"><figcaption>{title}</figcaption>
        {points.length ? <>
          <p>{measured(points[points.length - 1].y, unit, scale)}</p>
          {stats && <p>Min {measured(stats.min, unit, scale)} · Avg {measured(stats.average, unit, scale)} · Max {measured(stats.max, unit, scale)}</p>}
          <svg viewBox="0 0 320 80" role="img" aria-label={`${title}, ${points.length} measured samples`}>
            {[6, 40, 74].map(y => <path key={y} d={`M6 ${y}H314`} stroke="var(--border)" strokeDasharray="3 4" />)}
            <polyline strokeLinejoin="round" fill="none" stroke="currentColor" strokeWidth="2" points={points.map(point => `${6 + (point.x - first) * 308 / span},${74 - point.y * 68 / max}`).join(" ")} />
            {points.length === 1 && <circle cx={6 + (points[0].x - first) * 308 / span} cy={74 - points[0].y * 68 / max} r="4" fill="currentColor" />}
          </svg>
        </> : <p>Unavailable</p>}
      </figure>;
    })}</div> : <p role="status">{record ? "No measured history for this range." : "Loading measured history…"}</p>}
    {record && <><button onClick={() => setShowSettings(!showSettings)} aria-expanded={showSettings}>Health check settings</button>
      {showSettings && <form className="pilot-actions" onSubmit={async event => {
        event.preventDefault();
        const form = new FormData(event.currentTarget);
        const response = await api.monitoringConfig(deploymentId, { ...record.settings,
          mode: String(form.get("mode")) as History["settings"]["mode"], path: String(form.get("path")),
          interval: Number(form.get("interval")), failures: Number(form.get("failures")),
          timeout: Number(form.get("timeout")), startup_grace: Number(form.get("startup_grace")),
          cpu_percent: Number(form.get("cpu_percent")), memory_percent: Number(form.get("memory_percent")),
          slow_ms: Number(form.get("slow_ms")), cooldown: Number(form.get("cooldown")),
        });
        setError(response.error?.message ?? ""); setSaved(!response.error);
      }}>
        <label>Protocol <select name="mode" defaultValue={record.settings.mode}><option value="http">HTTP</option><option value="tcp">TCP</option><option value="docker">Docker health</option></select></label>
        <label>HTTP path <input name="path" defaultValue={record.settings.path} maxLength={256} /></label>
        <label>Interval in seconds <input type="number" name="interval" min={10} max={300} defaultValue={record.settings.interval} required /></label>
        <label>Failure threshold <input type="number" name="failures" min={1} max={10} defaultValue={record.settings.failures} required /></label>
        <label>Timeout in seconds <input type="number" name="timeout" min={0.25} max={5} step={0.25} defaultValue={record.settings.timeout} required /></label>
        <label>Startup grace in seconds <input type="number" name="startup_grace" min={0} max={300} defaultValue={record.settings.startup_grace} required /></label>
        <label>CPU alert threshold (%) <input type="number" name="cpu_percent" min={1} max={100} defaultValue={record.settings.cpu_percent} required /></label>
        <label>Memory alert threshold (%) <input type="number" name="memory_percent" min={1} max={100} defaultValue={record.settings.memory_percent} required /></label>
        <label>Slow response threshold (ms) <input type="number" name="slow_ms" min={50} max={5000} defaultValue={record.settings.slow_ms} required /></label>
        <label>Alert cooldown in seconds <input type="number" name="cooldown" min={30} max={86400} defaultValue={record.settings.cooldown} required /></label>
        <button>Save health check</button>{saved && <span role="status">Settings saved.</span>}
      </form>}
    </>}
  </section>;
}

export function OverviewPanel({ containers = false }: { containers?: boolean }) {
  const [data, setData] = useState<Overview | null>(null);
  const [open, setOpen] = useState<Incident[]>([]);
  const [error, setError] = useState("");
  useEffect(() => {
    let active = true;
    let timer: ReturnType<typeof setTimeout>;
    async function read() {
      try {
        const [overview, incidents] = await Promise.all([api.monitoring(), api.incidents("state=open")]);
        if (active) { setData(overview.data); setOpen(incidents.data ?? []); setError(overview.error?.message ?? ""); }
      } catch { if (active) setError("Monitoring is unavailable."); }
      if (active) timer = setTimeout(read, 10000);
    }
    void read();
    return () => { active = false; clearTimeout(timer); };
  }, []);
  const rows = data?.deployments ?? [];
  const [selected, setSelected] = useState("");
  const current = selected || rows[0]?.id;
  const times = rows.flatMap(row => row.sample?.response_ms == null ? [] : [row.sample.response_ms]);
  return <main className="workspace-page">
    <header className="page-heading"><div><h1>{containers ? "Containers" : "Monitoring"}</h1><p>Local Docker deployments and measured health.</p></div></header>
    {error && <p role="alert" className="message error">{error}</p>}
    {!containers && <section className="pilot-panel health-summary"><h2>Workspace status</h2><dl className="facts">
      <dt>Running deployments</dt><dd>{data ? rows.filter(row => row.status === "running").length : "Unavailable"}</dd>
      <dt>Healthy deployments</dt><dd>{data ? rows.filter(row => row.status === "running" && row.sample?.health === "healthy").length : "Unavailable"}</dd>
      <dt>Unhealthy deployments</dt><dd>{data ? rows.filter(row => row.status === "running" && row.sample?.health === "unhealthy").length : "Unavailable"}</dd>
      <dt>Open incidents</dt><dd>{data ? open.length : "Unavailable"}</dd>
      <dt>Average measured response</dt><dd>{measured(times.length ? times.reduce((sum, value) => sum + value, 0) / times.length : null, " ms")}</dd>
      <dt>Windows CPU</dt><dd>{measured(data?.host.cpu_percent, "%")}</dd>
      <dt>Windows memory</dt><dd>{measured(data?.host.memory_percent, "%")}</dd>
      <dt>Available Windows memory</dt><dd>{measured(data?.host.memory_available_bytes, " GiB", 1024 ** 3)} / {measured(data?.host.memory_total_bytes, " GiB", 1024 ** 3)}</dd>
      <dt>Available data disk</dt><dd>{measured(data?.host.disk_free_bytes, " GiB", 1024 ** 3)}</dd>
      <dt>Docker Engine</dt><dd>{data?.docker.status ?? "Unavailable"}</dd>
    </dl></section>}
    <section className="pilot-panel"><h2>Deployments</h2>
      {rows.length ? <ul>{rows.map(row => <li key={row.id}><Link href={`/dashboard/deployments/${row.id}`}>{row.project}</Link> · {row.status} · {row.sample?.health ?? "unknown"}</li>)}</ul>
        : <p role="status">{data ? "No deployments to monitor." : "Loading deployments…"}</p>}
      {!containers && rows.length > 0 && <label>Chart deployment <select value={current} onChange={e => setSelected(e.target.value)}>{rows.map(row => <option key={row.id} value={row.id}>{row.project} · {row.id.slice(0, 8)}</option>)}</select></label>}
    </section>
    {!containers && current && <MonitoringPanel key={current} deploymentId={current} />}
    {!containers && <section className="pilot-panel"><h2>Recent open incidents</h2>{open.length ? <ul>{open.slice(0, 5).map(row => <li key={row.id}><Link href="/dashboard/incidents">{row.title}</Link> · {row.project}</li>)}</ul> : <p>No open incidents.</p>}</section>}
  </main>;
}

export function IncidentPanel({ troubleshooting = false }: { troubleshooting?: boolean }) {
  const [data, setData] = useState<Incident[] | null>(null);
  const [detail, setDetail] = useState<Incident | null>(null);
  const [state, setState] = useState("");
  const [severity, setSeverity] = useState("");
  const [category, setCategory] = useState("");
  const [project, setProject] = useState("");
  const [deployment, setDeployment] = useState("");
  const [projects, setProjects] = useState<Array<{ id: string; name: string }>>([]);
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    let active = true;
    void api.projects().then(result => { if (active && result.data) setProjects(result.data); }).catch(() => undefined);
    return () => { active = false; };
  }, []);
  useEffect(() => {
    let active = true;
    const filters = new URLSearchParams({ state, severity, category, project_id: project, deployment_id: deployment });
    void api.incidents(filters.toString()).then(response => {
      if (active) { setData(response.data); setError(response.error?.message ?? ""); }
    }).catch(() => { if (active) setError("Incidents are unavailable."); });
    return () => { active = false; };
  }, [state, severity, category, project, deployment, revision]);
  return <main className="workspace-page"><header className="page-heading"><div><h1>{troubleshooting ? "Troubleshooting" : "Incidents"}</h1><p>Evidence from local deployments.</p></div><button onClick={() => setRevision(value => value + 1)}>Refresh</button></header>
    {error && <p role="alert" className="message error">{error}</p>}
    <section className="pilot-panel"><div className="pilot-actions">
      <label>Status <select value={state} onChange={e => setState(e.target.value)}>{["", "open", "acknowledged", "investigating", "resolved"].map(value => <option key={value} value={value}>{value || "All"}</option>)}</select></label>
      <label>Severity <select value={severity} onChange={e => setSeverity(e.target.value)}>{["", "warning", "error"].map(value => <option key={value} value={value}>{value || "All"}</option>)}</select></label>
      <label>Category <select value={category} onChange={e => setCategory(e.target.value)}>{["", "health", "oom", "exit", "docker", "dependency", "deployment", "startup", "cpu", "memory", "slow", "restarts", "entrypoint", "build-timeout", "port"].map(value => <option key={value} value={value}>{value || "All"}</option>)}</select></label>
      <label>Project <select value={project} onChange={e => setProject(e.target.value)}><option value="">All</option>{projects.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}</select></label>
      <label>Deployment ID <input value={deployment} maxLength={32} onChange={e => setDeployment(e.target.value)} /></label>
    </div>
    {data?.length ? <ul>{data.map(row => <li key={row.id}><button onClick={async () => { const response = await api.incident(row.id); setDetail(response.data); setError(response.error?.message ?? ""); }}>{row.title}</button> · {row.project} · {row.state}</li>)}</ul>
      : <p role="status">{data ? "No matching incidents." : "Loading incidents…"}</p>}</section>
    {detail && <section className="pilot-panel"><h2>{detail.title}</h2><p>{detail.project} · {detail.severity} · {detail.state} · {stamp(detail.detected_at)}</p>
      <h3>Evidence</h3><pre className="code-panel">{detail.evidence}</pre><p>Evidence strength · {detail.confidence}</p>
      <h3>Recommendation</h3><p>{detail.recommendation}</p><Link href={`/dashboard/deployments/${detail.deployment_id}`}>Open deployment</Link>
      {detail.state !== "resolved" && <div className="pilot-actions">{(["acknowledged", "investigating", "resolved"] as const).map(value => <button key={value} onClick={async () => {
        const result = await api.incidentState(detail.id, value);
        setError(result.error?.message ?? "");
        if (result.data) { const next = await api.incident(detail.id); setDetail(next.data); setRevision(count => count + 1); }
      }}>{value === "acknowledged" ? "Acknowledge" : value === "investigating" ? "Investigate" : "Resolve"}</button>)}</div>}
      <h3>Timeline</h3><ul>{detail.timeline?.map((event, index) => <li key={index}>{stamp(event.at)} · {event.action}</li>)}</ul>
    </section>}
  </main>;
}

export function NotificationPanel() {
  const [data, setData] = useState<Notifications | null>(null);
  const [error, setError] = useState("");
  async function read() {
    try { const response = await api.notifications(); setData(response.data); setError(response.error?.message ?? ""); }
    catch { setError("Notifications are unavailable."); }
  }
  useEffect(() => {
    const initial = setTimeout(read, 0);
    const timer = setInterval(read, 15000);
    return () => { clearTimeout(initial); clearInterval(timer); };
  }, []);
  async function mark(id?: number) { const response = await api.readNotifications(id); if (response.error) setError(response.error.message); else await read(); }
  return <main className="workspace-page"><header className="page-heading"><div><h1>Notifications</h1><p>{data ? `${data.unread} unread` : "Checking notifications…"}</p></div><button disabled={!data?.unread} onClick={() => void mark()}>Mark all read</button></header>
    {error && <p role="alert" className="message error">{error}</p>}
    <section className="pilot-panel">{data?.items.length ? <ul>{data.items.map(item => <li key={item.id}><Link href="/dashboard/incidents">{item.title}</Link> · {item.project} · {item.severity} · {item.action} · {stamp(item.occurred_at)} {item.read_at == null && <button onClick={() => void mark(item.id)}>Mark read</button>}</li>)}</ul> : <p>{data ? "No notifications." : "Loading notifications…"}</p>}</section>
  </main>;
}
