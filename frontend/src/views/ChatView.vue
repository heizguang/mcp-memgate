<script setup lang="ts">
import { computed, nextTick, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { ElMessage } from "element-plus";
import { marked } from "marked";
import DOMPurify from "dompurify";
import { apiService } from "@/api/services";
import { streamChat } from "@/api/sse";
import { useAuthStore } from "@/stores/auth";

defineOptions({ name: "ChatView" });

interface ToolTrace {
  tool_name: string;
  arguments: Record<string, unknown>;
  result?: Record<string, unknown>;
}

interface ApprovalCard {
  approval_id: string;
  execution_id: string;
  tool_name: string;
  risk_summary: string;
  expires_at: string;
}

interface TokenUsage {
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
}

interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  content: string;
  traceId?: string;
  thinking?: string;
  availableTools?: string[];
  recalledMemories?: Array<{ memory: string; score: number; device_code?: string }>;
  estimatedTokens?: number;
  actualUsage?: TokenUsage;
  elapsedMs?: number;
  tools: ToolTrace[];
  approvals: ApprovalCard[];
  streaming?: boolean;
  error?: string;
}

const ROLE_VISIBLE_TOOLS: Record<string, string[]> = {
  viewer: ["query_device_profile", "query_device_metrics", "search_fault_manual"],
  operator: [
    "query_device_profile",
    "query_device_metrics",
    "search_fault_manual",
    "create_maintenance_ticket",
    "dispatch_shutdown_notice",
    "request_spare_parts_purchase",
  ],
  admin: [
    "query_device_profile",
    "query_device_metrics",
    "search_fault_manual",
    "create_maintenance_ticket",
    "dispatch_shutdown_notice",
    "request_spare_parts_purchase",
  ],
};

const authStore = useAuthStore();
const route = useRoute();
const router = useRouter();

const sessionId = ref(`sess-${Math.random().toString(16).slice(2, 10)}`);
const deviceCode = ref("CELL-03");
const inputText = ref("");
const isStreaming = ref(false);
const abortController = ref<AbortController | null>(null);
const scrollContainer = ref<HTMLElement | null>(null);

const roleVisibleTools = computed(() => {
  const role = authStore.user?.role || "viewer";
  return ROLE_VISIBLE_TOOLS[role] || ROLE_VISIBLE_TOOLS.viewer;
});

function buildWelcomeMessage(note?: string): ChatMessage {
  const u = authStore.user;
  const identityLine = u
    ? `当前登录身份：**${u.username}**（租户 \`${u.tenant_id}\` · 角色 \`${u.role}\` · 可见工具 **${roleVisibleTools.value.length}** 个）。\n\n`
    : "";
  const extra = note ? `${note}\n\n` : "";
  return {
    id: `welcome-${Date.now()}`,
    role: "assistant",
    content:
      `欢迎使用 **MCP-MemGate 工业设备运维智能诊断台**！\n\n` +
      identityLine +
      extra +
      "- **三层数据分流**：自动融合 MySQL 实时指标摘要、FastMCP 标准故障手册与 Mem0 厂区共享排障经验；\n" +
      "- **分级权限网关**：右上角切换 `viewer` / `operator` / `admin` / `plant_b` 角色，实时体验工具动态裁剪、多租户隔离、L1 语义幂等派单与 L2 高危审批挂起。",
    tools: [],
    approvals: [],
  };
}

const messages = ref<ChatMessage[]>([buildWelcomeMessage()]);

