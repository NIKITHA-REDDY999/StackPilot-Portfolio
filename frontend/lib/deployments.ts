export interface Deployment {
  id: string;
  project_id: string;
  project_name: string;
  plan_id: string;
  status: string;
  progress: number;
  host_port: number | null;
  url: string | null;
  public_access: {
    status: "waiting" | "verifying" | "verified" | "stopping" | "unavailable";
    detail: string;
    url: string | null;
    uptime_seconds: number | null;
  } | null;
  image_id: string | null;
  container_id: string | null;
  error_code: string | null;
  cleanup_pending: boolean;
  runtime_available: boolean;
  replaces_id: string | null;
  created_at: string;
  updated_at: string;
}

export type DeploymentAction = "start" | "stop" | "restart" | "cancel" | "remove";

export function applicationUrl(port: number, dashboardHost: string): string {
  // Host-only cookies ignore the port. Use the other loopback hostname.
  const host = dashboardHost === "127.0.0.1" ? "localhost" : "127.0.0.1";
  return `http://${host}:${port}/`;
}
