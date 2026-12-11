import { Link, useLocation } from "react-router-dom";
import { cn } from "@/lib/utils";
import { modeForPath, readLastMode } from "@/lib/mode";
import { BrandMark } from "./BrandMark";
import { ThemeToggle } from "./ThemeToggle";
import {
  isNavActive,
  MODES,
  settingsNav,
  type NavItem,
} from "./AppNav";
import type { Theme } from "../lib/theme";

function SidebarLink({
  item,
  active,
  onClick,
}: {
  item: NavItem;
  active: boolean;
  onClick?: () => void;
}) {
  const Icon = item.icon;
  return (
    <Link
      to={item.to}
      onClick={onClick}
      aria-current={active ? "page" : undefined}
      className={cn(
        "flex items-center gap-3 rounded-lg px-3 py-2 text-sm transition-colors focus-visible:ring-2 focus-visible:ring-(--color-accent)/35 focus-visible:outline-none",
        active
          ? "bg-(--color-accent-soft) font-medium text-(--color-accent-strong)"
          : "text-(--color-muted) hover:bg-(--color-panel) hover:text-(--color-text)",
      )}
    >
      <Icon size={17} aria-hidden="true" />
      {item.label}
    </Link>
  );
}

/** 抽屉导航内容：仅移动端使用；模式切换在顶部横向栏，这里只放品牌、导航与设置。 */
export function AppSidebarContent({
  theme,
  onToggleTheme,
  onNavigate,
}: {
  theme: Theme;
  onToggleTheme: () => void;
  onNavigate?: () => void;
}) {
  const { pathname } = useLocation();
  // 全局页面（如设置）保持上次模式，避免高亮在无关页面跳变
  const mode = modeForPath(pathname) ?? readLastMode();
  const activeMode = MODES.find((m) => m.id === mode) ?? MODES[0];

  return (
    <>
      <div className="flex shrink-0 items-center gap-2.5 px-4 pt-4 pb-3">
        <Link
          to={activeMode.home}
          className="flex items-center gap-2.5 rounded-md focus-visible:ring-2 focus-visible:ring-(--color-accent)/35 focus-visible:outline-none"
          aria-label={`DramaTools · ${activeMode.label}模式`}
        >
          <BrandMark size={22} />
          <span className="text-[15px] font-semibold tracking-tight">DramaTools</span>
        </Link>
      </div>

      <div className="mx-3 mb-1.5 h-px shrink-0 bg-(--color-border)" aria-hidden="true" />

      <nav
        aria-label={`${activeMode.label}模式导航`}
        className="min-h-0 flex-1 space-y-1 overflow-y-auto px-3 py-3"
      >
        {activeMode.nav.map((item) => (
          <SidebarLink
            key={item.to}
            item={item}
            active={isNavActive(pathname, item.to)}
            onClick={onNavigate}
          />
        ))}
      </nav>

      <div className="shrink-0 px-3 pb-2">
        <div className="space-y-1 border-t border-(--color-border) pt-3">
          <SidebarLink
            item={settingsNav}
            active={isNavActive(pathname, settingsNav.to)}
            onClick={onNavigate}
          />
        </div>
      </div>

      <div className="flex shrink-0 items-center justify-between border-t border-(--color-border) px-4 py-2.5">
        <span className="flex items-center gap-2 text-[11px] text-(--color-muted)">
          <span className="size-1.5 rounded-full bg-(--color-success)" aria-hidden="true" />
          本地工作区
        </span>
        <ThemeToggle theme={theme} onToggle={onToggleTheme} />
      </div>
    </>
  );
}
