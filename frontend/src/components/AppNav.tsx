import {
  BookOpen,
  Flame,
  FolderOpen,
  LayoutDashboard,
  Library,
  ListChecks,
  Settings,
  type LucideIcon,
} from "lucide-react";

export interface NavItem {
  to: string;
  label: string;
  icon: LucideIcon;
}

export interface NavGroup {
  label?: string;
  items: NavItem[];
}

const decomposeNav: NavItem[] = [
  { to: "/", label: "工作台", icon: LayoutDashboard },
  { to: "/library", label: "爆款库", icon: Library },
  { to: "/trending", label: "热播榜", icon: Flame },
];

export const translationNav: NavItem[] = [
  { to: "/translation", label: "项目", icon: FolderOpen },
  { to: "/translation/tasks", label: "任务", icon: ListChecks },
  { to: "/translation/knowledge", label: "术语库", icon: BookOpen },
];

/** 桌面工具轨平铺展示全部分组；移动抽屉用 navGroups 保留「翻译」分组标题。 */
export const primaryNav: NavItem[] = [...decomposeNav, ...translationNav];

export const navGroups: NavGroup[] = [
  { items: decomposeNav },
  { label: "翻译", items: translationNav },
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
