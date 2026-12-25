<script setup lang="ts">
import { onMounted, ref, watch } from "vue";
import { useRouter } from "vue-router";
import { ElMessage } from "element-plus";
import { apiService } from "@/api/services";
import { useAuthStore } from "@/stores/auth";
import type { DeviceItem, DeviceMetricItem, MaintenanceTicketItem } from "@/types";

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
const alarmOnly = ref(false);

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
      limit: 30,
    });
    activeMetrics.value = res.metrics;
  } catch (err) {
    ElMessage.error(`加载传感器指标失败：${(err as Error).message}`);
  } finally {
    drawerLoading.value = false;
  }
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

watch(() => authStore.authVersion, () => loadData());
onMounted(() => loadData());
</script>

<template>
  <div class="devices-page">
    <!-- 顶部 KPI 总览卡片 -->
    <div v-if="authStore.overview" class="kpi-grid">
      <div class="kpi-card">
        <div class="kpi-label">本厂区设备总数</div>
        <div class="kpi-value">{{ authStore.overview.device_total }}</div>
      </div>
      <div class="kpi-card warn">
        <div class="kpi-label">告警中设备 (WARNING)</div>
        <div class="kpi-value">{{ authStore.overview.device_warning }}</div>
      </div>
      <div class="kpi-card danger">
        <div class="kpi-label">待审批高危单</div>
        <div class="kpi-value">{{ authStore.overview.pending_approvals }}</div>
      </div>
      <div class="kpi-card primary">
        <div class="kpi-label">在办维修工单</div>
        <div class="kpi-value">{{ authStore.overview.open_tickets }}</div>
      </div>
      <div class="kpi-card ok">
        <div class="kpi-label">已确认长期记忆 (Mem0)</div>
        <div class="kpi-value">{{ authStore.overview.confirmed_memories }}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">累计拦截敏感注入</div>
        <div class="kpi-value">{{ authStore.overview.blocked_pii_memories }}</div>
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

      <el-table :data="devices" v-loading="loading" size="small" stripe>
        <el-table-column prop="device_code" label="设备编号" width="120">
          <template #default="{ row }">
            <span class="mono" style="font-weight: 600">{{ row.device_code }}</span>
          </template>
        </el-table-column>
        <el-table-column prop="device_name" label="设备名称" min-width="160" />
        <el-table-column prop="device_type" label="设备类型" width="100" />
        <el-table-column prop="workshop" label="所属车间" width="120" />
        <el-table-column prop="status" label="运行状态" width="120">
          <template #default="{ row }">
            <el-tag size="small" :type="statusTagType(row.status)" effect="dark">{{ row.status }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="installed_at" label="投产日期" width="115" />
        <el-table-column label="操作" width="210" fixed="right">
          <template #default="{ row }">
            <el-button size="small" link type="primary" @click="openDeviceMetrics(row)">
              实时指标
            </el-button>
            <el-button size="small" link type="warning" @click="diagnoseDevice(row)">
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
      <el-table :data="tickets" size="small" empty-text="当前厂区暂无维修工单，可在智能诊断对话台触发 L1 异步派单">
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
        <el-table-column prop="created_at" label="创建时间" width="160" />
      </el-table>
    </el-card>

    <!-- 传感器实时指标与告警抽屉 -->
    <el-drawer
      v-model="drawerVisible"
      :title="activeDevice ? `${activeDevice.device_code} · ${activeDevice.device_name} 传感器指标` : '设备指标'"
      size="560px"
    >
      <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px">
        <el-switch v-model="alarmOnly" active-text="仅看 WARN / CRITICAL 告警" @change="fetchMetrics" />
        <el-button size="small" @click="fetchMetrics">刷新</el-button>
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
        <el-table-column prop="recorded_at" label="采集时间" min-width="145" />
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
}

.kpi-card.warn { border-left: 3px solid #f59e0b; }
.kpi-card.danger { border-left: 3px solid #ef4444; }
.kpi-card.primary { border-left: 3px solid #38bdf8; }
.kpi-card.ok { border-left: 3px solid #22c55e; }

.kpi-label {
  font-size: 12px;
  color: var(--mg-muted);
  margin-bottom: 6px;
}

.kpi-value {
  font-size: 26px;
  font-weight: 700;
  color: #f8fafc;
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
</style>
