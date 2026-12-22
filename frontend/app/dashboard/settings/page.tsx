"use client";

import { useEffect, useState } from "react";
import { api, type DockerStatus, type HealthResponse } from "@/lib/api";
import { AssistantProviderSettings } from "./assistant-provider";

export default function SettingsPage() {
  const [docker, setDocker] = useState<DockerStatus | null>(null);
  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);

  async function check() {
    setLoading(true);
    setError("");
    try {
      const [runtime, status] = await Promise.all([api.dockerStatus(), api.health()]);
      if (runtime.error || status.error) throw new Error();
      setDocker(runtime.data);
      setHealth(status.data);
    } catch {
      setDocker(null);
      setHealth(null);
      setError("Could not check local services.");
    } finally {
      setLoading(false);
    }
  }
  useEffect(() => {
    const initial = setTimeout(check, 0);
    return () => clearTimeout(initial);
  }, []);

  return <main className="workspace-page">
    <header className="page-heading"><div><h1>Settings</h1><p>Check the services available on this computer.</p></div>
      <button type="button" onClick={check} disabled={loading}>{loading ? "Checking…" : "Refresh status"}</button>
    </header>
    {error && <p className="message error" role="alert">{error}</p>}
    <section id="system-health" className="pilot-panel">
      <h2>System health</h2><dl className="facts"><dt>FastAPI</dt><dd>{health?.api ?? "Unknown"}</dd><dt>SQLite</dt><dd>{health?.database ?? "Unknown"}</dd></dl>
    </section>
    <section className="pilot-panel">
      <h2>Local Docker</h2>
      <dl className="facts"><dt>Engine</dt><dd>{docker?.status === "available" ? "Available" : docker?.status === "not_installed" ? "Docker Desktop not detected" : docker ? "Unavailable" : "Unknown"}</dd>
        <dt>Version</dt><dd>{docker?.version ?? "Unknown"}</dd><dt>Build execution</dt><dd>{docker?.status === "available" ? "Resource limits checked per build" : "Docker is required"}</dd>
      </dl>
      {docker?.status === "unavailable" && <p>Open Docker Desktop and wait for the Linux Engine to start. Then refresh this status.</p>}
      {docker?.status === "not_installed" && <p>The status check looks for Docker Desktop in its standard Windows installation location.</p>}
    </section>
    <AssistantProviderSettings />
  </main>;
}