const quickScenarios = [
  {
    label: "① 查 CELL-03 告警+手册",
    device: "CELL-03",
    prompt: "请查询 CELL-03 的最新告警指标，结合标准故障手册给出根因定位与排查步骤。",
  },
  {
    label: "② L1 异步幂等派单",
    device: "CELL-03",
    prompt: "请为 CELL-03 创建高优先级维修工单，故障现象：E-CURR-01 电流剧烈抖动，疑似直流接触器触点烧蚀。",
  },
  {
    label: "③ 触发 L2 停机审批",
    device: "CELL-03",
    prompt: "CELL-03 直流接触器烧蚀严重，请立即下发停机检修通知，预计停机 3 小时。",
  },
  {
    label: "④ 触发 L2 大额备件采购",
    device: "MOTOR-02",
    prompt: "请核实 MOTOR-02 驱动端轴承超温告警数据，并发起紧急采购申请：SKF-6318 高温轴承 4 套，预估金额 18500 元。",
  },
  {
    label: "⑤ 跨厂区租户隔离验证",
    device: "CELL-B01",
    prompt: "请帮我查一下二厂（plant_b）设备 CELL-B01 的台账与最新告警指标。",
  },
];

function renderMarkdown(text: string): string {
  const html = marked.parse(text || "", { async: false }) as string;
  return DOMPurify.sanitize(html);
}

async function scrollToBottom(): Promise<void> {
  await nextTick();
  if (scrollContainer.value) {
    scrollContainer.value.scrollTop = scrollContainer.value.scrollHeight;
  }
}

async function resetSession(fromRoleSwitch = false): Promise<void> {
  if (isStreaming.value) {
    abortController.value?.abort();
  }
  const prevSession = sessionId.value;
  if (!fromRoleSwitch && authStore.isAuthenticated) {
    apiService.clearChatSession(prevSession).catch(() => {});
  }
  sessionId.value = `sess-${Math.random().toString(16).slice(2, 10)}`;
  if (authStore.user?.tenant_id === "plant_b") {
    deviceCode.value = "CELL-B01";
  } else if (deviceCode.value === "CELL-B01") {
    deviceCode.value = "CELL-03";
  }
  const note = fromRoleSwitch
    ? `已自动为您隔离开启新会话 \`${sessionId.value}\`，避免跨角色/跨租户上下文混淆。`
    : `已开启新会话 \`${sessionId.value}\`，Redis 短期滑窗已重置，Mem0 厂区共享历史排障经验仍可跨会话自动召回。`;
  messages.value = [buildWelcomeMessage(note)];
}

function useScenario(item: (typeof quickScenarios)[number]): void {
  deviceCode.value = item.device;
  inputText.value = item.prompt;
}

function stopStream(): void {
  abortController.value?.abort();
}

// 兼容 HTTP 非安全上下文与 HTTPS 的剪贴板复制
async function copyContent(text: string): Promise<void> {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
    } else {
      const textarea = document.createElement("textarea");
      textarea.value = text;
      textarea.style.position = "fixed";
      textarea.style.left = "-9999px";
      document.body.appendChild(textarea);
      textarea.focus();
      textarea.select();
      const ok = document.execCommand("copy");
      document.body.removeChild(textarea);
      if (!ok) throw new Error("execCommand failed");
    }
    ElMessage.success("已复制诊断内容到剪贴板");
  } catch {
    ElMessage.warning("复制失败，请手动选中文本复制");
  }
}

function jumpAudit(traceId?: string): void {
  if (!traceId) return;
  router.push({ path: "/audit", query: { trace_id: traceId } });
}

function jumpApprovals(): void {
  router.push("/approvals");
}

function buildChineseReasoningSummary(msg: ChatMessage): string {
  const parts: string[] = [];
  if (msg.recalledMemories && msg.recalledMemories.length > 0) {
    parts.push(`召回 ${msg.recalledMemories.length} 条厂区共享历史经验`);
  }
  if (msg.tools.length > 0) {
    const names = Array.from(new Set(msg.tools.map((t) => t.tool_name))).join(" → ");
    parts.push(`经 FastMCP 网关核验 ${msg.tools.length} 次工具（${names}）`);
  } else {
    parts.push("基于当前会话与权限策略直接研判");
  }
  if (msg.approvals.length > 0) {
    parts.push(`触发 ${msg.approvals.length} 项 L2 高危审批挂起`);
  }
  return parts.join("；") + "。";
}

