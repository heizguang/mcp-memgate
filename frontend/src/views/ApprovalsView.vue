<script setup lang="ts">
import { onMounted, onUnmounted, ref, watch } from "vue";
import { useRouter } from "vue-router";
import { ElMessage, ElMessageBox } from "element-plus";
import { apiService } from "@/api/services";
import { useAuthStore } from "@/stores/auth";
import type { ApprovalItem, ExecutionDetail } from "@/types";

const authStore = useAuthStore();
const router = useRouter();

const loading = ref(false);
const statusFilter = ref("");
const approvals = ref<ApprovalItem[]>([]);

const execDialogVisible = ref(false);
const execPolling = ref(false);
const execDetail = ref<ExecutionDetail | null>(null);
let execPollTimer: ReturnType<typeof setInterval> | null = null;

function stopExecPoll(): void {
  if (execPollTimer) {
    clearInterval(execPollTimer);
    execPollTimer = null;
  }
  execPolling.value = false;
}

async function loadApprovals(): Promise<void> {
  if (!authStore.isAuthenticated) return;
  loading.value = true;
  try {
    approvals.value = await apiService.listApprovals({
      status: statusFilter.value || undefined,
      limit: 50,
    });
    await authStore.refreshOverview();
  } catch (err) {
    ElMessage.error(`加载审批单失败：${(err as Error).message}`);
  } finally {
    loading.value = false;
  }
}

async function handleDecision(item: ApprovalItem, decision: "approve" | "reject"): Promise<void> {
  const defaultNote =
    decision === "approve"
      ? "已核实工艺与现场安全条件，批准恢复异步执行"
      : "当前产线负荷较高，暂缓高危操作";
  try {
    const { value: note } = await ElMessageBox.prompt(
      decision === "approve"
        ? `确认批准「${item.tool_name}」并投递 ARQ 异步恢复执行？`
        : `确认拒绝高危审批单 ${item.approval_id}？`,
      decision === "approve" ? "车间主管审批批准" : "车间主管审批拒绝",
      {
        inputValue: defaultNote,
        confirmButtonText: decision === "approve" ? "确认批准" : "确认拒绝",
        cancelButtonText: "取消",
      }
    );
    const res = await apiService.decideApproval(item.approval_id, decision, note);
    ElMessage.success(String(res.message || "审批操作已完成"));
    await loadApprovals();
    // 批准后自动打开执行回执弹窗并轮询 ARQ 异步执行终态
    if (decision === "approve") {
      await inspectExecution(item.execution_id, true);
    }
  } catch (err) {
    if (err !== "cancel" && err !== "close") {
      ElMessage.error(`审批失败：${(err as Error).message}`);
    }
  }
}

async function inspectExecution(executionId: string, autoPoll = false): Promise<void> {
  stopExecPoll();
  try {
    execDetail.value = await apiService.getExecution(executionId);
    execDialogVisible.value = true;
    const isPending =
      execDetail.value.status === "QUEUED" || execDetail.value.status === "RUNNING";
    if (autoPoll || isPending) {
      execPolling.value = true;
      let attempts = 0;
      execPollTimer = setInterval(async () => {
        attempts += 1;
        try {
          const latest = await apiService.getExecution(executionId);
          execDetail.value = latest;
          if (
            !["QUEUED", "RUNNING", "PENDING_APPROVAL"].includes(latest.status) ||
            attempts >= 15
          ) {
            stopExecPoll();
            await loadApprovals();
          }
        } catch {
          stopExecPoll();
        }
      }, 1500);
    }
  } catch (err) {
    ElMessage.error(`查询执行流水失败：${(err as Error).message}`);
  }
}

async function handleRenew(item: ApprovalItem): Promise<void> {
  try {
    const res = await apiService.renewApproval(item.approval_id);
    ElMessage.success(res.message);
    await loadApprovals();
  } catch (err) {
    ElMessage.error(`续期失败：${(err as Error).message}`);
  }
}

function shortTime(iso: string): string {
  if (!iso) return "-";
  return iso.replace(/^\d{4}-/, "").replace("T", " ").replace(/:\d{2}\+.*$/, "");
}

function jumpAudit(traceId: string): void {
  execDialogVisible.value = false;
  router.push({ path: "/audit", query: { trace_id: traceId } });
}

function statusTagType(status: string): "success" | "warning" | "danger" | "info" {
  if (status === "APPROVED" || status === "SUCCEEDED") return "success";
  if (status === "PENDING" || status === "QUEUED" || status === "RUNNING") return "warning";
  if (status === "REJECTED" || status === "FAILED") return "danger";
  return "info";
}

watch(execDialogVisible, (visible) => {
  if (!visible) stopExecPoll();
});
watch(() => authStore.authVersion, () => loadApprovals());
onMounted(() => loadApprovals());
onUnmounted(() => stopExecPoll());
</script>

