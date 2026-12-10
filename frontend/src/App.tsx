/** 应用外壳：黑色工具轨 + 单栏工作区，窄屏使用抽屉导航。 */

import { lazy, Suspense, useEffect, useState } from "react";
import { Link, Navigate, NavLink, Route, Routes, useLocation } from "react-router-dom";
import * as DialogPrimitive from "@radix-ui/react-dialog";
import { Menu, X } from "lucide-react";
import WorkbenchPage from "./pages/WorkbenchPage";
import { Button } from "@/components/ui/button";
import { Spinner } from "./components/States";
import { AppRail } from "./components/AppRail";
import { BrandMark } from "./components/BrandMark";
import { ThemeToggle } from "./components/ThemeToggle";
import {
  isNavActive,
  navGroups,
  settingsNav,
} from "./components/AppNav";
import { applyTheme, readTheme, type Theme } from "./lib/theme";
import { useTaskCompletionRefresh } from "./lib/useTaskCompletionRefresh";
import TranslationTaskNotifier from "./components/translation/TaskNotifier";
import TranslationToaster from "./components/translation/Toaster";

// 报告详情依赖 markdown 渲染，按需加载避免拖大首屏包体
const TasksPage = lazy(() => import("./pages/TasksPage"));
const SettingsPage = lazy(() => import("./pages/SettingsPage"));
const ReportsPage = lazy(() => import("./pages/ReportsPage"));
const TrendingPage = lazy(() => import("./pages/TrendingPage"));
const LibraryPage = lazy(() => import("./pages/LibraryPage"));
const VideoPage = lazy(() => import("./pages/VideoPage"));
const ProjectPage = lazy(() => import("./pages/ProjectPage"));
const ReviewPage = lazy(() => import("./pages/ReviewPage"));
const TranslationProjectsPage = lazy(() => import("./pages/translation/ProjectsPage"));
const TranslationProjectPage = lazy(() => import("./pages/translation/ProjectPage"));
const TranslationTasksPage = lazy(() => import("./pages/translation/TasksPage"));
const TranslationKnowledgeOverviewPage = lazy(
  () => import("./pages/translation/KnowledgeOverviewPage"),
);
const TranslationKnowledgePage = lazy(() => import("./pages/translation/KnowledgePage"));

function mobileNavClass(active: boolean) {
  const base =
    "flex items-center gap-3 rounded-lg px-3 py-2.5 text-sm transition-colors focus-visible:ring-2 focus-visible:ring-(--color-accent)/35 focus-visible:outline-none";
  return active
    ? `${base} bg-(--color-accent-soft) font-medium text-(--color-accent-strong)`
    : `${base} text-(--color-muted) hover:bg-(--color-panel) hover:text-(--color-text)`;
}

