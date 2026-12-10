import { useState } from "react";
import { Link, useLocation } from "react-router-dom";
import { Check } from "lucide-react";
import { cn } from "@/lib/utils";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { BrandMark } from "./BrandMark";
import { ThemeToggle } from "./ThemeToggle";
import {
  isNavActive,
  MODES,
  settingsNav,
  type NavItem,
} from "./AppNav";
import { modeForPath, readLastMode, useModeSwitch } from "@/lib/mode";
import type { Theme } from "../lib/theme";

function RailLink({ item, active }: { item: NavItem; active: boolean }) {
  const Icon = item.icon;
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Link
          to={item.to}
          aria-label={item.label}
          aria-current={active ? "page" : undefined}
          className={cn(
            "flex size-9 items-center justify-center rounded-lg transition-colors focus-visible:ring-2 focus-visible:ring-(--color-rail-active)/50 focus-visible:outline-none",
            active
              ? "bg-(--color-accent)/20 text-(--color-rail-active)"
              : "text-(--color-rail-muted) hover:bg-(--color-rail-hover) hover:text-(--color-rail-hover-foreground)",
          )}
        >
          <Icon size={16} strokeWidth={1.8} />
        </Link>
      </TooltipTrigger>
      <TooltipContent side="right">{item.label}</TooltipContent>
    </Tooltip>
  );
}

/** 56px 图标轨：模式按钮即切换器（点击弹出模式选项），功能按钮平铺并随模式切换；主题在上、设置置底。 */
export function AppRail({
  theme,
  onToggleTheme,
}: {
  theme: Theme;
  onToggleTheme: () => void;
}) {
  const { pathname } = useLocation();
  // 全局页面（如设置）保持上次模式，避免高亮在无关页面跳变
  const mode = modeForPath(pathname) ?? readLastMode();
  const activeMode = MODES.find((m) => m.id === mode) ?? MODES[0];
  const ActiveModeIcon = activeMode.icon;
  // 菜单展开时挂起 tooltip，避免「切换模式」提示与右侧菜单重叠
  const [menuOpen, setMenuOpen] = useState(false);

  const { switchMode } = useModeSwitch();

  return (
    <nav
      aria-label="主导航"
      className="hidden w-14 shrink-0 flex-col items-center border-r border-(--color-rail-border) bg-(--color-rail) py-3 lg:flex"
    >
      <Link
        to={activeMode.home}
        aria-label="DramaTools 工作台"
        className="flex size-9 items-center justify-center rounded-[10px] transition-transform hover:scale-105 focus-visible:ring-2 focus-visible:ring-(--color-rail-active)/60 focus-visible:outline-none"
      >
        <BrandMark size={22} />
      </Link>

      <div className="mt-6 flex w-full flex-col items-center gap-1">
        <DropdownMenu onOpenChange={setMenuOpen}>
          <Tooltip open={menuOpen ? false : undefined}>
            <TooltipTrigger asChild>
              <DropdownMenuTrigger asChild>
                <button
                  type="button"
                  aria-label={`切换模式，当前${activeMode.label}`}
                  className="flex size-10 items-center justify-center rounded-lg text-(--color-rail-active) transition-colors hover:bg-(--color-rail-hover) focus-visible:ring-2 focus-visible:ring-(--color-rail-active)/50 focus-visible:outline-none"
                >
                  <ActiveModeIcon size={18} strokeWidth={1.8} />
                </button>
              </DropdownMenuTrigger>
            </TooltipTrigger>
            <TooltipContent side="right">切换模式</TooltipContent>
          </Tooltip>
          <DropdownMenuContent side="right" align="start">
            {MODES.map((m) => {
              const Icon = m.icon;
              const current = m.id === mode;
              return (
                <DropdownMenuItem
                  key={m.id}
                  onSelect={() => {
                    if (m.id !== mode) switchMode(m.id);
                  }}
                  className={cn(current && "font-medium text-(--color-accent-strong)")}
                >
                  <Icon size={15} strokeWidth={1.8} />
                  {m.label}
                  {current && (
                    <Check size={14} className="ml-auto" aria-hidden="true" />
                  )}
                </DropdownMenuItem>
              );
            })}
          </DropdownMenuContent>
        </DropdownMenu>

        {activeMode.nav.map((item) => (
          <RailLink
            key={item.to}
            item={item}
            active={isNavActive(pathname, item.to)}
          />
        ))}
      </div>

      <div className="mt-auto flex flex-col items-center gap-1.5">
        <span className="mb-1 h-px w-6 bg-(--color-rail-border)" aria-hidden="true" />
        <Tooltip>
          <TooltipTrigger asChild>
            <span>
              <ThemeToggle
                theme={theme}
                onToggle={onToggleTheme}
                rail
                className="size-9"
              />
            </span>
          </TooltipTrigger>
          <TooltipContent side="right">
            {theme === "dark" ? "切换到浅色主题" : "切换到深色主题"}
          </TooltipContent>
        </Tooltip>
        <RailLink
          item={settingsNav}
          active={isNavActive(pathname, settingsNav.to)}
        />
      </div>
    </nav>
  );
}
