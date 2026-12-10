import { invoke, isTauri } from "@tauri-apps/api/core";
import { listen } from "@tauri-apps/api/event";

export const backendConnection = { origin: "", token: import.meta.env.VITE_AUTH_TOKEN as string | undefined };

export async function initializeBackend() {
  if (!isTauri()) return;
  const [port, token] = await invoke<[number, string]>("get_backend_config");
  backendConnection.origin = `http://127.0.0.1:${port}`;
  backendConnection.token = token;

  // 桌面壳在 sidecar 打印 READY 时推送事件；事件与轻量轮询双通道，任一先到即就绪
  let readyByEvent = false;
  const readyEvent = new Promise<void>((resolve) => {
    listen("backend-ready", () => {
      readyByEvent = true;
      resolve();
    }).catch(() => {});
  });

  // 首次解包或升级迁移可能超过普通查询的重试时间。
  const deadline = Date.now() + 30_000;
  while (Date.now() < deadline) {
    if (readyByEvent) return;
    try {
      const response = await fetch(`${backendConnection.origin}/api/ready`, {
        headers: { "x-auth-token": token },
        signal: AbortSignal.timeout(Math.min(1000, deadline - Date.now())),
      });
      // 401=鉴权层已就绪（token 由 refresh 自愈）；404=复用旧版残留后端，
      // 旧版没有 /api/ready 但业务接口可用，同样视为就绪
      if (response.ok || response.status === 401 || response.status === 404) return;
    } catch {
      // 服务监听端口之前，连接会被拒绝。
    }
    await Promise.race([readyEvent, new Promise((resolve) => setTimeout(resolve, 100))]);
  }
  // 超时必须显式失败：由 main.tsx 渲染「无法连接桌面后端」重试页，
  // 而不是带着失效令牌进入应用后满屏 401
  throw new Error("backend-start-timeout");
}

let refreshing: Promise<boolean> | null = null;

/** 后端重启后令牌会轮换；重新读取壳配置，幂等重放前调用。 */
export function refreshBackendToken(): Promise<boolean> {
  if (!isTauri()) return Promise.resolve(false);
  refreshing ??= invoke<[number, string]>("get_backend_config")
    .then(([port, token]) => {
      backendConnection.origin = `http://127.0.0.1:${port}`;
      backendConnection.token = token;
      return true;
    })
    .catch(() => false)
    .finally(() => {
      refreshing = null;
    });
  return refreshing;
}
