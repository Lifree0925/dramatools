import { useState, type ReactNode } from "react";
import { Link } from "react-router-dom";
import * as DialogPrimitive from "@radix-ui/react-dialog";
import { useQuery } from "@tanstack/react-query";
import {
  Archive,
  ArrowUpRight,
  Bell,
  CheckCircle2,
  ChevronRight,
  Cpu,
  Database,
  HardDrive,
  Inbox,
  Plus,
  Trash2,
  X,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import { Tag } from "../Tag";
import { APP_VERSION } from "../../lib/version";
import { getJson } from "../../api/client";
import { useModelSettings, type ModelSettings } from "../../api/settings";
import type { ProjectSummary } from "../../api/projects";
import type { Task } from "../../api/tasks";
import {
  PROJECT_LABEL,
  latestTaskForProject,
  shortTime,
  type NotificationEvent,
  type ReviewItem,
} from "./workbench-data";

export type DrawerKind = "review" | "projects" | "activity" | "system";

const TITLES: Record<DrawerKind, string> = {
  review: "待审核",
  projects: "项目",
  activity: "消息提醒",
  system: "本机状态",
};

function DrawerRow({
  to,
  title,
  meta,
  trailing,
  compact = false,
}: {
  to: string;
  title?: string;
  meta: ReactNode;
  trailing?: ReactNode;
  /** 组内子消息与父级同名，省掉标题行只留事件信息 */
  compact?: boolean;
}) {
  return (
    <Link
      to={to}
      className={cn(
        "group flex gap-3 rounded-lg px-2.5 transition-colors hover:bg-(--color-panel) focus-visible:ring-2 focus-visible:ring-(--color-accent)/35 focus-visible:outline-none",
        compact ? "items-center py-2" : "items-start py-3",
      )}
    >
      <span className="min-w-0 flex-1">
        {!compact && title && (
          <span className="block truncate text-[13px] leading-snug font-medium">
            {title}
          </span>
        )}
        <span
          className={cn(
            "flex flex-wrap items-center gap-x-2 gap-y-1 text-(--color-muted)",
            compact ? "text-[12px]" : "mt-1 text-[10px]",
          )}
        >
          {meta}
        </span>
      </span>
      {trailing}
      <ArrowUpRight
        size={14}
        aria-hidden="true"
        className={cn(
          "shrink-0 text-(--color-muted) opacity-0 transition-opacity group-hover:opacity-100",
          compact ? "mt-0" : "mt-0.5",
        )}
      />
    </Link>
  );
}

function EmptyState({ icon, label }: { icon: ReactNode; label: string }) {
  return (
    <div className="flex flex-col items-center gap-2 px-4 py-16 text-center">
      <span className="text-(--color-muted)">{icon}</span>
      <p className="text-xs text-(--color-muted)">{label}</p>
    </div>
  );
}

function DrawerSkeleton() {
  return (
    <div className="space-y-2 p-1">
      {Array.from({ length: 4 }, (_, index) => (
        <div key={index} className="rounded-lg px-2.5 py-3">
          <span className="block h-3 w-3/5 animate-pulse rounded bg-(--color-panel2)" />
          <span className="mt-2 block h-2.5 w-2/5 animate-pulse rounded bg-(--color-panel)" />
        </div>
      ))}
    </div>
  );
}

function ReviewList({ items }: { items: ReviewItem[] }) {
  if (items.length === 0) {
    return <EmptyState icon={<CheckCircle2 size={20} />} label="没有待审核项" />;
  }
  return (
    <div className="space-y-0.5">
      {items.map((item) => (
        <DrawerRow
          key={item.id}
          to={item.to}
          title={item.title}
          meta={
            <>
              <Tag tone={item.kind === "task" ? "warning" : "info"}>
                {item.meta}
              </Tag>
              <span className="font-mono tabular-nums">{shortTime(item.date)}</span>
            </>
          }
        />
      ))}
    </div>
  );
}

function ProjectList({
  projects,
  tasks,
}: {
  projects: ProjectSummary[];
  tasks: Task[];
}) {
  if (projects.length === 0) {
    return <EmptyState icon={<Inbox size={20} />} label="还没有项目" />;
  }
  const statusTone = {
    draft: "neutral",
    ready: "info",
    analyzing: "accent",
    done: "success",
  } as const;
  return (
    <div className="space-y-0.5">
      {[...projects]
        .sort((a, b) => b.created_at.localeCompare(a.created_at))
        .map((project) => {
          const task = latestTaskForProject(tasks, project.id);
          const percent = Math.min(
            100,
            Math.round((project.video_count / 10) * 100),
          );
          return (
            <DrawerRow
              key={project.id}
              to={`/projects/${project.id}`}
              title={project.title}
              meta={
                <>
                  <Tag tone={statusTone[project.status]}>
                    {PROJECT_LABEL[project.status]}
                  </Tag>
                  <span className="font-mono tabular-nums">
                    {project.video_count}/10 集
                  </span>
                  {task && (
                    <>
                      <span aria-hidden="true">·</span>
                      <span>{task.stage_label}</span>
                    </>
                  )}
                </>
              }
              trailing={
                <span
                  className="mt-1.5 hidden h-1 w-14 shrink-0 overflow-hidden rounded-full bg-(--color-panel2) sm:block"
                  aria-hidden="true"
                >
                  <span
                    className="block h-full rounded-full bg-(--color-accent-fill)"
                    style={{ width: `${percent}%` }}
                  />
                </span>
              }
            />
          );
        })}
    </div>
  );
}

function notificationMeta(event: NotificationEvent) {
  return (
    <>
      <span
        className="inline-block size-1.5 rounded-full"
        style={{ background: event.tone }}
        aria-hidden="true"
      />
      <span>{event.meta}</span>
      <span className="font-mono tabular-nums">{shortTime(event.time)}</span>
    </>
  );
}

interface ProjectNotificationGroup {
  projectId: number;
  title: string;
  events: NotificationEvent[];
}

type NotificationTimelineItem =
  | { kind: "group"; key: string; time: string; group: ProjectNotificationGroup }
  | { kind: "event"; key: string; time: string; event: NotificationEvent };

function NotificationList({ events }: { events: NotificationEvent[] }) {
  // 默认全部收起；事件按项目收拢后，父行保持与抽屉一致的点击展开习惯
  const [expanded, setExpanded] = useState<Set<number>>(() => new Set());

  if (events.length === 0) {
    return <EmptyState icon={<Bell size={20} />} label="暂无消息" />;
  }

  const groups = new Map<number, ProjectNotificationGroup>();
  const standalone: NotificationEvent[] = [];
  for (const event of events) {
    if (event.projectId !== undefined && event.projectTitle) {
      const group = groups.get(event.projectId);
      if (group) {
        group.events.push(event);
      } else {
        groups.set(event.projectId, {
          projectId: event.projectId,
          title: event.projectTitle,
          events: [event],
        });
      }
    } else {
      standalone.push(event);
    }
  }

  // 项目组和独立消息共用一条时间轴，最新的系统通知不会被折叠组压到列表底部
  const timeline: NotificationTimelineItem[] = [
    ...[...groups.values()].map((group) => ({
      kind: "group" as const,
      key: `project-${group.projectId}`,
      time: group.events[0].time,
      group,
    })),
    ...standalone.map((event) => ({
      kind: "event" as const,
      key: event.id,
      time: event.time,
      event,
    })),
  ].sort((a, b) => b.time.localeCompare(a.time));

  const toggleGroup = (projectId: number) => {
    setExpanded((current) => {
      const next = new Set(current);
      if (next.has(projectId)) next.delete(projectId);
      else next.add(projectId);
      return next;
    });
  };

  return (
    <div className="space-y-0.5">
      {timeline.map((item) => {
        if (item.kind === "event") {
          return (
            <DrawerRow
              key={item.key}
              to={item.event.to}
              title={item.event.label}
              meta={notificationMeta(item.event)}
            />
          );
        }

        const { group } = item;
        const open = expanded.has(group.projectId);
        const latest = group.events[0];
        const panelId = `notification-group-${group.projectId}`;
        return (
          <div key={item.key}>
            <button
              type="button"
              aria-expanded={open}
              aria-controls={panelId}
              onClick={() => toggleGroup(group.projectId)}
              className="flex w-full items-start gap-2 rounded-lg px-2.5 py-3 text-left transition-colors hover:bg-(--color-panel) focus-visible:ring-2 focus-visible:ring-(--color-accent)/35 focus-visible:outline-none"
            >
              <span className="min-w-0 flex-1">
                <span className="block truncate text-[13px] leading-snug font-medium">
                  {group.title}
                </span>
                <span className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-[10px] text-(--color-muted)">
                  <span
                    className="inline-block size-1.5 rounded-full"
                    style={{ background: latest.tone }}
                    aria-hidden="true"
                  />
                  <span>{group.events.length} 条消息</span>
                  <span className="font-mono tabular-nums">
                    {shortTime(latest.time)}
                  </span>
                </span>
              </span>
              <ChevronRight
                size={14}
                aria-hidden="true"
                className={cn(
                  "mt-0.5 shrink-0 text-(--color-muted) transition-transform duration-200",
                  open && "rotate-90",
                )}
              />
            </button>
            {open && (
              <div
                id={panelId}
                className="ml-3 space-y-0.5 border-l border-(--color-border) pl-1.5"
              >
                {group.events.map((event) => (
                  <DrawerRow
                    key={event.id}
                    to={event.to}
                    meta={notificationMeta(event)}
                    compact
                  />
                ))}
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}

interface StoragePayload {
  active_path: string;
  pending_path: string | null;
}

/** 文本模型统一落在 L2–L4；三层同值才算已配置，与设置页判定一致。 */
function configuredTextModel(settings: ModelSettings | undefined): string | null {
  if (!settings) return null;
  const layers = ["L2", "L3", "L4"].map((key) => settings.layer_overrides[key]);
  if (layers.some((layer) => layer === undefined)) return null;
  const first = layers[0];
  if (!first?.model_name.trim()) return null;
  const consistent = layers.every(
    (layer) =>
      layer?.base_url === first.base_url &&
      layer?.model_name === first.model_name,
  );
  return consistent ? first.model_name : null;
}

function SystemPanel({ running, review }: { running: number; review: number }) {
  const modelQuery = useModelSettings();
  const storageQuery = useQuery({
    queryKey: ["settings", "storage"],
    queryFn: () => getJson<StoragePayload>("/settings/storage"),
  });
  const model = modelQuery.data?.default_model;
  const textModel = configuredTextModel(modelQuery.data);
  const configured = model?.has_api_key === true;

  return (
    <div className="space-y-3">
      <div className="rounded-xl border border-(--color-border) p-3.5">
        <div className="flex items-center gap-2 text-[11px] text-(--color-muted)">
          <Cpu size={14} aria-hidden="true" />
          模型
        </div>
        <div className="mt-2 space-y-1.5">
          <div className="flex items-center justify-between gap-3">
            <span className="shrink-0 text-[10px] text-(--color-muted)">主模型</span>
            <span className="flex min-w-0 items-center gap-2 font-mono text-[12px]">
              <span
                className={
                  configured
                    ? "size-1.5 shrink-0 rounded-full bg-(--color-success)"
                    : "size-1.5 shrink-0 rounded-full bg-(--color-warning)"
                }
                aria-hidden="true"
              />
              <span className="truncate">{model?.model_name ?? "读取中"}</span>
            </span>
          </div>
          {textModel !== null && (
            <div className="flex items-center justify-between gap-3">
              <span className="shrink-0 text-[10px] text-(--color-muted)">文本模型</span>
              <span className="min-w-0 truncate font-mono text-[12px]">{textModel}</span>
            </div>
          )}
        </div>
        <p className="mt-1 text-[10px] text-(--color-muted)">
          {configured ? "API Key 已配置" : "尚未配置模型"}
        </p>
      </div>

      <div className="rounded-xl border border-(--color-border) p-3.5">
        <div className="flex items-center gap-2 text-[11px] text-(--color-muted)">
          <HardDrive size={14} aria-hidden="true" />
          数据目录
        </div>
        <p
          className="mt-2 font-mono text-[10px] leading-relaxed break-all text-(--color-text)"
          title={storageQuery.data?.active_path}
        >
          {storageQuery.data?.active_path ?? "读取中"}
        </p>
        <p className="mt-1 flex items-center gap-1.5 text-[10px] text-(--color-muted)">
          <Database size={11} aria-hidden="true" />
          SQLite · 数据留在本机
        </p>
      </div>

      <div className="grid grid-cols-2 gap-3">
        <div className="rounded-xl border border-(--color-border) p-3.5">
          <p className="text-[10px] text-(--color-muted)">进行中</p>
          <p className="mt-1 font-mono text-[22px] leading-none font-semibold tabular-nums">
            {running}
          </p>
        </div>
        <div className="rounded-xl border border-(--color-border) p-3.5">
          <p className="text-[10px] text-(--color-muted)">待审核</p>
          <p className="mt-1 font-mono text-[22px] leading-none font-semibold tabular-nums">
            {review}
          </p>
        </div>
      </div>

      <div className="rounded-xl border border-(--color-border) p-3.5">
        <div className="flex items-center justify-between text-[11px]">
          <span className="text-(--color-muted)">版本</span>
          <span className="font-mono tabular-nums">v{APP_VERSION}</span>
        </div>
        <div className="mt-2 flex items-center justify-between text-[11px]">
          <span className="text-(--color-muted)">存储</span>
          <span>本机 SQLite</span>
        </div>
      </div>

      <Button variant="outline" className="w-full justify-start" asChild>
        <Link to="/settings">
          打开设置
          <ArrowUpRight data-icon="inline-end" />
        </Link>
      </Button>
    </div>
  );
}

export function WorkbenchDrawer({
  kind,
  onClose,
  reviewItems,
  projects,
  tasks,
  notifications,
  onClearNotifications,
  running,
  reviewCount,
  loading,
  onCreateProject,
  onOpenArchived,
}: {
  kind: DrawerKind | null;
  onClose: () => void;
  reviewItems: ReviewItem[];
  projects: ProjectSummary[];
  tasks: Task[];
  notifications: NotificationEvent[];
  onClearNotifications: () => void;
  running: number;
  reviewCount: number;
  loading: boolean;
  onCreateProject: () => void;
  onOpenArchived: () => void;
}) {
  if (!kind) return null;

  const count = loading
    ? undefined
    : kind === "review"
      ? reviewItems.length
      : kind === "projects"
        ? projects.length
        : kind === "activity"
          ? notifications.length
          : undefined;

  return (
    <DialogPrimitive.Root open onOpenChange={(open) => !open && onClose()}>
      <DialogPrimitive.Portal>
        <DialogPrimitive.Overlay className="fixed inset-0 z-50 bg-black/20 backdrop-blur-[1px] data-open:animate-in data-open:fade-in-0 data-closed:animate-out data-closed:fade-out-0 dark:bg-black/50" />
        <DialogPrimitive.Content className="fixed inset-y-0 right-0 z-50 flex w-full flex-col border-l border-(--color-border) bg-(--color-surface) shadow-2xl outline-none data-open:animate-in data-open:slide-in-from-right data-open:duration-200 data-closed:animate-out data-closed:slide-out-to-right data-closed:duration-150 sm:w-[440px]">
          <header className="flex shrink-0 items-start gap-3 border-b border-(--color-border) px-4 py-4">
            <div className="min-w-0 flex-1">
              <DialogPrimitive.Title className="flex items-center gap-2 text-[16px] font-semibold">
                {TITLES[kind]}
                {count !== undefined && (
                  <span className="rounded-full bg-(--color-panel) px-1.5 py-0.5 font-mono text-[10px] font-normal tabular-nums text-(--color-muted)">
                    {count}
                  </span>
                )}
              </DialogPrimitive.Title>
              <DialogPrimitive.Description className="sr-only">
                {TITLES[kind]}详情
              </DialogPrimitive.Description>
            </div>
            {kind === "projects" && (
              <Button
                type="button"
                variant="ghost"
                size="sm"
                onClick={onOpenArchived}
                className="mt-0.5 shrink-0"
              >
                <Archive />
                已归档
              </Button>
            )}
            <DialogPrimitive.Close asChild>
              <button
                type="button"
                aria-label="关闭"
                className="inline-flex size-8 shrink-0 items-center justify-center rounded-lg text-(--color-muted) transition-colors hover:bg-(--color-panel) hover:text-(--color-text) focus-visible:ring-2 focus-visible:ring-(--color-accent)/35 focus-visible:outline-none"
              >
                <X size={16} />
              </button>
            </DialogPrimitive.Close>
          </header>

          <div className="min-h-0 flex-1 overflow-y-auto p-3">
            {loading ? (
              <DrawerSkeleton />
            ) : (
              <>
                {kind === "review" && <ReviewList items={reviewItems} />}
                {kind === "projects" && (
                  <ProjectList projects={projects} tasks={tasks} />
                )}
                {kind === "activity" && (
                  <NotificationList events={notifications} />
                )}
                {kind === "system" && (
                  <SystemPanel running={running} review={reviewCount} />
                )}
              </>
            )}
          </div>

          {(kind === "projects" || kind === "activity") && (
            <footer className="flex shrink-0 items-center gap-2 border-t border-(--color-border) px-4 py-3">
              {kind === "projects" ? (
                <Button
                  variant="accent"
                  className="flex-1"
                  onClick={() => {
                    onClose();
                    onCreateProject();
                  }}
                >
                  <Plus />
                  新建项目
                </Button>
              ) : (
                <Button
                  variant="outline"
                  className="flex-1"
                  disabled={notifications.length === 0}
                  onClick={onClearNotifications}
                >
                  <Trash2 />
                  一键清除
                </Button>
              )}
            </footer>
          )}
        </DialogPrimitive.Content>
      </DialogPrimitive.Portal>
    </DialogPrimitive.Root>
  );
}
