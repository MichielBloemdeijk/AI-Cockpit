import type { CouncilResponse, UsageStats } from "../api/conversations";

export interface ChatActionError {
  scope: "send" | "archive" | "branch";
  message: string;
}

export interface ChatMessage {
  id: string;
  activityId?: string;
  runId?: string | null;
  role: "user" | "assistant" | "system";
  content: string;
  createdAt?: string | null;
  branchable?: boolean;
  branchBlockReason?: string;
  councilData?: CouncilResponse;
  usage?: UsageStats;
  streaming?: boolean;
  status?: string | null;
  taskId?: string | null;
}

