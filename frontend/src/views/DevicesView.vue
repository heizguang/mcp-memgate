<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { useRouter } from "vue-router";
import { ElMessage } from "element-plus";
import { apiService } from "@/api/services";
import { useAuthStore } from "@/stores/auth";
import { formatShortDateTime } from "@/utils/format";
import type { DeviceItem, DeviceMetricItem, MaintenanceTicketItem } from "@/types";

interface MetricTrendCard {
  metricType: string;
  label: string;
  unit: string;
  latest: number;
  min: number;
  max: number;
  alarmCount: number;
  polyline: string;
  areaPath: string;
  points: Array<{ x: number; y: number; alarm: string; value: number }>;
}

const METRIC_LABELS: Record<string, string> = {
  TEMPERATURE: "设备温度",
  VIBRATION: "振动幅值",
  CURRENT: "运行电流",
  PRESSURE: "管路压力",
};

const authStore = useAuthStore();
const router = useRouter();

const loading = ref(false);
const devices = ref<DeviceItem[]>([]);
const tickets = ref<MaintenanceTicketItem[]>([]);
const statusFilter = ref("");
const workshopFilter = ref("");

const drawerVisible = ref(false);
const drawerLoading = ref(false);
const activeDevice = ref<DeviceItem | null>(null);
const activeMetrics = ref<DeviceMetricItem[]>([]);
const metricsLatestAt = ref<string | null>(null);
const metricsAgeMinutes = ref<number | null>(null);
const metricsIsStale = ref(false);
const alarmOnly = ref(false);

// 零依赖 SVG 工业遥测折线趋势卡片（按指标类型自动分组）
const metricTrendCards = computed<MetricTrendCard[]>(() => {
  const groups = new Map<string, DeviceMetricItem[]>();
  for (const m of activeMetrics.value) {
    const arr = groups.get(m.metric_type) || [];
    arr.push(m);
    groups.set(m.metric_type, arr);
  }
  const width = 220;
  const height = 56;
  const padX = 8;
  const padY = 8;
  const cards: MetricTrendCard[] = [];

  for (const [metricType, rawItems] of groups.entries()) {
    const chronological = [...rawItems].reverse();
    const vals = chronological.map((i) => i.metric_value);
    const min = Math.min(...vals);
    const max = Math.max(...vals);
    const span = max - min || 1;
    const pts = chronological.map((item, idx) => {
      const x =
        chronological.length === 1
          ? width / 2
          : padX + (idx / (chronological.length - 1)) * (width - padX * 2);
      const y = height - padY - ((item.metric_value - min) / span) * (height - padY * 2);
      return {
        x: Number(x.toFixed(1)),
        y: Number(y.toFixed(1)),
        alarm: item.alarm_level,
        value: item.metric_value,
      };
    });
    const polyline = pts.map((p) => `${p.x},${p.y}`).join(" ");
    const areaPath =
      pts.length > 1
        ? `M ${pts[0].x},${height - 2} L ${pts.map((p) => `${p.x},${p.y}`).join(" L ")} L ${pts[pts.length - 1].x},${height - 2} Z`
        : "";
    cards.push({
      metricType,
      label: METRIC_LABELS[metricType] || metricType,
      unit: rawItems[0]?.unit || "",
      latest: rawItems[0]?.metric_value ?? 0,
      min,
      max,
      alarmCount: rawItems.filter((i) => i.alarm_level !== "NORMAL").length,
      polyline,
      areaPath,
      points: pts,
    });
  }
  return cards;
});

async function loadData(): Promise<void> {
  if (!authStore.isAuthenticated) return;
  loading.value = true;
  try {
    const [devList, ticketList] = await Promise.all([
      apiService.listDevices({
        status: statusFilter.value || undefined,
        workshop: workshopFilter.value || undefined,
      }),
      apiService.listTickets({ limit: 30 }),
      authStore.refreshOverview(),
    ]);
    devices.value = devList;
    tickets.value = ticketList;
  } catch (err) {
    ElMessage.error(`加载厂区设备与工单失败：${(err as Error).message}`);
  } finally {
    loading.value = false;
  }
}

async function openDeviceMetrics(device: DeviceItem): Promise<void> {
  activeDevice.value = device;
  drawerVisible.value = true;
  await fetchMetrics();
}

