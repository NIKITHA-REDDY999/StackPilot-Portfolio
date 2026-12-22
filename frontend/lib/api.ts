/**
 * Typed API client for all /api/v1/* calls.
 *
 * Rules:
 * - All mutating requests (POST, DELETE) include the CSRF header.
 * - Cookies are sent automatically (same-origin, credentials: "include").
 * - Errors are returned as { code, message } matching the API_DESIGN.md envelope.
 * - No secret values are stored in module state.
 */

import type { Preview, Project, ProjectDetail, ProjectListItem, Root } from "./projects";
import type { Deployment, DeploymentAction } from "./deployments";
import type { AssistantDeployment, AssistantReply, CloudProvider } from "./assistant";
import type { DiagnosisReport, History, Incident, MonitoringSettings, Notifications, Overview, Window } from "./monitoring";

const BASE = "/api/v1";
const CSRF_HEADER = { "X-StackPilot-Request": "1" } as const;

// ── Types ─────────────────────────────────────────────────────────────────────

export interface ApiError {
  code: string;
  message: string;
  status: number;
}

export function loginErrorMessage(error: ApiError): string {
  if (error.status === 401 && error.code === "INVALID_CREDENTIALS") {
    return "Invalid username or password.";
  }
  if (error.status === 429) {
    return "Too many failed attempts. Please wait a moment.";
  }
  if (error.status >= 500) {
    return "StackPilot could not complete sign-in. Check that the backend is running, then try again.";
  }
  return error.message;
}

export interface User {
  id: string;
  username: string;
  local_session?: boolean;
}

export interface HealthResponse {
  api: "ok" | "error";
  database: "ok" | "error";
  container_runtime: "ok" | "unavailable";
  setup_required: boolean;
  local_session?: boolean;
}

export interface DockerStatus {
  status: "available" | "unavailable" | "not_installed";
  version: string | null;
}

// ── Low-level fetch wrapper ───────────────────────────────────────────────────

async function request<T>(
  path: string,
  options: RequestInit = {}
): Promise<{ data: T; error: null } | { data: null; error: ApiError }> {
  const headers = new Headers(options.headers);
  if (!headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }

  const response = await fetch(`${BASE}${path}`, {
    credentials: "include",
    ...options,
    headers,
  });

  if (response.status === 204) {
    return { data: null as T, error: null };
  }

  const json = await response.json().catch(() => null);

  if (!response.ok) {
    const err: ApiError = {
      code: json?.error?.code ?? "HTTP_ERROR",
      message: json?.error?.message ?? `HTTP ${response.status}`,
      status: response.status,
    };
    return { data: null, error: err };
  }

  return { data: json as T, error: null };
}

