<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import { apiService } from "@/api/services";
import { useAuthStore } from "@/stores/auth";
import { formatShortDateTime } from "@/utils/format";
import type { MemoryCandidateItem, MemorySearchHit } from "@/types";

const authStore = useAuthStore();
const isViewer = computed(() => authStore.user?.role === "viewer");

const loading = ref(false);
const staging = ref(false);
const searching = ref(false);

const rawText = ref("");
const deviceCode = ref("CELL-03");
const statusFilter = ref("");
const candidates = ref<MemoryCandidateItem[]>([]);

const searchQuery = ref("3号槽电流抖动怎么修");
const searchDevice = ref("");
const searchHits = ref<MemorySearchHit[]>([]);

const detailVisible = ref(false);
const activeCandidate = ref<MemoryCandidateItem | null>(null);

async function loadCandidates(): Promise<void> {
  if (!authStore.isAuthenticated) return;
  loading.value = true;
  try {
    candidates.value = await apiService.listMemoryCandidates({
      status: statusFilter.value || undefined,
      limit: 60,
    });
    await authStore.refreshOverview();
  } catch (err) {
    ElMessage.error(`加载候选记忆失败：${(err as Error).message}`);
  } finally {
    loading.value = false;
  }
}

async function submitStage(): Promise<void> {
  if (!rawText.value.trim()) {
    ElMessage.warning("请先输入现场口语化维修反馈");
    return;
  }
  staging.value = true;
  try {
    const res = await apiService.stageMemory({
      raw_text: rawText.value.trim(),
      device_code: deviceCode.value.trim() || null,
      use_llm: true,
    });
    if (res.candidate?.pii_flagged) {
      ElMessage.warning(res.message);
      // 命中敏感信息拦截后立刻清空输入框，避免明文敏感信息残留在界面上
      rawText.value = "";
    } else if (res.staged) {
      ElMessage.success(res.message);
      rawText.value = "";
    } else {
      ElMessage.info(res.message);
    }
    await loadCandidates();
  } catch (err) {
    ElMessage.error(`抽取暂存失败：${(err as Error).message}`);
  } finally {
    staging.value = false;
  }
}

async function handleConfirm(item: MemoryCandidateItem): Promise<void> {
  try {
    await apiService.confirmMemory(item.candidate_id);
    ElMessage.success("已确认并以 infer=False 精准写入 Mem0 + Qdrant");
    await loadCandidates();
  } catch (err) {
    ElMessage.error(`确认写入失败：${(err as Error).message}`);
  }
}

async function handleReject(item: MemoryCandidateItem): Promise<void> {
  try {
    await apiService.rejectMemory(item.candidate_id);
    ElMessage.info("已拒绝该候选记忆");
    await loadCandidates();
  } catch (err) {
    ElMessage.error(`操作失败：${(err as Error).message}`);
  }
}

async function handleDelete(item: MemoryCandidateItem): Promise<void> {
  try {
    await ElMessageBox.confirm(
      item.mem0_memory_id
        ? "确认删除该记忆？已写入 Mem0 向量库的共享经验也将同步撤销清除。"
        : "确认删除该条候选/拦截记忆记录？",
      "删除记忆二次确认",
      {
        type: "warning",
        confirmButtonText: "确认删除",
        cancelButtonText: "取消",
      }
    );
    await apiService.deleteMemory(item.candidate_id);
    ElMessage.success("已删除并同步清理向量库记忆");
    await loadCandidates();
  } catch (err) {
    if (err !== "cancel" && err !== "close") {
      ElMessage.error(`删除失败：${(err as Error).message}`);
    }
  }
}

async function runMem0Search(): Promise<void> {
  if (!searchQuery.value.trim()) return;
  searching.value = true;
  try {
    const res = await apiService.searchMemories({
      q: searchQuery.value.trim(),
      device_code: searchDevice.value.trim() || undefined,
      top_k: 5,
      threshold: 0.5,
    });
    searchHits.value = res.results;
    if (!res.results.length) {
      ElMessage.info("未命中相关长期经验（可先在上方确认一条维修记忆入库后再测）");
    }
  } catch (err) {
    ElMessage.error(`语义检索失败：${(err as Error).message}`);
  } finally {
    searching.value = false;
  }
}

function fillCleanSample(): void {
  deviceCode.value = "CELL-03";
  rawText.value = "3号铝电解槽早上电流抖得厉害，停电换了直流接触器并紧固阳极导杆夹具后彻底稳住了。";
}

function fillPiiSample(): void {
  deviceCode.value = "CELL-03";
  rawText.value = "3号电解槽PLC内网IP是192.168.10.45，维护密码admin#2026，有问题打老李手机号13812345678。";
}

function statusTagType(status: string): "success" | "warning" | "danger" | "info" {
  if (status === "CONFIRMED") return "success";
  if (status === "PENDING") return "warning";
  if (status === "BLOCKED_PII") return "danger";
  return "info";
}

function inspectCandidate(item: MemoryCandidateItem): void {
  activeCandidate.value = item;
  detailVisible.value = true;
}

