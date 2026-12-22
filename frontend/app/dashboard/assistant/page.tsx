"use client";

import Link from "next/link";
import { useEffect, useState, type FormEvent } from "react";
import { api } from "@/lib/api";
import { cloudNotice, type AssistantDeployment, type AssistantReply } from "@/lib/assistant";
import { AssistantReplyText } from "@/lib/assistant-markdown";
import type { ProjectListItem } from "@/lib/projects";

const suggestions = ["Where is the data stored?", "Why did the deployment fail?", "Is the app healthy?", "How much memory is it using?"];

export default function AssistantPage() {
  const [projects, setProjects] = useState<ProjectListItem[] | null>(null);
  const [project, setProject] = useState("");
  const [error, setError] = useState("");

  useEffect(() => {
    let active = true;
    api.projects().then(({ data, error }) => {
      if (active) { setProjects(data); setError(error?.message ?? ""); }
    }).catch(() => { if (active) setError("Projects could not be loaded."); });
    return () => { active = false; };
  }, []);

  return <main className="workspace-page">
    <header className="page-heading"><div><h1>AI Assistant</h1><p>Ask about storage, packages, deployment settings, health or errors.</p></div>
      <Link href="/dashboard/settings#ai-provider">AI provider settings</Link>
    </header>
    {error && <p role="alert" className="message error">{error}</p>}
    <section className="pilot-panel">
      <label>Project <select value={project} onChange={event => setProject(event.target.value)} disabled={!projects?.length}>
        <option value="">{projects ? "Select a project" : "Loading projects…"}</option>
        {projects?.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
      </select></label>
      {projects?.length === 0 && <p>Import a project and deploy it to ask about it here.</p>}
    </section>
    {project && <DeploymentPicker key={project} project={project} />}
  </main>;
}

function DeploymentPicker({ project }: { project: string }) {
  const [deployments, setDeployments] = useState<AssistantDeployment[] | null>(null);
  const [deployment, setDeployment] = useState("");
  const [error, setError] = useState("");

  useEffect(() => {
    let active = true;
    api.assistantDeployments(project).then(({ data, error }) => {
      if (active) { setDeployments(data); setError(error?.message ?? ""); }
    }).catch(() => { if (active) setError("Deployments could not be loaded."); });
    return () => { active = false; };
  }, [project]);

  return <>
    <section className="pilot-panel">
      <label>Deployment <select value={deployment} onChange={event => setDeployment(event.target.value)} disabled={!deployments?.length}>
        <option value="">{deployments ? "Select a deployment" : "Loading deployments…"}</option>
        {deployments?.map(item => <option key={item.id} value={item.id}>
          {item.status} · {new Date(item.created_at).toLocaleString()}
        </option>)}
      </select></label>
      {error && <p role="alert" className="message error">{error}</p>}
      {deployments?.length === 0 && <p>This project has no deployments yet.</p>}
    </section>
    {deployment && <Conversation key={deployment} deployment={deployment} />}
  </>;
}

function Conversation({ deployment }: { deployment: string }) {
  const [question, setQuestion] = useState("");
  const [cloud, setCloud] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [turns, setTurns] = useState<Array<{ id: string; question: string; reply: AssistantReply }>>([]);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const text = question.trim();
    if (!text || busy) return;
    setBusy(true);
    setError("");
    try {
      const result = await api.askAssistant(deployment, text, cloud, turns.slice(-3).reverse().find(turn => !["clarify", "greeting"].includes(turn.reply.topic))?.reply.topic);
      if (result.data) {
        const turn = { id: crypto.randomUUID(), question: text, reply: result.data };
        setTurns(previous => [...previous.slice(-11), turn]);
        setQuestion("");
      } else setError(result.error.message);
    } catch {
      setError("StackPilot could not read this deployment. Try again.");
    } finally {
      setBusy(false);
    }
  }

  return <section className="pilot-panel chat-space" aria-labelledby="assistant-conversation">
    <h2 id="assistant-conversation">Conversation</h2>
    {!turns.length&&<p>Ask about this deployment. Offline by default. Your choice applies only to this deployment while this conversation is open.</p>}
    {busy&&<p role="status">Checking the selected deployment…</p>}
    <ol aria-live="polite" aria-relevant="additions">
      {turns.map(({ id, question, reply }) => <li key={id}>
        <p className="message">{question}</p>
        <strong>{reply.groq_check ? "StackPilot facts + Groq guidance" : reply.mode === "cloud" ? "Groq cloud answer" : "Offline rule-based answer"}</strong>
        <AssistantReplyText answer={reply.answer} />
        {reply.groq_check && <p><strong>Groq suggests checking</strong> · {reply.groq_check}</p>}
        {reply.telemetry_notice && <p>{reply.telemetry_notice}</p>}
        {reply.mode === "offline" && !reply.groq_check && reply.cloud_status !== "not_requested" && <p>{cloudNotice(reply.cloud_status)}</p>}
        {!!reply.diagnoses.length && <ul aria-label="Local evidence">
          {reply.diagnoses.map(issue => <li key={issue.category}>
            <strong>{issue.title}</strong> · {issue.confidence}<p>{issue.evidence}</p><p>{issue.recommendation}</p>
          </li>)}
        </ul>}
      </li>)}
    </ol>
    {error && <p role="alert" className="message error">{error}</p>}
    <form onSubmit={submit}>
      <div className="pilot-actions">{suggestions.map(text => <button key={text} type="button" disabled={busy}
        onClick={() => setQuestion(text)}>{text}</button>)}</div>
      <p><label>Question <textarea value={question} onChange={event => setQuestion(event.target.value)}
        rows={2} maxLength={500} disabled={busy} required /></label></p>
      <p><label><input type="checkbox" checked={cloud} onChange={event => setCloud(event.target.checked)} disabled={busy} />
        Allow Groq for this conversation. Each “Ask Groq” sends only the relevant topic and intent (including follow-ups),
        detected technologies, known package and database clues, runtime requirements, app port, storage and security
        settings, resource limits, status, measurements or fixed error matches. Your exact words, source, logs,
        personal details and records stay local. Uncheck to switch to offline answers.</label></p>
      <button type="submit" disabled={busy || !question.trim()}>{busy ? "Checking…" : cloud ? "Ask Groq" : "Ask offline"}</button>
    </form>
  </section>;
}
