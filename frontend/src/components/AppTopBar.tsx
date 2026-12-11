import { useEffect, useState, type MouseEvent } from "react";
import { Link, useLocation } from "react-router-dom";
import { Copy, FileCheck2, History, Menu, Minus, Plus, Search, Square, X } from "lucide-react";
import { isTauri } from "@tauri-apps/api/core";
import { getCurrentWindow } from "@tauri-apps/api/window";
import { cn } from "@/lib/utils";
import { modeForPath, readLastMode, useModeSwitch } from "@/lib/mode";
import { BrandMark } from "./BrandMark";
import { ThemeToggle } from "./ThemeToggle";
import { TrendingToolbar } from "./trending/TrendingToolbar";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { isNavActive, MODES, settingsNav, type NavItem } from "./AppNav";
import type { Theme } from "../lib/theme";

function TopLink({ item, active }: { item: NavItem; active: boolean }) {
  const Icon = item.icon;
  return (
    <Link
      to={item.to}
      aria-current={active ? "page" : undefined}
      className={cn(
        "flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-[13px] transition-colors focus-visible:ring-2 focus-visible:ring-(--color-accent)/35 focus-visible:outline-none",
        active
          ? "bg-(--color-accent-soft) font-medium text-(--color-accent-strong)"
          : "text-(--color-muted) hover:bg-(--color-panel) hover:text-(--color-text)",
      )}
    >
      <Icon size={15} strokeWidth={1.9} aria-hidden="true" />
      {item.label}
    </Link>
  );
}

function IconLinkButton({
  to,
  label,
  children,
}: {
  to: string;
  label: string;
  children: React.ReactNode;
}) {
  return (
    <Link
      to={to}
      aria-label={label}
      title={label}
      className="flex size-8 items-center justify-center rounded-lg text-(--color-muted) transition-colors hover:bg-(--color-panel) hover:text-(--color-text) focus-visible:ring-2 focus-visible:ring-(--color-accent)/35 focus-visible:outline-none"
    >
      {children}
    </Link>
  );
}

/** 无边框窗口下的标题栏控制：关闭走 CloseRequested 拦截 → 托盘驻留。 */
function WindowControls() {
  const [maximized, setMaximized] = useState(false);
  const appWindow = isTauri() ? getCurrentWindow() : null;

  useEffect(() => {
    if (!appWindow) return;
    let unlisten: (() => void) | undefined;
    appWindow.isMaximized().then(setMaximized).catch(() => {});
    void appWindow
      .onResized(() => {
        void appWindow.isMaximized().then(setMaximized).catch(() => {});
      })
      .then((stop) => {
        unlisten = stop;
      });
    return () => unlisten?.();
  }, [appWindow]);

  if (!appWindow) return null;
  return (
    <div className="flex items-center gap-0.5 pl-2">
      <button
        type="button"
        onClick={() => appWindow.minimize()}
        aria-label="最小化"
        className="flex size-7 items-center justify-center rounded-md text-(--color-muted) transition-colors hover:bg-(--color-panel) hover:text-(--color-text) focus-visible:ring-2 focus-visible:ring-(--color-accent)/35 focus-visible:outline-none"
      >
        <Minus size={15} />
      </button>
      <button
        type="button"
        onClick={() => appWindow.toggleMaximize()}
        aria-label={maximized ? "还原窗口" : "最大化"}
        className="flex size-7 items-center justify-center rounded-md text-(--color-muted) transition-colors hover:bg-(--color-panel) hover:text-(--color-text) focus-visible:ring-2 focus-visible:ring-(--color-accent)/35 focus-visible:outline-none"
      >
        {maximized ? <Copy size={13} /> : <Square size={13} />}
      </button>
      <button
        type="button"
        onClick={() => appWindow.close()}
        aria-label="关闭到托盘"
        className="flex size-7 items-center justify-center rounded-md text-(--color-muted) transition-colors hover:bg-(--color-danger-soft) hover:text-(--color-danger) focus-visible:ring-2 focus-visible:ring-(--color-accent)/35 focus-visible:outline-none"
      >
        <X size={15} />
      </button>
    </div>
  );
}