function toolSummaryPreview(res: Record<string, unknown>): string {
  if (res.denied) return `已拦截：${String(res.error || res.message || "权限不足")}`;
  if (res.requires_approval) return `已挂起等待主管审批（审批单：${String(res.approval_id || "-")}）`;
  if (res.replayed) return `命中幂等防重：${String(res.message || "已复放既有流水")}`;
  const raw = JSON.stringify(res);
  return raw.length > 140 ? `${raw.slice(0, 140)}...` : raw;
}

async function sendMessage(): Promise<void> {
  const text = inputText.value.trim();
  if (!text || isStreaming.value) return;
  if (!authStore.isAuthenticated) {
    ElMessage.warning("请先在右上角选择角色登录");
    return;
  }

  inputText.value = "";
  messages.value.push({
    id: `u-${Date.now()}`,
    role: "user",
    content: text,
    tools: [],
    approvals: [],
  });

  messages.value.push({
    id: `a-${Date.now() + 1}`,
    role: "assistant",
    content: "",
    thinking: "",
    tools: [],
    approvals: [],
    streaming: true,
  });
  const botMsg = messages.value[messages.value.length - 1];
  await scrollToBottom();

  isStreaming.value = true;
  const controller = new AbortController();
  abortController.value = controller;

  try {
    await streamChat({
      session_id: sessionId.value,
      message: text,
      device_code: deviceCode.value || null,
      signal: controller.signal,
      onEvent(ev) {
        if (ev.trace_id) botMsg.traceId = ev.trace_id;
        const d = ev.data || {};
        if (ev.event === "context") {
          botMsg.availableTools = (d.available_tools as string[]) || [];
          botMsg.recalledMemories =
            (d.recalled_memories as Array<{ memory: string; score: number; device_code?: string }>) ||
            [];
          botMsg.estimatedTokens = Number(d.estimated_prompt_tokens || 0);
        } else if (ev.event === "thinking") {
          botMsg.thinking = (botMsg.thinking || "") + String(d.delta || "");
        } else if (ev.event === "tool_call") {
          botMsg.tools.push({
            tool_name: String(d.tool_name || ""),
            arguments: (d.arguments as Record<string, unknown>) || {},
          });
        } else if (ev.event === "tool_result") {
          const targetName = String(d.tool_name || "");
          const pending = [...botMsg.tools]
            .reverse()
            .find((t) => t.tool_name === targetName && !t.result);
          if (pending) {
            pending.result = (d.result as Record<string, unknown>) || {};
          }
        } else if (ev.event === "approval_required") {
          botMsg.approvals.push({
            approval_id: String(d.approval_id || ""),
            execution_id: String(d.execution_id || ""),
            tool_name: String(d.tool_name || ""),
            risk_summary: String(d.risk_summary || ""),
            expires_at: String(d.expires_at || ""),
          });
        } else if (ev.event === "token") {
          botMsg.content += String(d.delta || "");
        } else if (ev.event === "done") {
          const u = d.usage as TokenUsage | undefined;
          if (u && typeof u.total_tokens === "number") {
            botMsg.actualUsage = u;
          }
          if (typeof d.elapsed_ms === "number") {
            botMsg.elapsedMs = d.elapsed_ms;
          }
        } else if (ev.event === "error") {
          botMsg.error = String(d.message || "推理发生异常");
        }
        scrollToBottom();
      },
    });
  } catch (err) {
    if ((err as Error).name !== "AbortError") {
      botMsg.error = (err as Error).message;
      ElMessage.error(botMsg.error);
    }
  } finally {
    botMsg.streaming = false;
    isStreaming.value = false;
    abortController.value = null;
    await authStore.refreshOverview();
    await scrollToBottom();
  }
}

// 每次身份/租户切换均无条件同步重置会话、欢迎语与可见工具提示，彻底消除跨角色状态残留
watch(
  () => authStore.authVersion,
  () => {
    resetSession(true);
  }
);

watch(
  () => route.query.device,
  (val) => {
    if (typeof val === "string" && val.trim()) {
      deviceCode.value = val.trim().toUpperCase();
    }
  },
  { immediate: true }
);

