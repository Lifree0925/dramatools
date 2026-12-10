import { Link, useLocation } from "react-router-dom";
import { cn } from "@/lib/utils";
import { modeForPath, readLastMode, useModeSwitch } from "@/lib/mode";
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

/** 侧边栏内容：桌面侧边栏与移动抽屉共用。 */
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
  // 全局页面（如设置）保持上次模式，避免切换器在无关页面跳变
  const mode = modeForPath(pathname) ?? readLastMode();
  const activeMode = MODES.find((m) => m.id === mode) ?? MODES[0];

  const { switchMode } = useModeSwitch(onNavigate);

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

      <div className="shrink-0 px-3">
        <div
          role="group"
          aria-label="工作模式"
          className="grid gap-1 rounded-xl bg-(--color-panel) p-1"
          style={{ gridTemplateColumns: `repeat(${MODES.length}, 1fr)` }}
        >
          {MODES.map((m) => {
            const active = m.id === mode;
            const Icon = m.icon;
            return (
              <button
                key={m.id}
                type="button"
                onClick={() => switchMode(m.id)}
                aria-pressed={active}
                title={`切换到${m.label}模式`}
                className={cn(
                  "flex items-center justify-center gap-1.5 rounded-[10px] px-2 py-1.5 text-[13px] transition-colors focus-visible:ring-2 focus-visible:ring-(--color-accent)/35 focus-visible:outline-none",
                  active
                    ? "bg-(--color-accent-soft) font-medium text-(--color-accent-strong)"
                    : "text-(--color-muted) hover:text-(--color-text)",
                )}
              >
                <Icon size={15} strokeWidth={1.9} aria-hidden="true" />
                {m.label}
              </button>
            );
          })}
        </div>
      </div>

      <div className="mx-3 mt-2.5 mb-1.5 h-px shrink-0 bg-(--color-border)" aria-hidden="true" />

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
