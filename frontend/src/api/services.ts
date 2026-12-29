import { http } from "./http";
import type {
  ApprovalItem,
  AuditLogItem,
  DeviceItem,
  DeviceMetricItem,
  ExecutionDetail,
  HealthStatus,
  LoginResponse,
  MaintenanceTicketItem,
  MemoryCandidateItem,
  MemorySearchHit,
  TenantOverview,
  UserProfile,
} from "@/types";

export const apiService = {
  async getHealth(): Promise<HealthStatus> {
    const { data } = await http.get<HealthStatus>("/health");
    return data;
  },

  async login(tenant_id: string, account: string, password: string): Promise<LoginResponse> {
    const { data } = await http.post<LoginResponse>("/api/v1/auth/login", {
      tenant_id,
      account,
      password,
    });
    return data;
  },

  async getMe(): Promise<UserProfile> {
    const { data } = await http.get<UserProfile>("/api/v1/auth/me");
    return data;
  },

  async getOverview(): Promise<TenantOverview> {
    const { data } = await http.get<TenantOverview>("/api/v1/overview");
    return data;
  },

  async listDevices(params?: { status?: string; workshop?: string }): Promise<DeviceItem[]> {
    const { data } = await http.get<DeviceItem[]>("/api/v1/devices", { params });
    return data;
  },

  async getDeviceMetrics(
    deviceCode: string,
    params?: { alarm_only?: boolean; limit?: number }
  ): Promise<{
    device: DeviceItem;
    latest_recorded_at: string | null;
    data_age_minutes: number | null;
    is_stale: boolean;
    metrics: DeviceMetricItem[];
  }> {
    const { data } = await http.get(`/api/v1/devices/${encodeURIComponent(deviceCode)}/metrics`, {
      params,
    });
    return data;
  },

  async listTickets(params?: {
    device_code?: string;
    status?: string;
    limit?: number;
  }): Promise<MaintenanceTicketItem[]> {
    const { data } = await http.get<MaintenanceTicketItem[]>("/api/v1/tickets", { params });
    return data;
  },

  async getExecution(executionId: string): Promise<ExecutionDetail> {
    const { data } = await http.get<ExecutionDetail>(
      `/api/v1/executions/${encodeURIComponent(executionId)}`
    );
    return data;
  },

  async clearChatSession(sessionId: string): Promise<void> {
    await http.delete(`/api/v1/chat/sessions/${encodeURIComponent(sessionId)}`);
  },

  async listApprovals(params?: { status?: string; limit?: number }): Promise<ApprovalItem[]> {
    const { data } = await http.get<ApprovalItem[]>("/api/v1/approvals", { params });
    return data;
  },

  async decideApproval(
    approvalId: string,
    decision: "approve" | "reject",
    note?: string
  ): Promise<Record<string, unknown>> {
    const { data } = await http.post(`/api/v1/approvals/${encodeURIComponent(approvalId)}/decision`, {
      decision,
      note: note || null,
    });
    return data;
  },

  async renewApproval(approvalId: string): Promise<{ approval_id: string; expires_at: string; message: string }> {
    const { data } = await http.post(`/api/v1/approvals/${encodeURIComponent(approvalId)}/renew`);
    return data;
  },

  async listMemoryCandidates(params?: {
    status?: string;
    device_code?: string;
    limit?: number;
  }): Promise<MemoryCandidateItem[]> {
    const { data } = await http.get<MemoryCandidateItem[]>("/api/v1/memories/candidates", {
      params,
    });
    return data;
  },

  async stageMemory(payload: {
    raw_text: string;
    session_id?: string;
    device_code?: string | null;
    use_llm?: boolean;
  }): Promise<{ staged: boolean; candidate?: MemoryCandidateItem; message: string }> {
    const { data } = await http.post("/api/v1/memories/stage", payload);
    return data;
  },

  async confirmMemory(candidateId: string): Promise<MemoryCandidateItem> {
    const { data } = await http.post<MemoryCandidateItem>(
      `/api/v1/memories/candidates/${encodeURIComponent(candidateId)}/confirm`
    );
    return data;
  },

  async rejectMemory(candidateId: string): Promise<MemoryCandidateItem> {
    const { data } = await http.post<MemoryCandidateItem>(
      `/api/v1/memories/candidates/${encodeURIComponent(candidateId)}/reject`
    );
    return data;
  },

  async deleteMemory(candidateId: string): Promise<void> {
    await http.delete(`/api/v1/memories/candidates/${encodeURIComponent(candidateId)}`);
  },

  async searchMemories(params: {
    q: string;
    device_code?: string;
    top_k?: number;
    threshold?: number;
  }): Promise<{ count: number; results: MemorySearchHit[] }> {
    const { data } = await http.get("/api/v1/memories/search", { params });
    return data;
  },

  async getAuditMeta(): Promise<{
    action_types: Array<{ value: string; label: string }>;
    decisions: Array<{ value: string; label: string }>;
  }> {
    const { data } = await http.get("/api/v1/audit/meta");
    return data;
  },

  async queryAuditLogs(params?: {
    trace_id?: string;
    action_type?: string;
    target?: string;
    decision?: string;
    limit?: number;
    offset?: number;
  }): Promise<AuditLogItem[]> {
    const { data } = await http.get<AuditLogItem[]>("/api/v1/audit", { params });
    return data;
  },
};