watch(
  () => route.query.prompt,
  (val) => {
    if (typeof val === "string" && val.trim()) {
      inputText.value = val.trim();
    }
  },
  { immediate: true }
);
</script>

<template>
  <div class="chat-page">
    <div class="chat-header-bar">
      <div class="session-meta">
        <span>当前会话：</span>
        <el-tag size="small" effect="plain" class="mono">{{ sessionId }}</el-tag>
        <span style="margin-left: 6px">关联设备：</span>
        <el-input
          v-model="deviceCode"
          size="small"
          style="width: 115px"
          placeholder="如 CELL-03"
          clearable
        />
        <span style="margin-left: 6px">当前角色可见工具（{{ roleVisibleTools.length }}）：</span>
        <el-tag
          v-for="t in roleVisibleTools"
          :key="t"
          size="small"
          :type="authStore.user?.role === 'viewer' ? 'info' : 'primary'"
          effect="plain"
          class="mono"
        >
          {{ t }}
        </el-tag>
      </div>
      <div class="session-actions">
        <el-button size="small" @click="resetSession(false)">开启新会话</el-button>
      </div>
    </div>

    <div ref="scrollContainer" class="chat-messages">
      <div
        v-for="msg in messages"
        :key="msg.id"
        class="bubble"
        :class="msg.role"
      >
        <div class="bubble-top">
          <span class="speaker">{{ msg.role === "user" ? "现场运维提问" : "MCP-MemGate 智能体" }}</span>
          <div class="bubble-tools">
            <el-button
              v-if="msg.role === 'assistant' && msg.content && !msg.streaming"
              size="small"
              link
              type="info"
              @click="copyContent(msg.content)"
            >
              <el-icon style="margin-right: 3px"><CopyDocument /></el-icon>
              复制
            </el-button>
            <el-link
              v-if="msg.traceId"
              type="primary"
              :underline="false"
              class="mono"
              style="font-size: 11.5px"
              @click="jumpAudit(msg.traceId)"
            >
              审计回放：{{ msg.traceId }}
            </el-link>
          </div>
        </div>

        <!-- 上下文、动态工具裁剪与真实 Token/耗时状态条 -->
        <div v-if="msg.availableTools" class="context-pill">
          <span>网关可见工具（{{ msg.availableTools.length }}）：</span>
          <el-tag
            v-for="t in msg.availableTools"
            :key="t"
            size="small"
            effect="plain"
            class="mono"
          >
            {{ t }}
          </el-tag>
          <span style="margin-left: 6px">
            Mem0 召回：<b>{{ msg.recalledMemories?.length || 0 }}</b> 条
            <template v-if="msg.actualUsage && msg.actualUsage.total_tokens > 0">
              ｜ 多轮实际消耗：<b>{{ msg.actualUsage.total_tokens }}</b> tokens（输入 {{ msg.actualUsage.prompt_tokens }} / 输出 {{ msg.actualUsage.completion_tokens }}）
            </template>
            <template v-else>
              ｜ 首轮输入估算：<b>~{{ msg.estimatedTokens }}</b> tokens
            </template>
            <template v-if="msg.elapsedMs">
              ｜ 总耗时：<b>{{ (msg.elapsedMs / 1000).toFixed(1) }}s</b>
            </template>
          </span>
        </div>

        <!-- Mem0 召回历史经验明细折叠框 -->
        <details v-if="msg.recalledMemories && msg.recalledMemories.length" class="mem-box">
          <summary>
            Mem0 厂区共享历史维修经验召回（{{ msg.recalledMemories.length }} 条，点击展开核对）
          </summary>
          <div class="mem-list">
            <div v-for="(m, idx) in msg.recalledMemories" :key="idx" class="mem-row">
              <el-tag size="small" type="success" effect="dark">
                {{ typeof m.score === "number" ? m.score.toFixed(2) : m.score }}
              </el-tag>
              <span>{{ m.memory }}</span>
            </div>
          </div>
        </details>

        <!-- 中文诊断路径摘要（模型原始思维链收起至二级调试视图，避免大片英文原文干扰阅读） -->
        <details v-if="msg.thinking" class="think-box">
          <summary>中文推理摘要：{{ buildChineseReasoningSummary(msg) }}</summary>
          <details class="raw-think-nested">
            <summary>展开模型原始思维链（调试视图）</summary>
            <div class="think-body">{{ msg.thinking }}</div>
          </details>
        </details>

        <!-- 工具调用轨迹（支持展开完整格式化 JSON 回执） -->
        <div v-if="msg.tools.length" class="tools-stack">
          <div v-for="(tool, idx) in msg.tools" :key="idx" class="tool-item">
            <div class="tool-head">
              <el-tag
                size="small"
                :type="tool.result?.denied ? 'danger' : tool.result?.requires_approval ? 'warning' : 'success'"
                effect="dark"
              >
                MCP 工具：{{ tool.tool_name }}
              </el-tag>
              <span class="mono tool-args">{{ JSON.stringify(tool.arguments) }}</span>
            </div>
            <details v-if="tool.result" class="tool-res-details">
              <summary class="mono tool-res-summary">{{ toolSummaryPreview(tool.result) }}</summary>
              <pre class="mono tool-res-json">{{ JSON.stringify(tool.result, null, 2) }}</pre>
            </details>
          </div>
        </div>

        <!-- L2 高危审批挂起卡片 -->
        <div v-for="appr in msg.approvals" :key="appr.approval_id" class="approval-banner">
          <div class="approval-title">
            高危生产操作已被权限网关拦截，等待车间主管审批
          </div>
          <div class="approval-desc">{{ appr.risk_summary }}</div>
          <div class="approval-foot">
            <span class="mono">审批单：{{ appr.approval_id }} ｜ 有效期至：{{ appr.expires_at }}</span>
            <el-button size="small" type="warning" @click="jumpApprovals">
              前往高危审批中心处理
            </el-button>
          </div>
        </div>

        <!-- 正文 Markdown 渲染 -->
        <div
          v-if="msg.content"
          class="md-body"
          :class="{ 'is-streaming': msg.streaming }"
          v-html="renderMarkdown(msg.content)"
        />
        <div v-else-if="msg.streaming" class="streaming-hint">
          <span class="pulse-dot" />
          正在联动实时指标、标准手册与 Mem0 历史经验分析中...
        </div>
        <el-alert
          v-if="msg.error"
          :title="msg.error"
          type="error"
          show-icon
          :closable="false"
          style="margin-top: 8px"
        />
      </div>
    </div>

    <div class="quick-bar">
      <el-button
        v-for="sc in quickScenarios"
        :key="sc.label"
        size="small"
        plain
        @click="useScenario(sc)"
      >
        {{ sc.label }}
      </el-button>
    </div>

    <div class="composer">
      <el-input
        v-model="inputText"
        type="textarea"
        :rows="2"
        resize="none"
        placeholder="输入工业设备故障现象、排障反馈或维修派单指令（Enter 发送，Shift+Enter 换行）"
        @keydown.enter.exact.prevent="sendMessage"
      />
      <div class="composer-btns">
        <el-button v-if="isStreaming" type="danger" @click="stopStream">停止生成</el-button>
        <el-button v-else type="primary" @click="sendMessage">发送指令</el-button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.chat-page {
  height: 100%;
  display: flex;
  flex-direction: column;
  background: var(--mg-surface);
  border: 1px solid var(--mg-border);
  border-radius: 12px;
  box-shadow: var(--mg-card-shadow);
  overflow: hidden;
}

