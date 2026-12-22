"use client";

import Link from "next/link";
import { FormEvent, useEffect, useState } from "react";
import { api } from "@/lib/api";
import { Braces, Hexagon, FileCode2 } from "lucide-react";
import type { Preview, ProjectListItem, Root } from "@/lib/projects";

export default function Projects({ autoImport = false }: { autoImport?: boolean }) {
  const [projects, setProjects] = useState<ProjectListItem[] | null>(null);
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState("all");
  const [sort,setSort]=useState("recent");
  const [roots, setRoots] = useState<Root[]>([]);
  const [mode, setMode] = useState<"root" | "project" | null>(null);
  const [path, setPath] = useState("");
  const [preview, setPreview] = useState<Preview | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  async function reload() {
    const [items, grants] = await Promise.all([api.projects(), api.importRoots()]);
    if (items.error || grants.error) throw new Error(items.error?.message ?? grants.error?.message);
    setProjects(items.data);
    setRoots(grants.data?.roots ?? []);
  }

  useEffect(() => {
    Promise.all([api.projects(), api.importRoots()]).then(([items, grants]) => {
      if (items.error || grants.error) throw new Error();
      setProjects(items.data);
      setRoots(grants.data.roots);
      if (autoImport) setMode(grants.data.roots.length ? "project" : "root");
    }).catch(() => setError("Could not load projects or authorized folders."));
  }, [autoImport]);

  function open(next: "root" | "project") {
    setMode(next);
    setPath("");
    setPreview(null);
    setError("");
    setNotice("");
  }

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!mode) return;
    setBusy(true);
    setError("");
    try {
      if (!preview) {
        const result = await api.previewFolder(mode, path);
        if (result.error) throw new Error(result.error.message);
        setPreview(result.data);
      } else {
        const result = await api.confirmFolder(mode, preview.confirmation_token);
        if (result.error) throw new Error(result.error.message);
        setNotice(mode === "root" ? "Folder authorized." : "Project imported.");
        setPreview(null);
        setMode(null);
        await reload();
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "The request failed.");
    } finally {
      setBusy(false);
    }
  }

  async function revoke(root: Root) {
    if (!window.confirm("Revoke access to this folder? Projects that use it will need to be imported under an active authorization.")) return;
    setBusy(true);
    setError("");
    try {
      const result = await api.revokeRoot(root.id);
      if (result.error) throw new Error(result.error.message);
      setNotice("Folder authorization revoked.");
      await reload();
    } catch (err) {
      setError(err instanceof Error ? err.message : "The request failed.");
    } finally {
      setBusy(false);
    }
  }

  async function archive(project: ProjectListItem) {
    if (!window.confirm(`Remove ${project.name} from StackPilot? Source files will stay on disk.`)) return;
    setBusy(true);
    setError("");
    try {
      const result = await api.archiveProject(project.id);
      if (result.error) throw new Error(result.error.message);
      setNotice("Project archived.");
      await reload();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not archive the project.");
    } finally {
      setBusy(false);
    }
  }

  const visible = projects?.filter((project) =>
    (filter === "all" || Boolean(project.latest_analysis) === (filter === "analyzed")) &&
    [project.name, project.latest_analysis?.language, project.latest_analysis?.framework]
      .some((value) => value?.toLowerCase().includes(query.trim().toLowerCase()))
    ).sort((a,b)=>sort==="name"?a.name.localeCompare(b.name):sort==="score"?(b.latest_analysis?.score??-1)-(a.latest_analysis?.score??-1):0) ?? [];

  return (
    <section className="pilot-projects" aria-busy={busy}>
      <header className="page-heading">
        <div><h1>Projects</h1><p>Import and review applications from authorized local folders.</p></div>
        <div className="pilot-actions">
          <button className="primary" disabled={busy || projects === null} onClick={() => open(roots.length ? "project" : "root")}>Import project</button>
          <button disabled={busy} onClick={() => open("root")}>Authorize folder</button>
        </div>
      </header>
      {error && <p className="message error" role="alert">{error}</p>}
      {notice && <p className="message success" role="status">{notice}</p>}
      {mode && (
        <form className="pilot-panel" onSubmit={submit} aria-label={mode === "root" ? "Authorize folder" : "Import project"}>
          <h2>{mode === "root" ? "Authorize a local folder" : "Import a project folder"}</h2>
          {preview ? (
            <div role="group" aria-label="Confirm folder">
              <p>{mode === "root" ? "Allow StackPilot to inspect projects inside this folder?" : "Add this folder to your projects?"}</p>
              <p><strong>{preview.canonical_path}</strong></p>
            </div>
          ) : (
            <>
              <p>{mode === "root" ? "Enter a local folder containing your source projects." : "Enter a project path inside an authorized folder."}</p>
              <label htmlFor="project-path">Absolute folder path</label>
              <input id="project-path" placeholder="C:\Users\you\projects\example" required maxLength={4096} value={path} disabled={busy} onChange={(event) => setPath(event.target.value)} />
            </>
          )}
          <div className="pilot-actions">
            <button className="primary" disabled={busy} type="submit">{busy ? "Working…" : preview ? "Confirm" : "Preview folder"}</button>
            <button disabled={busy} type="button" onClick={() => { setMode(null); setPreview(null); }}>Cancel</button>
          </div>
        </form>
      )}
      {roots.length > 0 && <details className="pilot-panel"><summary>Authorized folders</summary>
        <ul>{roots.map((root) => <li key={root.id}>{root.canonical_path} <button disabled={busy} onClick={() => revoke(root)}>Revoke</button></li>)}</ul>
      </details>}
      {projects && projects.length > 0 && <div className="project-filters">
        <label>Sort by<select value={sort} onChange={e=>setSort(e.target.value)}><option value="recent">Default order</option><option value="name">Name</option><option value="score">Readiness</option></select></label>
        <div><label htmlFor="project-search">Search projects</label><input type="search" id="project-search" value={query} onChange={(event) => setQuery(event.target.value)} /></div>
        <div><label htmlFor="project-filter">Analysis status</label>
          <select id="project-filter" value={filter} onChange={(event) => setFilter(event.target.value)}>
            <option value="all">All projects</option><option value="analyzed">Analyzed</option><option value="pending">Pending analysis</option>
          </select>
        </div>
      </div>}
      {!projects ? !error && <p role="status">Loading projects…</p> : projects.length === 0 ? (
        <p className="pilot-panel">No projects imported yet. Import a local folder to assess its deployment readiness.</p>
      ) : visible.length === 0 ? <p>No matching projects.</p> : (
        <ul className="pilot-grid">
          {visible.map((project) => (
            <li key={project.id} className="pilot-panel">
              <h2>{project.latest_analysis?.language==="Python"?<Braces/>:project.latest_analysis?.language==="Node.js"?<Hexagon/>:<FileCode2/>}<Link href={`/dashboard/projects/${project.id}`}>{project.name}</Link></h2>
              <p>{project.latest_analysis?.framework ?? project.latest_analysis?.language ?? "Analysis pending"}</p>
              <p>{project.source_path}</p>
              <dl className="facts">
                <dt>Readiness</dt><dd>{project.latest_analysis?.score == null ? "Unscored" : `${project.latest_analysis.score}/100`}</dd>
                <dt>Last analyzed</dt><dd>{project.latest_analysis ? new Date(project.latest_analysis.created_at).toLocaleDateString() : "Never"}</dd>
                <dt>Latest plan</dt><dd>{project.latest_plan_status ?? "None"}</dd>
              </dl>
              <div className="pilot-actions"><button disabled={busy} type="button" onClick={() => archive(project)}>Archive</button></div>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
