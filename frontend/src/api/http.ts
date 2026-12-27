import axios from "axios";

const API_BASE = (import.meta.env.VITE_API_BASE_URL || "").replace(/\/+$/, "");

export function getApiUrl(path: string): string {
  return `${API_BASE}${path}`;
}

export const http = axios.create({
  baseURL: API_BASE,
  timeout: 60000,
  headers: {
    "Content-Type": "application/json",
  },
});

http.interceptors.request.use((config) => {
  const token = localStorage.getItem("memgate_token");
  if (token) {
    config.headers.Authorization = `Bearer ${token}`;
  }
  return config;
});

http.interceptors.response.use(
  (response) => response,
  (error) => {
    const status = error?.response?.status;
    // 登录态失效时通知应用清理过期凭证并尝试静默恢复
    if (status === 401 && !String(error?.config?.url || "").includes("/api/v1/auth/login")) {
      window.dispatchEvent(new CustomEvent("memgate:unauthorized"));
    }
    const detail =
      error?.response?.data?.detail ||
      error?.response?.data?.message ||
      error?.message ||
      "请求服务端失败";
    return Promise.reject(new Error(typeof detail === "string" ? detail : JSON.stringify(detail)));
  }
);