/** 顶部横向栏（兼无边框窗口标题栏）：logo、模式下拉切换、功能导航、搜索/页内操作/主题/设置/窗口控制。 */
export function AppTopBar({
  theme,
  onToggleTheme,
  onOpenDrawer,
  onOpenSearch,
  onOpenReports,
}: {
  theme: Theme;
  onToggleTheme: () => void;
  onOpenDrawer: () => void;
  onOpenSearch: () => void;
  onOpenReports: () => void;
}) {
  const { pathname } = useLocation();
  // 全局页面（如设置）保持上次模式，避免切换器在无关页面跳变
  const mode = modeForPath(pathname) ?? readLastMode();
  const activeMode = MODES.find((m) => m.id === mode) ?? MODES[0];
  const ActiveModeIcon = activeMode.icon;

  const { switchMode } = useModeSwitch();

  const onHeaderMouseDown = (event: MouseEvent<HTMLElement>) => {
    // 显式 startDragging：只在空白区域启动拖拽；交互元素与已处理的事件放行，
    // 否则拖拽会吞掉后续 click，顶栏按钮表现为「点了没反应」
    if (!isTauri() || event.button !== 0 || event.defaultPrevented) return;
    const target = event.target as Element | null;
    if (
      target?.closest(
        "button, a, input, select, textarea, label, [role='menuitem'], [role='option']",
      )
    ) {
      return;
    }
    void getCurrentWindow().startDragging();
  };

  return (
    <header
      onMouseDown={onHeaderMouseDown}
      className="flex h-12 shrink-0 items-center gap-1 border-b border-(--color-border) bg-(--color-surface) pr-2 pl-3"
    >
      <button
        type="button"
        onClick={onOpenDrawer}
        aria-label="打开导航"
        className="flex size-8 items-center justify-center rounded-lg text-(--color-muted) transition-colors hover:bg-(--color-panel) hover:text-(--color-text) focus-visible:ring-2 focus-visible:ring-(--color-accent)/35 focus-visible:outline-none lg:hidden"
      >
        <Menu size={18} />
      </button>

      <Link
        to={activeMode.home}
        aria-label="DramaTools 工作台"
        className="flex size-9 shrink-0 items-center justify-center rounded-[10px] transition-transform hover:scale-105 focus-visible:ring-2 focus-visible:ring-(--color-accent)/35 focus-visible:outline-none"
      >
        <BrandMark size={22} />
      </Link>

      {/* 模式切换：仅当前模式图标，点击展开下拉，展开框只列非当前模式 */}
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <button
            type="button"
            aria-label={`切换模式，当前${activeMode.label}`}
            className="flex size-8 items-center justify-center rounded-lg text-(--color-accent-strong) transition-colors hover:bg-(--color-panel) focus-visible:ring-2 focus-visible:ring-(--color-accent)/35 focus-visible:outline-none"
          >
            <ActiveModeIcon size={17} strokeWidth={1.8} />
          </button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align="start">
          {MODES.filter((m) => m.id !== mode).map((m) => {
            const Icon = m.icon;
            return (
              <DropdownMenuItem
                key={m.id}
                onClick={() => switchMode(m.id)}
              >
                <Icon size={15} strokeWidth={1.8} />
                {m.label}
              </DropdownMenuItem>
            );
          })}
        </DropdownMenuContent>
      </DropdownMenu>

      <nav
        aria-label={`${activeMode.label}模式导航`}
        className="hidden items-center gap-1 lg:flex"
      >
        {activeMode.nav.map((item) => (
          <TopLink
            key={item.to}
            item={item}
            active={isNavActive(pathname, item.to)}
          />
        ))}
      </nav>

      <div className="ml-auto flex items-center gap-1">
        {/* 模式专属操作常驻顶栏右侧，互不混入对方模式；点击经查询参数唤起页面浮层 */}
        {mode === "translation" && (
          <>
            <IconLinkButton to="/translation?create=1" label="创建项目">
              <Plus size={16} />
            </IconLinkButton>
            <IconLinkButton to="/translation/tasks?history=1" label="历史记录">
              <History size={16} />
            </IconLinkButton>
          </>
        )}
        {mode === "decompose" && (
          <>
            <TrendingToolbar />
            <button
              type="button"
              onClick={onOpenReports}
              aria-label="拆解报告"
              title="拆解报告"
              className="flex size-8 items-center justify-center rounded-lg text-(--color-muted) transition-colors hover:bg-(--color-panel) hover:text-(--color-text) focus-visible:ring-2 focus-visible:ring-(--color-accent)/35 focus-visible:outline-none"
            >
              <FileCheck2 size={16} />
            </button>
          </>
        )}
        <button
          type="button"
          onClick={onOpenSearch}
          aria-label="搜索工作区"
          title="搜索工作区"
          className="flex size-8 items-center justify-center rounded-lg text-(--color-muted) transition-colors hover:bg-(--color-panel) hover:text-(--color-text) focus-visible:ring-2 focus-visible:ring-(--color-accent)/35 focus-visible:outline-none"
        >
          <Search size={16} />
        </button>
        <ThemeToggle theme={theme} onToggle={onToggleTheme} />
        <Link
          to={settingsNav.to}
          aria-label="设置"
          title="设置"
          aria-current={isNavActive(pathname, settingsNav.to) ? "page" : undefined}
          className={cn(
            "flex size-8 items-center justify-center rounded-lg transition-colors focus-visible:ring-2 focus-visible:ring-(--color-accent)/35 focus-visible:outline-none",
            isNavActive(pathname, settingsNav.to)
              ? "bg-(--color-accent-soft) text-(--color-accent-strong)"
              : "text-(--color-muted) hover:bg-(--color-panel) hover:text-(--color-text)",
          )}
        >
          <settingsNav.icon size={16} aria-hidden="true" />
        </Link>
        <WindowControls />
      </div>
    </header>
  );
}
