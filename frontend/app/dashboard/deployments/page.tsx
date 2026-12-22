"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { api } from "@/lib/api";
import type { Deployment } from "@/lib/deployments";

export default function DeploymentsPage() {
  const [items, setItems] = useState<Deployment[] | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    let active = true;
    let timeout: ReturnType<typeof setTimeout>;
    async function load() {
      try {
        const response = await api.deployments();
        if (response.error) throw new Error(response.error.message);
        if (active) {
          setItems(response.data);
          setError("");
        }
      } catch {
        if (active) setError("Could not load local deployments.");
      } finally {
        if (active) timeout = setTimeout(load, 5000);
      }
    }
    void load();
    return () => { active = false; clearTimeout(timeout); };
  }, []);
  return <main className="workspace-page">
    <header className="page-heading"><div><h1>Deployments</h1><p>Build and container activity on this computer.</p></div>
      <Link className="button-link" href="/dashboard/projects">View projects</Link>
    </header>
    {error && <p role="alert" className="message error">{error}</p>}
    <section className="pilot-panel" aria-label="Deployment history">
      {items === null ? <p role="status">Loading deployments…</p>
        : items.length === 0 ? <div className="empty-panel"><h2>No deployments yet</h2><p>Approve a deployment-compatible plan from a project to get started.</p></div>
        : <ul className="readiness-list">{items.map((item) => <li key={item.id}>
          <div><Link href={`/dashboard/deployments/${item.id}`}>{item.project_name}</Link><p>{new Date(item.created_at).toLocaleString()}</p></div>
          <span className="status-label">{item.status}</span>
        </li>)}</ul>}
    </section>
  </main>;
}
