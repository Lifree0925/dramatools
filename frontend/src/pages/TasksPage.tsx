/** 工作台拆解记录及旧列表链接兼容。 */

import { useEffect, useState } from "react";
import { Link, Navigate, useSearchParams } from "react-router-dom";
import {
  Eye,
  FileText,
  ListChecks,
  RotateCw,
  X,
} from "lucide-react";
import {
  isActiveTask,
  isAwaitingTaskReview,
  useCancelTask,
  useRetryTask,
  useTasks,
  type Task,
  type TaskStage,
} from "../api/tasks";
import { useShows } from "../api/reports";
import { ShowListCard } from "../components/ShowViews";
import { Tag, type TagTone } from "../components/Tag";
import { EmptyState, ErrorNotice, ListSkeleton, Spinner } from "../components/States";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Progress } from "@/components/ui/progress";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { errorMessage, formatDateTime } from "../lib/format";

const FILTERS = [
  ["all", "全部"],
  ["running", "拆解中"],
  ["review", "待我审核"],
  ["reports", "已出报告"],
  ["archived", "已归档"],
] as const;

const ACTIVE_META: { tone: TagTone; bar: string } = {
  tone: "info",
  bar: "bg-(--color-info)",
};

const AWAITING_META: { tone: TagTone; bar: string } = {
  tone: "warning",
  bar: "bg-(--color-warning)",
};

const TERMINAL_META: Record<
  Extract<TaskStage, "done" | "failed" | "canceled">,
  { tone: TagTone; bar: string }
> = {
  done: { tone: "success", bar: "bg-(--color-success)" },
  failed: { tone: "danger", bar: "bg-(--color-danger)" },
  canceled: { tone: "neutral", bar: "bg-(--color-border-strong)" },
};

const DANGER_OUTLINE =
  "border-(--color-danger-border) text-(--color-danger) hover:bg-(--color-danger-soft) hover:text-(--color-danger)";

function stageMeta(stage: TaskStage) {
  if (stage === "awaiting_review" || stage === "awaiting_report_review") return AWAITING_META;
  if (stage === "done" || stage === "failed" || stage === "canceled") {
    return TERMINAL_META[stage];
  }
  return ACTIVE_META;
}

export default function TasksPage() {
  return <Navigate to="/" replace />;
}

