<script setup lang="ts">
import { onMounted, ref, watch } from "vue";
import { useRoute } from "vue-router";
import { ElMessage } from "element-plus";
import { apiService } from "@/api/services";
import { useAuthStore } from "@/stores/auth";
import { formatShortDateTime } from "@/utils/format";
import type { AuditLogItem } from "@/types";

const FALLBACK_ACTIONS = [
  { value: "CHAT_COMPLETE", label: "CHAT_COMPLETE（对话闭环完成）" },
  { value: "TOOL_CALL", label: "TOOL_CALL（MCP 工具调用）" },
  { value: "TOOL_EXEC_DONE", label: "TOOL_EXEC_DONE（异步执行成功）" },
  { value: "POLICY_DENY", label: "POLICY_DENY（策略/RBAC/限流拦截）" },
  { value: "APPROVAL", label: "APPROVAL（主管审批决策）" },
  { value: "MEMORY_RECALL", label: "MEMORY_RECALL（Mem0 跨会话召回）" },
  { value: "MEMORY_STAGE", label: "MEMORY_STAGE（记忆暂存落库）" },
  { value: "MEMORY_COMMIT", label: "MEMORY_COMMIT（人工确认入 Mem0）" },
  { value: "MEMORY_BLOCK_PII", label: "MEMORY_BLOCK_PII（PII/密钥闸门拦截）" },
];

const authStore = useAuthStore();
const route = useRoute();

const loading = ref(false);
const traceId = ref("");
const targetFilter = ref("");
const decisionFilter = ref("");
const actionFilter = ref("");
const actionOptions = ref<Array<{ value: string; label: string }>>(FALLBACK_ACTIONS);
const logs = ref<AuditLogItem[]>([]);

const detailVisible = ref(false);
const activeLog = ref<AuditLogItem | null>(null);

async function loadMeta(): Promise<void> {
  if (!authStore.isAuthenticated) return;
  try {
    const meta = await apiService.getAuditMeta();
    if (meta.action_types?.length) {
      actionOptions.value = meta.action_types;
    }
  } catch {
    // 降级使用兜底清单
  }
}

async function loadAudit(): Promise<void> {
  if (!authStore.isAuthenticated) return;
  loading.value = true;
  try {
    logs.value = await apiService.queryAuditLogs({
      trace_id: traceId.value.trim() || undefined,
      target: targetFilter.value.trim() || undefined,
      decision: decisionFilter.value || undefined,
      action_type: actionFilter.value.trim() || undefined,
      limit: 100,
    });
  } catch (err) {
    ElMessage.error(`加载审计日志失败：${(err as Error).message}`);
  } finally {
    loading.value = false;
  }
}

function resetFilters(): void {
  traceId.value = "";
  targetFilter.value = "";
  decisionFilter.value = "";
  actionFilter.value = "";
  loadAudit();
}

function inspectDetail(row: AuditLogItem): void {
  activeLog.value = row;
  detailVisible.value = true;
}

function exportAuditJson(): void {
  if (!logs.value.length) {
    ElMessage.warning("当前无可导出的审计记录");
    return;
  }
  const payload = {
    exported_at: new Date().toISOString(),
    tenant_id: authStore.user?.tenant_id || "",
    filters: {
      trace_id: traceId.value || null,
      target: targetFilter.value || null,
      decision: decisionFilter.value || null,
      action_type: actionFilter.value || null,
    },
    count: logs.value.length,
    records: logs.value,
  };
  const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `mcp-memgate-audit-${Date.now()}.json`;
  a.click();
  URL.revokeObjectURL(url);
  ElMessage.success(`已导出 ${logs.value.length} 条审计记录（JSON）`);
}

