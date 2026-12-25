<script setup lang="ts">
import { onMounted, ref, watch } from "vue";
import { useRoute } from "vue-router";
import { ElMessage } from "element-plus";
import { apiService } from "@/api/services";
import { useAuthStore } from "@/stores/auth";
import type { AuditLogItem } from "@/types";

const authStore = useAuthStore();
const route = useRoute();

const loading = ref(false);
const traceId = ref("");
const decisionFilter = ref("");
const actionFilter = ref("");
const logs = ref<AuditLogItem[]>([]);

async function loadAudit(): Promise<void> {
  if (!authStore.isAuthenticated) return;
  loading.value = true;
  try {
    logs.value = await apiService.queryAuditLogs({
      trace_id: traceId.value.trim() || undefined,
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

watch(() => authStore.authVersion, () => loadAudit());
onMounted(() => loadAudit());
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
            style="width: 220px"
            placeholder="输入 trace_id 精确回放"
            clearable
            @keyup.enter="loadAudit"
          />
          <el-select v-model="decisionFilter" size="small" placeholder="全部决策" clearable style="width: 155px" @change="loadAudit">
            <el-option label="ALLOW (放行)" value="ALLOW" />
            <el-option label="REQUIRE_APPROVAL (待批)" value="REQUIRE_APPROVAL" />
            <el-option label="DENY (拦截拒绝)" value="DENY" />
          </el-select>
          <el-input
            v-model="actionFilter"
            size="small"
            style="width: 155px"
            placeholder="动作类型如 TOOL_CALL"
            clearable
            @keyup.enter="loadAudit"
          />
          <el-button size="small" type="primary" :loading="loading" @click="loadAudit">查询回放</el-button>
        </div>
      </div>
    </template>

    <el-table :data="logs" v-loading="loading" size="small" stripe empty-text="当前暂无匹配的审计记录">
      <el-table-column prop="created_at" label="时间" width="175" />
      <el-table-column prop="trace_id" label="全链路 trace_id" width="185">
        <template #default="{ row }">
          <el-link type="primary" :underline="false" class="mono" @click="traceId = row.trace_id; loadAudit()">
            {{ row.trace_id }}
          </el-link>
        </template>
      </el-table-column>
      <el-table-column prop="user_id" label="操作用户" width="115" />
      <el-table-column prop="action_type" label="动作类型" width="145">
        <template #default="{ row }"><span class="mono">{{ row.action_type }}</span></template>
      </el-table-column>
      <el-table-column prop="target" label="目标对象" width="190">
        <template #default="{ row }"><span class="mono">{{ row.target }}</span></template>
      </el-table-column>
      <el-table-column prop="decision" label="策略决策" width="145">
        <template #default="{ row }">
          <el-tag size="small" :type="decisionTagType(row.decision)" effect="dark">{{ row.decision }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column prop="latency_ms" label="耗时" width="75">
        <template #default="{ row }"><span class="mono">{{ row.latency_ms }}ms</span></template>
      </el-table-column>
      <el-table-column label="脱敏详情" min-width="240">
        <template #default="{ row }">
          <span class="mono detail-text">{{ row.detail_json ? JSON.stringify(row.detail_json) : "-" }}</span>
        </template>
      </el-table-column>
    </el-table>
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
</style>
