import { useEffect, useRef, useState, type CSSProperties, type FormEvent } from "react";
import { useNavigate } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { invoke, isTauri } from "@tauri-apps/api/core";
import {
  Bell,
  FileCheck2,
  Flame,
  FolderKanban,
  HardDrive,
  Library,
  Search,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { ErrorNotice } from "@/components/States";
import {
  isActiveTask,
  isAwaitingTaskReview,
  useTasks,
} from "../api/tasks";
import { useCreateProject, useProjects } from "../api/projects";
import { useShows } from "../api/reports";
import { useTrendingDramas } from "../api/trending";
import { getJson } from "../api/client";
import { errorMessage } from "../lib/format";
import {
  dismissNotifications,
  readDismissedNotifications,
  readUpdateNotice,
} from "../lib/notifications";
import { APP_VERSION } from "../lib/version";
import { cn } from "@/lib/utils";
import {
  LightTable,
  type WorkbenchFocus,
} from "../components/workbench/LightTable";
import {
  WorkbenchCard,
  type CardTone,
} from "../components/workbench/WorkbenchCard";
import {
  WorkbenchDrawer,
  type DrawerKind,
} from "../components/workbench/WorkbenchDrawer";
import { ArchivedProjectsDialog } from "../components/workbench/ArchivedProjectsDialog";
import { LibraryDrawer } from "../components/workbench/LibraryDrawer";
import { TrendingDrawer } from "../components/workbench/TrendingDrawer";
import { MonitorFrame } from "../components/workbench/MonitorFrame";
import { CommandPalette } from "../components/workbench/CommandPalette";
import {
  PROJECT_LABEL,
  buildNotifications,
  buildReviewItems,
  latestTaskForProject,
  shortTime,
} from "../components/workbench/workbench-data";

interface CardDef {
  key: string;
  label: string;
  icon: typeof FileCheck2;
  count?: number;
  detail: string;
  meta: string;
  tone: CardTone;
  onClick?: () => void;
  to?: string;
}

interface StorageStatus {
  active_path: string;
  pending_path: string | null;
  error: string | null;
}

export default function WorkbenchPage() {
  const navigate = useNavigate();
  const projectsQuery = useProjects();
  const tasksQuery = useTasks();
  const approvedQuery = useShows();
  const pendingQuery = useShows("", "pending");
  const trendingQuery = useTrendingDramas();
  const storageQuery = useQuery({
    queryKey: ["settings", "storage"],
    queryFn: () => getJson<StorageStatus>("/settings/storage"),
    staleTime: 30_000,
  });
  const createProject = useCreateProject();

  const [createOpen, setCreateOpen] = useState(false);
  const [projectTitle, setProjectTitle] = useState("");
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [drawer, setDrawer] = useState<DrawerKind | null>(null);
  const [libraryOpen, setLibraryOpen] = useState(false);
  const [trendingOpen, setTrendingOpen] = useState(false);
  const [archivedOpen, setArchivedOpen] = useState(false);
  const [selectedRunId, setSelectedRunId] = useState<number | null>(null);
  const [selectedReviewId, setSelectedReviewId] = useState<string | null>(null);
  const sceneRef = useRef<HTMLDivElement | null>(null);
  const [dismissed, setDismissed] = useState<Set<string>>(() =>
    readDismissedNotifications(),
  );
  const [updateNotice] = useState(() => readUpdateNotice());

  const projects = projectsQuery.data ?? [];
  const tasks = tasksQuery.data ?? [];
  const approved = approvedQuery.data ?? [];
  const pending = pendingQuery.data ?? [];
  const trending = trendingQuery.data?.items ?? [];
  const topTrending = trending[0];
  const sortedProjects = [...projects].sort((a, b) =>
    b.created_at.localeCompare(a.created_at),
  );

  const activeRuns = tasks
    .filter(
      (task) => !task.archived && isActiveTask(task) && !isAwaitingTaskReview(task),
    )
    .sort((a, b) => b.created_at.localeCompare(a.created_at));
  const reviewItems = buildReviewItems(tasks, pending);
  const reviewCount = reviewItems.length;
  const storageStatus = storageQuery.data;
  const notifications = buildNotifications(tasks, approved, pending, projects, {
    storage: storageStatus
      ? { error: storageStatus.error, pendingPath: storageStatus.pending_path }
      : undefined,
    // 已经运行到提醒中的版本后，旧更新提醒不再出现
    update:
      updateNotice && updateNotice.version !== APP_VERSION
        ? updateNotice
        : undefined,
  }).filter((event) => !dismissed.has(event.id));
  const totalEpisodes = projects.reduce(
    (sum, project) => sum + project.video_count,
    0,
  );
  const selectedRun =
    activeRuns.find((task) => task.id === selectedRunId) ?? activeRuns[0] ?? null;
  const selectedReview =
    reviewItems.find((item) => item.id === selectedReviewId) ?? reviewItems[0];
  const latestProject = sortedProjects[0] ?? null;

  const loading =
    projectsQuery.isPending ||
    tasksQuery.isPending ||
    approvedQuery.isPending ||
    pendingQuery.isPending;
  const error =
    projectsQuery.error ??
    tasksQuery.error ??
    approvedQuery.error ??
    pendingQuery.error;

  let focus: WorkbenchFocus | null = null;
  if (!loading) {
    if (selectedRun) {
      focus = { kind: "run", task: selectedRun, runs: activeRuns };
    } else if (selectedReview) {
      focus = {
        kind: "review",
        review: selectedReview,
        items: reviewItems,
        count: reviewCount,
      };
    } else {
      focus = { kind: "idle", project: latestProject };
    }
  }

  const topReview = reviewItems[0];
  const topNotification = notifications[0];
  const latestProjectTask = latestProject
    ? latestTaskForProject(tasks, latestProject.id)
    : undefined;

  const cards: CardDef[] = [
    {
      key: "review",
      label: "待审核",
      icon: FileCheck2,
      count: reviewCount,
      detail: topReview?.title ?? "没有待审核项",
      meta: topReview
        ? `${topReview.meta} · ${shortTime(topReview.date)}`
        : "队列已清空",
      tone: "warning",
      onClick: () => setDrawer("review"),
    },
    {
      key: "projects",
      label: "项目",
      icon: FolderKanban,
      count: projects.length,
      detail: latestProject?.title ?? "还没有项目",
      meta: latestProject
        ? `${latestProject.video_count}/10 集 · ${latestProjectTask?.stage_label ?? PROJECT_LABEL[latestProject.status]}`
        : "新建一个项目开始",
      tone: "neutral",
      onClick: () => setDrawer("projects"),
    },
    {
      key: "library",
      label: "爆款库",
      icon: Library,
      count: approved.length,
      detail: approved[0]?.title ?? "爆款库还是空的",
      meta: approved[0]
        ? `已入库 · ${shortTime(approved[0].created_at)}`
        : "等待第一份报告",
      tone: "success",
      onClick: () => setLibraryOpen(true),
    },
    {
      key: "trending",
      label: "热播榜",
      icon: Flame,
      count: trending.length || undefined,
      detail: topTrending?.title ?? "本周热播趋势",
      meta: topTrending
        ? `#${topTrending.rank} · ${topTrending.plays_label} 播放`
        : "打开完整榜单",
      tone: "accent",
      onClick: () => setTrendingOpen(true),
    },
    {
      key: "activity",
      label: "消息提醒",
      icon: Bell,
      count: notifications.length,
      detail: topNotification?.label ?? "暂无消息",
      meta: topNotification
        ? `${topNotification.meta} · ${shortTime(topNotification.time)}`
        : "消息会汇总在这里",
      tone: "neutral",
      onClick: () => setDrawer("activity"),
    },
    {
      key: "system",
      label: "本机",
      icon: HardDrive,
      detail: "SQLite · 本机",
      meta: "模型、存储与版本",
      tone: "success",
      onClick: () => setDrawer("system"),
    },
  ];

  useEffect(() => {
    if (projectsQuery.isSuccess && isTauri()) {
      void invoke("mark_workbench_ready").catch(() => {});
    }
  }, [projectsQuery.isSuccess]);

  useEffect(() => {
    const handler = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        setPaletteOpen(true);
      }
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, []);

  const openCreate = () => {
    setDrawer(null);
    setLibraryOpen(false);
    setTrendingOpen(false);
    createProject.reset();
    setProjectTitle("");
    setCreateOpen(true);
  };

  const handleCreate = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const title = projectTitle.trim();
    if (!title || createProject.isPending) return;
    createProject.mutate(
      { title },
      {
        onSuccess: (project) => {
          setCreateOpen(false);
          setProjectTitle("");
          navigate(`/projects/${project.id}`);
        },
      },
    );
  };

  const retryAll = () => {
    void projectsQuery.refetch();
    void tasksQuery.refetch();
    void approvedQuery.refetch();
    void pendingQuery.refetch();
  };

  const clearNotifications = () => {
    setDismissed(dismissNotifications(notifications.map((event) => event.id)));
  };

  return (
    <div className="flex h-full min-h-0 flex-col">
      <header className="shrink-0 px-4 pt-4 pb-3 sm:px-6 lg:px-8">
        <div className="mx-auto flex w-full max-w-[1440px] flex-wrap items-center gap-x-4 gap-y-3">
          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-2.5">
              <h1 className="text-[20px] leading-none font-semibold tracking-[-0.02em] sm:text-[22px]">
                工作台
              </h1>
              <span className="flex items-center gap-1.5 text-[10px] text-(--color-muted)">
                <span
                  className="size-1.5 rounded-full bg-(--color-success)"
                  aria-hidden="true"
                />
                本地
              </span>
            </div>
            <p className="mt-1.5 flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-(--color-muted)">
              <span>{loading ? "—" : projects.length} 个项目</span>
              <span aria-hidden="true">·</span>
              <span>{loading ? "—" : totalEpisodes} 集素材</span>
              <span aria-hidden="true">·</span>
              <span>{loading ? "—" : activeRuns.length} 个进行中</span>
              <span aria-hidden="true">·</span>
              <span>{loading ? "—" : reviewCount} 项待审核</span>
            </p>
          </div>

          <div className="flex shrink-0 items-center gap-2">
            <button
              type="button"
              onClick={() => setPaletteOpen(true)}
              className="hidden h-8 w-56 items-center gap-2 rounded-lg border border-(--color-border) bg-(--color-surface) px-2.5 text-left text-[11px] text-(--color-muted) transition-colors hover:border-(--color-border-strong) hover:text-(--color-text) focus-visible:ring-2 focus-visible:ring-(--color-accent)/35 focus-visible:outline-none sm:flex"
            >
              <Search size={14} aria-hidden="true" />
              <span className="min-w-0 flex-1 truncate">搜索项目、报告、任务</span>
              <kbd className="rounded border border-(--color-border) bg-(--color-panel) px-1 py-0.5 font-mono text-[9px]">
                Ctrl K
              </kbd>
            </button>
            <Button
              type="button"
              variant="outline"
              size="icon-sm"
              onClick={() => setPaletteOpen(true)}
              aria-label="搜索工作区"
              className="sm:hidden"
            >
              <Search />
            </Button>
          </div>
        </div>
      </header>

      <div className="min-h-0 flex-1 overflow-y-auto xl:overflow-hidden">
        <div className="mx-auto flex w-full max-w-[1440px] flex-col px-4 py-2 pb-8 sm:px-6 lg:px-8 xl:h-full xl:pb-4">
          {error && (
            <ErrorNotice
              className="mb-3"
              message={errorMessage(error)}
              onRetry={retryAll}
            />
          )}

          {/* 桌面工作台：透视舞台内，灯台与工具卡组成一个随指针微转的 3D 场景 */}
          <div
            ref={sceneRef}
            className="relative hidden min-h-[600px] flex-1 [perspective:1100px] [perspective-origin:50%_25%] xl:block"
          >
            <div className="workbench-scene relative h-full w-full">
              <div
                className="absolute top-1/2 left-1/2 w-[min(46vw,600px)] -translate-x-1/2 -translate-y-1/2"
                style={{ "--pose-z": "26px", "--pose-rx": "10deg" } as CSSProperties}
              >
                <div className="animate-table-in">
                  <MonitorFrame>
                    <LightTable
                      focus={focus}
                      onSelectRun={setSelectedRunId}
                      onSelectReview={setSelectedReviewId}
                      onCreateProject={openCreate}
                    />
                  </MonitorFrame>
                </div>
              </div>

              {cards.map(({ key, ...card }, index) => {
                const positions = [
                  "top-[2%] left-[2%]",
                  "top-[2%] right-[2%]",
                  "top-[38%] left-[1%]",
                  "top-[38%] right-[1%]",
                  "bottom-[2%] left-[2%]",
                  "bottom-[2%] right-[2%]",
                ];
                // 环绕位姿：左右列朝中央灯台转 ±28°，上排后倾、下排前倾，
                // 面板像真实工作台上斜放的工具牌，hover 时转正浮起。
                // 光照方向与位姿配套：朝中央的一面受光，背面落暗角。
                const poses = [
                  { "--pose-rx": "14deg", "--pose-ry": "28deg", "--light-x": "88%", "--light-y": "0%", "--shade-dir": "bottom left" },
                  { "--pose-rx": "14deg", "--pose-ry": "-28deg", "--light-x": "12%", "--light-y": "0%", "--shade-dir": "bottom right" },
                  { "--pose-rx": "5deg", "--pose-ry": "28deg", "--light-x": "84%", "--light-y": "0%", "--shade-dir": "bottom left" },
                  { "--pose-rx": "5deg", "--pose-ry": "-28deg", "--light-x": "16%", "--light-y": "0%", "--shade-dir": "bottom right" },
                  { "--pose-rx": "-14deg", "--pose-ry": "28deg", "--light-x": "78%", "--light-y": "12%", "--shade-dir": "bottom left" },
                  { "--pose-rx": "-14deg", "--pose-ry": "-28deg", "--light-x": "22%", "--light-y": "12%", "--shade-dir": "bottom right" },
                ];
                return (
                  <div
                    key={key}
                    className={cn(
                      "absolute w-[220px] 2xl:w-[240px]",
                      positions[index],
                    )}
                    style={poses[index] as CSSProperties}
                  >
                    <span className="card-floor-shadow" aria-hidden="true" />
                    <div
                      className="animate-card-in"
                      style={{ animationDelay: `${40 + index * 45}ms` }}
                    >
                      <WorkbenchCard
                        {...card}
                        loading={loading}
                        beam={index % 2 === 0 ? "right" : "left"}
                      />
                    </div>
                  </div>
                );
              })}
            </div>
          </div>

          {/* 窄窗口：仍以灯台为先，工具卡在其后展开 */}
          <div className="grid gap-3 xl:hidden">
            <div className="min-w-0 sm:col-span-2">
              <div className="animate-table-in">
                <MonitorFrame>
                  <LightTable
                    focus={focus}
                    onSelectRun={setSelectedRunId}
                    onSelectReview={setSelectedReviewId}
                    onCreateProject={openCreate}
                  />
                </MonitorFrame>
              </div>
            </div>
            <div className="grid grid-cols-1 gap-3 sm:col-span-2 sm:grid-cols-2">
              {cards.map(({ key, ...card }, index) => (
                <div
                  key={key}
                  className="animate-card-in"
                  style={{ animationDelay: `${40 + index * 45}ms` }}
                >
                  <WorkbenchCard {...card} loading={loading} />
                </div>
              ))}
            </div>
          </div>
        </div>
      </div>

      <WorkbenchDrawer
        kind={drawer}
        onClose={() => setDrawer(null)}
        reviewItems={reviewItems}
        projects={projects}
        tasks={tasks}
        notifications={notifications}
        onClearNotifications={clearNotifications}
        running={activeRuns.length}
        reviewCount={reviewCount}
        loading={loading}
        onCreateProject={openCreate}
        onOpenArchived={() => setArchivedOpen(true)}
      />

      {archivedOpen && (
        <ArchivedProjectsDialog
          open
          onClose={() => setArchivedOpen(false)}
        />
      )}

      {libraryOpen && (
        <LibraryDrawer
          shows={approved}
          loading={approvedQuery.isPending}
          error={approvedQuery.error}
          onRetry={() => void approvedQuery.refetch()}
          onClose={() => setLibraryOpen(false)}
        />
      )}

      {trendingOpen && (
        <TrendingDrawer
          open={trendingOpen}
          onClose={() => setTrendingOpen(false)}
        />
      )}

      {paletteOpen && (
        <CommandPalette
          projects={projects}
          shows={approved}
          tasks={tasks}
          onCreateProject={() => {
            setPaletteOpen(false);
            openCreate();
          }}
          onClose={() => setPaletteOpen(false)}
        />
      )}

      <Dialog open={createOpen} onOpenChange={setCreateOpen}>
        <DialogContent className="sm:max-w-md">
          <form onSubmit={handleCreate}>
            <DialogHeader>
              <DialogTitle>新建项目</DialogTitle>
            </DialogHeader>
            <div className="py-4">
              <Input
                value={projectTitle}
                onChange={(event) => setProjectTitle(event.target.value)}
                placeholder="剧名"
                autoFocus
                maxLength={80}
                aria-label="项目名称"
              />
            </div>
            <DialogFooter>
              <Button
                type="button"
                variant="outline"
                onClick={() => setCreateOpen(false)}
              >
                取消
              </Button>
              <Button
                type="submit"
                variant="accent"
                disabled={!projectTitle.trim() || createProject.isPending}
              >
                {createProject.isPending ? "创建中" : "创建项目"}
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>
    </div>
  );
}