export function WorkRuns({
  projectId,
  videoIds,
  hiddenTaskId,
  onSelectTask,
  onViewReport,
}: {
  projectId?: number;
  videoIds: readonly number[];
  hiddenTaskId?: number | null;
  onSelectTask?: (taskId: number) => void;
  onViewReport?: (showId: number) => void;
}) {
  const [params, setParams] = useSearchParams();
  const view = FILTERS.find(([value]) => value === params.get("view"))?.[0] ?? "all";
  const selectedTask = Number(params.get("task"));
  const archivedView = view === "archived";
  const tasksQuery = useTasks(archivedView);
  const reportsQuery = useShows();
  const reports = (view === "all" || view === "reports") ? (reportsQuery.data ?? []).filter(show =>
    show.project_id != null ? show.project_id === projectId
      : show.video_id != null && videoIds.includes(show.video_id)
  ) : [];
  const selectedTaskLoaded = tasksQuery.data?.some((task) => task.id === selectedTask);
  useEffect(() => {
    if (selectedTaskLoaded) document.getElementById(`run-${selectedTask}`)?.scrollIntoView({ block: "nearest" });
  }, [selectedTask, selectedTaskLoaded]);
  const tasks = [...(tasksQuery.data ?? [])].sort((a, b) => b.id - a.id);
  const groups = new Map<string, { title: string; tasks: Task[] }>();
  for (const task of tasks) {
    if (hiddenTaskId != null && task.id === hiddenTaskId) continue;
    const belongs = task.project_id != null
      ? task.project_id === projectId
      : task.video_id != null && videoIds.includes(task.video_id);
    if (!belongs) continue;
    if (view === "running" && (!isActiveTask(task) || isAwaitingTaskReview(task))) continue;
    if (view === "review" && !isAwaitingTaskReview(task)) continue;
    if (view === "reports" && (task.stage !== "done" || task.show_id == null)) continue;
    const key = task.project_id != null ? `project-${task.project_id}` : `video-${task.video_id ?? task.id}`;
    const title = task.project_id != null ? "整剧拆解" : task.video_title;
    const group = groups.get(key) ?? { title, tasks: [] };
    group.tasks.push(task);
    groups.set(key, group);
  }

  return (
    <section id="work-runs" className="mb-8 scroll-mt-4 space-y-3">
      <h2 className="text-sm font-medium">拆解记录</h2>
      <Tabs value={view} onValueChange={(value) => {
        const next = new URLSearchParams(params);
        next.set("view", value);
        next.delete("task");
        setParams(next, { replace: true });
      }}>
        <TabsList variant="line" className="max-w-full flex-wrap">
          {FILTERS.map(([value, label]) => <TabsTrigger key={value} value={value}>{label}</TabsTrigger>)}
        </TabsList>
      </Tabs>
      {tasksQuery.isPending || ((view === "all" || view === "reports") && reportsQuery.isPending) ? (
        <ListSkeleton rows={2} />
      ) : tasksQuery.isError ? (
        <ErrorNotice message={errorMessage(tasksQuery.error)} onRetry={() => void tasksQuery.refetch()} />
      ) : (view === "all" || view === "reports") && reportsQuery.isError ? (
        <ErrorNotice message={errorMessage(reportsQuery.error)} onRetry={() => void reportsQuery.refetch()} />
      ) : groups.size === 0 && reports.length === 0 ? (
        <EmptyState icon={ListChecks} title="暂无符合筛选条件的拆解记录" />
      ) : (
        <div className="space-y-4">
          {reports.map(show => (
            <ShowListCard
              key={show.id}
              show={show}
              to={`/reports/${show.id}`}
              onOpen={onViewReport ? () => onViewReport(show.id) : undefined}
            />
          ))}
          {[...groups].map(([key, group]) => (
            <section key={key} className="space-y-2">
              <h3 className="text-sm font-medium">{group.title}</h3>
              {group.tasks.map((task) => (
                <TaskRow
                  key={task.id}
                  task={task}
                  archivedView={archivedView}
                  selected={task.id === selectedTask}
                  onSelectTask={onSelectTask}
                  onViewReport={onViewReport}
                />
              ))}
            </section>
          ))}
        </div>
      )}
    </section>
  );
}

