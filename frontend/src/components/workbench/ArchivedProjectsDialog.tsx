/** 已归档项目浮层：集中查看归档任务，并提供项目删除入口。 */

import { useState } from "react";
import { Link } from "react-router-dom";
import { Archive, Trash2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { ErrorNotice, ListSkeleton, Spinner } from "../States";
import { Tag } from "../Tag";
import { errorMessage, formatDateTime } from "../../lib/format";
import {
  useDeleteProject,
  useProjects,
  type ProjectSummary,
} from "../../api/projects";
import { useTasks, type Task } from "../../api/tasks";

function ArchivedProjectGroup({
  project,
  tasks,
}: {
  project: ProjectSummary;
  tasks: Task[];
}) {
  const remove = useDeleteProject(project.id);
  const [confirmOpen, setConfirmOpen] = useState(false);
  const archivedTasks = tasks
    .filter((task) => task.project_id === project.id)
    .sort((a, b) => b.id - a.id);

  const openConfirm = () => {
    remove.reset();
    setConfirmOpen(true);
  };

  const confirmDelete = () => {
    remove.mutate(undefined, { onSuccess: () => setConfirmOpen(false) });
  };

  return (
    <section className="space-y-2 rounded-lg border border-(--color-border) p-3">
      <header className="flex items-center gap-3">
        <div className="min-w-0 flex-1">
          <p className="truncate text-sm font-medium">{project.title}</p>
          <p className="mt-0.5 text-xs text-(--color-muted)">
            {project.video_count}/10 集
          </p>
        </div>
        <Button
          type="button"
          variant="destructive"
          size="sm"
          onClick={openConfirm}
          disabled={remove.isPending}
        >
          {remove.isPending ? <Spinner /> : <Trash2 />}
          删除项目
        </Button>
      </header>

      {archivedTasks.length === 0 ? (
        <p className="px-2 py-1 text-xs text-(--color-muted)">暂无归档任务</p>
      ) : (
        <div className="space-y-0.5">
          {archivedTasks.map((task) => (
            <Link
              key={task.id}
              to={
                task.project_id != null
                  ? `/projects/${task.project_id}?task=${task.id}`
                  : task.video_id != null
                    ? `/videos/${task.video_id}?task=${task.id}`
                    : `/tasks`
              }
              className="flex items-center gap-2 rounded-md px-2 py-1.5 transition-colors hover:bg-(--color-panel) focus-visible:ring-2 focus-visible:ring-(--color-accent)/35 focus-visible:outline-none"
            >
              <span className="min-w-0 flex-1 truncate text-[13px]">
                {task.video_title || "整剧拆解"}
              </span>
              <Tag tone="neutral">{task.stage_label}</Tag>
              <span className="shrink-0 font-mono text-[10px] tabular-nums text-(--color-muted)">
                {formatDateTime(task.created_at)}
              </span>
            </Link>
          ))}
        </div>
      )}

      <Dialog
        open={confirmOpen}
        onOpenChange={(open) => {
          if (!remove.isPending) setConfirmOpen(open);
        }}
      >
        <DialogContent showCloseButton={!remove.isPending}>
          <DialogHeader>
            <DialogTitle>删除已归档项目？</DialogTitle>
            <DialogDescription>
              《{project.title}》及其任务、视频与报告将被删除，此操作无法撤销。
            </DialogDescription>
          </DialogHeader>
          {remove.isError && (
            <ErrorNotice message={errorMessage(remove.error)} />
          )}
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              onClick={() => setConfirmOpen(false)}
              disabled={remove.isPending}
            >
              取消
            </Button>
            <Button
              type="button"
              variant="destructive"
              onClick={confirmDelete}
              disabled={remove.isPending}
              className="bg-(--color-danger-fill) text-(--color-on-danger) hover:bg-(--color-danger-fill-hover) focus-visible:ring-danger/20"
            >
              {remove.isPending ? <Spinner /> : <Trash2 />}
              确认删除
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </section>
  );
}

export function ArchivedProjectsDialog({
  open,
  onClose,
}: {
  open: boolean;
  onClose: () => void;
}) {
  const projectsQuery = useProjects(true);
  const tasksQuery = useTasks(true);
  const projects = [...(projectsQuery.data ?? [])].sort((a, b) =>
    b.created_at.localeCompare(a.created_at),
  );
  const tasks = tasksQuery.data ?? [];
  const loading = projectsQuery.isPending || tasksQuery.isPending;
  const error = projectsQuery.error ?? tasksQuery.error;

  const retry = () => {
    void projectsQuery.refetch();
    void tasksQuery.refetch();
  };

  return (
    <Dialog open={open} onOpenChange={(next) => !next && onClose()}>
      <DialogContent className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>已归档项目</DialogTitle>
          <DialogDescription>
            归档项目不会出现在工作台；删除会连同任务、视频与报告一并清理。
          </DialogDescription>
        </DialogHeader>

        <div className="max-h-[60vh] space-y-2 overflow-y-auto pr-1">
          {loading ? (
            <ListSkeleton rows={2} />
          ) : error ? (
            <ErrorNotice message={errorMessage(error)} onRetry={retry} />
          ) : projects.length === 0 ? (
            <div className="flex flex-col items-center gap-2 py-10 text-center text-(--color-muted)">
              <Archive size={20} aria-hidden="true" />
              <p className="text-xs">暂无已归档项目</p>
            </div>
          ) : (
            projects.map((project) => (
              <ArchivedProjectGroup
                key={project.id}
                project={project}
                tasks={tasks}
              />
            ))
          )}
        </div>

        <DialogFooter>
          <Button type="button" variant="outline" onClick={onClose}>
            关闭
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
