<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from "vue";
import { useRoute, useRouter } from "vue-router";
import { ElMessage } from "element-plus";
import zhCn from "element-plus/es/locale/lang/zh-cn";
import { DEMO_ACCOUNT_PRESETS, useAuthStore } from "@/stores/auth";
import { useThemeStore } from "@/stores/theme";

const authStore = useAuthStore();
const themeStore = useThemeStore();
const route = useRoute();
const router = useRouter();

const selectedPresetKey = ref("plant_a|u_operator_a");
const switching = ref(false);
const mobileNavOpen = ref(false);
let pollTimer: ReturnType<typeof setInterval> | null = null;
let recoveringAuth = false;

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
  mobileNavOpen.value = false;
  router.push(path);
}

async function handleUnauthorized(): Promise<void> {
  if (recoveringAuth) return;
  recoveringAuth = true;
  try {
    authStore.logout();
    ElMessage.warning("登录凭证已过期，正在自动恢复演示会话...");
    await authStore.ensureSession();
  } finally {
    recoveringAuth = false;
  }
}

function healthTip(name: string, state?: string, ms?: number): string {
  const statusText = state === "up" ? "正常" : "异常";
  return typeof ms === "number" ? `${name}：${statusText}（探活耗时 ${ms} ms）` : `${name}：${statusText}`;
}

async function refreshAll(): Promise<void> {
  await Promise.all([authStore.refreshHealth(), authStore.refreshOverview()]);
}

onMounted(async () => {
  window.addEventListener("memgate:unauthorized", handleUnauthorized);
  await authStore.ensureSession();
  if (authStore.user) {
    const matched = DEMO_ACCOUNT_PRESETS.find(
      (p) => p.tenant_id === authStore.user?.tenant_id && p.account === authStore.user?.user_id
    );
    if (matched) selectedPresetKey.value = matched.key;
  }
  // 仅在页面可见时静默同步健康状态与侧边栏实时徽标（30s）
  pollTimer = setInterval(() => {
    if (document.visibilityState === "visible") {
      refreshAll();
    }
  }, 30000);
});

onUnmounted(() => {
  window.removeEventListener("memgate:unauthorized", handleUnauthorized);
  if (pollTimer) clearInterval(pollTimer);
});
</script>

<template>
  <el-config-provider :locale="zhCn">
    <div class="layout-shell">
      <!-- 窄屏遮罩层 -->
      <div
        v-if="mobileNavOpen"
        class="mobile-mask"
        @click="mobileNavOpen = false"
      />

      <!-- 左侧导航栏 -->
      <aside class="sidebar" :class="{ 'mobile-open': mobileNavOpen }">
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
            <span class="nav-label">设备台账与工单</span>
            <span
              v-if="authStore.overview && authStore.overview.device_warning > 0"
              class="nav-badge warn"
              title="告警中设备数量"
            >
              {{ authStore.overview.device_warning }}
            </span>
          </button>

          <button
            class="nav-item"
            :class="{ active: activeMenu === '/approvals' }"
            @click="go('/approvals')"
          >
            <el-icon><Stamp /></el-icon>
            <span class="nav-label">高危审批中心</span>
            <span
              v-if="authStore.overview && authStore.overview.pending_approvals > 0"
              class="nav-badge danger"
              title="待审批高危单数量"
            >
              {{ authStore.overview.pending_approvals }}
            </span>
          </button>

          <button
            class="nav-item"
            :class="{ active: activeMenu === '/memories' }"
            @click="go('/memories')"
          >
            <el-icon><Collection /></el-icon>
            <span class="nav-label">长期记忆治理</span>
            <span
              v-if="authStore.overview && authStore.overview.pending_memories > 0"
              class="nav-badge primary"
              title="待确认候选记忆数量"
            >
              {{ authStore.overview.pending_memories }}
            </span>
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
          <div class="health-grid">
            <span
              class="health-pill"
              :title="healthTip('MySQL', authStore.health.components.mysql, authStore.health.latencies_ms?.mysql)"
            >
              <span class="dot" :class="authStore.health.components.mysql === 'up' ? 'ok' : 'bad'" />
              MySQL
            </span>
            <span
              class="health-pill"
              :title="healthTip('Redis', authStore.health.components.redis, authStore.health.latencies_ms?.redis)"
            >
              <span class="dot" :class="authStore.health.components.redis === 'up' ? 'ok' : 'bad'" />
              Redis
            </span>
            <span
              class="health-pill"
              :title="healthTip('FastMCP 网关', authStore.health.mcp_gateway, authStore.health.latencies_ms?.mcp_gateway)"
            >
              <span class="dot" :class="authStore.health.mcp_gateway === 'up' ? 'ok' : 'warn'" />
              MCP
            </span>
          </div>
          <div class="arch-note">Vue 3 SPA · FastAPI · FastMCP · Mem0</div>
        </div>
      </aside>

      <!-- 右侧主工作区 -->
      <div class="main-column">
        <header class="topbar">
          <div class="topbar-left">
            <el-button
              class="mobile-menu-btn"
              size="small"
              text
              @click="mobileNavOpen = !mobileNavOpen"
            >
              <el-icon size="18"><Expand /></el-icon>
            </el-button>
            <span class="page-title">{{ route.meta.title || "控制台" }}</span>
            <el-tag v-if="authStore.user" size="small" effect="plain" class="mono hide-xs">
              租户：{{ authStore.user.tenant_id }}
            </el-tag>
            <el-tag v-if="authStore.user" size="small" :type="roleTagType" effect="dark" class="hide-xs">
              {{ roleLabel }}
            </el-tag>
          </div>

          <div class="topbar-right">
            <el-select
              v-model="selectedPresetKey"
              size="small"
              class="role-select"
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
                  <span style="font-size: 11px; color: var(--mg-muted)">{{ item.roleDesc }}</span>
                </div>
              </el-option>
            </el-select>
            <el-button
              size="small"
              class="theme-btn"
              :title="themeStore.mode === 'light' ? '切换至深色工业模式' : '切换至清爽白色模式'"
              @click="themeStore.toggleTheme"
            >
              <el-icon style="margin-right: 4px">
                <Moon v-if="themeStore.mode === 'light'" />
                <Sunny v-else />
              </el-icon>
              <span>{{ themeStore.mode === "light" ? "深色" : "白色" }}</span>
            </el-button>
            <el-button size="small" class="hide-xs" @click="refreshAll">
              <el-icon style="margin-right: 4px"><Refresh /></el-icon>
              刷新
            </el-button>
            <el-link href="/docs" target="_blank" type="primary" :underline="false" class="hide-xs" style="font-size: 12px">
              API 文档
            </el-link>
          </div>
        </header>

        <main class="page-content">
          <!-- 对话页启用 keep-alive，跨页查看审批/审计再返回不会丢失诊断上下文 -->
          <router-view v-slot="{ Component }">
            <keep-alive :include="['ChatView']">
              <component :is="Component" />
            </keep-alive>
          </router-view>
        </main>
      </div>
    </div>
  </el-config-provider>
