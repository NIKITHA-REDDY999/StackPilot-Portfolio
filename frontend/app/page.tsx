"use client";

/**
 * Root page — session gate.
 *
 * On load, calls GET /api/v1/auth/me:
 *   - Authenticated  → redirect to /dashboard
 *   - Unauthenticated → redirect to /login
 *   - setup_required  → redirect to /setup
 *
 * This keeps session logic in one place. No session state is stored
 * in localStorage (architecture D4).
 */

import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { api } from "@/lib/api";

export default function RootPage() {
  const router = useRouter();
  const [message, setMessage] = useState("Loading…");

  useEffect(() => {
    async function gate() {
      // Check if first-time setup is needed.
      const { data: health, error: serviceError } = await api.health();
      if (serviceError) { setMessage("StackPilot could not reach its local backend."); return; }
      if (health?.setup_required && !health.local_session) {
        router.replace("/setup");
        return;
      }

      // Check if the user has a valid session.
      const { error } = await api.me();
      if (error) {
        if (error.status !== 401) setMessage(error.message);
        else if (health?.local_session) setMessage("Open StackPilot using Start-StackPilot.bat to start a local session.");
        else router.replace("/login");
      } else {
        router.replace("/dashboard");
      }
    }
    void gate().catch(() => setMessage("StackPilot could not reach its local backend."));
  }, [router]);

  return (
    <div
      style={{
        minHeight: "100vh",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        color: "var(--text-muted)",
        fontSize: "13px",
      }}
    >
      {message}
    </div>
  );
}
