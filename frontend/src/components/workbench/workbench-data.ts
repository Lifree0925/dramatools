import type { ProjectSummary } from "../../api/projects";
import type { ShowListItem } from "../../api/reports";
import { isAwaitingTaskReview, type Task, type TaskStage } from "../../api/tasks";

export interface ReviewItem {
  id: string;
  kind: "task" | "show";
  title: string;
  meta: string;
  date: string;
  to: string;
  task?: Task;
  show?: ShowListItem;
}

export interface NotificationEvent {
  id: string;
  time: string;
  label: string;
  meta: string;
  to: string;
  tone: string;
  /** 有归属的事件按项目收拢；系统通知与报告事件保持平铺。 */
  projectId?: number;
  projectTitle?: string;
}

interface NotificationExtra {
  /** error 与 pendingPath 由后端互斥返回，同时存在时以 error 为准。 */
  storage?: {
    error?: string | null;
    pendingPath?: string | null;
  };
  update?: {
    version: string;
    notes?: string;
  } | null;
}

const TASK_EVENT_TONE: Partial<Record<TaskStage, string>> = {
  awaiting_review: "var(--color-warning)",
  awaiting_report_review: "var(--color-warning)",
  done: "var(--color-success)",
  failed: "var(--color-danger)",
  canceled: "var(--color-muted)",
};

export function shortTime(value: string) {
  // 后端 SQLite 时间戳是 UTC 且不带时区后缀；直接截取会把 UTC 当成本地时间。
  const hasZone = /(?:Z|[+-]\d{2}:?\d{2})$/i.test(value);
  const date = new Date(hasZone ? value : `${value}Z`);
  if (Number.isNaN(date.getTime())) {
    return value.length >= 16 ? value.slice(5, 16).replace("T", " ") : value;
  }
  const pad = (part: number) => String(part).padStart(2, "0");
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(
    date.getHours(),
  )}:${pad(date.getMinutes())}`;
}

export function buildReviewItems(tasks: Task[], pendingShows: ShowListItem[]): ReviewItem[] {
  const taskItems: ReviewItem[] = tasks
    .filter((task) => !task.archived && isAwaitingTaskReview(task))
    .map((task) => {
      const reportReview = task.stage === "awaiting_report_review";
      return {
        id: `task-${task.id}`,
        kind: "task" as const,
        title: task.video_title,
        meta: reportReview ? "报告终审" : "确认锚点",
        date: task.created_at,
        to: reportReview ? `/tasks/${task.id}/review` : `/tasks/${task.id}`,
        task,
      };
    });

  const taskTitles = new Set(taskItems.map((item) => item.title));
  const showItems: ReviewItem[] = pendingShows
    .filter((show) => !taskTitles.has(show.title))
    .map((show) => ({
      id: `show-${show.id}`,
      kind: "show" as const,
      title: show.title,
      meta: "报告待入库",
      date: show.created_at,
      to: `/reports/${show.id}`,
      show,
    }));

  return [...taskItems, ...showItems].sort((a, b) => b.date.localeCompare(a.date));
}

function systemNotification(
  id: string,
  label: string,
  meta: string,
  tone: string,
): NotificationEvent {
  return {
    id,
    // 系统消息没有后端时间戳，取当前时间让它排在最新位置
    time: new Date().toISOString(),
    label,
    meta,
    to: "/settings",
    tone,
  };
}

export function buildNotifications(
  tasks: Task[],
  approved: ShowListItem[],
  pending: ShowListItem[],
  projects: ProjectSummary[],
  extra?: NotificationExtra,
): NotificationEvent[] {
  const projectTitleById = new Map(
    projects.map((project) => [project.id, project.title]),
  );
  const events: NotificationEvent[] = [
    ...tasks.map((task) => {
      // 项目不在列表里（刚被删除或列表未刷新）时宁可不归组，也不显示空标题的父行
      const projectTitle =
        task.project_id != null ? projectTitleById.get(task.project_id) : undefined;
      return {
        // id 必须带 stage：任务阶段变化是新消息，不能被之前清除的旧 id 吞掉
        id: `task-${task.id}-${task.stage}`,
        time: task.updated_at ?? task.created_at,
        label: task.video_title,
        meta: task.stage_label,
        to:
          task.stage === "awaiting_report_review"
            ? `/tasks/${task.id}/review`
            : task.project_id != null
              ? `/projects/${task.project_id}?task=${task.id}`
              : task.video_id != null
                ? `/videos/${task.video_id}?task=${task.id}`
                : `/tasks`,
        tone: TASK_EVENT_TONE[task.stage] ?? "var(--color-accent)",
        projectId: projectTitle ? task.project_id ?? undefined : undefined,
        projectTitle,
      };
    }),
    // 报告事件按项目归组：与拆解任务共用同一条项目消息，不再另起一条同名提醒
    ...approved.map((show) => {
      const projectTitle =
        show.project_id != null ? projectTitleById.get(show.project_id) : undefined;
      return {
        id: `show-${show.id}`,
        time: show.created_at,
        label: show.title,
        meta: "报告已入库",
        to: `/reports/${show.id}`,
        tone: "var(--color-success)",
        projectId: projectTitle ? show.project_id ?? undefined : undefined,
        projectTitle,
      };
    }),
    ...pending.map((show) => {
      const projectTitle =
        show.project_id != null ? projectTitleById.get(show.project_id) : undefined;
      return {
        id: `pending-${show.id}`,
        time: show.created_at,
        label: show.title,
        meta: "报告待审核",
        to: `/reports/${show.id}`,
        tone: "var(--color-warning)",
        projectId: projectTitle ? show.project_id ?? undefined : undefined,
        projectTitle,
      };
    }),
    ...projects.map((project) => ({
      id: `project-${project.id}`,
      time: project.created_at,
      label: project.title,
      meta: "新建项目",
      to: `/projects/${project.id}`,
      tone: "var(--color-info)",
      projectId: project.id,
      projectTitle: project.title,
    })),
  ];

  if (extra?.storage?.error) {
    events.push(
      systemNotification(
        `storage-error-${extra.storage.error}`,
        "数据位置迁移失败",
        extra.storage.error,
        "var(--color-danger)",
      ),
    );
  } else if (extra?.storage?.pendingPath) {
    events.push(
      systemNotification(
        `storage-pending-${extra.storage.pendingPath}`,
        "正在迁移数据位置",
        extra.storage.pendingPath,
        "var(--color-info)",
      ),
    );
  }

  if (extra?.update) {
    events.push(
      systemNotification(
        `update-${extra.update.version}`,
        `新版本 v${extra.update.version} 可用`,
        "前往设置更新",
        "var(--color-info)",
      ),
    );
  }

  return events.sort((a, b) => b.time.localeCompare(a.time)).slice(0, 50);
}

export function latestTaskForProject(tasks: Task[], projectId: number): Task | undefined {
  return tasks
    .filter((task) => task.project_id === projectId)
    .sort((a, b) => b.created_at.localeCompare(a.created_at))[0];
}

export const PROJECT_LABEL = {
  draft: "草稿",
  ready: "待拆解",
  analyzing: "拆解中",
  done: "完成",
} as const;
