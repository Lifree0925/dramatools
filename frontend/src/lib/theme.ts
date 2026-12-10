import { isTauri } from "@tauri-apps/api/core";

export type Theme = "light" | "dark";

const STORAGE_KEY = "dramatools-theme";

export function readTheme(): Theme {
  try {
    return localStorage.getItem(STORAGE_KEY) === "dark" ? "dark" : "light";
  } catch {
    return "light";
  }
}

export function applyTheme(theme: Theme) {
  const root = document.documentElement;
  root.classList.toggle("dark", theme === "dark");
  root.style.colorScheme = theme;
  document
    .querySelector('meta[name="theme-color"]')
    ?.setAttribute("content", theme === "dark" ? "#0f0e12" : "#f5f4f7");
  try {
    localStorage.setItem(STORAGE_KEY, theme);
  } catch {
    // 隐私模式下 localStorage 可能不可写，主题仍应在本次会话生效
  }
  if (isTauri()) {
    // Windows 标题栏跟随应用主题；失败时保留系统默认，不影响内容区
    void import("@tauri-apps/api/window")
      .then(({ getCurrentWindow }) => getCurrentWindow().setTheme(theme))
      .catch(() => {});
  }
}
