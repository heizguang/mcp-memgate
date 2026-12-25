import { getApiUrl } from "./http";
import type { SSEEventPayload } from "@/types";

export interface StreamChatParams {
  session_id: string;
  message: string;
  device_code?: string | null;
  signal?: AbortSignal;
  onEvent: (event: SSEEventPayload) => void;
}

/**
 * 基于原生 Fetch ReadableStream 的 SSE 流式对话客户端（前后端分离无缓冲逐帧解析）。
 */
export async function streamChat({
  session_id,
  message,
  device_code,
  signal,
  onEvent,
}: StreamChatParams): Promise<void> {
  const token = localStorage.getItem("memgate_token");
  const resp = await fetch(getApiUrl("/api/v1/chat/stream"), {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
    body: JSON.stringify({
      session_id,
      message,
      device_code: device_code?.trim() || null,
    }),
    signal,
  });

  if (!resp.ok) {
    let errMsg = `HTTP ${resp.status}`;
    try {
      const data = await resp.json();
      errMsg = data?.detail || data?.message || errMsg;
    } catch {
      errMsg = (await resp.text()) || errMsg;
    }
    throw new Error(errMsg);
  }

  if (!resp.body) {
    throw new Error("服务端未返回可读 SSE 流");
  }

  const reader = resp.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });

    const frames = buffer.split("\n\n");
    buffer = frames.pop() || "";

    for (const frame of frames) {
      const dataLine = frame
        .split("\n")
        .map((l) => l.trim())
        .find((l) => l.startsWith("data:"));
      if (!dataLine) continue;
      const rawJson = dataLine.slice(5).trim();
      if (!rawJson) continue;
      try {
        const parsed = JSON.parse(rawJson) as SSEEventPayload;
        onEvent(parsed);
      } catch {
        // 忽略偶发非 JSON 注释帧
      }
    }
  }
}