export default function App() {
  useTaskCompletionRefresh();
  const [theme, setTheme] = useState<Theme>(readTheme);
  const [mobileOpen, setMobileOpen] = useState(false);
  const location = useLocation();
  const inReview = /^\/tasks\/\d+\/review\/?$/.test(location.pathname);
  const toggleTheme = () =>
    setTheme((current) => (current === "dark" ? "light" : "dark"));

  useEffect(() => {
    applyTheme(theme);
  }, [theme]);

  useEffect(() => {
    // 浏览器前进/后退不经过导航点击，仍需在路由变化时收起抽屉
    // oxlint-disable-next-line react/set-state-in-effect
    setMobileOpen(false);
  }, [location.pathname]);

  return (
    <div className="flex h-full bg-(--color-bg)">
      <AppRail theme={theme} onToggleTheme={toggleTheme} />

      <div className="flex min-w-0 flex-1 flex-col">
        {!inReview && (
          <header className="flex h-12 shrink-0 items-center gap-2 border-b border-(--color-border) bg-(--color-surface) px-3 lg:hidden">
            <Button
              type="button"
              variant="ghost"
              size="icon-sm"
              onClick={() => setMobileOpen(true)}
              aria-label="打开导航"
            >
              <Menu />
            </Button>
            <Link
              to="/"
              className="flex items-center gap-2 rounded-md focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:outline-none"
            >
              <BrandMark size={20} />
              <span className="text-[15px] font-semibold tracking-tight">DramaTools</span>
            </Link>
            <div className="ml-auto">
              <ThemeToggle theme={theme} onToggle={toggleTheme} />
            </div>
          </header>
        )}

        <main className="min-h-0 min-w-0 flex-1 overflow-hidden">
          <Suspense
            fallback={
              <div className="flex h-full items-center justify-center gap-2 text-sm text-(--color-muted)">
                <Spinner />
                加载中
              </div>
            }
          >
            <Routes>
              <Route path="/" element={<WorkbenchPage />} />
              <Route path="/videos/:id" element={<VideoPage />} />
              <Route path="/projects/:id" element={<ProjectPage />} />
              <Route path="/tasks" element={<TasksPage />} />
              <Route path="/tasks/:id/review" element={<ReviewPage />} />
              {/* 任务详情已并入项目/视频页，旧链接统一回任务列表 */}
              <Route path="/tasks/:id" element={<Navigate to="/tasks" replace />} />
              <Route path="/trending" element={<TrendingPage />} />
              <Route path="/reports" element={<ReportsPage />} />
              <Route path="/reports/:showId" element={<ReportsPage />} />
              <Route path="/library" element={<LibraryPage />} />
              <Route path="/library/:showId" element={<LibraryPage />} />
              <Route path="/translation" element={<TranslationProjectsPage />} />
              <Route path="/translation/projects/:id" element={<TranslationProjectPage />} />
              <Route path="/translation/tasks" element={<TranslationTasksPage />} />
              <Route
                path="/translation/knowledge"
                element={<TranslationKnowledgeOverviewPage />}
              />
              <Route
                path="/translation/knowledge/:projectId"
                element={<TranslationKnowledgePage />}
              />
              <Route path="/settings" element={<SettingsPage />} />
              <Route
                path="*"
                element={
                  <div className="flex h-full flex-col items-center justify-center gap-3 text-sm text-(--color-muted)">
                    <p>页面不存在</p>
                    <Button variant="outline" asChild>
                      <NavLink to="/">返回工作台</NavLink>
                    </Button>
                  </div>
                }
              />
            </Routes>
          </Suspense>
        </main>
      </div>

      <DialogPrimitive.Root open={mobileOpen} onOpenChange={setMobileOpen}>
        <DialogPrimitive.Portal>
          <DialogPrimitive.Overlay className="fixed inset-0 z-50 bg-black/30 backdrop-blur-[1px] data-open:animate-in data-open:fade-in-0 data-closed:animate-out data-closed:fade-out-0 dark:bg-black/60" />
          <DialogPrimitive.Content className="fixed inset-y-0 left-0 z-50 flex w-72 flex-col border-r border-(--color-border) bg-(--color-surface) shadow-2xl outline-none data-open:animate-in data-open:slide-in-from-left data-open:duration-200 data-closed:animate-out data-closed:slide-out-to-left data-closed:duration-150">
            <DialogPrimitive.Title className="sr-only">导航</DialogPrimitive.Title>
            <DialogPrimitive.Description className="sr-only">
              DramaTools 主导航
            </DialogPrimitive.Description>
            <div className="flex shrink-0 items-center justify-between border-b border-(--color-border) px-4 py-3">
              <Link to="/" className="flex items-center gap-2">
                <BrandMark size={20} />
                <span className="text-[15px] font-semibold tracking-tight">DramaTools</span>
              </Link>
              <DialogPrimitive.Close asChild>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-sm"
                  aria-label="关闭导航"
                >
                  <X />
                </Button>
              </DialogPrimitive.Close>
            </div>

            <nav className="flex-1 overflow-y-auto p-3">
              {navGroups.map((group, groupIndex) => (
                <div
                  key={group.label ?? `group-${groupIndex}`}
                  className={
                    groupIndex === 0
                      ? "space-y-1"
                      : "mt-4 space-y-1 border-t border-(--color-border) pt-3"
                  }
                >
                  {group.label && (
                    <p className="px-3 pb-1 text-[11px] font-medium tracking-wide text-(--color-muted)">
                      {group.label}
                    </p>
                  )}
                  {group.items.map((item) => {
                    const Icon = item.icon;
                    const active = isNavActive(location.pathname, item.to);
                    return (
                      <Link
                        key={item.to}
                        to={item.to}
                        aria-current={active ? "page" : undefined}
                        className={mobileNavClass(active)}
                      >
                        <Icon size={17} aria-hidden="true" />
                        {item.label}
                      </Link>
                    );
                  })}
                </div>
              ))}
              <div className="mt-4 border-t border-(--color-border) pt-3">
                <Link
                  to={settingsNav.to}
                  aria-current={
                    isNavActive(location.pathname, settingsNav.to) ? "page" : undefined
                  }
                  className={mobileNavClass(
                    isNavActive(location.pathname, settingsNav.to),
                  )}
                >
                  {(() => {
                    const Icon = settingsNav.icon;
                    return <Icon size={17} aria-hidden="true" />;
                  })()}
                  设置
                </Link>
              </div>
            </nav>

            <div className="flex shrink-0 items-center justify-between border-t border-(--color-border) px-4 py-3">
              <span className="flex items-center gap-2 text-[11px] text-(--color-muted)">
                <span className="size-1.5 rounded-full bg-(--color-success)" aria-hidden="true" />
                本地工作区
              </span>
              <ThemeToggle theme={theme} onToggle={toggleTheme} />
            </div>
          </DialogPrimitive.Content>
        </DialogPrimitive.Portal>
      </DialogPrimitive.Root>

      <TranslationTaskNotifier />
      <TranslationToaster />
    </div>
  );
}
