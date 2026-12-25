<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { useRoute, useRouter } from "vue-router";
import { ElMessage } from "element-plus";
import { DEMO_ACCOUNT_PRESETS, useAuthStore } from "@/stores/auth";

const authStore = useAuthStore();
const route = useRoute();
const router = useRouter();

const selectedPresetKey = ref("plant_a|u_operator_a");
const switching = ref(false);

const activeMenu = computed(() => route.path);

const roleTagType = computed(() => {
  const role = authStore.user?.role;
  if (role === "admin") return "danger";
  if (role === "operator") return "warning";
  return "info";
});

const roleLabel = computed(() => {
  const role = authStore.user?.role;
  if (role === "admin") return "车间主管 · admin";
  if (role === "operator") return "维修工程师 · operator";
  if (role === "viewer") return "巡检员 · viewer";
  return "未登录";
});

async function handleSwitchAccount(key: string): Promise<void> {
  const preset = DEMO_ACCOUNT_PRESETS.find((p) => p.key === key);
  if (!preset) return;
  switching.value = true;
  try {
    await authStore.login(preset.tenant_id, preset.account, preset.password);
    ElMessage.success(`已切换为 ${preset.label}`);
  } catch (err) {
    ElMessage.error(`登录失败：${(err as Error).message}`);
  } finally {
    switching.value = false;
  }
}

function go(path: string): void {
  router.push(path);
}

onMounted(async () => {
  await authStore.ensureSession();
  if (authStore.user) {
    const matched = DEMO_ACCOUNT_PRESETS.find(
      (p) => p.tenant_id === authStore.user?.tenant_id && p.account === authStore.user?.user_id
    );
    if (matched) selectedPresetKey.value = matched.key;
  }
});
</script>

<template>
  <div class="layout-shell">
    <!-- 左侧导航栏 -->
    <aside class="sidebar">
      <div class="brand-box">
        <div class="brand-logo">MG</div>
        <div class="brand-meta">
          <div class="brand-title">MCP-MemGate</div>
          <div class="brand-sub">工业运维记忆与权限网关</div>
        </div>
      </div>

      <nav class="nav-list">
        <button
          class="nav-item"
          :class="{ active: activeMenu === '/chat' }"
          @click="go('/chat')"
        >
          <el-icon><ChatDotRound /></el-icon>
          <span>智能诊断对话台</span>
        </button>

        <button
          class="nav-item"
          :class="{ active: activeMenu === '/devices' }"
          @click="go('/devices')"
        >
          <el-icon><Monitor /></el-icon>
          <span>设备台账与工单</span>
          <el-tag
            v-if="authStore.overview && authStore.overview.device_warning > 0"
            size="small"
            type="warning"
            effect="dark"
            round
          >
            {{ authStore.overview.device_warning }}
          </el-tag>
        </button>

        <button
          class="nav-item"
          :class="{ active: activeMenu === '/approvals' }"
          @click="go('/approvals')"
        >
          <el-icon><Stamp /></el-icon>
          <span>高危审批中心</span>
          <el-tag
            v-if="authStore.overview && authStore.overview.pending_approvals > 0"
            size="small"
            type="danger"
            effect="dark"
            round
          >
            {{ authStore.overview.pending_approvals }}
          </el-tag>
        </button>

        <button
          class="nav-item"
          :class="{ active: activeMenu === '/memories' }"
          @click="go('/memories')"
        >
          <el-icon><Collection /></el-icon>
          <span>长期记忆治理</span>
          <el-tag
            v-if="authStore.overview && authStore.overview.pending_memories > 0"
            size="small"
            type="primary"
            effect="dark"
            round
          >
            {{ authStore.overview.pending_memories }}
          </el-tag>
        </button>

        <button
          class="nav-item"
          :class="{ active: activeMenu === '/audit' }"
          @click="go('/audit')"
        >
          <el-icon><DocumentChecked /></el-icon>
          <span>全链路安全审计</span>
        </button>
      </nav>

      <div class="sidebar-footer">
        <div class="health-row">
          <span
            class="dot"
            :class="authStore.health.status === 'ok' ? 'ok' : 'bad'"
          />
          <span>
            {{
              authStore.health.status === "ok"
                ? "MySQL / Redis 在线"
                : "后端服务降级或离线"
            }}
          </span>
        </div>
        <div class="arch-note">Vue 3 SPA · FastAPI · FastMCP · Mem0</div>
      </div>
    </aside>

    <!-- 右侧主工作区 -->
    <div class="main-column">
      <header class="topbar">
        <div class="topbar-left">
          <span class="page-title">{{ route.meta.title || "控制台" }}</span>
          <el-tag v-if="authStore.user" size="small" effect="plain" class="mono">
            租户：{{ authStore.user.tenant_id }}
          </el-tag>
          <el-tag v-if="authStore.user" size="small" :type="roleTagType" effect="dark">
            {{ roleLabel }}
          </el-tag>
        </div>

        <div class="topbar-right">
          <el-select
            v-model="selectedPresetKey"
            size="small"
            style="width: 250px"
            :loading="switching"
            placeholder="快速切换多租户演示角色"
            @change="handleSwitchAccount"
          >
            <el-option
              v-for="item in DEMO_ACCOUNT_PRESETS"
              :key="item.key"
              :label="item.label"
              :value="item.key"
            >
              <div style="display: flex; flex-direction: column; line-height: 1.3; padding: 2px 0">
                <span>{{ item.label }}</span>
                <span style="font-size: 11px; color: #94a3b8">{{ item.roleDesc }}</span>
              </div>
            </el-option>
          </el-select>
          <el-button size="small" @click="authStore.refreshHealth(); authStore.refreshOverview()">
            刷新状态
          </el-button>
          <el-link href="/docs" target="_blank" type="primary" :underline="false" style="font-size: 12px">
            API 文档
          </el-link>
        </div>
      </header>

      <main class="page-content">
        <router-view />
      </main>
    </div>
  </div>
