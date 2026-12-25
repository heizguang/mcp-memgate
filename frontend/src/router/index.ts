import { createRouter, createWebHistory } from "vue-router";

const router = createRouter({
  history: createWebHistory(),
  routes: [
    {
      path: "/",
      redirect: "/chat",
    },
    {
      path: "/chat",
      name: "chat",
      component: () => import("@/views/ChatView.vue"),
      meta: { title: "智能诊断对话台" },
    },
    {
      path: "/devices",
      name: "devices",
      component: () => import("@/views/DevicesView.vue"),
      meta: { title: "设备台账与工单" },
    },
    {
      path: "/approvals",
      name: "approvals",
      component: () => import("@/views/ApprovalsView.vue"),
      meta: { title: "高危审批中心" },
    },
    {
      path: "/memories",
      name: "memories",
      component: () => import("@/views/MemoriesView.vue"),
      meta: { title: "长期记忆与隐私治理" },
    },
    {
      path: "/audit",
      name: "audit",
      component: () => import("@/views/AuditView.vue"),
      meta: { title: "全链路安全审计" },
    },
  ],
});

export default router;
