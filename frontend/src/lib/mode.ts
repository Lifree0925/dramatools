/** 工作模式：每个工作流一个模式，模式持久化到本机，重启回到上次模式。 */

import { useNavigate } from "react-router-dom";

export type Mode = "decompose" | "translation";

const MODE_KEY = "dramatools-mode";

/** 路由推导模式；设置等全局页面返回 null，不改变当前模式。 */
export function modeForPath(pathname: string): Mode | null {
  if (pathname.startsWith("/translation")) return "translation";
  if (
    pathname === "/" ||
    /^\/(projects|videos|tasks|library|reports|trending)(\/|$)/.test(pathname)
  ) {
    return "decompose";
  }
  return null;
}

export function readLastMode(): Mode {
  try {
    const value = localStorage.getItem(MODE_KEY);
    return value === "translation" ? "translation" : "decompose";
  } catch {
    return "decompose";
  }
}

export function writeLastMode(mode: Mode) {
  try {
    localStorage.setItem(MODE_KEY, mode);
  } catch {
    // 隐私模式下不可写时，本次会话仍按当前路由推导模式
  }
}

export interface ModeSwitch {
  switchMode: (id: Mode) => void;
}

// 各模式首页（AppNav 的 MODES 也用同一约定，避免跨模块循环依赖所以在此内联）
const MODE_HOMES: Record<Mode, string> = {
  decompose: "/",
  translation: "/translation",
};

/** 模式切换的统一实现：先落盘再跳转，保证根路径重定向读到新选择。 */
export function useModeSwitch(onSwitched?: () => void): ModeSwitch {
  const navigate = useNavigate();
  const switchMode = (id: Mode) => {
    writeLastMode(id);
    navigate(MODE_HOMES[id]);
    onSwitched?.();
  };
  return { switchMode };
}