function escapeCsvCell(val: unknown): string {
  const str = val === null || val === undefined ? "" : String(val);
  if (/[",\r\n]/.test(str)) {
    return `"${str.replace(/"/g, '""')}"`;
  }
  return str;
}

function exportAuditCsv(): void {
  if (!logs.value.length) {
    ElMessage.warning("当前无可导出的审计记录");
    return;
  }
  const headers = [
    "id",
    "created_at",
    "trace_id",
    "tenant_id",
    "user_id",
    "action_type",
    "target",
    "decision",
    "latency_ms",
    "detail_json",
  ];
  const lines = [
    headers.join(","),
    ...logs.value.map((r) =>
      [
        r.id,
        r.created_at,
        r.trace_id,
        r.tenant_id,
        r.user_id,
        r.action_type,
        r.target,
        r.decision,
        r.latency_ms,
        r.detail_json ? JSON.stringify(r.detail_json) : "",
      ]
        .map(escapeCsvCell)
        .join(",")
    ),
  ];
  // 添加 UTF-8 BOM，确保 Excel 打开中文审计报表无乱码
  const blob = new Blob(["\uFEFF" + lines.join("\r\n")], { type: "text/csv;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `mcp-memgate-audit-${Date.now()}.csv`;
  a.click();
  URL.revokeObjectURL(url);
  ElMessage.success(`已导出 ${logs.value.length} 条审计记录（CSV）`);
}

function decisionTagType(decision: string): "success" | "warning" | "danger" {
  if (decision === "ALLOW") return "success";
  if (decision === "REQUIRE_APPROVAL") return "warning";
  return "danger";
}

watch(
  () => route.query.trace_id,
  (val) => {
    if (typeof val === "string") {
      traceId.value = val;
      loadAudit();
    }
  },
  { immediate: true }
);

watch(() => authStore.authVersion, () => { loadMeta(); loadAudit(); });
onMounted(() => { loadMeta(); loadAudit(); });
</script>

<template>
  <el-card shadow="never">
    <template #header>
      <div class="card-head">
        <span>不可变安全审计日志与全链路 trace_id 回放</span>
        <div class="filter-row">
          <el-input
            v-model="traceId"
            size="small"
            style="width: 190px"
            placeholder="输入 trace_id 精确回放"
            clearable
            @keyup.enter="loadAudit"
          />
          <el-input
            v-model="targetFilter"
            size="small"
            style="width: 165px"
            placeholder="目标对象(工具/接口)"
            clearable
            @keyup.enter="loadAudit"
          />
          <el-select v-model="decisionFilter" size="small" placeholder="全部决策" clearable style="width: 150px" @change="loadAudit">
            <el-option label="ALLOW (放行)" value="ALLOW" />
            <el-option label="REQUIRE_APPROVAL (待批)" value="REQUIRE_APPROVAL" />
            <el-option label="DENY (拦截拒绝)" value="DENY" />
          </el-select>
          <el-select
            v-model="actionFilter"
            size="small"
            placeholder="动作类型筛选"
            clearable
            filterable
            allow-create
            style="width: 195px"
            @change="loadAudit"
          >
            <el-option v-for="act in actionOptions" :key="act.value" :label="act.label" :value="act.value" />
          </el-select>
          <el-button size="small" type="primary" :loading="loading" @click="loadAudit">查询</el-button>
          <el-button size="small" @click="resetFilters">重置</el-button>
          <el-button size="small" type="success" plain @click="exportAuditJson">
            <el-icon style="margin-right: 4px"><Download /></el-icon>
            JSON
          </el-button>
          <el-button size="small" type="primary" plain @click="exportAuditCsv">
            <el-icon style="margin-right: 4px"><Download /></el-icon>
            CSV
          </el-button>
        </div>
      </div>
    </template>

    <el-table
      :data="logs"
      v-loading="loading"
      size="small"
      stripe
      :empty-text="loading ? '正在加载不可变审计日志...' : '当前暂无匹配的审计记录'"
    >
      <el-table-column prop="created_at" label="时间" width="118" show-overflow-tooltip>
        <template #default="{ row }"><span class="mono" :title="row.created_at">{{ formatShortDateTime(row.created_at, true) }}</span></template>
      </el-table-column>
      <el-table-column prop="trace_id" label="trace_id" width="138" show-overflow-tooltip>
        <template #default="{ row }">
          <el-link type="primary" :underline="false" class="mono" @click="traceId = row.trace_id; loadAudit()">
            {{ row.trace_id }}
          </el-link>
        </template>
      </el-table-column>
      <el-table-column prop="user_id" label="用户" width="92" show-overflow-tooltip />
      <el-table-column prop="action_type" label="动作类型" width="132" show-overflow-tooltip>
        <template #default="{ row }"><span class="mono">{{ row.action_type }}</span></template>
      </el-table-column>
      <el-table-column prop="target" label="目标对象" width="132" show-overflow-tooltip>
        <template #default="{ row }"><span class="mono">{{ row.target }}</span></template>
      </el-table-column>
      <el-table-column prop="decision" label="决策" width="108">
        <template #default="{ row }">
          <el-tag size="small" :type="decisionTagType(row.decision)" effect="dark">{{ row.decision }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column prop="latency_ms" label="耗时" width="64">
        <template #default="{ row }"><span class="mono">{{ row.latency_ms }}ms</span></template>
      </el-table-column>
      <el-table-column label="脱敏摘要" min-width="110" show-overflow-tooltip>
        <template #default="{ row }">
          <span class="mono detail-text">{{ row.detail_json ? JSON.stringify(row.detail_json).slice(0, 90) : "-" }}</span>
        </template>
      </el-table-column>
      <el-table-column label="操作" width="58">
        <template #default="{ row }">
          <el-button size="small" link type="primary" @click="inspectDetail(row as AuditLogItem)">详情</el-button>
        </template>
      </el-table-column>
    </el-table>

    <!-- 审计详情格式化 JSON 抽屉 -->
    <el-drawer v-model="detailVisible" title="不可变安全审计记录详情" size="520px">
      <div v-if="activeLog" class="detail-drawer">
        <el-descriptions :column="1" border size="small">
          <el-descriptions-item label="审计编号">#{{ activeLog.id }}</el-descriptions-item>
          <el-descriptions-item label="全链路 trace_id"><span class="mono">{{ activeLog.trace_id }}</span></el-descriptions-item>
          <el-descriptions-item label="租户 / 用户">{{ activeLog.tenant_id }} / {{ activeLog.user_id }}</el-descriptions-item>
          <el-descriptions-item label="动作类型"><span class="mono">{{ activeLog.action_type }}</span></el-descriptions-item>
          <el-descriptions-item label="目标对象"><span class="mono">{{ activeLog.target }}</span></el-descriptions-item>
          <el-descriptions-item label="策略决策">
            <el-tag size="small" :type="decisionTagType(activeLog.decision)" effect="dark">{{ activeLog.decision }}</el-tag>
          </el-descriptions-item>
          <el-descriptions-item label="耗时 / 时间">{{ activeLog.latency_ms }} ms · {{ activeLog.created_at }}</el-descriptions-item>
        </el-descriptions>
        <div class="json-label">脱敏载荷（detail_json）：</div>
        <pre class="json-pre mono">{{ JSON.stringify(activeLog.detail_json || {}, null, 2) }}</pre>
      </div>
    </el-drawer>
  </el-card>
</template>

<style scoped>
.card-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  font-weight: 600;
}

.filter-row {
  display: flex;
  gap: 8px;
  align-items: center;
  flex-wrap: wrap;
}

.detail-text {
  font-size: 11.5px;
  color: var(--mg-muted);
  word-break: break-all;
}

.detail-drawer {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.json-label {
  font-size: 12.5px;
  color: var(--mg-muted);
  font-weight: 600;
}

.json-pre {
  margin: 0;
  padding: 12px;
  border-radius: 8px;
  background: var(--mg-code-bg);
  border: 1px solid var(--mg-border);
  font-size: 12px;
  overflow: auto;
  color: var(--mg-code-text);
}
</style>
