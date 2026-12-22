"use client";

import Link from "next/link";
import { useParams, useRouter } from "next/navigation";
import { useCallback, useEffect, useState } from "react";
import { api } from "@/lib/api";
import type { ProjectDetail } from "@/lib/projects";

export default function ProjectPage() {
  const { projectId } = useParams<{ projectId: string }>();
  const router = useRouter();
  const [project, setProject] = useState<ProjectDetail | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [consentedPlan, setConsentedPlan] = useState<string | null>(null);
  const [preview, setPreview] = useState<{ id: string; content: string | null; ignore: string | null } | null>(null);
  const reload = useCallback(async () => {
    const result = await api.project(projectId);
    if (result.error?.code === "UNAUTHENTICATED") router.replace("/login");
    if (result.error) throw new Error(result.error.message);
    setProject(result.data);
  }, [projectId, router]);

  useEffect(() => {
    const initial = setTimeout(() => reload().catch((err: Error) => setError(err.message)), 0);
    return () => clearTimeout(initial);
  }, [reload]);

  async function action(work: () => Promise<{ error: { message: string } | null }>, success: string, archive = false) {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const result = await work();
      if (result.error) throw new Error(result.error.message);
      if (archive) { router.push("/dashboard"); return; }
      await reload();
      setNotice(success);
    } catch (err) {
      setError(err instanceof Error ? err.message : "The request failed.");
      if (!archive) await reload().catch(() => undefined);
    } finally {
      setBusy(false);
    }
  }

  const analysis = project?.latest_analysis;
  const plan = project?.latest_plan;

  async function deploy(publicConsent: boolean) {
    if (!plan) return;
    setBusy(true);
    setError("");
    try {
      if (publicConsent && !plan.approved) {
        const approval = await api.decidePlan(plan.id, plan.plan_hash, "approve");
        if (approval.error) throw new Error(approval.error.message);
      }
      const response = await api.deploy(plan.id, plan.plan_hash, publicConsent);
      if (response.error) throw new Error(response.error.message);
      router.push(`/dashboard/deployments/${response.data.id}`);
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Could not queue this deployment.");
      await reload().catch(() => undefined);
    } finally {
      setBusy(false);
    }
  }
  return (
    <main className="pilot-projects pilot-detail" aria-busy={busy}>
      <Link href="/dashboard/projects">Back to projects</Link>
      {error && <p className="message error" role="alert">{error}</p>}
      {notice && <p className="message success" role="status">{notice}</p>}
      {busy && <p role="status">Working…</p>}
      {!project ? !error && <p role="status">Loading project…</p> : (
        <>
          <header className="page-heading"><div><h1>{project.name}</h1><p>{project.source_path}</p></div></header>
          <div className="pilot-actions">
            <button className="primary" disabled={busy} onClick={() => action(() => api.analyzeProject(projectId), "Analysis complete.")}>Run analysis</button>
            <button disabled={busy} onClick={() => {
              if (window.confirm("Remove this project from StackPilot? Its source files will stay on disk.")) {
                void action(() => api.archiveProject(projectId), "", true);
              }
            }}>Remove project</button>
          </div>
          {!analysis && <p className="pilot-panel">Run analysis to see this project’s readiness checks and evidence.</p>}
          {analysis && <section className="pilot-panel">
            <h2>Deployment readiness</h2>
            <p>{analysis.language ?? "Language unknown"} · {analysis.framework ?? "Framework unknown"}</p>
            <p>Score {analysis.score === null ? "unknown" : `${analysis.score}/100`} · Coverage {analysis.coverage}%</p>
            {analysis.score !== null && <meter aria-label="Readiness score" min={0} max={100} value={analysis.score} />}
            <p>The score summarizes static checks. Deployment readiness also depends on resolving every blocker.</p>
            <dl>
              <dt>Dependency files</dt><dd>{[...analysis.manifests, ...analysis.lockfiles].join(", ") || "Unknown"}</dd>
              <dt>Declared runtime version</dt><dd>{analysis.runtime_requirement ?? "Unknown"}</dd>
              <dt>Environment variable names</dt><dd>{analysis.env_names.join(", ") || "None detected"}</dd>
              <dt>Container configuration</dt><dd>{[...(analysis.dockerfile_present ? ["Dockerfile"] : []), ...analysis.compose_files].join(", ") || "None detected"}</dd>
              <dt>Health check and README</dt><dd>{analysis.healthcheck_present ? "Health check detected" : "Health check unknown"} · {analysis.readme_present ? "README detected" : "README missing"}</dd>
            </dl>
            {analysis.blockers.length > 0 && <p><strong>Blockers</strong> {analysis.blockers.map((value) => value.replaceAll("_", " ").toLowerCase()).join(", ")}</p>}
            <ul>{analysis.checks.map((check) => {
              const label = check.status === "pass" ? "Passed" : check.status === "not_assessed" ? "Unknown"
                : check.severity === "blocker" ? "Failed" : "Warning";
              return <li key={check.code}>
                <strong>{label}</strong> · {check.message} {check.status !== "pass" && check.recommendation}
                {check.evidence.length > 0 && <small> Evidence: {check.evidence.join(", ")}</small>}
              </li>;
            })}</ul>
            <button className="primary" disabled={busy} onClick={() => action(() => api.generatePlan(projectId), "Plan generated.")}>Generate plan</button>
          </section>}
          {plan && <section className="pilot-panel">
            <h2>Deployment plan v{plan.version}</h2>
            <p>Status <strong>{plan.approved ? "approved" : plan.status}</strong>{plan.approved_at && ` · reviewed ${new Date(plan.approved_at).toLocaleString()}`}</p>
            <p>Approval covers the reviewed source snapshot and generated Dockerfile. A build runs project and dependency code inside Docker.</p>
            {plan.deployment_blocker && <p className="message error" role="status">{plan.deployment_blocker.replaceAll("_", " ").toLowerCase()}</p>}
            {!plan.deployment_context_hash && !plan.deployment_blocker && <p>Generate a new plan to bind it to a deployable snapshot.</p>}
            {analysis?.dockerfile_present && <p>This project has its own Dockerfile. Review that file in your editor. StackPilot’s proposal uses separate generated instructions.</p>}
            <dl>
              <dt>Declared runtime</dt><dd>{plan.runtime_requirement ?? "Unknown"}</dd>
              <dt>Install</dt><dd><code>{plan.install_command?.join(" ") ?? "Unknown"}</code></dd>
              <dt>Build</dt><dd><code>{plan.build_command?.join(" ") ?? "No build step proposed"}</code></dd>
              <dt>Start</dt><dd><code>{plan.start_command?.join(" ") ?? "Unknown"}</code></dd>
              <dt>Container port</dt><dd>{plan.container_port ?? "Unknown"}</dd>
              <dt>Environment variable names</dt><dd>{plan.required_env_names.join(", ") || "None detected"}</dd>
              <dt>Proposed limits</dt><dd>{plan.container_policy.memory_mb} MB RAM · {plan.container_policy.cpu_limit} CPU · {plan.container_policy.pids_limit} processes · {plan.container_policy.publish_address}</dd>
              <dt>Health check</dt><dd>{plan.health_check}</dd>
            </dl>
            {plan.blockers.length > 0 && <p><strong>Blockers</strong> {plan.blockers.map((value) => value.replaceAll("_", " ").toLowerCase()).join(", ")}</p>}
            <h3>Risks and preconditions</h3>
            <ul>{[...plan.risks, ...plan.preconditions].map((item) => <li key={item}>{item}</li>)}</ul>
            <div className="pilot-actions">
              <button disabled={busy} onClick={async () => {
                setBusy(true);
                setError("");
                try {
                  const { data, error } = await api.previewDockerfile(plan.id);
                  if (error) throw new Error(error.message);
                  setPreview({ id: plan.id, content: data.dockerfile, ignore: data.dockerignore });
                } catch (failure) {
                  setError(failure instanceof Error ? failure.message : "Could not generate a Dockerfile preview.");
                } finally {
                  setBusy(false);
                }
              }}>Preview Dockerfile</button>
              <button disabled={busy || plan.status !== "ready" || plan.approved} onClick={() => action(() => api.decidePlan(plan.id, plan.plan_hash, "approve"), "Plan approved for review.")}>Approve plan</button>
              {plan.approved && plan.deployment_context_hash && <button className="primary" disabled={busy}
                onClick={() => deploy(false)}>Build and deploy</button>}
              <button disabled={busy || !["ready", "blocked"].includes(plan.status)} onClick={() => action(() => api.decidePlan(plan.id, plan.plan_hash, "reject"), "Plan rejected.")}>Reject plan</button>
            </div>
            {plan.status === "ready" && plan.deployment_context_hash && <fieldset disabled={busy}>
              <legend>Public HTTPS deployment</legend>
              <p>Cloudflare creates a temporary address after the app passes its health check. The app can be reached from the internet. Use your app’s own sign-in to protect private pages and data.</p>
              <p>Public deployment needs the approved Cloudflare image in Docker Desktop. If this computer is new, use the one-time setup in the StackPilot project notes.</p>
              <label>
                <input type="checkbox" checked={consentedPlan === plan.id}
                  onChange={(event) => setConsentedPlan(event.target.checked ? plan.id : null)} />
                I agree to expose this application to the internet.
              </label>
              <div className="pilot-actions">
                <button disabled={consentedPlan !== plan.id} onClick={() => deploy(true)}>Approve public deployment and build</button>
              </div>
            </fieldset>}
            {preview?.id === plan.id && (preview.content ? <>
              <h3>Proposed Dockerfile</h3>
              <p>These build instructions can run code from your project and its dependencies if executed in Docker.</p>
              <pre className="code-panel">{preview.content}</pre>
              <details><summary>Proposed .dockerignore</summary><pre className="code-panel">{preview.ignore}</pre></details>
            </> : <p role="status">No Dockerfile proposal is available for this plan. Review its runtime requirement and blockers.</p>)}
          </section>}
        </>
      )}
    </main>
  );
}
