"use client";

import { useEffect, useState, type FormEvent } from "react";
import { api } from "@/lib/api";
import { cloudNotice, type CloudProvider } from "@/lib/assistant";

export function AssistantProviderSettings() {
  const [provider, setProvider] = useState<CloudProvider | null>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");

  useEffect(() => {
    let active = true;
    api.assistantProvider().then(({ data }) => { if (active) setProvider(data); }).catch(() => {
      if (active) setMessage("Provider settings could not be loaded.");
    });
    return () => { active = false; };
  }, []);

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const fields = new FormData(form);
    const key = String(fields.get("key") ?? "").trim();
    if (fields.get("free") !== "on" || !key) return;
    form.reset();
    setBusy(true);
    setMessage("");
    try {
      const result = await api.saveAssistantKey(key);
      if (result.data) setProvider(result.data);
      setMessage(result.error?.message ?? "Key saved on this computer. Test Connection is ready.");
    } catch {
      setMessage("The key could not be saved. Try again.");
    } finally {
      setBusy(false);
    }
  }

  async function check() {
    setBusy(true);
    setMessage("Sending a short connection test to Groq…");
    try {
      const result = await api.testAssistantProvider();
      setMessage(result.error?.message ?? (result.data?.connected
        ? "Connected. Groq returned a real AI response."
        : cloudNotice(result.data?.reason ?? "unavailable")));
    } catch {
      setMessage("The connection test could not be completed.");
    } finally {
      setBusy(false);
    }
  }

  return <section className="pilot-panel" id="ai-provider">
    <h2>AI provider</h2>
    <p>{provider?.configured ? `Groq key saved · ${provider.model}` : "Offline by default. Add a Groq Free key to enable optional cloud answers."}</p>
    <form onSubmit={save}>
      <label>Groq API key <input name="key" type="password" autoComplete="off" maxLength={164} required /></label>
      <p><label><input name="free" type="checkbox" required /> This key belongs to a Groq Free account without billing.</label></p>
      <p>Check your plan in Groq. StackPilot cannot see your billing plan.</p>
      <div className="pilot-actions">
        <button type="submit" disabled={busy}>Save key</button>
        <button type="button" disabled={busy || !provider?.configured} onClick={check}>Test Connection</button>
      </div>
    </form>
    {message && <p role="status">{message}</p>}
  </section>;
}
