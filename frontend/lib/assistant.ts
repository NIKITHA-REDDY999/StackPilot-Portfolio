import type { DiagnosisReport } from "./monitoring";

export type CloudProvider = { configured: boolean; provider: string; model: string };
export type AssistantDeployment = { id: string; status: string; created_at: string };
export type AssistantReply = {
  topic: string;
  groq_check?: string;
  mode: "offline" | "cloud" | "hybrid";
  answer: string;
  diagnoses: DiagnosisReport["diagnoses"];
  telemetry_notice: string | null;
  cloud_status: string;
};

export function cloudNotice(reason: string) {
  switch (reason) {
    case "unsafe_answer": return "Groq replied, but the storage guidance could not be verified. Showing local facts only.";
    case "project_consent_required": return "Project sharing requires updated consent. Reload and review Allow Groq. Nothing was sent.";
    case "unclear_question": return "I could not identify a supported topic safely. Nothing was sent to Groq.";
    case "invalid_response": return "Groq returned an incomplete or unusable reply. Showing the offline answer.";
    case "provider_unavailable": return "StackPilot could not reach Groq or the service is unavailable.";
    case "context_too_large": return "The safe context exceeded the request limit. Nothing was sent.";
    case "local_only": return "Answered locally. Nothing was sent to Groq.";
    case "not_configured": return "Add a Groq Free key in Settings to use cloud answers.";
    case "key_unavailable": return "The saved key could not be opened. Save it again in Settings.";
    case "invalid_key": return "Groq rejected the key. Check or replace it in Settings.";
    case "rate_limited": return "There are too many requests right now. Wait and try again later.";
    case "quota": return "Groq reported a quota or billing limit. StackPilot stays offline.";
    case "timeout": return "Groq took too long to respond.";
    case "insufficient_evidence": return "StackPilot kept this answer offline because there was too little evidence to send.";
    default: return "Groq is unavailable or did not return a usable answer.";
  }
}
