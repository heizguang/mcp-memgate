<script setup lang="ts">
import { nextTick, onMounted, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { ElMessage } from "element-plus";
import { marked } from "marked";
import DOMPurify from "dompurify";
import { streamChat } from "@/api/sse";
import { useAuthStore } from "@/stores/auth";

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

interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  content: string;
  traceId?: string;
  thinking?: string;
  availableTools?: string[];
  recalledMemories?: Array<{ memory: string; score: number }>;
  estimatedTokens?: number;
  tools: ToolTrace[];
  approvals: ApprovalCard[];
  streaming?: boolean;
  error?: string;
}

const authStore = useAuthStore();
const route = useRoute();
const router = useRouter();

const sessionId = ref(`sess-${Math.random().toString(16).slice(2, 10)}`);
const deviceCode = ref("CELL-03");
const inputText = ref("");
const isStreaming = ref(false);
const abortController = ref<AbortController | null>(null);
const scrollContainer = ref<HTMLElement | null>(null);

const messages = ref<ChatMessage[]>([
  {
    id: "welcome",
    role: "assistant",
    content:
      "欢迎使用 **MCP-MemGate 工业设备运维智能诊断台**！\n\n" +
      "- **三层数据分流**：自动融合 MySQL 实时传感器指标、FastMCP 标准故障手册与 Mem0 历史维修经验；\n" +
      "- **分级权限网关**：右上角切换 `viewer` / `operator` / `admin` / `plant_b` 角色，实时体验工具动态裁剪、越权拦截、L1 幂等派单与 L2 高危审批挂起。",
    tools: [],
    approvals: [],
  },
]);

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
    prompt: "MOTOR-02 驱动端轴承超温达 96℃，请发起紧急采购申请：SKF-6318 高温轴承 4 套，预估金额 18500 元。",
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

function resetSession(): void {
  if (isStreaming.value) {
    abortController.value?.abort();
  }
  sessionId.value = `sess-${Math.random().toString(16).slice(2, 10)}`;
  messages.value = [
    {
      id: `sys-${Date.now()}`,
      role: "assistant",
      content: `已开启新会话 \`${sessionId.value}\`，Redis 短期滑窗已重置，Mem0 长期历史排障经验仍可跨会话自动召回。`,
      tools: [],
      approvals: [],
    },
  ];
}

function useScenario(item: (typeof quickScenarios)[number]): void {
  deviceCode.value = item.device;
  inputText.value = item.prompt;
}

function stopStream(): void {
  abortController.value?.abort();
}

function jumpAudit(traceId?: string): void {
  if (!traceId) return;
  router.push({ path: "/audit", query: { trace_id: traceId } });
}

function jumpApprovals(): void {
  router.push("/approvals");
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
  // 取数组中的响应式 Proxy 引用，确保流式 SSE 每个分片实时驱动 Vue 视图刷新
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
            (d.recalled_memories as Array<{ memory: string; score: number }>) || [];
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

watch(
  () => route.query.device,
  (val) => {
    if (typeof val === "string" && val.trim()) {
      deviceCode.value = val.trim().toUpperCase();
    }
  },
  { immediate: true }
);

onMounted(() => {
  if (typeof route.query.prompt === "string" && route.query.prompt.trim()) {
    inputText.value = route.query.prompt.trim();
  }
});
</script>

<template>
  <div class="chat-page">
    <div class="chat-header-bar">
      <div class="session-meta">
        <span>当前会话：</span>
        <el-tag size="small" effect="plain" class="mono">{{ sessionId }}</el-tag>
        <span style="margin-left: 8px">关联设备：</span>
        <el-input
          v-model="deviceCode"
          size="small"
          style="width: 120px"
          placeholder="如 CELL-03"
          clearable
        />
      </div>
      <div class="session-actions">
        <el-button size="small" @click="resetSession">开启新会话</el-button>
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

        <!-- 上下文与动态工具裁剪状态条 -->
        <div v-if="msg.availableTools" class="context-pill">
          <span>角色可见工具（{{ msg.availableTools.length }}）：</span>
          <el-tag
            v-for="t in msg.availableTools"
            :key="t"
            size="small"
            effect="plain"
            class="mono"
          >
            {{ t }}
          </el-tag>
          <span style="margin-left: 8px">
            Mem0 召回：<b>{{ msg.recalledMemories?.length || 0 }}</b> 条 ｜ 估算 Prompt：<b>{{ msg.estimatedTokens }}</b> tokens
          </span>
        </div>

        <!-- 思考过程折叠框 -->
        <details v-if="msg.thinking" class="think-box">
          <summary>深度推理过程（点击展开 / 收起）</summary>
          <div class="think-body">{{ msg.thinking }}</div>
        </details>

        <!-- 工具调用轨迹 -->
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
            <div v-if="tool.result" class="mono tool-res">
              {{ JSON.stringify(tool.result).slice(0, 320) }}
            </div>
          </div>
        </div>

        <!-- L2 高危审批挂起卡片 -->
        <div v-for="appr in msg.approvals" :key="appr.approval_id" class="approval-banner">
          <div class="approval-title">
            ⚠️ 高危生产操作已被权限网关拦截，等待车间主管审批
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
          v-html="renderMarkdown(msg.content)"
        />
        <div v-else-if="msg.streaming" class="streaming-hint">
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
  font-size: 13px;
  color: var(--mg-muted);
}

.session-meta {
  display: flex;
  align-items: center;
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
  background: rgba(2, 132, 199, 0.16);
  border-color: rgba(56, 189, 248, 0.45);
}

.bubble.assistant {
  align-self: stretch;
}

.bubble-top {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 6px;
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
  background: rgba(11, 17, 32, 0.7);
  border: 1px solid var(--mg-border);
  font-size: 12px;
  color: var(--mg-muted);
}

.think-box {
  margin-bottom: 8px;
  padding: 8px 10px;
  border-radius: 8px;
  background: rgba(11, 17, 32, 0.7);
  border: 1px dashed var(--mg-border);
  font-size: 12px;
  color: var(--mg-muted);
}

.think-box summary {
  cursor: pointer;
  user-select: none;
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
  background: #0c1425;
  border: 1px solid #223149;
}

.tool-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.tool-args {
  font-size: 11.5px;
  color: #93c5fd;
  word-break: break-all;
}

.tool-res {
  margin-top: 5px;
  font-size: 11.5px;
  color: var(--mg-muted);
  word-break: break-all;
}

.approval-banner {
  margin: 8px 0;
  padding: 12px 14px;
  border-radius: 9px;
  border: 1px solid #f59e0b;
  background: rgba(245, 158, 11, 0.12);
}

.approval-title {
  font-weight: 700;
  color: #fde68a;
  margin-bottom: 4px;
}

.approval-desc {
  font-size: 13px;
  color: #fef3c7;
  margin-bottom: 8px;
}

.approval-foot {
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  font-size: 12px;
  color: #fcd34d;
}

.streaming-hint {
  font-size: 13px;
  color: var(--mg-muted);
}

.quick-bar {
  padding: 8px 14px;
  border-top: 1px solid var(--mg-border);
  background: rgba(11, 17, 32, 0.5);
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}

.composer {
  padding: 12px 14px;
  border-top: 1px solid var(--mg-border);
  background: var(--mg-bg);
  display: flex;
  gap: 10px;
  align-items: flex-end;
}

.composer-btns {
  flex-shrink: 0;
}
</style>
