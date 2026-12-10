/** 翻译工作区 API 客户端：/api/v1 基座的薄包装，请求与错误处理统一走 client.ts。 */

import { requestApi } from "@/api/client";

export async function api<T>(path: string, init?: RequestInit): Promise<T> {
  // FormData 必须由浏览器自动生成 multipart boundary，禁止强制 JSON content-type
  const isFormData = typeof FormData !== "undefined" && init?.body instanceof FormData;
  const headers: Record<string, string> = isFormData
    ? {}
    : { "content-type": "application/json" };
  return requestApi<T>(path, { ...init, headers: { ...headers, ...init?.headers } }, "/api/v1");
}
