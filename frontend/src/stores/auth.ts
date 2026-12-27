import { defineStore } from "pinia";
import { ref, computed } from "vue";
import { apiService } from "@/api/services";
import type { HealthStatus, TenantOverview, UserProfile } from "@/types";

export interface DemoAccountPreset {
  key: string;
  label: string;
  tenant_id: string;
  account: string;
  password: string;
  roleDesc: string;
}

export const DEMO_ACCOUNT_PRESETS: DemoAccountPreset[] = [
  {
    key: "plant_a|u_viewer_a",
    label: "厂区A · 巡检员小王 (viewer)",
    tenant_id: "plant_a",
    account: "u_viewer_a",
    password: "viewer123",
    roleDesc: "仅 L0_READ 只读诊断",
  },
  {
    key: "plant_a|u_operator_a",
    label: "厂区A · 维修工老李 (operator)",
    tenant_id: "plant_a",
    account: "u_operator_a",
    password: "operator123",
    roleDesc: "L0 只读 + L1 异步派单（L2 触发审批）",
  },
  {
    key: "plant_a|u_admin_a",
    label: "厂区A · 车间主管张工 (admin)",
    tenant_id: "plant_a",
    account: "u_admin_a",
    password: "admin123",
    roleDesc: "全量权限 + 审批 L2 高危操作",
  },
  {
    key: "plant_b|u_operator_b",
    label: "厂区B · 二厂维修老赵 (plant_b)",
    tenant_id: "plant_b",
    account: "u_operator_b",
    password: "operator123",
    roleDesc: "跨厂区租户隔离验证账号",
  },
];

export const useAuthStore = defineStore("auth", () => {
  const token = ref<string>(localStorage.getItem("memgate_token") || "");
  const user = ref<UserProfile | null>(
    (() => {
      try {
        const raw = localStorage.getItem("memgate_user");
        return raw ? (JSON.parse(raw) as UserProfile) : null;
      } catch {
        return null;
      }
    })()
  );
  const health = ref<HealthStatus>({
    status: "offline",
    version: "-",
    components: { mysql: "down", redis: "down" },
    mcp_gateway: "down",
    errors: {},
  });
  const overview = ref<TenantOverview | null>(null);
  const authVersion = ref(0);

  const isAuthenticated = computed(() => Boolean(token.value && user.value));
  const isAdmin = computed(() => user.value?.role === "admin");

  async function refreshHealth(): Promise<void> {
    try {
      health.value = await apiService.getHealth();
    } catch {
      health.value = {
        status: "offline",
        version: "-",
        components: { mysql: "down", redis: "down" },
        errors: { api: "无法连接后端服务" },
      };
    }
  }

  async function refreshOverview(): Promise<void> {
    if (!token.value) {
      overview.value = null;
      return;
    }
    try {
      overview.value = await apiService.getOverview();
    } catch {
      // 忽略暂时的鉴权过期
    }
  }

  async function login(tenant_id: string, account: string, password: string): Promise<void> {
    const res = await apiService.login(tenant_id, account, password);
    token.value = res.access_token;
    user.value = {
      tenant_id: res.tenant_id,
      user_id: res.user_id,
      username: res.username,
      role: res.role,
    };
    localStorage.setItem("memgate_token", res.access_token);
    localStorage.setItem("memgate_user", JSON.stringify(user.value));
    authVersion.value += 1;
    await refreshOverview();
  }

  async function ensureSession(): Promise<void> {
    await refreshHealth();
    if (token.value) {
      try {
        user.value = await apiService.getMe();
        localStorage.setItem("memgate_user", JSON.stringify(user.value));
        await refreshOverview();
        return;
      } catch {
        logout();
      }
    }
    // 演示环境默认自动登录厂区A 维修工老李，支持随时在顶栏一键切换角色
    const defaultPreset = DEMO_ACCOUNT_PRESETS[1];
    try {
      await login(defaultPreset.tenant_id, defaultPreset.account, defaultPreset.password);
    } catch {
      // 若后端尚未启动则保持未登录状态
    }
  }

  function logout(): void {
    token.value = "";
    user.value = null;
    overview.value = null;
    localStorage.removeItem("memgate_token");
    localStorage.removeItem("memgate_user");
    authVersion.value += 1;
  }

  return {
    token,
    user,
    health,
    overview,
    authVersion,
    isAuthenticated,
    isAdmin,
    refreshHealth,
    refreshOverview,
    login,
    ensureSession,
    logout,
  };
});
