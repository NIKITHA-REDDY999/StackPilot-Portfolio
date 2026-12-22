"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { type FormEvent, useState } from "react";
import { api } from "@/lib/api";
import { AuthSurface } from "../interface";

export default function SetupPage() {
  const router = useRouter();
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    const password = String(data.get("password"));
    setError("");
    if (password !== data.get("confirm")) {
      setError("Passwords do not match.");
      return;
    }
    setLoading(true);
    try {
      const result = await api.setup(String(data.get("username")), password);
      if (result.error) setError(result.error.code === "SETUP_CLOSED"
        ? "Setup is already complete. Please sign in." : result.error.message);
      else router.push("/dashboard");
    } catch {
      setError("Could not reach StackPilot. Check that the backend is running.");
    } finally {
      for (const name of ["password", "confirm"]) {
        const input = form.elements.namedItem(name);
        if (input instanceof HTMLInputElement) input.value = "";
      }
      setLoading(false);
    }
  }
  return <AuthSurface title="Create your account" description="Set up the owner account for this local workspace.">
    {error && <p id="setup-error" className="message error" role="alert">{error}</p>}
    <form onSubmit={submit}>
      <label htmlFor="setup-username">Username</label>
      <input id="setup-username" name="username" autoComplete="username" required maxLength={64} disabled={loading} />
      <label htmlFor="setup-password">Password</label>
      <input id="setup-password" name="password" type="password" autoComplete="new-password" minLength={12}
        required disabled={loading} aria-describedby="setup-password-hint" />
      <small id="setup-password-hint">Use at least 12 characters.</small>
      <label htmlFor="setup-confirm">Confirm password</label>
      <input id="setup-confirm" name="confirm" type="password" autoComplete="new-password" required disabled={loading} />
      <button id="setup-submit" className="primary" type="submit" disabled={loading}>{loading ? "Creating account…" : "Create account"}</button>
    </form>
    <p className="auth-footer">Already have an account? <Link href="/login">Sign in</Link></p>
  </AuthSurface>;
}
