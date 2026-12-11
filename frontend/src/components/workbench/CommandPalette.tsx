import { useEffect, useMemo, useRef, useState, type KeyboardEvent } from "react";
import { useNavigate } from "react-router-dom";
import * as DialogPrimitive from "@radix-ui/react-dialog";
import {
  ArrowUpRight,
  CornerDownLeft,
  FileText,
  Flame,
  FolderKanban,
  ListChecks,
  Plus,
  Search,
  Settings,
  type LucideIcon,
} from "lucide-react";
import { cn } from "@/lib/utils";
import type { ProjectSummary } from "../../api/projects";
import type { ShowListItem } from "../../api/reports";
import type { Task } from "../../api/tasks";

interface CommandItem {
  id: string;
  group: string;
  label: string;
  meta: string;
  monoMeta?: boolean;
  icon: LucideIcon;
  to?: string;
  action?: () => void;
}

export function CommandPalette({
  projects,
  shows,
  tasks,
  onCreateProject,
  onClose,
}: {
  projects: ProjectSummary[];
  shows: ShowListItem[];
  tasks: Task[];
  onCreateProject: () => void;
  onClose: () => void;
}) {
  const navigate = useNavigate();
  const [query, setQuery] = useState("");
  // -1 = 无键盘选中：打开时不预设高亮，hover 背景由 CSS 承担
  const [active, setActive] = useState(-1);
  const listRef = useRef<HTMLDivElement>(null);

  const items = useMemo<CommandItem[]>(() => {
    const q = query.trim().toLowerCase();
    const match = (value: string) => !q || value.toLowerCase().includes(q);
    const actions: CommandItem[] = [
      {
        id: "action-new",
        group: "快捷操作",
        label: "新建项目",
        meta: "操作",
        icon: Plus,
        action: onCreateProject,
      },
      {
        id: "action-trending",
        group: "快捷操作",
        label: "打开热播榜",
        meta: "页面",
        icon: Flame,
        to: "/trending",
      },
      {
        id: "action-settings",
        group: "快捷操作",
        label: "打开设置",
        meta: "页面",
        icon: Settings,
        to: "/settings",
      },
    ].filter((item) => match(item.label));

    const projectItems: CommandItem[] = projects
      .filter((project) => match(project.title))
      .slice(0, 6)
      .map((project) => ({
        id: `project-${project.id}`,
        group: "项目",
        label: project.title,
        meta: `${project.video_count}/10 集`,
        monoMeta: true,
        icon: FolderKanban,
        to: `/projects/${project.id}`,
      }));

    const reportItems: CommandItem[] = shows
      .filter((show) => match(`${show.title} ${show.engines.join(" ")}`))
      .slice(0, 6)
      .map((show) => ({
        id: `show-${show.id}`,
        group: "报告",
        label: show.title,
        meta: show.review_status === "approved" ? "已入库" : "待审核",
        icon: FileText,
        to: `/reports/${show.id}`,
      }));

    const taskItems: CommandItem[] = tasks
      .filter((task) => match(`${task.video_title} #${task.id} ${task.stage_label}`))
      .slice(0, 6)
      .map((task) => ({
        id: `task-${task.id}`,
        group: "任务",
        label: task.video_title,
        meta: task.stage_label,
        icon: ListChecks,
        to:
          task.stage === "awaiting_report_review"
            ? `/tasks/${task.id}/review`
            : task.project_id != null
              ? `/projects/${task.project_id}?task=${task.id}`
              : task.video_id != null
                ? `/videos/${task.video_id}?task=${task.id}`
                : `/tasks`,
      }));

    return [...actions, ...projectItems, ...reportItems, ...taskItems];
  }, [projects, shows, tasks, query, onCreateProject]);

  const activeItem = active >= 0 && active < items.length ? items[active] : undefined;

  useEffect(() => {
    listRef.current
      ?.querySelector(`[data-index="${active}"]`)
      ?.scrollIntoView({ block: "nearest" });
  }, [active]);

  const run = (item: CommandItem) => {
    onClose();
    if (item.action) item.action();
    else if (item.to) navigate(item.to);
  };

  const onKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    if (event.key === "ArrowDown") {
      event.preventDefault();
      setActive((index) => Math.min(index + 1, items.length - 1));
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      setActive((index) => Math.max(index - 1, -1));
    } else if (event.key === "Enter" && activeItem) {
      event.preventDefault();
      run(activeItem);
    }
  };

  let lastGroup = "";

  return (
    <DialogPrimitive.Root open onOpenChange={(open) => !open && onClose()}>
      <DialogPrimitive.Portal>
        <DialogPrimitive.Overlay className="fixed inset-0 z-50 bg-black/20 backdrop-blur-[2px] data-open:animate-in data-open:fade-in-0 data-closed:animate-out data-closed:fade-out-0 dark:bg-black/60" />
        <DialogPrimitive.Content className="fixed top-[12vh] left-1/2 z-50 w-[min(92vw,620px)] -translate-x-1/2 overflow-hidden rounded-xl border border-(--color-border-strong) bg-(--color-surface) shadow-2xl outline-none data-open:animate-in data-open:fade-in-0 data-open:zoom-in-95 data-closed:animate-out data-closed:fade-out-0 data-closed:zoom-out-95">
          <DialogPrimitive.Title className="sr-only">搜索工作区</DialogPrimitive.Title>
          <DialogPrimitive.Description className="sr-only">
            搜索项目、报告、任务或执行快捷操作
          </DialogPrimitive.Description>

          <div className="flex items-center gap-2 border-b border-(--color-border) px-3 transition-colors focus-within:bg-(--color-panel)/40 focus-within:ring-2 focus-within:ring-(--color-accent)/20 focus-within:ring-inset">
            <Search size={16} aria-hidden="true" className="shrink-0 text-(--color-muted)" />
            <input
              autoFocus
              value={query}
              onChange={(event) => {
                setQuery(event.target.value);
                setActive(-1);
              }}
              onKeyDown={onKeyDown}
              aria-label="搜索工作区"
              role="combobox"
              aria-expanded="true"
              aria-controls="command-results"
              aria-autocomplete="list"
              aria-activedescendant={activeItem ? `cmd-item-${active}` : undefined}
              placeholder="搜索项目、报告、任务"
              className="h-11 min-w-0 flex-1 bg-transparent text-sm outline-none placeholder:text-(--color-muted)"
              autoComplete="off"
              spellCheck={false}
            />
            <kbd className="rounded border border-(--color-border) bg-(--color-panel) px-1.5 py-0.5 font-mono text-[9px] text-(--color-muted)">
              ESC
            </kbd>
          </div>

          <div
            ref={listRef}
            id="command-results"
            role="listbox"
            aria-label="搜索结果"
            // 鼠标接管后清除键盘选中，背景只随 hover 出现与消失
            onMouseMove={() => {
              if (active >= 0) setActive(-1);
            }}
            className="max-h-[56vh] overflow-y-auto p-1.5"
          >
            {items.length === 0 ? (
              <p className="px-3 py-10 text-center text-xs text-(--color-muted)">
                没有匹配的项目、报告或任务
              </p>
            ) : (
              items.map((item, index) => {
                const Icon = item.icon;
                const showGroup = item.group !== lastGroup;
                lastGroup = item.group;
                return (
                  <div key={item.id}>
                    {showGroup && (
                      <div className="px-2.5 pt-3 pb-1 text-[10px] font-medium tracking-[0.06em] text-(--color-muted)">
                        {item.group}
                      </div>
                    )}
                    <button
                      type="button"
                      role="option"
                      id={`cmd-item-${index}`}
                      tabIndex={-1}
                      aria-selected={index === active}
                      data-index={index}
                      onClick={() => run(item)}
                      className={cn(
                        "group flex w-full items-center gap-2.5 rounded-md px-2.5 py-2 text-left transition-colors",
                        index === active
                          ? "bg-(--color-panel2) text-(--color-text)"
                          : "text-(--color-muted) hover:bg-(--color-panel2)/60 hover:text-(--color-text)",
                      )}
                    >
                      <Icon
                        size={15}
                        aria-hidden="true"
                        className={index === active ? "text-(--color-accent)" : undefined}
                      />
                      <span className="min-w-0 flex-1 truncate text-[13px]">
                        {item.label}
                      </span>
                      <span
                        className={cn(
                          "shrink-0 text-[10px] tracking-wide text-(--color-muted)",
                          item.monoMeta && "font-mono tabular-nums",
                        )}
                      >
                        {item.meta}
                      </span>
                      <ArrowUpRight
                        size={13}
                        aria-hidden="true"
                        className="shrink-0 opacity-0 transition-opacity group-hover:opacity-100"
                      />
                    </button>
                  </div>
                );
              })
            )}
          </div>

          <div className="flex items-center gap-4 border-t border-(--color-border) px-3 py-2 font-mono text-[9px] tracking-[0.12em] text-(--color-muted)">
            <span className="flex items-center gap-1">
              <CornerDownLeft size={11} aria-hidden="true" />
              ENTER
            </span>
            <span>↑↓ 选择</span>
            <span className="ml-auto">{items.length} 项</span>
          </div>
        </DialogPrimitive.Content>
      </DialogPrimitive.Portal>
    </DialogPrimitive.Root>
  );
}