async function copyContent(text: string): Promise<void> {
  if (!text) return;
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
    } else {
      const textarea = document.createElement("textarea");
      textarea.value = text;
      textarea.style.position = "fixed";
      textarea.style.opacity = "0";
      document.body.appendChild(textarea);
      textarea.select();
      document.execCommand("copy");
      document.body.removeChild(textarea);
    }
    ElMessage.success("已复制记忆正文至剪贴板");
  } catch {
    ElMessage.warning("当前浏览器限制自动复制，请手动选中复制");
  }
}

async function handleDrawerConfirm(): Promise<void> {
  if (!activeCandidate.value) return;
  const target = activeCandidate.value;
  await handleConfirm(target);
  detailVisible.value = false;
}

async function handleDrawerReject(): Promise<void> {
  if (!activeCandidate.value) return;
  const target = activeCandidate.value;
  await handleReject(target);
  detailVisible.value = false;
}

watch(() => authStore.authVersion, () => loadCandidates());
onMounted(() => loadCandidates());
</script>

<template>
  <div class="memories-page">
    <el-alert
      v-if="isViewer"
      title="当前为只读巡检员（viewer）角色，可检索复用本厂区共享的已确认排障经验，不可提交、确认或删除记忆。如需体验记忆治理流程，请切换为维修工程师或车间主管。"
      type="info"
      show-icon
      :closable="false"
    />
    <div class="top-grid">
      <!-- 左侧：口语经验四要素抽取 + PII 闸门 -->
      <el-card shadow="never">
        <template #header>
          <div class="card-head">
            <span>提交口语维修经验（四要素抽取 + PII 敏感闸门）</span>
          </div>
        </template>
        <div class="form-col">
          <el-input
            v-model="rawText"
            type="textarea"
            :rows="3"
            :disabled="isViewer"
            placeholder="输入老师傅口语排障反馈，系统将自动执行设备台账实体归一化、四要素标准化与 PII/密钥正则审查..."
          />
          <div class="row">
            <el-input v-model="deviceCode" size="small" style="width: 120px" :disabled="isViewer" placeholder="设备编号(可选)" />
            <el-button size="small" type="primary" :loading="staging" :disabled="isViewer" @click="submitStage">
              抽取并落暂存表
            </el-button>
            <el-button size="small" :disabled="isViewer" @click="fillCleanSample">填正常经验</el-button>
            <el-button size="small" type="danger" plain :disabled="isViewer" @click="fillPiiSample">填敏感注入样本</el-button>
          </div>
        </div>
      </el-card>

      <!-- 右侧：Mem0 语义检索验证 -->
      <el-card shadow="never">
        <template #header>
          <div class="card-head">
            <span>Mem0 + Qdrant 长期经验语义检索（按租户隔离）</span>
          </div>
        </template>
        <div class="form-col">
          <div class="row">
            <el-input v-model="searchQuery" size="small" style="flex: 1" placeholder="输入故障现象或排查问题" @keyup.enter="runMem0Search" />
            <el-input v-model="searchDevice" size="small" style="width: 110px" placeholder="设备过滤" />
            <el-button size="small" type="primary" :loading="searching" @click="runMem0Search">检索</el-button>
          </div>
          <div class="hits-box">
            <div v-if="!searchHits.length" class="empty-hint">输入关键词并点击检索，验证已确认入 Mem0 的跨会话经验召回效果。</div>
            <div v-for="hit in searchHits" :key="hit.id" class="hit-item">
              <div class="hit-meta">
                <el-tag size="small" type="success" effect="dark">相似度 {{ hit.score }}</el-tag>
                <span class="mono">{{ hit.device_code || "通用设备" }}</span>
              </div>
              <div>{{ hit.memory }}</div>
            </div>
          </div>
        </div>
      </el-card>
    </div>

    <!-- 候选记忆暂存与审核列表 -->
    <el-card shadow="never">
      <template #header>
        <div class="card-head">
          <span>记忆暂存与人工审核清单（先暂存、后确认，BLOCKED_PII 严禁入库）</span>
          <div class="row">
            <el-radio-group v-model="statusFilter" size="small" @change="loadCandidates">
              <el-radio-button value="">全部</el-radio-button>
              <el-radio-button value="PENDING">待确认</el-radio-button>
              <el-radio-button value="CONFIRMED">已入 Mem0</el-radio-button>
              <el-radio-button value="BLOCKED_PII">敏感拦截</el-radio-button>
              <el-radio-button value="REJECTED">已拒绝</el-radio-button>
            </el-radio-group>
            <el-button size="small" :loading="loading" @click="loadCandidates">刷新</el-button>
          </div>
        </div>
      </template>

      <el-table
        :data="candidates"
        v-loading="loading"
        size="small"
        :empty-text="loading ? '正在加载记忆清单...' : '暂无暂存或已确认记忆'"
      >
        <el-table-column prop="device_code" label="设备编号" width="100">
          <template #default="{ row }"><span class="mono">{{ row.device_code || "通用" }}</span></template>
        </el-table-column>
        <el-table-column prop="category" label="分类" width="90" />
        <el-table-column prop="content" label="四要素标准化内容 / PII安全拦截指纹" min-width="260" show-overflow-tooltip />
        <el-table-column prop="status" label="审核状态" width="115">
          <template #default="{ row }">
            <el-tag size="small" :type="statusTagType(row.status)" effect="dark">{{ row.status }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="mem0_memory_id" label="Mem0 ID" width="135" show-overflow-tooltip>
          <template #default="{ row }"><span class="mono">{{ row.mem0_memory_id || "-" }}</span></template>
        </el-table-column>
        <el-table-column label="操作" :width="isViewer ? 72 : 230">
          <template #default="{ row }">
            <el-button size="small" link type="primary" @click="inspectCandidate(row as MemoryCandidateItem)">
              详情
            </el-button>
            <template v-if="!isViewer">
              <template v-if="row.status === 'PENDING'">
                <el-button size="small" type="success" @click="handleConfirm(row as MemoryCandidateItem)">确认入库</el-button>
                <el-button size="small" type="warning" plain @click="handleReject(row as MemoryCandidateItem)">拒绝</el-button>
              </template>
              <el-button size="small" link type="danger" @click="handleDelete(row as MemoryCandidateItem)">删除</el-button>
            </template>
          </template>
        </el-table-column>
      </el-table>
    </el-card>

    <!-- 单条长期记忆 / PII 拦截指纹完整详情抽屉 -->
    <el-drawer v-model="detailVisible" title="长期记忆治理详情" size="520px">
      <div v-if="activeCandidate" class="detail-drawer">
        <el-descriptions :column="1" border size="small">
          <el-descriptions-item label="候选编号">
            <span class="mono">{{ activeCandidate.candidate_id }}</span>
          </el-descriptions-item>
          <el-descriptions-item label="租户 / 提交人">
            {{ activeCandidate.tenant_id }} / {{ activeCandidate.user_id }}
          </el-descriptions-item>
          <el-descriptions-item label="关联设备">
            <span class="mono">{{ activeCandidate.device_code || "通用设备" }}</span>
          </el-descriptions-item>
          <el-descriptions-item label="经验分类">{{ activeCandidate.category }}</el-descriptions-item>
          <el-descriptions-item label="审核状态">
            <el-tag size="small" :type="statusTagType(activeCandidate.status)" effect="dark">
              {{ activeCandidate.status }}
            </el-tag>
          </el-descriptions-item>
          <el-descriptions-item label="Mem0 向量 ID">
            <span class="mono">{{ activeCandidate.mem0_memory_id || "未写入向量库" }}</span>
          </el-descriptions-item>
          <el-descriptions-item label="暂存时间">
            <span class="mono" :title="activeCandidate.created_at">
              {{ formatShortDateTime(activeCandidate.created_at, true) }}
            </span>
          </el-descriptions-item>
          <el-descriptions-item label="确认入库时间">
            <span class="mono" :title="activeCandidate.confirmed_at || ''">
              {{ formatShortDateTime(activeCandidate.confirmed_at, true) }}
            </span>
          </el-descriptions-item>
        </el-descriptions>

        <div class="detail-content-head">
          <span class="detail-label">
            {{ activeCandidate.pii_flagged ? "PII / 密钥安全拦截指纹（零原文落库）" : "四要素标准化排障正文" }}
          </span>
          <el-button size="small" link type="primary" @click="copyContent(activeCandidate.content)">
            复制全文
          </el-button>
        </div>
        <pre class="detail-pre">{{ activeCandidate.content }}</pre>

        <div v-if="!isViewer && activeCandidate.status === 'PENDING'" class="detail-actions">
          <el-button type="success" size="small" @click="handleDrawerConfirm">核实无误，确认写入 Mem0</el-button>
          <el-button type="warning" plain size="small" @click="handleDrawerReject">拒绝该候选记忆</el-button>
        </div>
      </div>
    </el-drawer>
  </div>
</template>

<style scoped>
.memories-page {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.top-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 14px;
}

@media (max-width: 1000px) {
  .top-grid {
    grid-template-columns: 1fr;
  }
}

.card-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  font-weight: 600;
}

.form-col {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.row {
  display: flex;
  gap: 8px;
  align-items: center;
  flex-wrap: wrap;
}

.hits-box {
  max-height: 130px;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.empty-hint {
  font-size: 12.5px;
  color: var(--mg-muted);
}

.hit-item {
  padding: 8px 10px;
  border-radius: 7px;
  background: var(--mg-panel);
  border: 1px solid var(--mg-border);
  font-size: 12.5px;
}

.hit-meta {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 4px;
}

.detail-drawer {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.detail-content-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
}

.detail-label {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--mg-muted);
}

.detail-pre {
  margin: 0;
  padding: 12px;
  border-radius: 8px;
  background: var(--mg-code-bg);
  border: 1px solid var(--mg-border);
  font-size: 12.5px;
  line-height: 1.65;
  white-space: pre-wrap;
  word-break: break-word;
  color: var(--mg-code-text);
}

.detail-actions {
  display: flex;
  gap: 8px;
  padding-top: 4px;
}
</style>
