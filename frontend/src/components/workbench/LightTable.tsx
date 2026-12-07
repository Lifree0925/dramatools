import { Link } from "react-router-dom";
import {
  ArrowRight,
  ArrowUpRight,
  Clapperboard,
  FileCheck2,
  FolderOpen,
  Plus,
} from "lucide-react";
import { cn } from "@/lib/utils";
import { Button } from "@/components/ui/button";
import { Tag } from "../Tag";
import type { ProjectSummary } from "../../api/projects";
import type { Task, TaskStage } from "../../api/tasks";
import { shortTime, type ReviewItem } from "./workbench-data";

export type WorkbenchFocus =
  | { kind: "run"; task: Task; runs: Task[] }
  | { kind: "review"; review: ReviewItem; items: ReviewItem[]; count: number }
  | { kind: "idle"; project: ProjectSummary | null };

const STEPS = [
  { key: "preprocessing", label: "预处理" },
  { key: "analyzing", label: "拆解" },
  { key: "rendering", label: "渲染" },
  { key: "review", label: "终审" },
] as const;

const STAGE_STEP: Record<TaskStage, number> = {
  preprocessing: 0,
  analyzing: 1,
  rendering: 2,
  awaiting_review: 3,
  awaiting_report_review: 3,
  done: 3,
  failed: 0,
  canceled: 0,
};

function taskLink(task: Task) {
  return task.stage === "awaiting_report_review"
    ? `/tasks/${task.id}/review`
    : `/tasks/${task.id}`;
}

function Filmstrip({
  runs,
  selectedId,
  onSelect,
}: {
  runs: Task[];
  selectedId: number;
  onSelect: (taskId: number) => void;
}) {
  return (
    <div
      className="mt-4 flex gap-2 overflow-x-auto pb-1 [scrollbar-width:none] [&::-webkit-scrollbar]:hidden"
      role="group"
      aria-label="进行中的拆解"
    >
      {runs.map((run, index) => {
        const active = run.id === selectedId;
        const percent = Math.min(100, Math.max(0, Math.round(run.progress || 0)));
        return (
          <button
            key={run.id}
            type="button"
            onClick={() => onSelect(run.id)}
            aria-pressed={active}
            title={run.video_title}
            className={cn(
              "group w-[92px] shrink-0 rounded-lg border p-2 text-left transition-colors focus-visible:ring-2 focus-visible:ring-(--color-accent)/35 focus-visible:outline-none",
              active
                ? "border-(--color-accent) bg-(--color-accent-soft)"
                : "border-(--color-border) bg-(--color-panel)/70 hover:border-(--color-border-strong)",
            )}
          >
            <span
              className={cn(
                "font-mono text-[9px] tabular-nums",
                active ? "text-(--color-accent)" : "text-(--color-muted)",
              )}
            >
              {String(index + 1).padStart(2, "0")}
            </span>
            <span className="mt-1 block truncate text-[10px] font-medium text-(--color-text)">
              {run.video_title}
            </span>
            <span className="mt-2 block h-[3px] overflow-hidden rounded-full bg-(--color-panel2)">
              <span
                className={cn(
                  "block h-full rounded-full",
                  active
                    ? "bg-(--color-accent-fill)"
                    : "bg-(--color-border-strong)",
                )}
                style={{ width: `${percent}%` }}
              />
            </span>
          </button>
        );
      })}
    </div>
  );
}

function ReviewStrip({
  items,
  selectedId,
  onSelect,
}: {
  items: ReviewItem[];
  selectedId: string;
  onSelect: (id: string) => void;
}) {
  return (
    <div
      className="mt-4 flex gap-2 overflow-x-auto pb-1 [scrollbar-width:none] [&::-webkit-scrollbar]:hidden"
      role="group"
      aria-label="待审核队列"
    >
      {items.map((item, index) => {
        const active = item.id === selectedId;
        return (
          <button
            key={item.id}
            type="button"
            onClick={() => onSelect(item.id)}
            aria-pressed={active}
            title={item.title}
            className={cn(
              "w-[104px] shrink-0 rounded-lg border p-2 text-left transition-colors focus-visible:ring-2 focus-visible:ring-(--color-warning)/35 focus-visible:outline-none",
              active
                ? "border-(--color-warning)/55 bg-(--color-warning-soft)"
                : "border-(--color-border) bg-(--color-panel)/70 hover:border-(--color-border-strong)",
            )}
          >
            <span
              className={cn(
                "font-mono text-[9px] tabular-nums",
                active ? "text-(--color-warning)" : "text-(--color-muted)",
              )}
            >
              {String(index + 1).padStart(2, "0")}
            </span>
            <span className="mt-1 block truncate text-[10px] font-medium text-(--color-text)">
              {item.title}
            </span>
            <span className="mt-1.5 block truncate text-[9px] text-(--color-muted)">
              {item.meta}
            </span>
          </button>
        );
      })}
    </div>
  );
}

