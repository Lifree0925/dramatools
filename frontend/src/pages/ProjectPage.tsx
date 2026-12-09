import { useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import {
  Archive,
  ArrowLeft,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Clapperboard,
  Cpu,
  Pencil,
  RotateCw,
  Sparkles,
  Upload,
  UserMinus,
} from "lucide-react";
import { PageShell } from "../components/PageShell";
import { ImportVideoDialog } from "../components/ImportVideoDialog";
import { ShowDetailBody } from "../components/ShowViews";
import { ProjectStatusTag } from "../components/ProjectStatus";
import { DetailSkeleton, EmptyState, ErrorNotice, Spinner } from "../components/States";
import { Tag } from "../components/Tag";
import { VideoPlayerDialog } from "../components/VideoPlayerDialog";
import { TaskDetailBody } from "../components/task-detail/TaskDetailBody";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { useTaskDetail } from "../api/artifacts";
import {
  isActiveTask,
  isAwaitingTaskReview,
  useCreateTask,
  useRetryTask,
  useTasks,
  type Task,
} from "../api/tasks";
import {
  PROJECT_CAPACITY,
  projectKeys,
  useAddVideoToProject,
  useArchiveProject,
  useCreateProjectTask,
  useProject,
  useRenameProject,
  type ProjectVideo,
} from "../api/projects";
import { errorMessage, formatDateTime, formatLayerModels } from "../lib/format";
import { formatDuration, latestTaskFor, mediaUrl } from "../lib/media";
import { readLastVideo } from "../lib/playback";

export default function ProjectPage() {
  const { id } = useParams();
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const queryClient = useQueryClient();
  const projectId = Number(id);
  const validId = Number.isInteger(projectId) && projectId > 0;
  const projectQuery = useProject(projectId, validId);
  const project = projectQuery.data;
  const tasksQuery = useTasks();
  const renameProject = useRenameProject(projectId);
  const archiveProject = useArchiveProject(projectId);
  const addVideo = useAddVideoToProject();
  const createProjectTask = useCreateProjectTask(projectId);
  const analyzedModels = formatLayerModels(project?.analyzed_models);

  const [renameOpen, setRenameOpen] = useState(false);
  const [title, setTitle] = useState("");
  const [archiveOpen, setArchiveOpen] = useState(false);
  const [importOpen, setImportOpen] = useState(false);
  const [reviewChoiceOpen, setReviewChoiceOpen] = useState(false);
  const [reAnalyzeOpen, setReAnalyzeOpen] = useState(false);
  const [reAnalyzeReset, setReAnalyzeReset] = useState(false);
  const [reportShowId, setReportShowId] = useState<number | null>(null);
  // 集列表默认收起，让内联任务详情更靠前
  const [episodesOpen, setEpisodesOpen] = useState(false);
  const [playingVideo, setPlayingVideo] = useState<{
    videoId: number;
    title: string;
  } | null>(null);

  const tasks = tasksQuery.data ?? [];
  const reviewTasks = tasks
    .filter((task) => task.project_id === projectId && isAwaitingTaskReview(task))
    .sort((a, b) => b.id - a.id);
  // 集列表固定按集号升序，未编号的集排在最后
  const videos = useMemo(
    () =>
      [...(project?.videos ?? [])].sort(
        (a, b) =>
          (a.ep_no ?? Number.MAX_SAFE_INTEGER) -
          (b.ep_no ?? Number.MAX_SAFE_INTEGER),
      ),
    [project?.videos],
  );

  // 会话内从主页返回时自动恢复上次播放的弹窗；弹窗自身会 seek 到上次进度并保持暂停
  const restoreAttempted = useRef(false);
  useEffect(() => {
    // oxlint-disable-next-line react/set-state-in-effect
    // 恢复依赖异步到达的集列表，属于一次性外部同步，restoreAttempted 守卫防重复
    if (restoreAttempted.current || project === undefined) return;
    restoreAttempted.current = true;
    const last = readLastVideo();
    if (last === null) return;
    const video = videos.find((item) => item.id === last.videoId);
    if (video !== undefined) {
      setPlayingVideo({ videoId: video.id, title: video.title });
    }
  }, [project, videos]);

  const taskParam = Number(params.get("task"));
  // tasks 数组每次渲染都是新引用，按内容拼 key 让 useMemo 依赖保持稳定
  const tasksKey = tasks
    .map((task) => `${task.id}:${task.status}:${task.stage}:${task.project_id}:${task.video_id}`)
    .join("|");
  const videosKey = videos.map((video) => `${video.id}:${video.ep_no ?? ""}`).join("|");
  // 项目页内联展示产物：URL 指定优先，否则默认最新整剧任务，再退回最新任务
  const taskCandidates = useMemo(
    () =>
      tasks
        .filter(
          (task) =>
            task.project_id === projectId ||
            (task.video_id != null &&
              videos.some((video) => video.id === task.video_id)),
        )
        .sort((a, b) => b.id - a.id),
    // eslint-disable-next-line react-hooks/exhaustive-deps -- tasksKey/videosKey 是 tasks/videos 的内容代理
    [tasksKey, videosKey, projectId],
  );
  const selectedTaskId = useMemo(() => {
    if (taskCandidates.some((task) => task.id === taskParam)) return taskParam;
    const projectTask = taskCandidates.find(
      (task) =>
        task.project_id != null &&
        task.stage !== "failed" &&
        task.stage !== "canceled",
    );
    return projectTask?.id ?? taskCandidates[0]?.id ?? null;
  }, [taskCandidates, taskParam]);
  const detailQuery = useTaskDetail(selectedTaskId ?? 0, selectedTaskId != null);

  // 项目状态可能停在 analyzing（历史数据），任务侧已 done/出报告也算拆解完成
  const projectAnalyzed =
    project?.status === "done" ||
    taskCandidates.some(
      (task) =>
        task.project_id === projectId &&
        (task.stage === "done" || task.show_id != null),
    );

  const refreshProject = () => {
    // 项目详情聚合了集状态，单集操作后一并失效，避免等轮询才更新
    void queryClient.invalidateQueries({ queryKey: projectKeys.all });
  };

  const openRename = () => {
    renameProject.reset();
    setTitle(project?.title ?? "");
    setRenameOpen(true);
  };

  const openImport = () => {
    addVideo.reset();
    setImportOpen(true);
  };

  const handleRename = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const value = title.trim();
    if (!value || value === project?.title || renameProject.isPending) return;
    renameProject.mutate(value, { onSuccess: () => setRenameOpen(false) });
  };

  const handleArchive = () => {
    archiveProject.mutate(undefined, {
      onSuccess: () => {
        setArchiveOpen(false);
        navigate("/");
      },
    });
  };

  const handleImported = async (videoId: number) => {
    // 多选上传逐集调用；失败交给弹窗汇总，未成功的集不会中断后续文件
    await addVideo.mutateAsync({ projectId, videoId });
    refreshProject();
  };

  const startProjectTask = (autoReview: boolean, reset = false) => {
    createProjectTask.mutate(
      { auto_review: autoReview, reset },
      {
        onSuccess: ({ task_id }) => {
          setReviewChoiceOpen(false);
          setReAnalyzeReset(false);
          navigate(`/projects/${projectId}?task=${task_id}`);
        },
      },
    );
  };

  return (
    <PageShell
      title={project?.title ?? "项目"}
      leading={
        <Button
          type="button"
          variant="ghost"
          size="icon-sm"
          asChild
          aria-label="返回工作台"
        >
          <Link to="/">
            <ArrowLeft />
          </Link>
        </Button>
      }
      description={
        project ? (
          <span className="flex flex-wrap items-center gap-2">
            <ProjectStatusTag status={project.status} />
            {project.archived && (
              <Badge variant="secondary" className="text-(--color-muted)">
                已归档
              </Badge>
            )}
            <span>
              {videos.length}/{PROJECT_CAPACITY} 集
            </span>
            <span>{formatDateTime(project.created_at)}</span>
            {analyzedModels && (
              <span
                className="inline-flex min-w-0 items-center gap-1"
                title={`拆解模型：${analyzedModels}`}
              >
                <Cpu className="size-3.5 shrink-0" />
                <span className="truncate">拆解模型：{analyzedModels}</span>
              </span>
            )}
          </span>
        ) : undefined
      }
      actions={
        <>
          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            onClick={openRename}
            disabled={!project}
            aria-label="重命名项目"
            title="重命名项目"
          >
            <Pencil />
          </Button>
          {project && !project.archived && (
            <Button
              type="button"
              variant="ghost"
              size="icon-sm"
              onClick={() => {
                archiveProject.reset();
                setArchiveOpen(true);
              }}
              aria-label="归档项目"
              title="归档项目"
            >
              <Archive />
            </Button>
          )}
        </>
      }
    >
      <div className="space-y-8">
        {!validId ? (
          <div className="space-y-4">
            <ErrorNotice message="项目不存在" />
            <Button type="button" variant="outline" size="sm" asChild>
              <Link to="/">
                <ArrowLeft />
                返回工作台
              </Link>
            </Button>
          </div>
        ) : projectQuery.isPending ? (
          <DetailSkeleton />
        ) : projectQuery.isError ? (
          <div className="space-y-4">
            <ErrorNotice
              message={errorMessage(projectQuery.error)}
              onRetry={() => void projectQuery.refetch()}
            />
            <Button type="button" variant="outline" size="sm" asChild>
              <Link to="/">
                <ArrowLeft />
                返回工作台
              </Link>
            </Button>
          </div>
        ) : project ? (
          <section className="space-y-4">
            <div className="flex flex-wrap items-center gap-2">
              <button
                type="button"
                onClick={() => setEpisodesOpen((open) => !open)}
                aria-expanded={episodesOpen}
                className="flex items-center gap-2 rounded-md text-sm font-medium focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:outline-none"
              >
                {episodesOpen ? (
                  <ChevronUp className="size-4 text-(--color-muted)" />
                ) : (
                  <ChevronDown className="size-4 text-(--color-muted)" />
                )}
                集列表
                <Badge variant="secondary" className="text-(--color-muted)">
                  {videos.length}/{PROJECT_CAPACITY}
                </Badge>
              </button>
              <Button
                type="button"
                size="sm"
                className="ml-auto"
                disabled={!project || project.videos.length === 0 || createProjectTask.isPending}
                title={project && project.videos.length === 0 ? "请先添加集" : undefined}
                onClick={() => {
                  createProjectTask.reset();
                  if (projectAnalyzed) {
                    setReAnalyzeOpen(true);
                  } else {
                    setReviewChoiceOpen(true);
                  }
                }}
              >
                {projectAnalyzed ? <CheckCircle2 /> : <Sparkles />}
                {createProjectTask.isPending
                  ? "提交中…"
                  : projectAnalyzed
                    ? "已拆解"
                    : "整剧拆解"}
              </Button>
              {!project.from_trending && (
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={openImport}
                  disabled={videos.length >= PROJECT_CAPACITY}
                  title={
                    videos.length >= PROJECT_CAPACITY ? "已满 10 集" : undefined
                  }
                >
                  <Upload />
                  导入视频
                </Button>
              )}
            </div>

            {createProjectTask.isError && (
              <ErrorNotice message={errorMessage(createProjectTask.error)} />
            )}

            {addVideo.isError && (
              <ErrorNotice message={errorMessage(addVideo.error)} />
            )}

            {episodesOpen &&
              (videos.length === 0 ? (
                <EmptyState
                  icon={Clapperboard}
                  title="还没有集"
                  action={
                    project.from_trending ? undefined : (
                      <Button
                        type="button"
                        variant="outline"
                        onClick={openImport}
                      >
                        <Upload />
                        导入视频
                      </Button>
                    )
                  }
                />
              ) : (
                <div className="space-y-3">
                  {videos.map((video) => (
                    <EpisodeRow
                      key={video.id}
                      video={video}
                      tasks={tasks}
                      projectId={projectId}
                      onPlay={() =>
                        setPlayingVideo({
                          videoId: video.id,
                          title: video.title,
                        })
                      }
                      onViewReport={setReportShowId}
                    />
                  ))}
                </div>
              ))}
          </section>
        ) : null}

        {detailQuery.data && <TaskDetailBody detail={detailQuery.data} />}

        {reviewTasks.length > 0 && (
          <section className="space-y-3">
            <h2 className="text-sm font-medium">待审核</h2>
            {reviewTasks.map((task) => (
              <Card
                key={task.id}
                className="flex-row flex-wrap items-center justify-between gap-3 p-4"
              >
                <div className="flex min-w-0 items-center gap-2">
                  <span className="truncate text-sm font-medium">
                    {task.video_title || "整剧拆解"}
                  </span>
                  <Tag tone="warning">{task.stage_label}</Tag>
                </div>
                <Button size="sm" asChild>
                  {task.stage === "awaiting_report_review" ? (
                    <Link to={`/tasks/${task.id}/review`}>审核卡片</Link>
                  ) : (
                    <Link to={`/projects/${projectId}?task=${task.id}`}>确认锚点</Link>
                  )}
                </Button>
              </Card>
            ))}
          </section>
        )}
      </div>

      <Dialog
        open={renameOpen}
        onOpenChange={(open) => {
          if (!renameProject.isPending) setRenameOpen(open);
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>重命名项目</DialogTitle>
          </DialogHeader>
          <form onSubmit={handleRename} className="space-y-4">
            <Input
              value={title}
              onChange={(event) => setTitle(event.target.value)}
              placeholder="项目名称"
              aria-label="项目名称"
              autoFocus
              maxLength={100}
              disabled={renameProject.isPending}
            />
            {renameProject.error && (
              <ErrorNotice message={errorMessage(renameProject.error)} />
            )}
            <DialogFooter>
              <Button
                type="button"
                variant="outline"
                onClick={() => setRenameOpen(false)}
                disabled={renameProject.isPending}
              >
                取消
              </Button>
              <Button
                type="submit"
                disabled={
                  !title.trim() ||
                  title.trim() === project?.title ||
                  renameProject.isPending
                }
              >
                {renameProject.isPending ? <Spinner /> : <Pencil />}
                保存
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>

      <Dialog
        open={archiveOpen}
        onOpenChange={(open) => {
          if (!archiveProject.isPending) setArchiveOpen(open);
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>归档项目？</DialogTitle>
            <DialogDescription>
              《{project?.title}》归档后可在工作台「项目」抽屉的「已归档」中查看与删除。
            </DialogDescription>
          </DialogHeader>
          {archiveProject.error && (
            <ErrorNotice message={errorMessage(archiveProject.error)} />
          )}
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              onClick={() => setArchiveOpen(false)}
              disabled={archiveProject.isPending}
            >
              取消
            </Button>
            <Button
              type="button"
              variant="accent"
              onClick={handleArchive}
              disabled={archiveProject.isPending}
            >
              {archiveProject.isPending ? <Spinner /> : <Archive />}
              归档
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={reAnalyzeOpen} onOpenChange={setReAnalyzeOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>重新拆解整剧？</DialogTitle>
            <DialogDescription>将清空既有结果，从零开始重新拆解。</DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              onClick={() => setReAnalyzeOpen(false)}
            >
              取消
            </Button>
            <Button
              type="button"
              onClick={() => {
                setReAnalyzeOpen(false);
                setReAnalyzeReset(true);
                setReviewChoiceOpen(true);
              }}
            >
              重新拆解
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog
        open={reviewChoiceOpen}
        onOpenChange={(open) => {
          if (!createProjectTask.isPending) {
            setReviewChoiceOpen(open);
            if (!open) setReAnalyzeReset(false);
          }
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>AI 审核</DialogTitle>
          </DialogHeader>
          <div className="grid gap-2">
            <Button
              type="button"
              variant="outline"
              className="h-auto w-full justify-start gap-3 py-3 text-left"
              disabled={createProjectTask.isPending}
              onClick={() => startProjectTask(true, reAnalyzeReset)}
            >
              {createProjectTask.isPending &&
              createProjectTask.variables?.auto_review === true ? (
                <Spinner />
              ) : (
                <Sparkles />
              )}
              <span className="flex min-w-0 flex-col gap-0.5 whitespace-normal">
                <span className="font-medium">AI 审核</span>
                <span className="text-xs font-normal text-(--color-muted)">
                  拆解完成后 AI 自动审核并入库
                </span>
              </span>
            </Button>
            <Button
              type="button"
              variant="outline"
              className="h-auto w-full justify-start gap-3 py-3 text-left"
              disabled={createProjectTask.isPending}
              onClick={() => startProjectTask(false, reAnalyzeReset)}
            >
              {createProjectTask.isPending &&
              createProjectTask.variables?.auto_review === false ? (
                <Spinner />
              ) : (
                <CheckCircle2 />
              )}
              <span className="flex min-w-0 flex-col gap-0.5 whitespace-normal">
                <span className="font-medium">人工审核</span>
                <span className="text-xs font-normal text-(--color-muted)">
                  拆解完成后由你终审
                </span>
              </span>
            </Button>
          </div>
          {createProjectTask.isError && (
            <ErrorNotice message={errorMessage(createProjectTask.error)} />
          )}
        </DialogContent>
      </Dialog>

      <ImportVideoDialog
        open={importOpen}
        onOpenChange={setImportOpen}
        onImported={handleImported}
        disabled={addVideo.isPending}
        remaining={PROJECT_CAPACITY - videos.length}
      />

      <Dialog
        open={reportShowId != null}
        onOpenChange={(open) => {
          if (!open) setReportShowId(null);
        }}
      >
        <DialogContent className="max-h-[86vh] w-[min(92vw,880px)] overflow-y-auto border-(--color-border) bg-(--color-surface) p-0">
          {reportShowId != null && <ShowDetailBody showId={reportShowId} />}
        </DialogContent>
      </Dialog>

      <VideoPlayerDialog
        videoId={playingVideo?.videoId ?? null}
        title={playingVideo?.title}
        open={playingVideo !== null}
        onOpenChange={(open) => {
          if (!open) setPlayingVideo(null);
        }}
      />
    </PageShell>
  );
}

function EpisodeRow({
  video,
  tasks,
  projectId,
  onPlay,
  onViewReport,
}: {
  video: ProjectVideo;
  tasks: Task[];
  projectId: number;
  onPlay: () => void;
  onViewReport: (showId: number) => void;
}) {
  const navigate = useNavigate();
  const {
    mutate: createTask,
    isPending: isCreatingTask,
    error: createTaskError,
  } = useCreateTask(video.id);
  const {
    mutate: retryTask,
    isPending: isRetryingTask,
  } = useRetryTask();
  const latestTask = latestTaskFor(tasks, video.id);
  const taskActive = latestTask !== null && isActiveTask(latestTask);
  const analyzed = latestTask?.stage === "done" || latestTask?.show_id != null;
  const [confirmOpen, setConfirmOpen] = useState(false);

  const analyze = (reset = false) =>
    createTask(reset ? { reset: true } : undefined, {
      onSuccess: ({ task_id }) => {
        setConfirmOpen(false);
        navigate(`/projects/${projectId}?task=${task_id}`);
      },
    });

  return (
    <Card className="gap-0 p-0">
      <div className="flex flex-wrap items-center gap-3 px-4 py-3">
        <Badge
          variant="secondary"
          className="h-7 min-w-14 justify-center rounded-md px-2 font-mono text-xs"
        >
          {video.ep_no == null ? "未编号" : `EP${video.ep_no}`}
        </Badge>

        <button
          type="button"
          onClick={onPlay}
          aria-label={`播放 ${video.title}`}
          className="shrink-0 overflow-hidden rounded transition-opacity hover:opacity-80 focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:outline-none"
        >
          <img
            src={mediaUrl(`/videos/${video.id}/cover`)}
            alt=""
            className="h-16 w-28 rounded bg-(--color-panel2) object-contain"
            onError={(event) => {
              // 尚未抽帧时接口 404，留空占位而不是显示破图
              event.currentTarget.style.visibility = "hidden";
            }}
          />
        </button>

        <div className="min-w-0 flex-1">
          <button
            type="button"
            onClick={onPlay}
            title={video.title}
            className="block w-full truncate text-left text-sm font-medium hover:underline"
          >
            {video.ep_no != null ? `第${video.ep_no}集` : video.title}
          </button>
          <div className="mt-1 flex flex-wrap items-center gap-2 text-xs text-(--color-muted)">
            <span>{formatDuration(video.duration_s)}</span>
            {analyzed && latestTask?.show_id != null && (
              <button
                type="button"
                onClick={() => onViewReport(latestTask.show_id ?? 0)}
                className="text-(--color-success) hover:underline"
              >
                查看报告
              </button>
            )}
            {taskActive && latestTask && (
              <span className="text-(--color-info)">{latestTask.stage_label}</span>
            )}
            {latestTask?.stage === "canceled" && <span>任务已取消</span>}
          </div>
        </div>

        <div className="flex shrink-0 flex-wrap items-center gap-1">
          <Button
            type="button"
            size="sm"
            onClick={() => (analyzed ? setConfirmOpen(true) : analyze())}
            disabled={isCreatingTask || taskActive}
          >
            {isCreatingTask || taskActive ? (
              <Spinner />
            ) : analyzed ? (
              <RotateCw />
            ) : (
              <Sparkles />
            )}
            {isCreatingTask || taskActive
              ? "拆解中"
              : analyzed
                ? "重新拆解"
                : "拆解"}
          </Button>

          <Button
            type="button"
            variant="ghost"
            size="sm"
            disabled
            title="移出功能待集成"
            className="text-(--color-danger) hover:bg-(--color-danger-soft) hover:text-(--color-danger)"
          >
            <UserMinus />
            移出
          </Button>
        </div>
      </div>

      {(createTaskError || latestTask?.stage === "failed") && (
        <div className="space-y-2 px-4 pb-3">
          {latestTask?.stage === "failed" && (
            <ErrorNotice
              message={latestTask.error ?? "拆解任务失败"}
              action={
                <Button
                  variant="link"
                  size="xs"
                  disabled={isRetryingTask}
                  className="h-auto shrink-0 px-0 text-(--color-danger) hover:text-(--color-danger-hover)"
                  onClick={() => latestTask && retryTask(latestTask.id)}
                >
                  {isRetryingTask && <Spinner />}
                  重试
                </Button>
              }
            />
          )}
          {createTaskError && (
            <ErrorNotice message={errorMessage(createTaskError)} />
          )}
        </div>
      )}

      <Dialog
        open={confirmOpen}
        onOpenChange={(open) => {
          if (!isCreatingTask) setConfirmOpen(open);
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>重新拆解该集？</DialogTitle>
            <DialogDescription>将清空既有结果，从零开始重新拆解。</DialogDescription>
          </DialogHeader>
          {createTaskError && (
            <ErrorNotice message={errorMessage(createTaskError)} />
          )}
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              onClick={() => setConfirmOpen(false)}
              disabled={isCreatingTask}
            >
              取消
            </Button>
            <Button
              type="button"
              onClick={() => analyze(true)}
              disabled={isCreatingTask}
            >
              {isCreatingTask && <Spinner />}
              重新拆解
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </Card>
  );
}