async function fetchMetrics(): Promise<void> {
  if (!activeDevice.value) return;
  drawerLoading.value = true;
  try {
    const res = await apiService.getDeviceMetrics(activeDevice.value.device_code, {
      alarm_only: alarmOnly.value,
      limit: 40,
    });
    activeMetrics.value = res.metrics;
    metricsLatestAt.value = res.latest_recorded_at;
    metricsAgeMinutes.value = res.data_age_minutes;
    metricsIsStale.value = res.is_stale;
  } catch (err) {
    ElMessage.error(`加载传感器指标失败：${(err as Error).message}`);
  } finally {
    drawerLoading.value = false;
  }
}

function filterByStatus(targetStatus: string): void {
  statusFilter.value = targetStatus;
  loadData();
}

function diagnoseDevice(device: DeviceItem): void {
  router.push({
    path: "/chat",
    query: {
      device: device.device_code,
      prompt: `请排查 ${device.device_code}（${device.device_name}）最新传感器告警并结合标准手册给出处置建议。`,
    },
  });
}

function statusTagType(status: string): "success" | "warning" | "danger" | "info" {
  if (status === "RUNNING" || status === "NORMAL" || status === "RESOLVED") return "success";
  if (status === "WARNING" || status === "WARN" || status === "MAINTENANCE") return "warning";
  if (status === "CRITICAL" || status === "STOPPED" || status === "URGENT") return "danger";
  return "info";
}

function pointColor(alarm: string): string {
  if (alarm === "CRITICAL") return "#ef4444";
  if (alarm === "WARN") return "#f59e0b";
  return "var(--mg-accent)";
}

watch(() => authStore.authVersion, () => loadData());
onMounted(() => loadData());
</script>