</template>

<style scoped>
.layout-shell {
  display: flex;
  height: 100vh;
  width: 100vw;
  overflow: hidden;
  background: var(--mg-bg);
  position: relative;
}

.mobile-mask {
  display: none;
}

.sidebar {
  width: 256px;
  flex-shrink: 0;
  background: var(--mg-surface);
  border-right: 1px solid var(--mg-border);
  display: flex;
  flex-direction: column;
  z-index: 40;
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
  color: var(--mg-heading);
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
  padding: 9px 10px;
  border-radius: 8px;
  cursor: pointer;
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 13.5px;
  font-weight: 500;
  transition: all 0.15s;
}

.nav-item .nav-label,
.nav-item > span:not(.nav-badge) {
  flex: 1;
  min-width: 0;
  text-align: left;
  white-space: nowrap;
}

.nav-badge {
  flex-shrink: 0;
  min-width: 20px;
  height: 20px;
  padding: 0 6px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 700;
  line-height: 20px;
  text-align: center;
  color: #ffffff;
}

.nav-badge.warn {
  background: #f59e0b;
}

.nav-badge.danger {
  background: #ef4444;
}

.nav-badge.primary {
  background: #0284c7;
}

.nav-item:hover {
  background: var(--mg-nav-hover);
}

.nav-item.active {
  background: var(--mg-nav-active-bg);
  border-color: var(--mg-nav-active-border);
  color: var(--mg-nav-active-text);
  font-weight: 600;
}

.sidebar-footer {
  padding: 12px 14px;
  border-top: 1px solid var(--mg-border);
  font-size: 12px;
  color: var(--mg-muted);
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.health-grid {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.health-pill {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  color: var(--mg-text);
  font-size: 11.5px;
}

.dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
}

.dot.ok {
  background: #22c55e;
  box-shadow: 0 0 6px rgba(34, 197, 94, 0.75);
}

.dot.warn {
  background: #f59e0b;
}

.dot.bad {
  background: #ef4444;
}

.arch-note {
  font-size: 11px;
  color: var(--mg-subtle);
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
  padding: 0 18px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.topbar-left,
.topbar-right {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}

.mobile-menu-btn {
  display: none;
  padding: 4px 6px;
}

.role-select {
  width: 248px;
}

.page-title {
  font-size: 15.5px;
  font-weight: 700;
  color: var(--mg-heading);
  white-space: nowrap;
}

.page-content {
  flex: 1;
  min-height: 0;
  overflow: auto;
  padding: 16px 20px;
}

@media (max-width: 900px) {
  .mobile-menu-btn {
    display: inline-flex;
  }

  .mobile-mask {
    display: block;
    position: fixed;
    inset: 0;
    background: rgba(0, 0, 0, 0.55);
    z-index: 35;
  }

  .sidebar {
    position: fixed;
    top: 0;
    bottom: 0;
    left: 0;
    transform: translateX(-100%);
    transition: transform 0.2s ease;
  }

  .sidebar.mobile-open {
    transform: translateX(0);
  }

  .role-select {
    width: 185px;
  }

  .hide-xs {
    display: none;
  }

  .page-content {
    padding: 12px;
  }
}
</style>