.chat-header-bar {
  padding: 10px 16px;
  border-bottom: 1px solid var(--mg-border);
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  font-size: 12.5px;
  color: var(--mg-muted);
}

.session-meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}

.chat-messages {
  flex: 1;
  overflow-y: auto;
  padding: 16px;
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.bubble {
  padding: 12px 16px;
  border-radius: 10px;
  border: 1px solid var(--mg-border);
  background: var(--mg-panel);
}

.bubble.user {
  align-self: flex-end;
  max-width: 82%;
  background: var(--mg-user-bubble-bg);
  border-color: var(--mg-user-bubble-border);
}

.bubble.assistant {
  align-self: stretch;
}

.bubble-top {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  margin-bottom: 6px;
}

.bubble-tools {
  display: flex;
  align-items: center;
  gap: 10px;
}

.speaker {
  font-size: 12px;
  font-weight: 600;
  color: var(--mg-muted);
}

.context-pill {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  padding: 7px 10px;
  margin-bottom: 8px;
  border-radius: 8px;
  background: var(--mg-sub-bg);
  border: 1px solid var(--mg-border);
  font-size: 12px;
  color: var(--mg-muted);
}

.mem-box {
  margin-bottom: 8px;
  padding: 7px 10px;
  border-radius: 8px;
  background: var(--mg-mem-bg);
  border: 1px solid var(--mg-mem-border);
  font-size: 12px;
  color: var(--mg-mem-title);
}

.mem-box summary {
  cursor: pointer;
  user-select: none;
  font-weight: 600;
}

.mem-list {
  margin-top: 6px;
  display: flex;
  flex-direction: column;
  gap: 5px;
}

.mem-row {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  color: var(--mg-text);
  line-height: 1.45;
}

.think-box {
  margin-bottom: 8px;
  padding: 8px 10px;
  border-radius: 8px;
  background: var(--mg-sub-bg);
  border: 1px dashed var(--mg-border);
  font-size: 12px;
  color: var(--mg-muted);
}

.think-box summary {
  cursor: pointer;
  user-select: none;
}

.raw-think-nested {
  margin-top: 6px;
  padding-top: 6px;
  border-top: 1px dashed var(--mg-border);
  font-size: 11.5px;
}

.think-body {
  margin-top: 6px;
  white-space: pre-wrap;
  line-height: 1.5;
}

.tools-stack {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-bottom: 8px;
}

.tool-item {
  padding: 8px 10px;
  border-radius: 8px;
  background: var(--mg-tool-bg);
  border: 1px solid var(--mg-tool-border);
}

.tool-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.tool-args {
  font-size: 11.5px;
  color: var(--mg-tool-args);
  word-break: break-all;
}

.tool-res-details {
  margin-top: 5px;
}

.tool-res-summary {
  cursor: pointer;
  font-size: 11.5px;
  color: var(--mg-muted);
  word-break: break-all;
}

.tool-res-json {
  margin: 6px 0 0;
  padding: 8px 10px;
  border-radius: 6px;
  background: var(--mg-code-bg);
  border: 1px solid var(--mg-border);
  font-size: 11.5px;
  max-height: 220px;
  overflow: auto;
  color: var(--mg-code-text);
}

.approval-banner {
  margin: 8px 0;
  padding: 12px 14px;
  border-radius: 9px;
  border: 1px solid var(--mg-approval-border);
  background: var(--mg-approval-bg);
}

.approval-title {
  font-weight: 700;
  color: var(--mg-approval-title);
  margin-bottom: 4px;
}

.approval-desc {
  font-size: 13px;
  color: var(--mg-approval-desc);
  margin-bottom: 8px;
}

.approval-foot {
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  font-size: 12px;
  color: var(--mg-approval-foot);
}

.streaming-hint {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
  color: var(--mg-muted);
}

.pulse-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--mg-accent);
  animation: pulse 1.2s ease-in-out infinite;
}

.md-body.is-streaming::after {
  content: "▍";
  color: var(--mg-accent);
  margin-left: 2px;
  animation: pulse 0.9s steps(2, start) infinite;
}

@keyframes pulse {
  0%,
  100% {
    opacity: 1;
  }
  50% {
    opacity: 0.25;
  }
}

.quick-bar {
  padding: 8px 14px;
  border-top: 1px solid var(--mg-border);
  background: var(--mg-sub-bg);
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}

.composer {
  padding: 12px 14px;
  border-top: 1px solid var(--mg-border);
  background: var(--mg-surface);
  display: flex;
  gap: 10px;
  align-items: flex-end;
}

.composer-btns {
  flex-shrink: 0;
}
</style>