<template>
  <div class="devices-page">
    <!-- 顶部 KPI 总览卡片（覆盖全部设备状态并标明角色统计口径） -->
    <div v-if="authStore.overview" class="kpi-grid">
      <div class="kpi-card clickable" @click="filterByStatus('')">
        <div class="kpi-label">本厂区设备总数（运行 {{ authStore.overview.device_running ?? "-" }}）</div>
        <div class="kpi-value">{{ authStore.overview.device_total }}</div>
      </div>
      <div class="kpi-card warn clickable" @click="filterByStatus('WARNING')">
        <div class="kpi-label">告警中设备（点击筛选）</div>
        <div class="kpi-value">{{ authStore.overview.device_warning }}</div>
      </div>
      <div class="kpi-card clickable" @click="filterByStatus(authStore.overview.device_stopped ? 'STOPPED' : 'MAINTENANCE')">
        <div class="kpi-label">维护 {{ authStore.overview.device_maintenance }} / 停机 {{ authStore.overview.device_stopped ?? 0 }}</div>
        <div class="kpi-value">{{ authStore.overview.device_maintenance + (authStore.overview.device_stopped ?? 0) }}</div>
      </div>
      <div class="kpi-card danger clickable" @click="router.push('/approvals')">
        <div class="kpi-label">待审批高危单（{{ authStore.isAdmin ? "全厂区" : "本人" }}）</div>
        <div class="kpi-value">{{ authStore.overview.pending_approvals }}</div>
      </div>
      <div class="kpi-card primary">
        <div class="kpi-label">在办维修工单（全厂区）</div>
        <div class="kpi-value">{{ authStore.overview.open_tickets }}</div>
      </div>
      <div class="kpi-card ok clickable" @click="router.push('/memories')">
        <div class="kpi-label">厂区共享记忆 / 拦截敏感</div>
        <div class="kpi-value">
          {{ authStore.overview.confirmed_memories }}
          <span class="kpi-sub">/ {{ authStore.overview.blocked_pii_memories }}</span>
        </div>
      </div>
    </div>

    <!-- 工业设备台账表 -->
    <el-card shadow="never" class="section-card">
      <template #header>
        <div class="card-head">
          <span>工业设备台账（租户严格隔离：{{ authStore.user?.tenant_id }}）</span>
          <div class="filter-row">
            <el-select v-model="statusFilter" size="small" placeholder="全部状态" clearable style="width: 130px" @change="loadData">
              <el-option label="RUNNING" value="RUNNING" />
              <el-option label="WARNING" value="WARNING" />
              <el-option label="MAINTENANCE" value="MAINTENANCE" />
              <el-option label="STOPPED" value="STOPPED" />
            </el-select>
            <el-input
              v-model="workshopFilter"
              size="small"
              placeholder="按车间筛选"
              clearable
              style="width: 150px"
              @keyup.enter="loadData"
            />
            <el-button size="small" type="primary" :loading="loading" @click="loadData">查询</el-button>
          </div>
        </div>
      </template>

      <el-table
        :data="devices"
        v-loading="loading"
        size="small"
        stripe
        :empty-text="loading ? '正在加载厂区设备台账...' : '当前暂无匹配设备'"
      >
        <el-table-column prop="device_code" label="设备编号" width="110">
          <template #default="{ row }">
            <span class="mono" style="font-weight: 600">{{ row.device_code }}</span>
          </template>
        </el-table-column>
        <el-table-column prop="device_name" label="设备名称" min-width="150" show-overflow-tooltip />
        <el-table-column prop="device_type" label="设备类型" width="95" />
        <el-table-column prop="workshop" label="所属车间" width="110" />
        <el-table-column prop="status" label="运行状态" width="115">
          <template #default="{ row }">
            <el-tag size="small" :type="statusTagType(row.status)" effect="dark">{{ row.status }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="installed_at" label="投产日期" width="108" />
        <el-table-column label="操作" width="180">
          <template #default="{ row }">
            <el-button size="small" link type="primary" @click="openDeviceMetrics(row as DeviceItem)">
              采集指标
            </el-button>
            <el-button size="small" link type="warning" @click="diagnoseDevice(row as DeviceItem)">
              发起 AI 诊断
            </el-button>
          </template>
        </el-table-column>
      </el-table>
    </el-card>

    <!-- 异步维修工单表 -->
    <el-card shadow="never" class="section-card">
      <template #header>
        <div class="card-head">
          <span>工业维修工单列表（ARQ 异步派单落库）</span>
          <el-tag size="small" effect="plain">共 {{ tickets.length }} 条</el-tag>
        </div>
      </template>
      <el-table
        :data="tickets"
        v-loading="loading"
        size="small"
        :empty-text="loading ? '正在加载维修工单...' : '当前厂区暂无维修工单，可在智能诊断对话台触发 L1 异步派单'"
      >
        <el-table-column prop="ticket_no" label="工单号" width="185">
          <template #default="{ row }"><span class="mono">{{ row.ticket_no }}</span></template>
        </el-table-column>
        <el-table-column prop="device_code" label="设备编号" width="110" />
        <el-table-column prop="fault_summary" label="故障摘要" min-width="200" />
        <el-table-column prop="root_cause" label="初步根因" min-width="160" />
        <el-table-column prop="priority" label="优先级" width="90">
          <template #default="{ row }">
            <el-tag size="small" :type="statusTagType(row.priority)">{{ row.priority }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="status" label="状态" width="95" />
        <el-table-column prop="created_at" label="创建时间" width="132" show-overflow-tooltip>
          <template #default="{ row }">
            <span class="mono" :title="row.created_at">{{ formatShortDateTime(row.created_at, true) }}</span>
          </template>
        </el-table-column>
      </el-table>
    </el-card>

    <!-- 传感器采集指标与 SVG 趋势抽屉 -->
    <el-drawer
      v-model="drawerVisible"
      :title="activeDevice ? `${activeDevice.device_code} · ${activeDevice.device_name} 传感器采集指标` : '传感器采集指标'"
      size="620px"
    >
      <div class="drawer-toolbar">
        <div class="freshness-row">
          <el-tag
            v-if="metricsAgeMinutes !== null"
            size="small"
            :type="metricsIsStale ? 'warning' : 'success'"
            effect="dark"
          >
            {{
              metricsIsStale
                ? `数据已过期（距今约 ${Math.round(metricsAgeMinutes / 60)} 小时）`
                : `数据新鲜（最新采集距今 ${metricsAgeMinutes} 分钟）`
            }}
          </el-tag>
          <span v-if="metricsLatestAt" class="mono freshness-time">最新采集：{{ metricsLatestAt }}</span>
        </div>
        <div style="display: flex; justify-content: space-between; align-items: center">
          <el-switch v-model="alarmOnly" active-text="仅看 WARN / CRITICAL 告警" @change="fetchMetrics" />
          <el-button size="small" @click="fetchMetrics">刷新</el-button>
        </div>
      </div>

      <!-- 零依赖轻量 SVG 遥测趋势卡片 -->
      <div v-if="metricTrendCards.length" class="trend-grid">
        <div v-for="card in metricTrendCards" :key="card.metricType" class="trend-card">
          <div class="trend-head">
            <span class="trend-title">{{ card.label }}</span>
            <el-tag v-if="card.alarmCount > 0" size="small" type="danger" effect="dark">
              告警 {{ card.alarmCount }}
            </el-tag>
            <el-tag v-else size="small" type="success" effect="plain">正常</el-tag>
          </div>
          <div class="trend-val mono">{{ card.latest }} <span>{{ card.unit }}</span></div>
          <svg viewBox="0 0 220 56" class="trend-svg">
            <path v-if="card.areaPath" :d="card.areaPath" fill="var(--mg-trend-area)" />
            <polyline
              v-if="card.points.length > 1"
              :points="card.polyline"
              fill="none"
              stroke="var(--mg-accent)"
              stroke-width="2"
              stroke-linejoin="round"
            />
            <circle
              v-for="(pt, idx) in card.points"
              :key="idx"
              :cx="pt.x"
              :cy="pt.y"
              :r="pt.alarm !== 'NORMAL' ? 3.5 : 2.3"
              :fill="pointColor(pt.alarm)"
            />
          </svg>
          <div class="trend-foot mono">
            <span>最小 {{ card.min }}</span>
            <span>最大 {{ card.max }}</span>
          </div>
        </div>
      </div>

      <el-table :data="activeMetrics" v-loading="drawerLoading" size="small" stripe>
        <el-table-column prop="metric_type" label="指标类型" width="115" />
        <el-table-column label="实测值" width="105">
          <template #default="{ row }">
            <span class="mono">{{ row.metric_value }} {{ row.unit }}</span>
          </template>
        </el-table-column>
        <el-table-column prop="alarm_level" label="告警级别" width="95">
          <template #default="{ row }">
            <el-tag size="small" :type="statusTagType(row.alarm_level)" effect="dark">
              {{ row.alarm_level }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="alarm_code" label="故障码" width="100">
          <template #default="{ row }"><span class="mono">{{ row.alarm_code || "-" }}</span></template>
        </el-table-column>
        <el-table-column prop="recorded_at" label="采集时间" min-width="132" show-overflow-tooltip>
          <template #default="{ row }">
            <span class="mono" :title="row.recorded_at">{{ formatShortDateTime(row.recorded_at, true) }}</span>
          </template>
        </el-table-column>
      </el-table>
    </el-drawer>
  </div>
</template>

<style scoped>
.devices-page {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.kpi-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
  gap: 12px;
}

.kpi-card {
  background: var(--mg-surface);
  border: 1px solid var(--mg-border);
  border-radius: 10px;
  padding: 14px 16px;
  box-shadow: var(--mg-card-shadow);
  transition: transform 0.15s, border-color 0.15s;
}

.kpi-card.clickable {
  cursor: pointer;
}

.kpi-card.clickable:hover {
  transform: translateY(-2px);
  border-color: var(--mg-accent);
}

.kpi-card.warn { border-left: 3px solid #f59e0b; }
.kpi-card.danger { border-left: 3px solid #ef4444; }
.kpi-card.primary { border-left: 3px solid var(--mg-accent); }
.kpi-card.ok { border-left: 3px solid #22c55e; }

.kpi-label {
  font-size: 12px;
  color: var(--mg-muted);
  margin-bottom: 6px;
}

.kpi-value {
  font-size: 26px;
  font-weight: 700;
  color: var(--mg-heading);
}

.kpi-sub {
  font-size: 14px;
  font-weight: 500;
  color: var(--mg-muted);
}

.drawer-toolbar {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-bottom: 12px;
}

.freshness-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.freshness-time {
  font-size: 11.5px;
  color: var(--mg-muted);
}

.section-card {
  border-radius: 10px;
}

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

.trend-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(230px, 1fr));
  gap: 10px;
  margin-bottom: 14px;
}

.trend-card {
  padding: 10px 12px;
  border-radius: 9px;
  background: var(--mg-panel);
  border: 1px solid var(--mg-border);
}

.trend-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 4px;
}

.trend-title {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--mg-heading);
}

.trend-val {
  font-size: 18px;
  font-weight: 700;
  color: var(--mg-accent-text);
  margin-bottom: 4px;
}

.trend-val span {
  font-size: 11.5px;
  color: var(--mg-muted);
  font-weight: 400;
}

.trend-svg {
  width: 100%;
  height: 56px;
  display: block;
}

.trend-foot {
  display: flex;
  justify-content: space-between;
  font-size: 11px;
  color: var(--mg-muted);
  margin-top: 2px;
}
</style>
