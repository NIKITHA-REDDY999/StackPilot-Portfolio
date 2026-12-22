export type Window = "5m" | "15m" | "1h" | "24h" | "7d";

export type Sample = {
  state?: string;
  health?: string;
  cpu_percent?: number | null;
  memory_bytes?: number | null;
  memory_limit_bytes?: number | null;
  memory_percent?: number | null;
  network_rx_bytes?: number | null;
  network_tx_bytes?: number | null;
  disk_read_bytes?: number | null;
  disk_write_bytes?: number | null;
  restart_count?: number | null;
  uptime_seconds?: number | null;
  exit_code?: number | null;
  oom_killed?: boolean | null;
  docker_health?: string | null;
  response_ms?: number | null;
  http_status?: number | null;
  last_success_at?: number | null;
  last_failure_at?: number | null;
};

export type MonitoringSettings = {
  mode: "http" | "tcp" | "docker";
  path: string;
  interval: number;
  timeout: number;
  failures: number;
  startup_grace: number;
  cpu_percent: number;
  memory_percent: number;
  slow_ms: number;
  cooldown: number;
};

export type History = {
  points: Array<Sample & { sampled_at: number }>;
  sample: Sample | null;
  sampled_at: number | null;
  settings: MonitoringSettings;
  statistics: Partial<Record<keyof Sample, { min: number | null; max: number | null; average: number | null }>>;
};

export type Overview = {
  deployments: Array<{ id: string; project_id: string; project: string; status: string; sample: Sample | null; sampled_at: number | null }>;
  host: { cpu_percent: number | null; memory_percent: number | null; memory_total_bytes: number | null; memory_available_bytes: number | null; disk_free_bytes: number };
  docker: { status: string; version: string | null };
};

export type Incident = {
  id: number;
  project: string;
  deployment_id: string;
  category: string;
  state: string;
  severity: string;
  detected_at: number;
  title: string;
  evidence: string;
  recommendation: string;
  confidence: string;
  timeline?: Array<{ at: number; action: string }>;
};

export type Notifications = {
  unread: number;
  items: Array<{ id: number; incident_id: number; project: string; title: string; severity: string; action: string; occurred_at: number; read_at: number | null }>;
};

export type DiagnosisReport = {
  mode: "offline";
  telemetry_notice: string | null;
  diagnoses: Array<{
    category: string;
    title: string;
    root_cause: string;
    evidence: string;
    severity: string;
    recommendation: string;
    next_action: string;
    confidence: string;
  }>;
};
