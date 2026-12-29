export type UserRole = "viewer" | "operator" | "admin";

export interface UserProfile {
  tenant_id: string;
  user_id: string;
  username: string;
  role: UserRole;
}

export interface LoginResponse extends UserProfile {
  access_token: string;
  token_type: string;
}

export interface HealthStatus {
  status: "ok" | "degraded" | "offline";
  version: string;
  components: {
    mysql: string;
    redis: string;
  };
  mcp_gateway?: string;
  latencies_ms?: {
    mysql?: number;
    redis?: number;
    mcp_gateway?: number;
  };
  errors: Record<string, string>;
}

export interface TenantOverview {
  tenant_id: string;
  role: UserRole;
  scope_note?: string;
  device_total: number;
  device_running?: number;
  device_warning: number;
  device_maintenance: number;
  device_stopped?: number;
  pending_approvals: number;
  open_tickets: number;
  pending_memories: number;
  confirmed_memories: number;
  blocked_pii_memories: number;
  audit_total: number;
}

export interface DeviceItem {
  device_code: string;
  device_name: string;
  device_type: string;
  workshop: string;
  status: "RUNNING" | "WARNING" | "MAINTENANCE" | "STOPPED";
  installed_at: string;
}

export interface DeviceMetricItem {
  id: number;
  metric_type: "TEMPERATURE" | "VIBRATION" | "CURRENT" | "PRESSURE";
  metric_value: number;
  unit: string;
  alarm_level: "NORMAL" | "WARN" | "CRITICAL";
  alarm_code: string | null;
  recorded_at: string;
}

export interface MaintenanceTicketItem {
  ticket_no: string;
  device_code: string;
  creator_id: string;
  assignee_id: string | null;
  fault_summary: string;
  root_cause: string | null;
  priority: "LOW" | "MEDIUM" | "HIGH" | "URGENT";
  status: "OPEN" | "IN_PROGRESS" | "RESOLVED" | "CLOSED";
  execution_id: string | null;
  created_at: string;
}

export interface ApprovalItem {
  approval_id: string;
  execution_id: string;
  tenant_id: string;
  requester_id: string;
  approver_id: string | null;
  tool_name: string;
  risk_summary: string;
  status: "PENDING" | "APPROVED" | "REJECTED" | "EXPIRED";
  decision_note: string | null;
  expires_at: string;
  decided_at: string | null;
  created_at: string;
}

export interface ExecutionDetail {
  execution_id: string;
  trace_id: string;
  tenant_id: string;
  user_id: string;
  session_id: string;
  tool_name: string;
  status: string;
  args: Record<string, unknown>;
  result: Record<string, unknown> | null;
  error_message: string | null;
  retry_count: number;
  started_at: string | null;
  finished_at: string | null;
  created_at: string;
}

export interface MemoryCandidateItem {
  candidate_id: string;
  tenant_id: string;
  user_id: string;
  session_id: string;
  device_code: string | null;
  category: string;
  content: string;
  pii_flagged: boolean;
  status: "PENDING" | "CONFIRMED" | "REJECTED" | "BLOCKED_PII";
  mem0_memory_id: string | null;
  created_at: string;
  confirmed_at: string | null;
}

export interface MemorySearchHit {
  id: string;
  memory: string;
  score: number;
  device_code: string | null;
  category: string | null;
  metadata: Record<string, unknown>;
}

export interface AuditLogItem {
  id: number;
  trace_id: string;
  tenant_id: string;
  user_id: string;
  action_type: string;
  target: string;
  decision: "ALLOW" | "DENY" | "REQUIRE_APPROVAL";
  detail_json: Record<string, unknown> | null;
  latency_ms: number;
  created_at: string;
}

export interface SSEEventPayload {
  event: string;
  trace_id: string;
  data: Record<string, unknown>;
}
