/** 报告下载：导出接口返回 base64；桌面端弹另存为对话框，浏览器模式走 Blob 下载。 */

import { invoke, isTauri } from "@tauri-apps/api/core";
import { getJson } from "../api/client";

export type ReportFormat = "md" | "txt" | "docx";

interface ReportExport {
  filename: string;
  content_base64: string;
}

const MIME_TYPES: Record<ReportFormat, string> = {
  md: "text/markdown;charset=utf-8",
  txt: "text/plain;charset=utf-8",
  docx: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
};

function reportFileName(title: string, format: ReportFormat) {
  // 控制字符无法出现在 Windows 文件名里，先替换再处理保留字符
  const sanitized = [...title]
    .map((char) => (char.charCodeAt(0) < 32 ? " " : char))
    .join("");
  const base = sanitized
    // Windows 文件名不允许这些字符，直接替换避免下载失败
    .replace(/[\\/:*?"<>|]/g, " ")
    .replace(/\s+/g, " ")
    .trim()
    .replace(/[. ]+$/g, "")
    .slice(0, 120)
    .trim();
  return `${base || "拆解报告"}.${format}`;
}

function base64ToBytes(base64: string) {
  const binary = atob(base64);
  const bytes = new Uint8Array(binary.length);
  for (let index = 0; index < binary.length; index += 1) {
    bytes[index] = binary.charCodeAt(index);
  }
  return bytes;
}

export async function downloadShowReport(
  showId: number,
  fallbackTitle: string,
  format: ReportFormat = "md",
): Promise<string | null> {
  const exported = await getJson<ReportExport>(
    `/shows/${showId}/export/${format}`,
  );
  const fileName = exported.filename || reportFileName(fallbackTitle, format);

  if (isTauri()) {
    // Tauri 命令参数默认按 camelCase 接收 Rust 侧的 snake_case 字段
    const savedPath = await invoke<string | null>("save_file_base64", {
      defaultName: fileName,
      contentBase64: exported.content_base64,
    });
    // null 表示用户在另存为对话框里取消，静默返回交给调用方处理
    return savedPath ?? null;
  }

  const blob = new Blob([base64ToBytes(exported.content_base64)], {
    type: MIME_TYPES[format],
  });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = fileName;
  anchor.rel = "noopener";
  document.body.append(anchor);
  anchor.click();
  anchor.remove();
  // 立即 revoke 可能让部分 WebView 取消下载，等浏览器接管后再释放
  window.setTimeout(() => URL.revokeObjectURL(url), 0);
  return null;
}