function ReviewRail() {
  const steps = ["提交", "审核", "入库"];
  return (
    <ol className="mt-5 flex items-start gap-1.5" aria-label="审核阶段">
      {steps.map((label, index) => {
        const active = index === 1;
        const done = index === 0;
        return (
          <li key={label} className="flex min-w-0 flex-1 items-start gap-1.5">
            <span className="flex min-w-0 flex-1 flex-col gap-1.5">
              <span className="flex items-center gap-1.5">
                <span
                  className={cn(
                    "size-1.5 shrink-0 rounded-full",
                    done && "bg-(--color-accent)",
                    active && "bg-(--color-warning) ring-4 ring-(--color-warning)/15",
                    index === 2 && "bg-(--color-border-strong)",
                  )}
                  aria-hidden="true"
                />
                <span
                  className={cn(
                    "truncate text-[10px]",
                    active
                      ? "font-medium text-(--color-warning)"
                      : done
                        ? "text-(--color-text)"
                        : "text-(--color-muted)",
                  )}
                >
                  {label}
                </span>
              </span>
              {index < steps.length - 1 && (
                <span
                  className={cn(
                    "h-px w-full",
                    done ? "bg-(--color-accent)/35" : "bg-(--color-border)",
                  )}
                  aria-hidden="true"
                />
              )}
            </span>
          </li>
        );
      })}
    </ol>
  );
}

function StageRail({ stage }: { stage: TaskStage }) {
  const current = STAGE_STEP[stage];
  return (
    <ol className="mt-5 flex items-start gap-1.5" aria-label="拆解阶段">
      {STEPS.map((step, index) => {
        const done = index < current;
        const active = index === current;
        return (
          <li key={step.key} className="flex min-w-0 flex-1 items-start gap-1.5">
            <span className="flex min-w-0 flex-1 flex-col gap-1.5">
              <span className="flex items-center gap-1.5">
                <span
                  className={cn(
                    "size-1.5 shrink-0 rounded-full",
                    done && "bg-(--color-accent)",
                    active && "bg-(--color-accent) ring-4 ring-(--color-accent)/15",
                    !done && !active && "bg-(--color-border-strong)",
                  )}
                  aria-hidden="true"
                />
                <span
                  className={cn(
                    "truncate text-[10px]",
                    active
                      ? "font-medium text-(--color-accent-strong)"
                      : done
                        ? "text-(--color-text)"
                        : "text-(--color-muted)",
                  )}
                >
                  {step.label}
                </span>
              </span>
              {index < STEPS.length - 1 && (
                <span
                  className={cn(
                    "h-px w-full",
                    done ? "bg-(--color-accent)/35" : "bg-(--color-border)",
                  )}
                  aria-hidden="true"
                />
              )}
            </span>
          </li>
        );
      })}
    </ol>
  );
}

function StageSkeleton() {
  return (
    <section className="light-table flex min-h-[420px] w-full flex-col p-5 sm:p-6">
      <div className="flex items-center justify-between">
        <span className="h-5 w-24 animate-pulse rounded bg-(--color-panel2)" />
        <span className="h-4 w-12 animate-pulse rounded bg-(--color-panel2)" />
      </div>
      <div className="mt-5 h-6 w-2/3 animate-pulse rounded bg-(--color-panel2)" />
      <div className="mt-3 h-3 w-1/2 animate-pulse rounded bg-(--color-panel2)" />
      <div className="mt-8 h-1.5 w-full animate-pulse rounded-full bg-(--color-panel2)" />
      <div className="mt-5 flex gap-2">
        {Array.from({ length: 4 }, (_, index) => (
          <span
            key={index}
            className="h-4 flex-1 animate-pulse rounded bg-(--color-panel2)"
          />
        ))}
      </div>
      <div className="mt-auto flex gap-2 pt-8">
        <span className="h-8 w-24 animate-pulse rounded-lg bg-(--color-panel2)" />
        <span className="h-8 w-24 animate-pulse rounded-lg bg-(--color-panel2)" />
      </div>
    </section>
  );
}