<template>
  <div class="approvals-page">
    <el-alert
      v-if="!authStore.isAdmin"
      title="当前登录角色非车间主管（admin），仅可查看本人发起的高危审批单。如需演示批准与恢复执行，请在右上角切换为「厂区A · 车间主管张工 (admin)」。"
      type="warning"
      show-icon
      :closable="false"
    />

    <el-card shadow="never">
      <template #header>
        <div class="card-head">
          <span>高危操作人工审批中心（Human-in-the-Loop）</span>
          <div class="row">
            <el-radio-group v-model="statusFilter" size="small" @change="loadApprovals">
              <el-radio-button value="">全部</el-radio-button>
              <el-radio-button value="PENDING">待审批</el-radio-button>
              <el-radio-button value="APPROVED">已批准</el-radio-button>
              <el-radio-button value="REJECTED">已拒绝</el-radio-button>
              <el-radio-button value="EXPIRED">已过期</el-radio-button>
            </el-radio-group>
            <el-button size="small" type="primary" :loading="loading" @click="loadApprovals">刷新</el-button>
          </div>
        </div>
      </template>

      <el-table
        :data="approvals"
        v-loading="loading"
        size="small"
        :empty-text="loading ? '正在加载高危审批单...' : '当前暂无高危审批单'"
      >
        <el-table-column prop="approval_id" label="审批单号" width="128" show-overflow-tooltip>
          <template #default="{ row }"><span class="mono">{{ row.approval_id }}</span></template>
        </el-table-column>
        <el-table-column prop="tool_name" label="高危工具" width="155" show-overflow-tooltip>
          <template #default="{ row }"><el-tag size="small" effect="plain" class="mono">{{ row.tool_name }}</el-tag></template>
        </el-table-column>
        <el-table-column prop="risk_summary" label="风险摘要" min-width="150" show-overflow-tooltip />
        <el-table-column prop="requester_id" label="申请人" width="90" show-overflow-tooltip />
        <el-table-column prop="status" label="状态" width="84">
          <template #default="{ row }">
            <el-tag size="small" :type="statusTagType(row.status)" effect="dark">{{ row.status }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="expires_at" label="有效期至" width="102" show-overflow-tooltip>
          <template #default="{ row }"><span class="mono" :title="row.expires_at">{{ shortTime(row.expires_at) }}</span></template>
        </el-table-column>
        <el-table-column label="操作" width="205">
          <template #default="{ row }">
            <template v-if="row.status === 'PENDING' && authStore.isAdmin">
              <el-button size="small" type="success" @click="handleDecision(row as ApprovalItem, 'approve')">
                批准
              </el-button>
              <el-button size="small" type="danger" plain @click="handleDecision(row as ApprovalItem, 'reject')">
                拒绝
              </el-button>
            </template>
            <el-button
              v-if="row.status === 'PENDING'"
              size="small"
              link
              type="warning"
              @click="handleRenew(row as ApprovalItem)"
            >
              续期
            </el-button>
            <el-button size="small" link type="primary" @click="inspectExecution(row.execution_id)">
              回执
            </el-button>
          </template>
        </el-table-column>
      </el-table>
    </el-card>

    <!-- 异步执行流水回执弹窗（自动轮询至终态） -->
    <el-dialog v-model="execDialogVisible" title="工具执行状态机与 ARQ 异步回执" width="620px">
      <div v-if="execDetail" class="exec-box">
        <el-alert
          v-if="execPolling"
          title="ARQ Worker 正在异步执行中，回执状态将自动刷新直至终态..."
          type="info"
          show-icon
          :closable="false"
        />
        <el-descriptions :column="2" border size="small">
          <el-descriptions-item label="流水号"><span class="mono">{{ execDetail.execution_id }}</span></el-descriptions-item>
          <el-descriptions-item label="状态">
            <el-tag size="small" :type="statusTagType(execDetail.status)" effect="dark">{{ execDetail.status }}</el-tag>
          </el-descriptions-item>
          <el-descriptions-item label="工具名"><span class="mono">{{ execDetail.tool_name }}</span></el-descriptions-item>
          <el-descriptions-item label="追踪 ID">
            <el-link type="primary" :underline="false" class="mono" @click="jumpAudit(execDetail.trace_id)">
              {{ execDetail.trace_id }}
            </el-link>
          </el-descriptions-item>
        </el-descriptions>
        <div class="json-title">脱敏入参：</div>
        <pre class="json-pre">{{ JSON.stringify(execDetail.args, null, 2) }}</pre>
        <div class="json-title">异步执行结果 / 回执：</div>
        <pre class="json-pre">{{ JSON.stringify(execDetail.result || execDetail.error_message || "排队或等待审批中", null, 2) }}</pre>
      </div>
    </el-dialog>
  </div>
</template>

<style scoped>
.approvals-page {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.card-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
  font-weight: 600;
}

.row {
  display: flex;
  gap: 8px;
  align-items: center;
  flex-wrap: wrap;
}

.exec-box {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.json-title {
  font-size: 12.5px;
  color: var(--mg-muted);
  font-weight: 600;
}

.json-pre {
  margin: 0;
  padding: 10px 12px;
  border-radius: 8px;
  background: var(--mg-code-bg);
  border: 1px solid var(--mg-border);
  font-size: 12px;
  overflow-x: auto;
  color: var(--mg-code-text);
}
</style>