function TaskRow({
  task,
  archivedView,
  selected,
  onSelectTask,
  onViewReport,
}: {
  task: Task;
  archivedView: boolean;
  selected: boolean;
  onSelectTask?: (taskId: number) => void;
  onViewReport?: (showId: number) => void;
}) {
  const retry = useRetryTask();
  const cancel = useCancelTask();
  const [cancelOpen, setCancelOpen] = useState(false);

  const meta = stageMeta(task.stage);
  const active = isActiveTask(task);
  // 任务详情已并入项目/视频页内联展示，链接直接定位到对应页面
  const taskUrl =
    task.project_id != null
      ? `/projects/${task.project_id}?task=${task.id}`
      : task.video_id != null
        ? `/videos/${task.video_id}?task=${task.id}`
        : `/tasks`;
  const percent = Number.isFinite(task.progress)
    ? Math.min(100, Math.max(0, Math.round(task.progress)))
    : 0;
  const actionError = retry.error ?? cancel.error;
  const errorText = actionError ? errorMessage(actionError) : task.error;

  const openCancelDialog = () => {
    cancel.reset();
    setCancelOpen(true);
  };

  const confirmCancel = () => {
    cancel.mutate(task.id, { onSuccess: () => setCancelOpen(false) });
  };

  return (
    <Card
      id={`run-${task.id}`}
      className={selected ? "gap-3 border-(--color-accent) p-4" : "gap-3 p-4"}
    >
      <div className="flex flex-wrap items-center gap-3">
        <div className="min-w-36 flex-1">
          {onSelectTask ? (
            <button
              type="button"
              onClick={() => onSelectTask(task.id)}
              className="block w-full truncate text-left text-sm font-medium hover:text-(--color-accent-strong)"
            >
              {task.video_title}
            </button>
          ) : (
            <Link className="block truncate text-sm font-medium hover:text-(--color-accent-strong)" to={taskUrl}>
              {task.video_title}
            </Link>
          )}
          <div className="mt-2 flex items-center gap-2">
            <Tag tone={meta.tone}>{task.stage_label}</Tag>
            <span className="text-xs tabular-nums text-(--color-muted)">{percent}%</span>
            <span className="ml-auto shrink-0 text-xs whitespace-nowrap text-(--color-muted)">
              {formatDateTime(task.created_at)}
            </span>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {!onSelectTask && (
            <Button variant="ghost" size="icon-sm" asChild>
              <Link to={taskUrl} aria-label="查看过程" title="查看过程"><Eye /></Link>
            </Button>
          )}
          {isAwaitingTaskReview(task) && (
            <Button size="sm" asChild>
              <Link to={task.stage === "awaiting_report_review" ? `/tasks/${task.id}/review` : taskUrl}>
                {task.stage === "awaiting_report_review" ? "审核卡片" : "确认锚点"}
              </Link>
            </Button>
          )}
          {task.stage === "done" && task.show_id != null && (
            onViewReport ? (
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => onViewReport(task.show_id ?? 0)}
              >
                <FileText />
                查看报告
              </Button>
            ) : (
              <Button variant="outline" size="sm" asChild>
                <Link to={`/reports/${task.show_id}`}>
                  <FileText />
                  查看报告
                </Link>
              </Button>
            )
          )}
          {!archivedView && (task.stage === "failed" || task.stage === "canceled") && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => retry.mutate(task.id)}
              disabled={retry.isPending}
            >
              {retry.isPending ? <Spinner /> : <RotateCw />}
              重试
            </Button>
          )}
          {!archivedView && active && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={openCancelDialog}
              disabled={cancel.isPending}
              className={DANGER_OUTLINE}
            >
              {cancel.isPending ? <Spinner /> : <X />}
              取消
            </Button>
          )}
        </div>
      </div>

      <Progress
        value={percent}
        className="h-1.5 bg-(--color-panel2)"
        indicatorClassName={meta.bar}
      />

      {task.progress_detail?.message && (
        <p className="text-xs text-(--color-muted)">
          {task.progress_detail.message}
        </p>
      )}

      {errorText && <ErrorNotice message={errorText} />}

      <Dialog
        open={cancelOpen}
        onOpenChange={(open) => {
          // 请求进行中不允许关闭，避免用户在结果未定时误以为任务已取消
          if (!cancel.isPending) setCancelOpen(open);
        }}
      >
        <DialogContent showCloseButton={!cancel.isPending}>
          <DialogHeader>
            <DialogTitle>取消拆解任务？</DialogTitle>
            <DialogDescription>
              《{task.video_title}》将停止处理，已完成的进度不会保留。
            </DialogDescription>
          </DialogHeader>
          {cancel.isError && <ErrorNotice message={errorMessage(cancel.error)} />}
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              onClick={() => setCancelOpen(false)}
              disabled={cancel.isPending}
            >
              保留任务
            </Button>
            <Button
              type="button"
              variant="destructive"
              onClick={confirmCancel}
              disabled={cancel.isPending}
              className="bg-(--color-danger-fill) text-(--color-on-danger) hover:bg-(--color-danger-fill-hover) focus-visible:ring-danger/20"
            >
              {cancel.isPending ? <Spinner /> : <X />}
              确认取消
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

    </Card>
  );
}