export function LightTable({
  focus,
  onSelectRun,
  onSelectReview,
  onCreateProject,
}: {
  focus: WorkbenchFocus | null;
  onSelectRun: (taskId: number) => void;
  onSelectReview: (reviewId: string) => void;
  onCreateProject: () => void;
}) {
  if (!focus) return <StageSkeleton />;

  if (focus.kind === "run") {
    const { task, runs } = focus;
    const percent = Math.min(100, Math.max(0, Math.round(task.progress || 0)));
    const ep = task.progress_detail?.ep;
    const epTotal = task.progress_detail?.ep_total;
    const recent = task.progress_detail?.recent ?? [];
    const episode =
      ep && epTotal
        ? `第 ${ep}/${epTotal} 集`
        : ep
          ? `第 ${ep} 集`
          : "拆解中";
    return (
      <section
        aria-label="正在拆解"
        className="light-table light-table-running flex min-h-[420px] w-full flex-col p-5 sm:p-6"
      >
        <div className="flex items-center justify-between gap-3">
          <span className="inline-flex items-center gap-1.5 rounded-full border border-(--color-accent)/25 bg-(--color-accent-soft) px-2 py-0.5 text-[10px] font-medium text-(--color-accent-strong)">
            <span
              className="animate-now-pulse size-1.5 rounded-full bg-(--color-accent)"
              aria-hidden="true"
            />
            正在拆解
          </span>
        </div>

        {runs.length > 0 && (
          <Filmstrip
            runs={runs}
            selectedId={task.id}
            onSelect={onSelectRun}
          />
        )}

        <div className="mt-5 min-w-0">
          <h2 className="line-clamp-2 text-[26px] leading-[1.15] font-semibold tracking-[-0.02em] text-balance sm:text-[30px]">
            {task.video_title}
          </h2>
          <p className="mt-2 flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-(--color-muted)">
            <span>{episode}</span>
            <span aria-hidden="true">·</span>
            <span>{task.stage_label}</span>
            <span aria-hidden="true">·</span>
            <span className="font-mono tabular-nums">{shortTime(task.created_at)}</span>
          </p>
        </div>

        <div className="mt-5">
          <div className="flex items-end justify-between gap-3">
            <span className="min-w-0 truncate text-[11px] text-(--color-muted)">
              {task.progress_detail?.message || "正在处理"}
            </span>
            <span className="shrink-0 font-mono text-[20px] leading-none font-semibold tabular-nums">
              {percent}
              <span className="ml-0.5 text-[11px] font-normal text-(--color-muted)">%</span>
            </span>
          </div>
          <div className="mt-2 h-1.5 overflow-hidden rounded-full bg-(--color-panel2)">
            <div
              className="relative h-full overflow-hidden rounded-full bg-(--color-accent-fill) transition-[width] duration-500"
              style={{ width: `${percent}%` }}
            >
              <span
                className="animate-progress-sheen absolute inset-y-0 left-0 w-1/4 rounded-full bg-gradient-to-r from-transparent via-white/40 to-transparent"
                aria-hidden="true"
              />
            </div>
          </div>
          <StageRail stage={task.stage} />
          {recent.length > 0 && (
            <ol className="mt-4 space-y-1" aria-label="拆解过程">
              {recent.length > 6 && (
                <li
                  className="pl-3 text-[10px] text-(--color-muted)"
                  aria-hidden="true"
                >
                  …
                </li>
              )}
              {recent.slice(-6).map((item, index, shown) => {
                const latest = index === shown.length - 1;
                return (
                  <li
                    key={`${item.phase ?? ""}-${item.message ?? ""}-${index}`}
                    className={cn(
                      "flex min-w-0 items-start gap-2 text-[11px]",
                      latest
                        ? "font-medium text-(--color-text)"
                        : "text-(--color-muted)",
                    )}
                  >
                    <span
                      className={cn(
                        "mt-[5px] size-1 shrink-0 rounded-full",
                        latest
                          ? "bg-(--color-accent)"
                          : "bg-(--color-border-strong)",
                      )}
                      aria-hidden="true"
                    />
                    <span className="min-w-0 truncate">
                      {item.message || item.phase || "—"}
                    </span>
                  </li>
                );
              })}
            </ol>
          )}
        </div>

        <div className="mt-auto flex flex-wrap items-center gap-2 pt-6">
          <Button variant="accent" asChild>
            <Link to={taskLink(task)}>
              查看任务
              <ArrowRight data-icon="inline-end" />
            </Link>
          </Button>
          {task.project_id != null && (
            <Button variant="outline" asChild>
              <Link to={`/projects/${task.project_id}`}>
                <FolderOpen />
                打开项目
              </Link>
            </Button>
          )}
        </div>
      </section>
    );
  }

  if (focus.kind === "review") {
    const { review, items, count } = focus;
    return (
      <section
        aria-label="待终审"
        className="light-table flex min-h-[420px] w-full flex-col p-5 sm:p-6"
      >
        <div className="flex items-center justify-between gap-3">
          <span className="inline-flex items-center gap-1.5 rounded-full border border-(--color-warning-border) bg-(--color-warning-soft) px-2 py-0.5 text-[10px] font-medium text-(--color-warning)">
            <FileCheck2 size={12} aria-hidden="true" />
            {review.meta}
          </span>
          <span className="font-mono text-[10px] tabular-nums text-(--color-muted)">
            {shortTime(review.date)}
          </span>
        </div>

        {items.length > 0 && (
          <ReviewStrip
            items={items}
            selectedId={review.id}
            onSelect={onSelectReview}
          />
        )}

        <div className="mt-5 min-w-0">
          <h2 className="line-clamp-2 text-[26px] leading-[1.15] font-semibold tracking-[-0.02em] text-balance sm:text-[30px]">
            {review.title}
          </h2>
          <p className="mt-2 flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-(--color-muted)">
            <span>{review.kind === "task" ? "任务审核" : "报告入库"}</span>
            {count > 1 && (
              <>
                <span aria-hidden="true">·</span>
                <span>队列中还有 {count - 1} 项</span>
              </>
            )}
          </p>
        </div>

        <div className="mt-6 flex flex-wrap gap-1.5">
          {review.kind === "task" ? (
            <>
              <Tag tone="warning">{review.task?.stage_label}</Tag>
              {review.task?.project_id != null && (
                <Tag tone="neutral">项目任务</Tag>
              )}
            </>
          ) : (
            <>
              <Tag tone="warning">待入库</Tag>
              {review.show?.partial && <Tag tone="info">单集样本</Tag>}
            </>
          )}
        </div>

        <ReviewRail />

        <div className="mt-auto flex flex-wrap items-center gap-2 pt-8">
          <Button variant="accent" asChild>
            <Link to={review.to}>
              开始审核
              <ArrowRight data-icon="inline-end" />
            </Link>
          </Button>
        </div>
      </section>
    );
  }

  const { project } = focus;
  return (
    <section
      aria-label="开始新的拆解"
      className="light-table flex min-h-[420px] w-full flex-col p-5 sm:p-6"
    >
      <div className="flex items-center justify-between gap-3">
        <span className="inline-flex items-center gap-1.5 rounded-full border border-(--color-border) bg-(--color-panel) px-2 py-0.5 text-[10px] font-medium text-(--color-muted)">
          <Clapperboard size={12} aria-hidden="true" />
          待开始
        </span>
        {project && (
          <span className="font-mono text-[10px] tabular-nums text-(--color-muted)">
            {project.video_count}/10 集
          </span>
        )}
      </div>

      <div className="mt-6 min-w-0">
        <h2 className="line-clamp-2 text-[26px] leading-[1.15] font-semibold tracking-[-0.02em] text-balance sm:text-[30px]">
          开始新的拆解
        </h2>
        <p className="mt-2 flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-(--color-muted)">
          {project ? (
            <>
              <span className="truncate">最近项目《{project.title}》</span>
              <span aria-hidden="true">·</span>
              <span className="font-mono tabular-nums">{shortTime(project.created_at)}</span>
            </>
          ) : (
            <span>还没有进行中的拆解</span>
          )}
        </p>
      </div>

      <ol className="mt-6 flex flex-wrap gap-2" aria-label="开始拆解的步骤">
        {["导入视频", "开始拆解", "终审入库"].map((label, index) => (
          <li
            key={label}
            className="inline-flex items-center gap-1.5 rounded-lg border border-(--color-border) bg-(--color-panel)/60 px-2.5 py-1.5 text-[11px] text-(--color-text)"
          >
            <span className="font-mono text-[9px] text-(--color-muted)">
              {String(index + 1).padStart(2, "0")}
            </span>
            {label}
          </li>
        ))}
      </ol>

      <div className="mt-auto flex flex-wrap items-center gap-2 pt-8">
        <Button variant="accent" onClick={onCreateProject}>
          <Plus />
          新建项目
        </Button>
        {project && (
          <Button variant="outline" asChild>
            <Link to={`/projects/${project.id}`}>
              打开最近项目
              <ArrowUpRight data-icon="inline-end" />
            </Link>
          </Button>
        )}
      </div>
    </section>
  );
}
