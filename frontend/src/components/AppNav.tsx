import {
  BookOpen,
  Clapperboard,
  Flame,
  FolderOpen,
  Languages,
  LayoutDashboard,
  Library,
  ListChecks,
  Settings,
  type LucideIcon,
} from "lucide-react";
import type { Mode } from "@/lib/mode";

export interface NavItem {
  to: string;
  label: string;
  icon: LucideIcon;
}

/** 每个工作流 = 一个模式：切换器列模式，侧边栏只展示当前模式的导航项。 */
export interface ModeDef {
  id: Mode;
  label: string;
  icon: LucideIcon;
  home: string;
  nav: NavItem[];
}

const decomposeNav: NavItem[] = [
  { to: "/", label: "工作台", icon: LayoutDashboard },
  { to: "/trending", label: "热播榜", icon: Flame },
  { to: "/library", label: "爆款库", icon: Library },
];

const translationNav: NavItem[] = [
  { to: "/translation", label: "项目", icon: FolderOpen },
  { to: "/translation/tasks", label: "任务", icon: ListChecks },
  { to: "/translation/knowledge", label: "术语库", icon: BookOpen },
];

export const MODES: ModeDef[] = [
  {
    id: "decompose",
    label: "拆解",
    icon: Clapperboard,
    home: "/",
    nav: decomposeNav,
  },
  {
    id: "translation",
    label: "翻译",
    icon: Languages,
    home: "/translation",
    nav: translationNav,
  },
];

export const settingsNav: NavItem = {
  to: "/settings",
  label: "设置",
  icon: Settings,
};

export function isNavActive(pathname: string, to: string): boolean {
  if (to === "/") {
    return (
      pathname === "/" ||
      /^\/(projects|videos|tasks)(\/|$)/.test(pathname)
    );
  }
  if (to === "/library") {
    return pathname.startsWith("/library") || pathname.startsWith("/reports");
  }
  if (to === "/translation") {
    return pathname === "/translation" || pathname.startsWith("/translation/projects");
  }
  return pathname.startsWith(to);
}
