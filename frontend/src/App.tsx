/** 应用外壳：顶部横向栏（模式切换 + 导航 + 主题/设置）+ 单栏工作区，窄屏使用抽屉导航。 */

import { lazy, Suspense, useEffect, useState } from "react";
import { Link, Navigate, NavLink, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import * as DialogPrimitive from "@radix-ui/react-dialog";
import { X } from "lucide-react";
// 首页也懒加载：它拖挂 react-markdown 与情绪图表链，不能进首屏入口 chunk
const WorkbenchPage = lazy(() => import("./pages/WorkbenchPage"));
import { Button } from "@/components/ui/button";
import { Spinner } from "./components/States";
import { AppSidebarContent } from "./components/AppSidebar";
import { AppTopBar } from "./components/AppTopBar";
import { BrandMark } from "./components/BrandMark";
// 搜索浮层只在唤起时才需要，不能拖进首屏入口 chunk
const GlobalCommandPalette = lazy(() => import("./components/GlobalCommandPalette"));
const LibraryReportsDialog = lazy(() => import("./components/reports/LibraryReportsDialog"));
import { applyTheme, readTheme, type Theme } from "./lib/theme";
import { modeForPath, readLastMode, writeLastMode } from "./lib/mode";
import { MODES } from "./components/AppNav";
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

/** 根路径只在应用启动时按持久化模式重定向一次；之后回到根路径一律渲染拆解首页。 */
function RootEntry() {
  const navigate = useNavigate();
  useEffect(() => {
    // sessionStorage 标记每个浏览器会话只判一次：StrictMode 双效应下第二次为 no-op，
    // 也避免每次访问根路径都读持久化模式导致浏览器后退陷入重定向循环
    if (sessionStorage.getItem("dt-root-boot-check") === null) {
      sessionStorage.setItem("dt-root-boot-check", "1");
      if (readLastMode() === "translation") {
        navigate("/translation", { replace: true });
      }
    }
  }, [navigate]);
  return <WorkbenchPage />;
}

export default function App() {
  useTaskCompletionRefresh();
  const [theme, setTheme] = useState<Theme>(readTheme);
  const [mobileOpen, setMobileOpen] = useState(false);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [reportsOpen, setReportsOpen] = useState(false);
  const location = useLocation();
  const inReview = /^\/tasks\/\d+\/review\/?$/.test(location.pathname);
  const toggleTheme = () =>
    setTheme((current) => (current === "dark" ? "light" : "dark"));

  useEffect(() => {
    // 全局搜索快捷键：浮层挂载在应用外壳，任何页面都能唤起
    const handler = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        setPaletteOpen(true);
      }
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, []);

  // 品牌 logo 一律回当前模式首页，避免在翻译模式点击时静默改写持久化模式
  const activeHome =
    MODES.find((m) => m.id === (modeForPath(location.pathname) ?? readLastMode()))
      ?.home ?? "/";

  useEffect(() => {
    applyTheme(theme);
  }, [theme]);

  useEffect(() => {
    // 模式随路由落盘：重启应用回到上次使用的工具；全局页面（如设置）不改写
    const mode = modeForPath(location.pathname);
    if (mode) writeLastMode(mode);
  }, [location.pathname]);

  useEffect(() => {
    // 浏览器前进/后退不经过导航点击，仍需在路由变化时收起抽屉
    // oxlint-disable-next-line react/set-state-in-effect
    setMobileOpen(false);
  }, [location.pathname]);

  return (
    <div className="flex h-full flex-col bg-(--color-bg)">
      {!inReview && (
        <AppTopBar
          theme={theme}
          onToggleTheme={toggleTheme}
          onOpenDrawer={() => setMobileOpen(true)}
          onOpenSearch={() => setPaletteOpen(true)}
          onOpenReports={() => setReportsOpen(true)}
        />
      )}

      {paletteOpen && (
        <Suspense fallback={null}>
          <GlobalCommandPalette onClose={() => setPaletteOpen(false)} />
        </Suspense>
      )}

      {reportsOpen && (
        <Suspense fallback={null}>
          <LibraryReportsDialog
            open={reportsOpen}
            onClose={() => setReportsOpen(false)}
          />
        </Suspense>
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
            <Route path="/" element={<RootEntry />} />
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
                    <NavLink to="/">返回首页</NavLink>
                  </Button>
                </div>
              }
            />
          </Routes>
        </Suspense>
      </main>

      <DialogPrimitive.Root open={mobileOpen} onOpenChange={setMobileOpen}>
        <DialogPrimitive.Portal>
          <DialogPrimitive.Overlay className="fixed inset-0 z-50 bg-black/30 backdrop-blur-[1px] data-open:animate-in data-open:fade-in-0 data-closed:animate-out data-closed:fade-out-0 dark:bg-black/60" />
          <DialogPrimitive.Content className="fixed inset-y-0 left-0 z-50 flex w-60 flex-col border-r border-(--color-border) bg-(--color-surface) shadow-2xl outline-none data-open:animate-in data-open:slide-in-from-left data-open:duration-200 data-closed:animate-out data-closed:slide-out-to-left data-closed:duration-150">
            <DialogPrimitive.Title className="sr-only">导航</DialogPrimitive.Title>
            <DialogPrimitive.Description className="sr-only">
              DramaTools 主导航
            </DialogPrimitive.Description>
            <div className="flex shrink-0 items-center justify-between border-b border-(--color-border) px-4 py-2.5">
              <Link to={activeHome} className="flex items-center gap-2">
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

            <AppSidebarContent
              theme={theme}
              onToggleTheme={toggleTheme}
              onNavigate={() => setMobileOpen(false)}
            />
          </DialogPrimitive.Content>
        </DialogPrimitive.Portal>
      </DialogPrimitive.Root>

      {/* 全局挂载：翻译任务常在用户停留在其他页面时完成/失败，漏掉通知等于白等 */}
      <TranslationTaskNotifier />
      <TranslationToaster />
    </div>
  );
}
