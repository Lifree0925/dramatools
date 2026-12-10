import { backendConnection, refreshBackendToken } from "../lib/backendConnection";

export class ApiError extends Error {
  readonly status: number;
  readonly detail?: unknown;

  constructor(message: string, status: number, detail?: unknown) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
  }
}

/** HTTP 状态码 → 全中文兜底提示（后端未返回可读 detail 时用）。 */
const STATUS_CN: Record<number, string> = {
  400: "请求参数有误",
  401: "未授权：会话令牌无效",
  403: "没有权限执行该操作",
  404: "请求的内容不存在",
  409: "操作冲突（可能存在进行中的任务）",
  422: "提交的数据格式不正确",
  429: "请求过于频繁，请稍后重试",
  500: "服务器内部错误",
};

function extractMessage(body: unknown, status: number): string {
  if (body && typeof body === "object") {
    const { error, detail } = body as { error?: unknown; detail?: unknown };
    if (typeof error === "string" && error.trim()) return error;
    if (typeof detail === "string" && detail.trim()) {
      if (status === 401 || detail === "unauthorized") {
        return "认证失败，请重启应用后重试";
      }
      return detail;
    }
    if (
      detail &&
      typeof detail === "object" &&
      typeof (detail as { message?: unknown }).message === "string" &&
      (detail as { message: string }).message.trim()
    ) {
      // 409 冲突等场景返回对象 detail（如 {task_id, message}），提取中文 message
      return (detail as { message: string }).message;
    }
    if (Array.isArray(detail)) {
      const messages = detail
        .map((item) =>
          item && typeof item === "object" && typeof (item as { msg?: unknown }).msg === "string"
            ? (item as { msg: string }).msg
            : null,
        )
        .filter((message): message is string => Boolean(message));
      if (messages.length > 0) return messages.join("；");
    }
  }
  // Vite 代理连不上后端时返回空响应体 502，这类网关错误统一提示检查后端
  if (status === 502 || status === 503 || status === 504) {
    return "无法连接本地服务，请确认后端已启动";
  }
  return STATUS_CN[status] ?? `请求失败（HTTP ${status}）`;
}

/** 统一请求入口：base 用于区分工作流 API 基座（/api 拆解、/api/v1 翻译）。 */
export async function requestApi<T>(
  path: string,
  init: RequestInit = {},
  base = "/api",
): Promise<T> {
  const headers = new Headers(init.headers);
  if (backendConnection.token) headers.set("x-auth-token", backendConnection.token);

  let response: Response;
  try {
    response = await fetch(`${backendConnection.origin}${base}${path}`, { ...init, headers });
  } catch {
    // fetch 仅在网络层失败时 reject；后端未启动时给出可操作的中文提示
    throw new ApiError("无法连接本地服务，请确认后端已启动", 0);
  }

  // 后端重启会轮换令牌：GET 幂等，刷新令牌后重放一次；写请求刷新后仍报 401
  if (response.status === 401 && (init.method ?? "GET") === "GET" && (await refreshBackendToken())) {
    const freshHeaders = new Headers(init.headers);
    if (backendConnection.token) freshHeaders.set("x-auth-token", backendConnection.token);
    try {
      response = await fetch(`${backendConnection.origin}${base}${path}`, { ...init, headers: freshHeaders });
    } catch {
      // 刷新与重放之间后端退出：同样收敛为统一 ApiError，不让原生 TypeError 穿透
      throw new ApiError("无法连接本地服务，请确认后端已启动", 0);
    }
  }

  if (!response.ok) {
    let body: unknown = null;
    try {
      body = await response.json();
    } catch {
      // 非 JSON 错误体按状态码兜底
    }
    const detail = body && typeof body === "object" && "detail" in body ? body.detail : undefined;
    throw new ApiError(extractMessage(body, response.status), response.status, detail);
  }

  if (response.status === 204) return undefined as T;
  return (await response.json()) as T;
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  return requestApi<T>(path, init, "/api");
}

export function getJson<T>(path: string): Promise<T> {
  return request<T>(path, { method: "GET" });
}

export function postJson<T>(path: string, body?: unknown): Promise<T> {
  const headers = new Headers();
  if (body !== undefined) headers.set("Content-Type", "application/json");
  return request<T>(path, {
    method: "POST",
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
  });
}

export function putJson<T>(path: string, body: unknown): Promise<T> {
  return request<T>(path, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
}

export function patchJson<T>(path: string, body?: unknown): Promise<T> {
  const headers = new Headers();
  if (body !== undefined) headers.set("Content-Type", "application/json");
  return request<T>(path, {
    method: "PATCH",
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
  });
}

export function deleteJson<T = void>(path: string): Promise<T> {
  return request<T>(path, { method: "DELETE" });
}

export function postForm<T>(path: string, formData: FormData): Promise<T> {
  // 不手动设置 Content-Type，交给浏览器生成 multipart boundary
  return request<T>(path, { method: "POST", body: formData });
}