function post<T>(path: string, body?: unknown) {
  return request<T>(path, {
    method: "POST",
    headers: CSRF_HEADER,
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
}

// ── API surface ───────────────────────────────────────────────────────────────

export const api = {
  monitoring: () => request<Overview>("/monitoring"),
  monitoringHistory: (id: string, range: Window) => request<History>(`/deployments/${encodeURIComponent(id)}/monitoring?window=${range}`),
  monitoringConfig: (id: string, settings: MonitoringSettings) => post<MonitoringSettings>(`/deployments/${encodeURIComponent(id)}/monitoring/config`, settings),
  incidents: (filters = "") => request<Incident[]>(`/incidents?${filters}`),
  incident: (id: number) => request<Incident>(`/incidents/${id}`),
  incidentState: (id: number, state: "acknowledged" | "investigating" | "resolved") => post<Incident>(`/incidents/${id}`, { state }),
  notifications: () => request<Notifications>("/notifications"),
  readNotifications: (id?: number) => post<void>(`/notifications/read${id === undefined ? "" : `?notification_id=${id}`}`),
  filteredLogs: (id: string, filters: string) => request<{ available: boolean; entries: Array<{ timestamp: number | null; text: string }> }>(`/deployments/${encodeURIComponent(id)}/log-entries?${filters}`),
  rollback: (id: string, target: string) => post<Deployment>(`/deployments/${encodeURIComponent(id)}/rollback`,
    { target, confirmed: true, restore_older_data: true }),
  deploymentHistory: (id: string) => request<Array<Deployment & { plan_version: number; plan_hash: string; source_snapshot: string | null }>>(`/deployments/${encodeURIComponent(id)}/history`),
  deployments: () => request<Deployment[]>("/deployments"),
  deploymentSummary: () => request<{ running: number; failed: number; successful: number }>("/deployments/summary"),
  deployment: (id: string) => request<Deployment>(`/deployments/${encodeURIComponent(id)}`),
  deploymentDiagnosis: (id: string) => request<DiagnosisReport>(`/deployments/${encodeURIComponent(id)}/diagnosis`),
  assistantProvider: () => request<CloudProvider>("/assistant/provider"),
  saveAssistantKey: (api_key: string) => post<CloudProvider>("/assistant/provider", { api_key, free_account: true }),
  testAssistantProvider: () => post<{ connected: boolean; reason: string | null }>("/assistant/provider/test"),
  assistantDeployments: (project: string) => request<AssistantDeployment[]>(`/assistant/deployments?project_id=${encodeURIComponent(project)}`),
  askAssistant: (deployment_id: string, question: string, allow_cloud: boolean, previous_topic?: string) =>
    post<AssistantReply>("/assistant/ask", { deployment_id, question, allow_cloud, allow_project_facts: allow_cloud, previous_topic }),
  deploymentLogs: (id: string) => request<{ build: string; runtime: string | null }>(`/deployments/${encodeURIComponent(id)}/logs`),
  deploymentUsage: (id: string) => request<{ cpu: string; memory: string }>(`/deployments/${encodeURIComponent(id)}/usage`),
  deploy: (id: string, plan_hash: string, public_consent = false) =>
    post<Deployment>(`/plans/${encodeURIComponent(id)}/deploy`, public_consent ? { plan_hash, public_consent } : { plan_hash }),
  publicAccess: (id: string, action: "stop" | "restart") =>
    post<Deployment>(`/deployments/${encodeURIComponent(id)}/public-access/${action}`),
  publicLogs: (id: string) => request<{events: string[]}>(`/deployments/${encodeURIComponent(id)}/public-access/logs`),
  redeploy: (id: string, plan_hash: string, public_consent = false) =>
    post<Deployment>(`/deployments/${encodeURIComponent(id)}/redeploy`, public_consent ? { plan_hash, public_consent } : { plan_hash }),
  deploymentAction: (id: string, action: DeploymentAction) => post<Deployment>(`/deployments/${encodeURIComponent(id)}/actions/${action}`),
  projects: () => request<ProjectListItem[]>("/projects"),
  dockerStatus: () => request<DockerStatus>("/system/docker"),
  importRoots: () => request<{ roots: Root[] }>("/import-roots"),
  previewFolder: (mode: "root" | "project", path: string) =>
    post<Preview>(mode === "root" ? "/import-roots/preview" : "/projects/preview", { path }),
  confirmFolder: (mode: "root" | "project", confirmation_token: string) =>
    post<Project | Root>(mode === "root" ? "/import-roots/confirm" : "/projects/import", { confirmation_token }),
  revokeRoot: (id: string) => request<void>(`/import-roots/${encodeURIComponent(id)}`, {
    method: "DELETE", headers: CSRF_HEADER,
  }),
  project: (id: string) => request<ProjectDetail>(`/projects/${encodeURIComponent(id)}`),
  analyzeProject: (id: string) => post(`/projects/${encodeURIComponent(id)}/analyze`),
  archiveProject: (id: string) => post(`/projects/${encodeURIComponent(id)}/archive`),
  generatePlan: (id: string) => post(`/projects/${encodeURIComponent(id)}/plans`),
  previewDockerfile: (id: string) => request<{ dockerfile: string | null; dockerignore: string | null }>(
    `/plans/${encodeURIComponent(id)}/dockerfile-preview`,
  ),
  decidePlan: (id: string, plan_hash: string, decision: "approve" | "reject") =>
    post(`/plans/${encodeURIComponent(id)}/${decision}`, { plan_hash }),
  health(): Promise<{ data: HealthResponse | null; error: ApiError | null }> {
    return request<HealthResponse>("/health");
  },

  setup(username: string, password: string) {
    return post<{ user: User }>("/auth/setup", { username, password });
  },

  login(username: string, password: string) {
    return post<{ user: User }>("/auth/login", { username, password });
  },

  logout() {
    return post<void>("/auth/logout");
  },

  me() {
    return request<User>("/auth/me");
  },
};