</template>

<style scoped>
.layout-shell {
  display: flex;
  height: 100vh;
  width: 100vw;
  overflow: hidden;
  background: var(--mg-bg);
}

.sidebar {
  width: 236px;
  flex-shrink: 0;
  background: var(--mg-surface);
  border-right: 1px solid var(--mg-border);
  display: flex;
  flex-direction: column;
}

.brand-box {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 16px;
  border-bottom: 1px solid var(--mg-border);
}

.brand-logo {
  width: 36px;
  height: 36px;
  border-radius: 9px;
  background: linear-gradient(135deg, #0284c7, #38bdf8);
  color: #fff;
  font-weight: 800;
  display: flex;
  align-items: center;
  justify-content: center;
  letter-spacing: 0.5px;
}

.brand-title {
  font-weight: 700;
  font-size: 15px;
  color: #f8fafc;
}

.brand-sub {
  font-size: 11.5px;
  color: var(--mg-muted);
}

.nav-list {
  flex: 1;
  padding: 12px 10px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.nav-item {
  width: 100%;
  border: 1px solid transparent;
  background: transparent;
  color: var(--mg-text);
  padding: 10px 12px;
  border-radius: 8px;
  cursor: pointer;
  display: flex;
  align-items: center;
  gap: 10px;
  font-size: 13.5px;
  font-weight: 500;
  transition: all 0.15s;
}

.nav-item span {
  flex: 1;
  text-align: left;
}

.nav-item:hover {
  background: rgba(56, 189, 248, 0.08);
}

.nav-item.active {
  background: rgba(2, 132, 199, 0.22);
  border-color: rgba(56, 189, 248, 0.45);
  color: #7dd3fc;
  font-weight: 600;
}

.sidebar-footer {
  padding: 12px 14px;
  border-top: 1px solid var(--mg-border);
  font-size: 12px;
  color: var(--mg-muted);
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.health-row {
  display: flex;
  align-items: center;
  gap: 8px;
  color: var(--mg-text);
}

.dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
}

.dot.ok {
  background: #22c55e;
  box-shadow: 0 0 8px rgba(34, 197, 94, 0.7);
}

.dot.bad {
  background: #ef4444;
}

.arch-note {
  font-size: 11px;
  color: #64748b;
}

.main-column {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
}

.topbar {
  height: 56px;
  flex-shrink: 0;
  background: var(--mg-surface);
  border-bottom: 1px solid var(--mg-border);
  padding: 0 20px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.topbar-left,
.topbar-right {
  display: flex;
  align-items: center;
  gap: 10px;
}

.page-title {
  font-size: 15.5px;
  font-weight: 700;
  color: #f8fafc;
}

.page-content {
  flex: 1;
  min-height: 0;
  overflow: auto;
  padding: 16px 20px;
}
</style>
