"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { type FormEvent, useState } from "react";
import { api, loginErrorMessage } from "@/lib/api";
import { AuthSurface } from "../interface";

export default function LoginPage() {
  const router = useRouter();
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    setError("");
    setLoading(true);
    try {
      const result = await api.login(String(data.get("username")), String(data.get("password")));
      if (result.error) setError(loginErrorMessage(result.error));
      else router.push("/dashboard");
    } catch {
      setError("Could not reach StackPilot. Check that the frontend and backend are running.");
    } finally {
      const input = form.elements.namedItem("password");
      if (input instanceof HTMLInputElement) input.value = "";
      setLoading(false);
    }
  }
  return <AuthSurface title="Sign in" description="Open your local StackPilot workspace.">
    {error && <p id="login-error" className="message error" role="alert">{error}</p>}
    <form onSubmit={submit}>
      <label htmlFor="login-username">Username</label>
      <input id="login-username" name="username" autoComplete="username" required disabled={loading} />
      <label htmlFor="login-password">Password</label>
      <input id="login-password" name="password" type="password" autoComplete="current-password" required disabled={loading} />
      <button className="primary" id="login-submit" type="submit" disabled={loading}>{loading ? "Signing in…" : "Sign in"}</button>
    </form>
    <p className="auth-footer">First time here? <Link id="setup-link" href="/setup">Create an account</Link></p>
  </AuthSurface>;
}
