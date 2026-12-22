export interface Project {
  id: string;
  name: string;
  source_path: string;
}
export interface Root {
  id: string;
  canonical_path: string;
}
export interface ProjectListItem extends Project {
  latest_analysis: { language: string | null; framework: string | null; score: number | null; created_at: string } | null;
  latest_plan_status: Plan["status"] | null;
}
export interface Preview {
  name: string;
  canonical_path: string;
  confirmation_token: string;
}
export interface Analysis {
  score: number | null;
  coverage: number;
  language: string | null;
  framework: string | null;
  checks: {
    code: string;
    status: "pass" | "fail" | "not_assessed";
    severity: string;
    evidence: string[];
    message: string;
    recommendation: string;
  }[];
  blockers: string[];
  manifests: string[];
  lockfiles: string[];
  env_names: string[];
  runtime_requirement: string | null;
  healthcheck_present: boolean;
  dockerfile_present: boolean;
  compose_files: string[];
  readme_present: boolean;
}
export interface Plan {
  deployment_context_hash?: string;
  deployment_blocker?: string;
  id: string;
  version: number;
  status: "ready" | "blocked" | "rejected" | "superseded";
  plan_hash: string;
  approved: boolean;
  approved_at: string | null;
  runtime_requirement: string | null;
  install_command: string[] | null;
  build_command: string[] | null;
  start_command: string[] | null;
  required_env_names: string[];
  container_port: number | null;
  container_policy: { memory_mb: number; cpu_limit: number; pids_limit: number; publish_address: string };
  blockers: string[];
  risks: string[];
  health_check: string;
  preconditions: string[];
}
export interface ProjectDetail extends Project {
  latest_analysis: Analysis | null;
  latest_plan: Plan | null;
}
