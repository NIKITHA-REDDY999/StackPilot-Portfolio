"use client";

import Link from "next/link";
import { useParams, useRouter } from "next/navigation";
import { useCallback, useEffect, useState } from "react";
import { api } from "@/lib/api";
import { applicationUrl, type Deployment, type DeploymentAction } from "@/lib/deployments";
import { MonitoringPanel } from "../../observability";
import { DeploymentTools } from "./tools";

const activeStates = ["queued", "building", "starting", "cancelling"];
const supportedStates = ["running", "stopped", "exited"];

export default function DeploymentPage() {
  const { deploymentId } = useParams<{ deploymentId: string }>();
  const router = useRouter();
  const [item, setItem] = useState<Deployment | null>(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const [logs, setLogs] = useState<{ build: string; runtime: string | null } | null>(null);
  const [logTab, setLogTab] = useState<"build" | "runtime">("build");
  const [usage, setUsage] = useState<{ cpu: string; memory: string } | null>(null);
  const [confirmRemove, setConfirmRemove] = useState(false);
  const [tunnelLogs, setTunnelLogs] = useState<string[] | null>(null);
  const refresh = useCallback(async () => {
    const response = await api.deployment(deploymentId);
    if (response.error) throw new Error(response.error.message);
    setItem(response.data);
    return response.data;
  }, [deploymentId]);
  const refreshLogs = useCallback(async () => {
    const response = await api.deploymentLogs(deploymentId);
    if (response.error) throw new Error(response.error.message);
    setLogs(response.data);
  }, [deploymentId]);

  useEffect(() => {
    let active = true;
    let timeout: ReturnType<typeof setTimeout>;
    async function poll() {
      try {
        const data = await refresh();
        if (!active) return;
        const response = await api.deploymentLogs(deploymentId);
        if (active && !response.error) setLogs(response.data);
        if (active) timeout = setTimeout(poll, activeStates.includes(data.status) || data.status === "stopping" ? 1200 : 4500);
      } catch (failure) {
        if (!active) return;
        setError(failure instanceof Error ? failure.message : "Could not load deployment.");
        timeout = setTimeout(poll, 4500);
      }
    }
    void poll();
    return () => { active = false; clearTimeout(timeout); };
  }, [deploymentId, refresh]);

  async function act(action: DeploymentAction | "redeploy" | "redeploy-public" | "logs" | "copy" | "usage" | "copy-public" | "stop-public" | "restart-public" | "tunnel-logs") {
    if (!item || busy) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      if (action === "tunnel-logs") {
        const response = await api.publicLogs(item.id);
        if (response.error) throw new Error(response.error.message);
        setTunnelLogs(response.data.events);
      } else if (action === "copy-public" && item.public_access?.url) {
        await navigator.clipboard.writeText(item.public_access.url);
        setNotice("Public URL copied.");
      } else if (action === "copy-public") {
        return;
      } else if (action === "stop-public" || action === "restart-public") {
        const response = await api.publicAccess(item.id, action === "stop-public" ? "stop" : "restart");
        if (response.error) throw new Error(response.error.message);
        setItem(response.data);
      } else if (action === "usage") {
        const response = await api.deploymentUsage(item.id);
        if (response.error) throw new Error(response.error.message);
        setUsage(response.data);
      } else if (action === "logs") {
        await refreshLogs();
        setNotice("Logs refreshed.");
      } else if (action === "copy") {
        await navigator.clipboard.writeText(logs?.[logTab] ?? "");
        setNotice("Logs copied.");
      } else if (action === "redeploy" || action === "redeploy-public") {
        const project = await api.project(item.project_id);
        const plan = project.data?.latest_plan;
        if (!plan?.approved) throw new Error("Review and approve the project's current plan before redeploying.");
        const response = await api.redeploy(item.id, plan.plan_hash, action === "redeploy-public");
        if (response.error) throw new Error(response.error.message);
        router.push(`/dashboard/deployments/${response.data.id}`);
      } else {
        const response = await api.deploymentAction(item.id, action);
        if (response.error) throw new Error(response.error.message);
        if (action === "remove") setConfirmRemove(false);
        setItem(response.data);
      }
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Could not complete the deployment action.");
    } finally {
      setBusy(false);
    }
  }

  const label = item?.status ?? "loading";
  const port = item?.host_port;
  const app = port && item?.url && typeof window !== "undefined" ? applicationUrl(port, window.location.hostname) : null;
  return <main className="workspace-page">
    <Link href="/dashboard/deployments">Back to deployments</Link>
    <header className="page-heading"><div><h1>{item?.project_name ?? "Deployment"}</h1><p>Local Docker deployment</p></div>
      <span className="status-label" role="status">{label}</span>
    </header>
    {error && <p role="alert" className="message error">{error}</p>}
    {notice && <p role="status" className="message success">{notice}</p>}
    {item && <>
      {item.public_access && <section className="pilot-panel">
        <h2>Public HTTPS</h2>
        <p role="status">{item.public_access.detail}</p>
        {typeof item.public_access.uptime_seconds === "number" && <p>Verified uptime {Math.floor(item.public_access.uptime_seconds / 60)}m {item.public_access.uptime_seconds % 60}s</p>}
        <p>Restarting the tunnel creates a new temporary address. Starting this app again can restore public access while approval is active.</p>
        <div className="pilot-actions">
          {item.public_access.url && <>
            <a href={item.public_access.url} target="_blank" rel="noreferrer">Open Public URL</a>
            <button disabled={busy} onClick={() => act("copy-public")}>Copy Public URL</button>
          </>}
          <button disabled={busy} onClick={() => act("stop-public")}>Stop Public Access</button>
          <button disabled={busy || label !== "running" || item.public_access.status === "stopping"}
            onClick={() => act("restart-public")}>Restart Tunnel</button>
          <button disabled={busy} onClick={() => act("tunnel-logs")}>View tunnel logs</button>
        </div>
        {item.public_access.url && <p style={{ overflowWrap: "anywhere" }}><code>{item.public_access.url}</code></p>}
        {tunnelLogs && <pre className="code-panel">{tunnelLogs.join("\n") || "No tunnel events recorded yet."}</pre>}
      </section>}
      <section className="pilot-panel">
        <h2>Deployment status</h2>
        {label === "stopping" && <p role="status">Waiting for Docker to confirm the application stopped.</p>}
        {item.error_code && <p role="alert" className="message error">{item.error_code === "PREVIOUS_CONTAINER_NOT_STOPPED"
          ? "StackPilot is still confirming the previous copy stopped."
          : item.error_code.toLowerCase().replaceAll("_", " ")}</p>}
        {!item.runtime_available && <p role="status">Docker is unavailable or cleanup is waiting. The status shown is last recorded.</p>}
        {item.cleanup_pending && <p role="status">Cleanup pending. StackPilot will retry when Docker is reachable.</p>}
        <progress aria-label="Deployment progress" value={item.progress} max={100} /> {item.progress}%
        <dl className="facts">
          <dt>Local port</dt><dd>{port ?? "Not assigned"}</dd>
          <dt>Application</dt><dd>{app ? <a href={app} target="_blank" rel="noreferrer">Open application</a>
            : label === "stopping" ? "Stop not yet confirmed" : "Not running"}</dd>
          <dt>Container ID</dt><dd><code>{item.container_id ?? "None"}</code></dd>
          <dt>Image ID</dt><dd><code>{item.image_id ?? "None"}</code></dd>
          <dt>Created</dt><dd>{new Date(item.created_at).toLocaleString()}</dd>
        </dl>
        <div className="pilot-actions">
          {activeStates.includes(label) && <button disabled={busy || label === "cancelling"} onClick={() => act("cancel")}>Cancel</button>}
          {label === "stopping" && <button disabled={busy || !item.runtime_available} onClick={() => act("stop")}>Retry stop</button>}
          {["stopped", "exited"].includes(label) && <button disabled={busy || !item.runtime_available} onClick={() => act("start")}>Start</button>}
          {label === "running" && <>
            <button disabled={busy || !item.runtime_available} onClick={() => act("stop")}>Stop</button>
            <button disabled={busy || !item.runtime_available} onClick={() => act("restart")}>Restart</button>
          </>}
          {supportedStates.includes(label) && <>
            <button disabled={busy || !item.runtime_available} onClick={() => act("redeploy")}>Redeploy</button>
            <button disabled={busy || !item.runtime_available} onClick={() => {
              if (window.confirm("Approve exposing the replacement application to the internet? Apps with persistent data pause while StackPilot tests a copy. Cloudflare provides a new temporary HTTPS address.")) {
                void act("redeploy-public");
              }
            }}>Redeploy publicly</button>
            <button disabled={busy || !item.runtime_available} onClick={() => setConfirmRemove(true)}>Remove container</button>
          </>}
        </div>
        {supportedStates.includes(label) && <p>Apps with a persistent data folder pause briefly while StackPilot copies and tests their data. Back up older apps that save data inside the container before replacing them.</p>}
        {confirmRemove && <div className="message" role="group" aria-label="Confirm container removal">
          <p>Remove this deployment’s container and image? Your project files stay on disk.</p>
          <div className="pilot-actions">
            <button className="primary" disabled={busy} onClick={() => act("remove")}>Confirm removal</button>
            <button disabled={busy} onClick={() => setConfirmRemove(false)}>Keep container</button>
          </div>
        </div>}
        {label === "running" && <div className="pilot-actions">
          <button disabled={busy || !item.runtime_available} onClick={() => act("usage")}>Sample resource usage</button>
          {usage && <p role="status">Last sample · CPU {usage.cpu} · Memory {usage.memory}</p>}
        </div>}
      </section>
      <section className="pilot-panel">
        <header className="section-heading"><h2>Logs</h2><div className="pilot-actions">
          <button disabled={busy} onClick={() => act("logs")}>Refresh logs</button>
          <button disabled={busy || !logs?.[logTab]} onClick={() => act("copy")}>Copy logs</button>
        </div></header>
        <div className="pilot-actions" aria-label="Log source">
          <button aria-pressed={logTab === "build"} onClick={() => setLogTab("build")}>Build logs</button>
          <button aria-pressed={logTab === "runtime"} onClick={() => setLogTab("runtime")}>Runtime logs</button>
        </div>
        <pre aria-label={logTab === "build" ? "Build output" : "Runtime output"} className="code-panel deployment-output" tabIndex={0}>
          {logs?.[logTab] || (logs ? "No output available." : "Loading logs…")}
        </pre>
      </section>
      <MonitoringPanel deploymentId={item.id} />
      <DeploymentTools deployment={item} />
    </>}
  </main>;
}
