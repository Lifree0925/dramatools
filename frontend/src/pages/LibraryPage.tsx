/** 爆款库页：本地剧集连续播放 + 已入库（approved）拆解报告列表。 */

import {
  Fragment,
  useEffect,
  useMemo,
  useRef,
  useState,
  type SyntheticEvent,
} from "react";
import { Link, Navigate, useParams } from "react-router-dom";
import * as DialogPrimitive from "@radix-ui/react-dialog";
import {
  ArrowLeft,
  Check,
  ChevronRight,
  Clapperboard,
  FileText,
  FolderOpen,
  Library,
  Maximize,
  Maximize2,
  Minimize,
  Pause,
  Pencil,
  Play,
  Search,
  SearchX,
  Trash2,
  Volume2,
  VolumeX,
  X,
} from "lucide-react";
import { invoke, isTauri } from "@tauri-apps/api/core";
import { getJson } from "../api/client";
import {
  useCleanupLibrary,
  useProjects,
  useRenameProject,
} from "../api/projects";
import {
  useRejectShow,
  useShow,
  useShows,
  type ShowListItem,
} from "../api/reports";
import { useVideos, type Video, type VideoSourceType } from "../api/videos";
import { useLibraryLabels, useSaveLibraryLabel } from "../api/settings";
import { ShowDetailView } from "../components/ShowViews";
import { ReportMarkdown } from "../components/ReportMarkdown";
import { PageShell } from "../components/PageShell";
import { Tag } from "../components/Tag";
import {
  EmptyState,
  ErrorNotice,
  ListSkeleton,
  Spinner,
} from "../components/States";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Separator } from "@/components/ui/separator";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { errorMessage, formatDateTime } from "../lib/format";
import { formatDuration, mediaUrl } from "../lib/media";
import {
  clearVideoProgress,
  readLibraryResume,
  writeLibraryResume,
  writeVideoProgress,
} from "../lib/playback";
import { cn } from "@/lib/utils";

const SOURCE_LABELS: Record<VideoSourceType, string> = {
  url: "链接下载",
  local: "本地导入",
};

interface PlaylistGroup {
  key: string;
  /** 项目分组才允许重命名；按来源分组的本地视频没有项目名。 */
  projectId: number | null;
  title: string;
  videos: Video[];
  latestId: number;
}

interface CleanupGroup {
  key: string;
  projectId: number | null;
  title: string;
  count: number;
}

interface ReportLookup {
  byVideo: Map<number, ShowListItem>;
  byProject: Map<number, ShowListItem>;
}

interface ResumePoint {
  time: number;
  play: boolean;
}

export default function LibraryPage() {
  const { showId } = useParams<{ showId: string }>();

  if (showId !== undefined) {
    const id = Number(showId);
    if (!Number.isInteger(id) || id <= 0) return <Navigate to="/library" replace />;
    return <ShowDetailView showId={id} backTo="/library" />;
  }

  return <LibraryList />;
}

function LibraryList() {
  const [reportsOpen, setReportsOpen] = useState(false);
  const [cleanupOpen, setCleanupOpen] = useState(false);
  // 详情目标由页面持有，播放器里的报告按钮可直接打开对应报告详情
  const [reportShowId, setReportShowId] = useState<number | null>(null);

  const videosQuery = useVideos();
  const projectsQuery = useProjects();
  const labelsQuery = useLibraryLabels();
  // 关联与计数用全量报告；浮层内的关键词只过滤浮层列表
  const allShowsQuery = useShows("", "approved");
  const videos = useMemo(() => videosQuery.data ?? [], [videosQuery.data]);
  const approvedShows = useMemo(
    () => allShowsQuery.data ?? [],
    [allShowsQuery.data],
  );

  const projectTitles = useMemo(
    () =>
      new Map(
        (projectsQuery.data ?? []).map((project) => [project.id, project.title]),
      ),
    [projectsQuery.data],
  );
  const groups = useMemo(
    () =>
      buildPlaylistGroups(videos, projectTitles, labelsQuery.data ?? {}),
    [videos, projectTitles, labelsQuery.data],
  );
  // 清理列表要包含没有视频的空项目，不能只从可播放分组推导。
  const cleanupGroups = useMemo<CleanupGroup[]>(() => {
    const rows: CleanupGroup[] = (projectsQuery.data ?? []).map((project) => ({
      key: `project-${project.id}`,
      projectId: project.id,
      title: project.title,
      count: project.video_count,
    }));
    for (const group of groups) {
      if (group.projectId === null) {
        rows.push({
          key: group.key,
          projectId: null,
          title: group.title,
          count: group.videos.length,
        });
      }
    }
    return rows;
  }, [projectsQuery.data, groups]);
  const episodeCount = useMemo(
    () => groups.reduce((total, group) => total + group.videos.length, 0),
    [groups],
  );
  const reportLookup = useMemo(
    () => buildReportLookup(approvedShows),
    [approvedShows],
  );
  const reportFor = (video: Video) =>
    reportLookup.byVideo.get(video.id) ??
    (video.project_id != null
      ? reportLookup.byProject.get(video.project_id)
      : undefined);

  const ready = !videosQuery.isPending && !allShowsQuery.isPending;
  const summary = [
    episodeCount > 0 ? `${episodeCount} 集` : null,
    approvedShows.length > 0 ? `${approvedShows.length} 份报告` : null,
  ]
    .filter(Boolean)
    .join(" · ");

  return (
    <PageShell
      title="爆款库"
      description={ready ? summary || undefined : undefined}
    >
      <div className="space-y-9">
        <section aria-label="拆解报告">
          <Card className="gap-0 p-0">
            <button
              type="button"
              aria-haspopup="dialog"
              onClick={() => {
                setReportShowId(null);
                setReportsOpen(true);
              }}
              className="group flex w-full items-center gap-3 px-4 py-3.5 text-left transition-colors hover:bg-(--color-panel)/70 focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:ring-inset focus-visible:outline-none sm:px-5"
            >
              <span className="flex size-8 shrink-0 items-center justify-center rounded-lg bg-(--color-panel) text-(--color-muted) transition-colors group-hover:text-(--color-text)">
                <FileText size={17} aria-hidden="true" />
              </span>
              <span className="min-w-0 flex-1">
                <span className="block text-sm font-medium">拆解报告</span>
                <span className="mt-0.5 block text-[11px] text-(--color-muted)">
                  {allShowsQuery.isPending
                    ? "读取中…"
                    : `已入库 ${approvedShows.length} 份`}
                </span>
              </span>
              <ChevronRight
                size={16}
                aria-hidden="true"
                className="shrink-0 text-(--color-muted) transition-transform duration-200 group-hover:translate-x-0.5"
              />
            </button>
          </Card>
        </section>

        <section className="space-y-3" aria-labelledby="library-episodes-title">
          <h2
            id="library-episodes-title"
            className="text-sm font-semibold tracking-[-0.01em]"
          >
            本地剧集
          </h2>

          {videosQuery.isPending ? (
            <ListSkeleton rows={2} />
          ) : videosQuery.isError ? (
            <ErrorNotice
              message={errorMessage(videosQuery.error)}
              onRetry={() => void videosQuery.refetch()}
            />
          ) : episodeCount === 0 ? (
            <EmptyState
              icon={Clapperboard}
              title="暂无可播放的剧集"
              action={
                <Button variant="outline" asChild>
                  <Link to="/trending">去热播榜下载</Link>
                </Button>
              }
            />
          ) : (
            <LocalEpisodePlayer
              groups={groups}
              reportFor={reportFor}
              onCleanup={() => setCleanupOpen(true)}
            />
          )}
        </section>
      </div>

      <LibraryReportsDialog
        open={reportsOpen}
        onOpenChange={(open) => {
          setReportsOpen(open);
          if (!open) setReportShowId(null);
        }}
        detailId={reportShowId}
        onSelectReport={setReportShowId}
        onBack={() => setReportShowId(null)}
      />

      <CleanupProjectsDialog
        open={cleanupOpen}
        onOpenChange={setCleanupOpen}
        groups={cleanupGroups}
      />
    </PageShell>
  );
}

function CleanupProjectsDialog({
  open,
  onOpenChange,
  groups,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  groups: CleanupGroup[];
}) {
  const cleanup = useCleanupLibrary();
  const [selected, setSelected] = useState<Set<string>>(() => new Set());

  const close = () => {
    if (cleanup.isPending) return;
    setSelected(new Set());
    cleanup.reset();
    onOpenChange(false);
  };

  const toggle = (key: string) => {
    setSelected((current) => {
      const next = new Set(current);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  const submit = () => {
    const chosen = groups.filter((group) => selected.has(group.key));
    if (chosen.length === 0) return;
    cleanup.mutate(
      {
        projectIds: chosen.flatMap((group) =>
          group.projectId === null ? [] : [group.projectId],
        ),
        sourceTypes: chosen.flatMap((group) =>
          group.projectId === null
            ? [group.key.replace(/^source-/, "")]
            : [],
        ),
      },
      {
        onSuccess: () => {
          setSelected(new Set());
          onOpenChange(false);
        },
      },
    );
  };

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (!next) close();
        else onOpenChange(true);
      }}
    >
      <DialogContent>
        <DialogHeader>
          <DialogTitle>清理数据</DialogTitle>
          <DialogDescription>
            选择要删除的项目或本地导入分组；剧集、视频文件与报告都会永久删除，不可恢复。
          </DialogDescription>
        </DialogHeader>
        {groups.length === 0 ? (
          <p className="py-6 text-center text-sm text-(--color-muted)">
            暂无可清理的数据
          </p>
        ) : (
          <div className="max-h-72 space-y-1 overflow-y-auto">
            {groups.map((group) => {
              const checked = selected.has(group.key);
              return (
                <button
                  key={group.key}
                  type="button"
                  role="checkbox"
                  aria-checked={checked}
                  onClick={() => toggle(group.key)}
                  className={cn(
                    "flex w-full items-center gap-2.5 rounded-lg border px-3 py-2 text-left transition-colors focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:outline-none",
                    checked
                      ? "border-(--color-danger-border) bg-(--color-danger-soft)"
                      : "border-(--color-border) hover:bg-(--color-panel)",
                  )}
                >
                  <span
                    className={cn(
                      "flex size-4 shrink-0 items-center justify-center rounded border",
                      checked
                        ? "border-(--color-danger) bg-(--color-danger) text-white"
                        : "border-(--color-border-strong)",
                    )}
                    aria-hidden="true"
                  >
                    {checked && <Check size={11} />}
                  </span>
                  <span className="min-w-0 flex-1 truncate text-sm">
                    {group.title}
                  </span>
                  <span className="shrink-0 text-[11px] text-(--color-muted) tabular-nums">
                    {group.count} 集
                  </span>
                </button>
              );
            })}
          </div>
        )}
        {cleanup.error && (
          <ErrorNotice message={errorMessage(cleanup.error)} />
        )}
        <DialogFooter>
          <Button
            type="button"
            variant="outline"
            onClick={close}
            disabled={cleanup.isPending}
          >
            取消
          </Button>
          <Button
            type="button"
            variant="destructive"
            onClick={submit}
            disabled={selected.size === 0 || cleanup.isPending}
          >
            <Trash2 size={14} aria-hidden="true" />
            删除{selected.size > 0 ? `（${selected.size}）` : ""}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function LocalEpisodePlayer({
  groups,
  reportFor,
  onCleanup,
}: {
  groups: PlaylistGroup[];
  reportFor: (video: Video) => ShowListItem | undefined;
  onCleanup: () => void;
}) {
  const videoRef = useRef<HTMLVideoElement>(null);
  const expandedVideoRef = useRef<HTMLVideoElement>(null);
  const playerRef = useRef<HTMLDivElement>(null);
  const inlineStageRef = useRef<HTMLDivElement>(null);
  const expandedStageRef = useRef<HTMLDivElement>(null);
  const listRef = useRef<HTMLDivElement>(null);
  const feedbackTimer = useRef<number | null>(null);
  // 原生 <video> 在同一元素内换 src 时保留音量与静音，显式记录以便恢复
  const mediaPrefs = useRef({ volume: 1, muted: false });
  // 页面播放器与放大浮层各有一个 video；进度和播放状态在这里统一后互相接续
  const playedRef = useRef(0);
  const playingRef = useRef(false);
  // 进度落盘节流时间戳
  const lastProgressSave = useRef(0);
  // 恢复现场只做一次，避免 groups 更新时把用户正在看的集重置回去
  const libraryRestored = useRef(false);
  // 点选集只是换片源，不能算用户已开始播放；播放键触发 onPlay 后才允许自动续播
  const userStartedRef = useRef(false);
  const inlineResume = useRef<ResumePoint | null>(null);
  const overlayResume = useRef<ResumePoint | null>(null);
  const [currentId, setCurrentId] = useState<number | null>(null);
  const [ended, setEnded] = useState(false);
  const [failed, setFailed] = useState(false);
  const [timing, setTiming] = useState({ played: 0, duration: 0 });
  const [playing, setPlaying] = useState(false);
  const [muted, setMuted] = useState(false);
  const [volume, setVolume] = useState(1);
  // 哪个播放器正处于全屏，控制条据此切换图标并撑满屏幕
  const [fullscreenOwner, setFullscreenOwner] = useState<
    "inline" | "expanded" | null
  >(null);
  const [revealFeedback, setRevealFeedback] = useState<string | null>(null);
  const [expanded, setExpanded] = useState(false);
  // 默认全部收起；开始播放某组时自动展开，但用户仍可手动收起
  const [collapsedGroups, setCollapsedGroups] = useState<Set<string>>(
    () => new Set(),
  );

  // 分组数据就绪后全部收进折叠集合；用户已展开的组在 groups 不变时不受影响
  useEffect(() => {
    if (groups.length === 0) return;
    setCollapsedGroups((previous) => {
      const next = new Set(previous);
      for (const group of groups) next.add(group.key);
      return next;
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [groups.length]);

  // 会话内回到爆款库时恢复上次播放的集与进度，恢复后保持暂停
  useEffect(() => {
    if (libraryRestored.current || groups.length === 0) return;
    libraryRestored.current = true;
    const resume = readLibraryResume();
    if (resume === null) return;
    const exists = groups.some((group) =>
      group.videos.some((video) => video.id === resume.videoId),
    );
    if (!exists) return;
    mediaPrefs.current = { volume: resume.volume, muted: resume.muted };
    setVolume(resume.volume);
    setMuted(resume.muted);
    inlineResume.current = { time: resume.time, play: false };
    setTiming({ played: resume.time, duration: resume.duration });
    setCurrentId(resume.videoId);
  }, [groups]);

  const currentVideo = useMemo(() => {
    if (currentId === null) return null;
    for (const group of groups) {
      const video = group.videos.find((item) => item.id === currentId);
      if (video) return video;
    }
    return null;
  }, [groups, currentId]);

  const currentGroup = useMemo(() => {
    if (currentId === null) return null;
    return (
      groups.find((group) =>
        group.videos.some((video) => video.id === currentId),
      ) ?? null
    );
  }, [groups, currentId]);

  // 开始播放某组后自动展开该组，保证当前集可见
  useEffect(() => {
    if (currentGroup === null) return;
    setCollapsedGroups((previous) => {
      if (!previous.has(currentGroup.key)) return previous;
      const next = new Set(previous);
      next.delete(currentGroup.key);
      return next;
    });
  }, [currentGroup]);

  // 只在本组内续播；到组末即停止，避免自动跳到另一部剧
  const nextVideo = useMemo(() => {
    if (currentGroup === null || currentId === null) return null;
    const index = currentGroup.videos.findIndex((video) => video.id === currentId);
    if (index < 0) return null;
    return currentGroup.videos[index + 1] ?? null;
  }, [currentGroup, currentId]);

  const applyPrefs = (element: HTMLVideoElement) => {
    element.volume = mediaPrefs.current.volume;
    element.muted = mediaPrefs.current.muted;
  };

  const changeVideo = (id: number) => {
    // 换集后旧进度不再适用，避免关闭浮层时把旧时间 seek 到新集
    playedRef.current = 0;
    lastProgressSave.current = 0;
    setEnded(false);
    setFailed(false);
    setCurrentId(id);
  };

  useEffect(() => {
    if (currentId === null) return;
    if (expanded) {
      // 浮层接管播放，底层 video 只跟随换源，避免两路声音
      videoRef.current?.pause();
      return;
    }
    const element = videoRef.current;
    if (element === null) return;
    const resume = inlineResume.current;
    if (resume !== null) {
      applyPrefs(element);
      if (element.readyState >= 1) {
        inlineResume.current = null;
        if (resume.time > 0) element.currentTime = resume.time;
        playedRef.current = resume.time;
        setTiming((previous) => ({ ...previous, played: resume.time }));
        if (resume.play) void element.play().catch(() => {});
        else element.pause();
      }
      // 元数据未就绪时交给 onLoadedMetadata 完成 seek 后再播放
      return;
    }
    setTiming({ played: 0, duration: 0 });
    playedRef.current = 0;
    applyPrefs(element);
    // 点选集保持暂停等待播放键；只有播完自动续集才继承已开始的播放
    if (userStartedRef.current) {
      void element.play().catch(() => {
        // 被浏览器策略拦截时保留原生控件，由用户手动继续
      });
    }
  }, [currentId, expanded]);

  useEffect(() => {
    const container = listRef.current;
    if (currentId === null || container === null) return;
    const row = container.querySelector<HTMLElement>(
      `[data-episode-id="${currentId}"]`,
    );
    if (row === null) return;
    // 只滚动剧集列表本身，避免自动续播时把页面从播放器位置拉走
    const top = row.offsetTop;
    const bottom = top + row.offsetHeight;
    if (top < container.scrollTop) {
      container.scrollTop = top;
    } else if (bottom > container.scrollTop + container.clientHeight) {
      container.scrollTop = bottom - container.clientHeight;
    }
  }, [currentId, collapsedGroups]);

  const toggleGroup = (key: string) => {
    setCollapsedGroups((current) => {
      const next = new Set(current);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  const openExpanded = () => {
    if (currentVideo === null) return;
    overlayResume.current = {
      time: playedRef.current,
      play: playingRef.current,
    };
    videoRef.current?.pause();
    setExpanded(true);
  };

  const closeExpanded = () => {
    // 先记下浮层里的进度/播放状态，再暂停并交还给页面播放器
    inlineResume.current = {
      time: playedRef.current,
      play: playingRef.current,
    };
    expandedVideoRef.current?.pause();
    setExpanded(false);
  };

  const selectVideo = (video: Video, fromOverlay = false) => {
    // 移动端列表在播放器下方，选中后把播放器带回视口；桌面同屏无需滚动
    if (!fromOverlay && window.innerWidth < 1024) {
      playerRef.current?.scrollIntoView({ block: "nearest" });
    }
    if (video.id === currentId) return;
    // 用户主动换集只选中不播放，需再按播放键；同时清掉旧播放状态
    userStartedRef.current = false;
    playingRef.current = false;
    setPlaying(false);
    overlayResume.current = null;
    changeVideo(video.id);
  };

  const handleEnded = () => {
    playingRef.current = false;
    setPlaying(false);
    if (currentId !== null) clearVideoProgress(currentId);
    if (nextVideo !== null) {
      // 自动续集是上一集播放的延续，继承用户已开始的播放
      userStartedRef.current = true;
      overlayResume.current = null;
      changeVideo(nextVideo.id);
    } else {
      setEnded(true);
    }
  };

  const handlePlay = () => {
    userStartedRef.current = true;
    playingRef.current = true;
    setPlaying(true);
    setEnded(false);
  };

  // 页面播放器与放大浮层共用同一份进度，落盘以当前集为准
  const savePlayback = (element: HTMLVideoElement) => {
    if (currentId === null) return;
    const duration = Number.isFinite(element.duration) ? element.duration : 0;
    const time = element.currentTime;
    writeVideoProgress(currentId, time, duration);
    writeLibraryResume({
      videoId: currentId,
      time,
      duration,
      volume: mediaPrefs.current.volume,
      muted: mediaPrefs.current.muted,
    });
  };

  const handlePause = (event: SyntheticEvent<HTMLVideoElement>) => {
    playingRef.current = false;
    setPlaying(false);
    const played = event.currentTarget.currentTime;
    playedRef.current = played;
    setTiming((previous) => ({ ...previous, played }));
    savePlayback(event.currentTarget);
  };

  const handleVolumeChange = (event: SyntheticEvent<HTMLVideoElement>) => {
    const { volume: nextVolume, muted: nextMuted } = event.currentTarget;
    mediaPrefs.current = { volume: nextVolume, muted: nextMuted };
    setVolume(nextVolume);
    setMuted(nextMuted);
    savePlayback(event.currentTarget);
  };

  const handleTimeUpdate = (event: SyntheticEvent<HTMLVideoElement>) => {
    const played = event.currentTarget.currentTime;
    playedRef.current = played;
    setTiming((previous) => ({ ...previous, played }));
    const now = Date.now();
    if (now - lastProgressSave.current < 3000) return;
    lastProgressSave.current = now;
    savePlayback(event.currentTarget);
  };

  // Esc 或系统手势退出全屏不会经过按钮，状态以浏览器事件为准
  useEffect(() => {
    const syncFullscreen = () => {
      const element = document.fullscreenElement;
      setFullscreenOwner(
        element === null
          ? null
          : element === inlineStageRef.current
            ? "inline"
            : element === expandedStageRef.current
              ? "expanded"
              : null,
      );
    };
    document.addEventListener("fullscreenchange", syncFullscreen);
    return () =>
      document.removeEventListener("fullscreenchange", syncFullscreen);
  }, []);

  useEffect(
    () => () => {
      if (feedbackTimer.current !== null) {
        window.clearTimeout(feedbackTimer.current);
      }
    },
    [],
  );

  // 同一时刻只有一个播放器在播放，控制条按浮层开关路由到对应 video
  const activeVideoElement = () =>
    expanded ? expandedVideoRef.current : videoRef.current;

  const togglePlay = () => {
    const element = activeVideoElement();
    if (element === null) return;
    if (element.paused) void element.play().catch(() => {});
    else element.pause();
  };

  const seekTo = (time: number) => {
    const element = activeVideoElement();
    if (element === null) return;
    const limit = Number.isFinite(element.duration) ? element.duration : time;
    const target = Math.max(0, Math.min(time, limit));
    element.currentTime = target;
    playedRef.current = target;
    setTiming((previous) => ({ ...previous, played: target }));
    setEnded(false);
  };

  const toggleMute = () => {
    const nextMuted = !mediaPrefs.current.muted;
    mediaPrefs.current.muted = nextMuted;
    setMuted(nextMuted);
    const element = activeVideoElement();
    if (element !== null) element.muted = nextMuted;
  };

  const changeVolume = (value: number) => {
    const nextVolume = Math.max(0, Math.min(1, value));
    const unmute = nextVolume > 0 && mediaPrefs.current.muted;
    mediaPrefs.current.volume = nextVolume;
    if (unmute) mediaPrefs.current.muted = false;
    setVolume(nextVolume);
    if (unmute) setMuted(false);
    const element = activeVideoElement();
    if (element !== null) {
      element.volume = nextVolume;
      if (unmute) element.muted = false;
    }
  };

  const toggleFullscreen = () => {
    if (document.fullscreenElement !== null) {
      void document.exitFullscreen().catch(() => {});
      return;
    }
    const stage = expanded ? expandedStageRef.current : inlineStageRef.current;
    if (stage === null) return;
    void stage.requestFullscreen().catch(() => {});
  };

  const showRevealFeedback = (message: string) => {
    setRevealFeedback(message);
    if (feedbackTimer.current !== null) {
      window.clearTimeout(feedbackTimer.current);
    }
    feedbackTimer.current = window.setTimeout(() => {
      setRevealFeedback(null);
      feedbackTimer.current = null;
    }, 1800);
  };

  const revealVideoFile = async () => {
    if (currentVideo === null) return;
    try {
      // 列表接口不含文件路径，再取一次详情；数据在本地，开销可忽略
      const detail = await getJson<{
        file_path?: string;
        original_path?: string | null;
      }>(`/videos/${currentVideo.id}`);
      // 迁移或手动移动后 file_path 可能失效，再退回导入时的原始路径
      const candidates = [detail.file_path, detail.original_path]
        .map((value) => value?.trim())
        .filter((value): value is string => Boolean(value));
      if (candidates.length === 0) {
        showRevealFeedback("文件不存在");
        return;
      }
      if (isTauri()) {
        for (const path of candidates) {
          try {
            await invoke("reveal_in_folder", { path });
            return;
          } catch {
            // 尝试下一个候选路径
          }
        }
        showRevealFeedback("打开失败");
      } else {
        // 浏览器模式没有资源管理器，复制路径作为可用的降级
        await navigator.clipboard.writeText(candidates[0]);
        showRevealFeedback("已复制路径");
      }
    } catch {
      showRevealFeedback(isTauri() ? "打开失败" : "复制失败");
    }
  };

  const handleInlineLoadedMetadata = (event: SyntheticEvent<HTMLVideoElement>) => {
    const element = event.currentTarget;
    applyPrefs(element);
    setFailed(false);
    const resume = inlineResume.current;
    // 关闭浮层后若元数据才就绪，在这里补上进度与播放
    if (resume !== null) {
      inlineResume.current = null;
      if (resume.time > 0) element.currentTime = resume.time;
      playedRef.current = resume.time;
      setTiming({
        played: resume.time,
        duration: Number.isFinite(element.duration) ? element.duration : 0,
      });
      if (resume.play) void element.play().catch(() => {});
      return;
    }
    setTiming({
      played: element.currentTime,
      duration: Number.isFinite(element.duration) ? element.duration : 0,
    });
  };

  const handleExpandedLoadedMetadata = (
    event: SyntheticEvent<HTMLVideoElement>,
  ) => {
    const element = event.currentTarget;
    applyPrefs(element);
    setFailed(false);
    // 首次打开沿用页面进度与暂停/播放状态；浮层内换集则从头播放
    const resume = overlayResume.current;
    overlayResume.current = null;
    const startAt = resume?.time ?? 0;
    if (startAt > 0) element.currentTime = startAt;
    playedRef.current = startAt;
    setTiming({
      played: startAt,
      duration: Number.isFinite(element.duration) ? element.duration : 0,
    });
    // 打开浮层沿用页面播放状态；浮层内换集只在用户已开始播放（自动续集）时开播
    const shouldPlay = resume !== null ? resume.play : userStartedRef.current;
    if (shouldPlay) void element.play().catch(() => {});
  };

  const duration = timing.duration || currentVideo?.duration_s || 0;

  return (
    <>
      <div className="overflow-hidden rounded-xl border border-(--color-border) bg-(--color-surface) lg:grid lg:grid-cols-[minmax(0,1.65fr)_minmax(0,1fr)]">
        <div
          ref={playerRef}
          className="flex h-[360px] min-w-0 flex-col lg:h-[470px]"
        >
          {/* 头部高度固定：未选剧集时也占位，避免点击后整块上下跳动 */}
          <div
            className={cn(
              "flex h-16 shrink-0 items-start justify-between gap-3 px-4 pt-3 pb-2",
              currentVideo === null && "bg-(--color-panel)",
            )}
          >
            {currentVideo !== null && (
              <>
                <div className="min-w-0">
                <div className="flex items-center gap-2 text-[11px] text-(--color-muted)">
                  <span className="font-mono font-medium text-(--color-accent)">
                    {groupEpisodeLabel(currentGroup, currentVideo)}
                  </span>
                  {currentGroup !== null && (
                    <>
                      <span aria-hidden="true">·</span>
                      <span className="truncate">{currentGroup.title}</span>
                    </>
                  )}
                </div>
                <h3 className="mt-1 truncate text-[15px] font-medium">
                  {currentVideo.title}
                </h3>
              </div>
              <div className="flex shrink-0 items-center gap-1">
                {ended && (
                  <Badge
                    variant="secondary"
                    className="bg-(--color-panel) text-(--color-muted)"
                  >
                    播放完毕
                  </Badge>
                )}
                <Tooltip>
                  <TooltipTrigger asChild>
                    <Button
                      type="button"
                      variant="ghost"
                      size="icon-sm"
                      onClick={openExpanded}
                      aria-label="放大播放"
                      className="text-(--color-muted) hover:text-(--color-text)"
                    >
                      <Maximize2 />
                    </Button>
                  </TooltipTrigger>
                  <TooltipContent>放大播放</TooltipContent>
                </Tooltip>
              </div>
              </>
            )}
          </div>

          <div
            ref={inlineStageRef}
            className={cn(
              "flex min-h-0 w-full flex-1 flex-col",
              fullscreenOwner === "inline" && "h-full bg-black",
            )}
          >
            <div
              className={cn(
                "relative flex min-h-0 flex-1 items-center justify-center overflow-hidden",
                currentVideo !== null ? "bg-black" : "bg-(--color-panel)",
              )}
            >
              {currentVideo !== null ? (
                <video
                  ref={(element) => {
                    videoRef.current = element;
                    if (element !== null) applyPrefs(element);
                  }}
                  src={mediaUrl(`/videos/${currentVideo.id}/file`)}
                  playsInline
                  preload="metadata"
                  aria-label={currentVideo.title}
                  className="h-full w-full object-contain"
                  onPlay={handlePlay}
                  onPause={handlePause}
                  onEnded={handleEnded}
                  onError={() => setFailed(true)}
                  onVolumeChange={handleVolumeChange}
                  onTimeUpdate={handleTimeUpdate}
                  onLoadedMetadata={handleInlineLoadedMetadata}
                />
              ) : (
                <div className="flex h-full w-full flex-col items-center justify-center gap-3 bg-(--color-panel) text-(--color-muted)">
                  <Clapperboard size={30} strokeWidth={1.5} aria-hidden="true" />
                  <p className="text-sm">选择一集开始播放</p>
                </div>
              )}
            </div>

            {currentVideo !== null ? (
              <>
                <PlayerControls
                  played={timing.played}
                  duration={duration}
                  playing={playing}
                  muted={muted}
                  volume={volume}
                  fullscreen={fullscreenOwner === "inline"}
                  feedback={revealFeedback}
                  onTogglePlay={togglePlay}
                  onSeek={seekTo}
                  onToggleMute={toggleMute}
                  onVolumeChange={changeVolume}
                  onToggleFullscreen={toggleFullscreen}
                  onReveal={() => void revealVideoFile()}
                />
                {failed && (
                  <p className="bg-black/90 px-3 pb-2 text-xs text-(--color-danger)">
                    视频加载失败
                  </p>
                )}
              </>
            ) : (
              // 未选剧集时保留控制条高度，选中后不会把整块撑高。
              <div className="h-12 shrink-0 bg-(--color-panel)" aria-hidden="true" />
            )}
          </div>
        </div>

        <div className="flex min-w-0 flex-col border-t border-(--color-border) lg:min-h-0 lg:border-t-0 lg:border-l">
          <div className="flex items-center justify-between gap-3 border-b border-(--color-border) px-4 py-2">
            <h3 className="text-sm font-medium">剧集列表</h3>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              onClick={onCleanup}
              className="h-7 gap-1 px-2 text-[11px] text-(--color-muted) hover:text-(--color-text)"
            >
              <Trash2 size={12} aria-hidden="true" />
              清理数据
            </Button>
          </div>
          <div
            ref={listRef}
            className="relative max-h-[430px] space-y-1 overflow-y-auto p-2 lg:max-h-[430px]"
          >
            {groups.map((group) => {
              const open = !collapsedGroups.has(group.key);
              const panelId = `episode-group-${group.key}`;
              return (
                <div key={group.key}>
                  <EpisodeGroupHeader
                    group={group}
                    open={open}
                    panelId={panelId}
                    onToggle={() => toggleGroup(group.key)}
                  />
                  {open && (
                    <div id={panelId} className="space-y-1">
                      {group.videos.map((video, index) => (
                        <EpisodeRow
                          key={video.id}
                          video={video}
                          label={
                            group.projectId === null
                              ? `第${index + 1}集`
                              : episodeLabel(video)
                          }
                          active={video.id === currentId}
                          report={reportFor(video)}
                          onSelect={() => selectVideo(video)}
                        />
                      ))}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        </div>
      </div>

      <DialogPrimitive.Root
        open={expanded}
        onOpenChange={(open) => {
          if (!open) closeExpanded();
        }}
      >
        <DialogPrimitive.Portal>
          <DialogPrimitive.Overlay className="fixed inset-0 z-50 bg-black/80 backdrop-blur-sm data-open:animate-in data-open:fade-in-0 data-closed:animate-out data-closed:fade-out-0" />
          <DialogPrimitive.Content className="fixed inset-0 z-50 flex flex-col overflow-hidden bg-black text-white outline-none data-open:animate-in data-open:fade-in-0 data-open:zoom-in-95 data-closed:animate-out data-closed:fade-out-0 data-closed:zoom-out-95 lg:inset-4 lg:rounded-2xl lg:ring-1 lg:ring-white/10">
            <header className="flex shrink-0 items-center gap-3 border-b border-white/10 px-4 py-3">
              <div className="min-w-0 flex-1">
                <DialogPrimitive.Title className="truncate text-sm font-medium">
                  {currentVideo !== null ? currentVideo.title : "放大播放"}
                </DialogPrimitive.Title>
                <DialogPrimitive.Description className="sr-only">
                  放大播放视频并切换剧集
                </DialogPrimitive.Description>
                {currentVideo !== null && (
                  <p className="mt-0.5 flex items-center gap-1.5 text-[11px] text-white/50">
                    <span className="font-mono font-medium text-(--color-accent)">
                      {groupEpisodeLabel(currentGroup, currentVideo)}
                    </span>
                    {currentGroup !== null && (
                      <>
                        <span aria-hidden="true">·</span>
                        <span className="truncate">{currentGroup.title}</span>
                      </>
                    )}
                  </p>
                )}
              </div>
              <DialogPrimitive.Close asChild>
                <button
                  type="button"
                  aria-label="关闭放大播放"
                  className="inline-flex size-9 shrink-0 items-center justify-center rounded-lg text-white/60 transition-colors hover:bg-white/10 hover:text-white focus-visible:ring-2 focus-visible:ring-white/40 focus-visible:outline-none"
                >
                  <X size={18} />
                </button>
              </DialogPrimitive.Close>
            </header>

            <div className="flex min-h-0 flex-1 flex-col lg:flex-row">
              <div
                ref={expandedStageRef}
                className="flex min-h-0 flex-1 flex-col bg-black"
              >
                <div className="relative flex min-h-0 flex-1 items-center justify-center">
                  {currentVideo !== null ? (
                    <video
                      ref={(element) => {
                        expandedVideoRef.current = element;
                        if (element !== null) applyPrefs(element);
                      }}
                      src={mediaUrl(`/videos/${currentVideo.id}/file`)}
                      playsInline
                      preload="metadata"
                      aria-label={currentVideo.title}
                      className="h-full w-full object-contain"
                      onPlay={handlePlay}
                      onPause={handlePause}
                      onEnded={handleEnded}
                      onError={() => setFailed(true)}
                      onVolumeChange={handleVolumeChange}
                      onTimeUpdate={handleTimeUpdate}
                      onLoadedMetadata={handleExpandedLoadedMetadata}
                    />
                  ) : (
                    <p className="text-sm text-white/50">选择一集开始播放</p>
                  )}
                </div>

                {currentVideo !== null && (
                  <>
                    <PlayerControls
                      played={timing.played}
                      duration={duration}
                      playing={playing}
                      muted={muted}
                      volume={volume}
                      fullscreen={fullscreenOwner === "expanded"}
                      feedback={revealFeedback}
                      onTogglePlay={togglePlay}
                      onSeek={seekTo}
                      onToggleMute={toggleMute}
                      onVolumeChange={changeVolume}
                      onToggleFullscreen={toggleFullscreen}
                      onReveal={() => void revealVideoFile()}
                    />
                    {failed && (
                      <p className="bg-black px-3 pb-2 text-xs text-(--color-danger)">
                        视频加载失败
                      </p>
                    )}
                  </>
                )}
              </div>

              {currentGroup !== null && (
                <aside className="flex max-h-44 shrink-0 flex-col border-t border-white/10 lg:max-h-none lg:w-64 lg:border-t-0 lg:border-l">
                  <div className="flex shrink-0 items-center justify-between gap-2 border-b border-white/10 px-3 py-2.5">
                    <span className="min-w-0 truncate text-[12px] font-medium text-white/80">
                      {currentGroup.title}
                    </span>
                    <span className="shrink-0 font-mono text-[10px] text-white/40 tabular-nums">
                      {currentGroup.videos.length} 集
                    </span>
                  </div>
                  <div className="min-h-0 flex-1 space-y-0.5 overflow-y-auto p-1.5">
                    {currentGroup.videos.map((video, index) => (
                      <EpisodeRow
                        key={video.id}
                        video={video}
                        label={
                          currentGroup.projectId === null
                            ? `第${index + 1}集`
                            : episodeLabel(video)
                        }
                        active={video.id === currentId}
                        report={reportFor(video)}
                        onSelect={() => selectVideo(video, true)}
                        dark
                      />
                    ))}
                  </div>
                </aside>
              )}
            </div>
          </DialogPrimitive.Content>
        </DialogPrimitive.Portal>
      </DialogPrimitive.Root>
    </>
  );
}

const CONTROL_BUTTON_CLASS =
  "inline-flex size-8 shrink-0 items-center justify-center rounded-md text-white/75 transition-colors hover:bg-white/10 hover:text-white focus-visible:ring-2 focus-visible:ring-white/40 focus-visible:outline-none";

/** 页面播放器与放大浮层共用的自绘控制条；避开 WebView2 原生控件的下载按钮。 */
function PlayerControls({
  played,
  duration,
  playing,
  muted,
  volume,
  fullscreen,
  feedback,
  onTogglePlay,
  onSeek,
  onToggleMute,
  onVolumeChange,
  onToggleFullscreen,
  onReveal,
}: {
  played: number;
  duration: number;
  playing: boolean;
  muted: boolean;
  volume: number;
  fullscreen: boolean;
  feedback: string | null;
  onTogglePlay: () => void;
  onSeek: (time: number) => void;
  onToggleMute: () => void;
  onVolumeChange: (volume: number) => void;
  onToggleFullscreen: () => void;
  onReveal: () => void;
}) {
  const volumeValue = muted ? 0 : volume;
  return (
    <div className="relative flex shrink-0 items-center gap-2 bg-black/90 px-2.5 py-2">
      <button
        type="button"
        onClick={onTogglePlay}
        aria-label={playing ? "暂停" : "播放"}
        className={CONTROL_BUTTON_CLASS}
      >
        {playing ? (
          <Pause size={16} fill="currentColor" aria-hidden="true" />
        ) : (
          <Play size={16} fill="currentColor" aria-hidden="true" />
        )}
      </button>

      <span className="shrink-0 font-mono text-[11px] text-white/60 tabular-nums">
        {formatDuration(played)}
      </span>
      <input
        type="range"
        min={0}
        max={duration > 0 ? duration : 0}
        step={0.1}
        value={duration > 0 ? Math.min(played, duration) : 0}
        onChange={(event) => onSeek(Number(event.target.value))}
        disabled={duration <= 0}
        aria-label="播放进度"
        className="min-w-0 flex-1 cursor-pointer disabled:cursor-default"
        style={{ accentColor: "var(--color-accent-fill)" }}
      />
      <span className="shrink-0 font-mono text-[11px] text-white/60 tabular-nums">
        {formatDuration(duration)}
      </span>

      <button
        type="button"
        onClick={onToggleMute}
        aria-label={muted ? "取消静音" : "静音"}
        className={CONTROL_BUTTON_CLASS}
      >
        {muted || volume === 0 ? (
          <VolumeX size={16} aria-hidden="true" />
        ) : (
          <Volume2 size={16} aria-hidden="true" />
        )}
      </button>
      <input
        type="range"
        min={0}
        max={1}
        step={0.05}
        value={volumeValue}
        onChange={(event) => onVolumeChange(Number(event.target.value))}
        aria-label="音量"
        className="hidden w-16 cursor-pointer sm:block"
        style={{ accentColor: "var(--color-accent-fill)" }}
      />

      <button
        type="button"
        onClick={onToggleFullscreen}
        aria-label={fullscreen ? "退出全屏" : "全屏"}
        className={CONTROL_BUTTON_CLASS}
      >
        {fullscreen ? (
          <Minimize size={16} aria-hidden="true" />
        ) : (
          <Maximize size={16} aria-hidden="true" />
        )}
      </button>
      <button
        type="button"
        onClick={onReveal}
        aria-label="打开文件位置"
        className={CONTROL_BUTTON_CLASS}
      >
        <FolderOpen size={15} aria-hidden="true" />
      </button>

      {feedback !== null && (
        <span
          role="status"
          aria-live="polite"
          className="pointer-events-none absolute -top-8 right-2 rounded-md bg-white/15 px-2 py-1 text-[11px] text-white backdrop-blur-sm"
        >
          {feedback}
        </span>
      )}
    </div>
  );
}

function EpisodeGroupHeader({
  group,
  open,
  panelId,
  onToggle,
}: {
  group: PlaylistGroup;
  open: boolean;
  panelId: string;
  onToggle: () => void;
}) {
  const projectRename = useRenameProject(group.projectId ?? 0);
  const labelRename = useSaveLibraryLabel();
  const isSource = group.projectId === null;
  const pending = isSource ? labelRename.isPending : projectRename.isPending;
  const error = isSource ? labelRename.error : projectRename.error;
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(group.title);

  const cancel = () => {
    setEditing(false);
    setDraft(group.title);
    projectRename.reset();
    labelRename.reset();
  };

  const submit = () => {
    const title = draft.trim();
    if (!title || title === group.title) {
      cancel();
      return;
    }
    if (isSource) {
      labelRename.mutate(
        { key: group.key, title },
        { onSuccess: () => setEditing(false) },
      );
      return;
    }
    projectRename.mutate(title, { onSuccess: () => setEditing(false) });
  };

  return (
    <div className="flex min-h-9 items-center gap-0.5 rounded-lg px-1 py-0.5 transition-colors hover:bg-(--color-panel)/60">
      {editing ? (
        <>
          <input
            autoFocus
            value={draft}
            onChange={(event) => setDraft(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter") {
                event.preventDefault();
                submit();
              }
              if (event.key === "Escape") {
                event.preventDefault();
                cancel();
              }
            }}
            aria-label={isSource ? "分组名称" : "项目名称"}
            maxLength={100}
            disabled={pending}
            title={error ? errorMessage(error) : undefined}
            className={cn(
              "min-w-0 flex-1 rounded-md border bg-(--color-surface) px-2 py-1 text-[11px] outline-none focus-visible:ring-2 focus-visible:ring-ring/50",
              error
                ? "border-(--color-danger)"
                : "border-(--color-border-strong)",
            )}
          />
          <button
            type="button"
            onClick={submit}
            disabled={pending || !draft.trim()}
            aria-label={isSource ? "保存分组名称" : "保存项目名称"}
            className="inline-flex size-7 shrink-0 items-center justify-center rounded-md text-(--color-success) transition-colors hover:bg-(--color-panel) focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:outline-none disabled:opacity-40"
          >
            <Check size={13} />
          </button>
          <button
            type="button"
            onClick={cancel}
            disabled={pending}
            aria-label="取消重命名"
            className="inline-flex size-7 shrink-0 items-center justify-center rounded-md text-(--color-muted) transition-colors hover:bg-(--color-panel) hover:text-(--color-text) focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:outline-none disabled:opacity-40"
          >
            <X size={13} />
          </button>
        </>
      ) : (
        <>
          <button
            type="button"
            aria-expanded={open}
            aria-controls={panelId}
            onClick={onToggle}
            className="flex min-w-0 flex-1 items-center gap-2 rounded-md px-1.5 py-1.5 text-left focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:outline-none"
          >
            <span className="min-w-0 flex-1 truncate text-[11px] font-medium text-(--color-muted)">
              {group.title}
            </span>
            <span className="shrink-0 font-mono text-[10px] text-(--color-muted) tabular-nums">
              {group.videos.length} 集
            </span>
            <ChevronRight
              size={12}
              aria-hidden="true"
              className={cn(
                "shrink-0 text-(--color-muted) transition-transform duration-200",
                open && "rotate-90",
              )}
            />
          </button>
          <button
            type="button"
            onClick={() => {
              setDraft(group.title);
              setEditing(true);
              projectRename.reset();
              labelRename.reset();
            }}
            aria-label={isSource ? "重命名分组" : "重命名项目"}
            title={isSource ? "重命名分组" : "重命名项目"}
            className="inline-flex size-7 shrink-0 items-center justify-center rounded-md text-(--color-muted) transition-colors hover:bg-(--color-panel) hover:text-(--color-text) focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:outline-none"
          >
            <Pencil size={12} />
          </button>
        </>
      )}
    </div>
  );
}

function EpisodeRow({
  video,
  label,
  active,
  report,
  onSelect,
  dark = false,
}: {
  video: Video;
  label: string;
  active: boolean;
  report: ShowListItem | undefined;
  onSelect: () => void;
  dark?: boolean;
}) {
  return (
    <div
      data-episode-id={video.id}
      className={cn(
        "flex items-center gap-0.5 rounded-lg",
        active && (dark ? "bg-white/10" : "bg-(--color-accent-soft)"),
      )}
    >
      <button
        type="button"
        onClick={onSelect}
        aria-current={active ? "true" : undefined}
        aria-label={`播放 ${label} ${video.title}`}
        className={cn(
          "flex min-w-0 flex-1 items-center gap-2.5 rounded-lg px-2 py-1.5 text-left transition-colors focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:outline-none",
          !active && (dark ? "hover:bg-white/5" : "hover:bg-(--color-panel)/60"),
        )}
      >
        <Badge
          variant="secondary"
          className={cn(
            "h-6 min-w-11 justify-center rounded-md px-1.5 font-mono text-[10px] tabular-nums",
            dark && !active && "bg-white/10 text-white/70",
            active && "bg-(--color-accent) text-(--color-on-accent)",
          )}
        >
          {label}
        </Badge>
        <span className="min-w-0 flex-1">
          <span
            className={cn(
              "block truncate text-[13px] font-medium",
              dark && "text-white/90",
            )}
          >
            {video.title}
          </span>
          <span
            className={cn(
              "mt-0.5 flex items-center gap-1 text-[11px]",
              dark ? "text-white/50" : "text-(--color-muted)",
            )}
          >
            <span className="tabular-nums">
              {formatDuration(video.duration_s)}
            </span>
            {report !== undefined && (
              <>
                <span aria-hidden="true">·</span>
                <span
                  className={
                    dark ? "text-emerald-400" : "text-(--color-success)"
                  }
                >
                  已拆解
                </span>
              </>
            )}
          </span>
        </span>
        {active && (
          <Play
            size={13}
            aria-hidden="true"
            fill="currentColor"
            className="shrink-0 text-(--color-accent)"
          />
        )}
      </button>
    </div>
  );
}

function episodeLabel(video: Video): string {
  return video.ep_no != null ? `第${video.ep_no}集` : "单集";
}

/** 未入项目的本地导入按列表顺序编号，避免一排「单集」。 */
function groupEpisodeLabel(group: PlaylistGroup | null, video: Video): string {
  if (group !== null && group.projectId === null) {
    const index = group.videos.findIndex((item) => item.id === video.id);
    if (index >= 0) return `第${index + 1}集`;
  }
  return episodeLabel(video);
}

/** 项目内按集号排序；未入项目的视频按来源分组，播放顺序与导入顺序一致。 */
function buildPlaylistGroups(
  videos: Video[],
  projectTitles: Map<number, string>,
  sourceLabels: Record<string, string>,
): PlaylistGroup[] {
  const byProject = new Map<number, Video[]>();
  const bySource = new Map<VideoSourceType, Video[]>();

  for (const video of videos) {
    // 失败的下载没有可播放文件，不进入连播队列
    if (video.status === "failed") continue;
    if (video.project_id != null) {
      const bucket = byProject.get(video.project_id) ?? [];
      bucket.push(video);
      byProject.set(video.project_id, bucket);
    } else {
      const bucket = bySource.get(video.source_type) ?? [];
      bucket.push(video);
      bySource.set(video.source_type, bucket);
    }
  }

  const groups: PlaylistGroup[] = [];
  for (const [projectId, bucket] of byProject) {
    bucket.sort(
      (a, b) =>
        (a.ep_no ?? Number.MAX_SAFE_INTEGER) -
          (b.ep_no ?? Number.MAX_SAFE_INTEGER) || a.id - b.id,
    );
    groups.push({
      key: `project-${projectId}`,
      projectId,
      title: projectTitles.get(projectId) ?? `项目 ${projectId}`,
      videos: bucket,
      latestId: Math.max(...bucket.map((video) => video.id)),
    });
  }
  for (const [source, bucket] of bySource) {
    bucket.sort((a, b) => a.id - b.id);
    const key = `source-${source}`;
    groups.push({
      key,
      projectId: null,
      title: sourceLabels[key] ?? SOURCE_LABELS[source] ?? "本地视频",
      videos: bucket,
      latestId: Math.max(...bucket.map((video) => video.id)),
    });
  }
  return groups.sort((a, b) => b.latestId - a.latestId);
}

/** 单集报告优先按 video_id 关联；整部剧报告通过 project_id 覆盖项目内所有集。 */
function buildReportLookup(shows: ShowListItem[]): ReportLookup {
  const byVideo = new Map<number, ShowListItem>();
  const byProject = new Map<number, ShowListItem>();
  for (const show of shows) {
    if (show.video_id != null && !byVideo.has(show.video_id)) {
      byVideo.set(show.video_id, show);
    }
    if (show.project_id != null && !byProject.has(show.project_id)) {
      byProject.set(show.project_id, show);
    }
  }
  return { byVideo, byProject };
}

/** 报告浮层：列表与详情共用同一容器，详情返回时保留搜索词与列表状态。 */
function LibraryReportsDialog({
  open,
  onOpenChange,
  detailId,
  onSelectReport,
  onBack,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  detailId: number | null;
  onSelectReport: (showId: number) => void;
  onBack: () => void;
}) {
  const [input, setInput] = useState("");
  const [keyword, setKeyword] = useState("");
  const showsQuery = useShows(keyword, "approved");
  const shows = showsQuery.data ?? [];
  const detailQuery = useShow(open && detailId !== null ? detailId : 0);
  const detail = detailQuery.data;

  useEffect(() => {
    const timer = window.setTimeout(() => setKeyword(input.trim()), 300);
    return () => window.clearTimeout(timer);
  }, [input]);

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        showCloseButton={false}
        className="max-h-[calc(100vh-2rem)] gap-0 overflow-hidden p-0 sm:max-w-2xl"
      >
        <div className="flex h-[600px] max-h-[calc(100vh-2rem)] w-full flex-col">
          <div className="flex shrink-0 items-center justify-between gap-3 border-b border-(--color-border) px-6 py-4">
            <div className="flex min-w-0 items-center gap-2">
              {detailId !== null && (
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-sm"
                  onClick={onBack}
                  aria-label="返回报告列表"
                  className="-ml-2 shrink-0 text-(--color-muted)"
                >
                  <ArrowLeft />
                </Button>
              )}
              <div className="min-w-0">
                <DialogTitle className="text-base font-semibold">
                  拆解报告
                </DialogTitle>
                <DialogDescription className="sr-only">
                  查看已入库的拆解报告
                </DialogDescription>
              </div>
            </div>
            <DialogClose asChild>
              <Button
                type="button"
                variant="ghost"
                size="icon-sm"
                aria-label="关闭"
                className="shrink-0 text-(--color-muted)"
              >
                <X size={18} aria-hidden="true" />
              </Button>
            </DialogClose>
          </div>

          <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-6 py-4">
            {detailId !== null ? (
              detailQuery.isPending ? (
                <div className="flex items-center justify-center gap-2 py-16 text-xs text-(--color-muted)">
                  <Spinner size={18} />
                  读取报告…
                </div>
              ) : detailQuery.isError ? (
                <ErrorNotice
                  message={errorMessage(detailQuery.error)}
                  onRetry={() => void detailQuery.refetch()}
                />
              ) : detail === undefined ? (
                <p className="text-sm text-(--color-muted)">报告内容为空</p>
              ) : (
                <div className="space-y-4">
                  <div>
                    <h2 className="text-[17px] leading-snug font-medium tracking-[-0.01em] break-words">
                      {detail.title}
                    </h2>
                    <div className="mt-2 flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-(--color-muted)">
                      <span className="shrink-0 tabular-nums">
                        {formatDateTime(detail.created_at)}
                      </span>
                      {detail.account && (
                        <>
                          <span aria-hidden="true">·</span>
                          <span className="max-w-60 truncate">
                            {detail.account}
                          </span>
                        </>
                      )}
                      {detail.partial && <Tag tone="warning">单集样本</Tag>}
                    </div>
                  </div>
                  {detail.report.trim() ? (
                    <article className="report-prose report-prose-detail">
                      {/* 切换报告时重新挂载，避免复用上一份报告的折叠状态 */}
                      <ReportMarkdown key={detail.id} markdown={detail.report} />
                    </article>
                  ) : (
                    <p className="text-sm text-(--color-muted)">报告内容为空</p>
                  )}
                </div>
              )
            ) : (
              <div className="space-y-3">
                <div className="relative w-full">
                  <Search
                    size={16}
                    aria-hidden="true"
                    className="pointer-events-none absolute top-1/2 left-3 -translate-y-1/2 text-(--color-muted)"
                  />
                  <Input
                    value={input}
                    onChange={(event) => setInput(event.target.value)}
                    placeholder="搜索拆解报告"
                    aria-label="搜索拆解报告"
                    autoComplete="off"
                    spellCheck={false}
                    className="h-9 bg-(--color-surface) pr-9 pl-9"
                  />
                  {input && (
                    <Tooltip>
                      <TooltipTrigger asChild>
                        <Button
                          type="button"
                          variant="ghost"
                          size="icon-xs"
                          onClick={() => setInput("")}
                          aria-label="清空搜索"
                          className="absolute top-1/2 right-1 -translate-y-1/2 text-(--color-muted) hover:text-(--color-text)"
                        >
                          <X />
                        </Button>
                      </TooltipTrigger>
                      <TooltipContent side="left">清空搜索</TooltipContent>
                    </Tooltip>
                  )}
                </div>

                {showsQuery.isPending ? (
                  <ListSkeleton rows={3} />
                ) : showsQuery.isError ? (
                  <ErrorNotice
                    message={errorMessage(showsQuery.error)}
                    onRetry={() => void showsQuery.refetch()}
                  />
                ) : shows.length === 0 ? (
                  <EmptyState
                    icon={keyword ? SearchX : Library}
                    title={keyword ? "没有匹配结果" : "爆款库为空"}
                    action={
                      keyword ? (
                        <Button variant="outline" onClick={() => setInput("")}>
                          清空搜索
                        </Button>
                      ) : (
                        <Button variant="outline" asChild>
                          <Link to="/">去工作台拆解</Link>
                        </Button>
                      )
                    }
                  />
                ) : (
                  <Card className="gap-0 p-0">
                    {shows.map((show, index) => (
                      <Fragment key={show.id}>
                        {index > 0 && <Separator />}
                        <LibraryReportRow
                          show={show}
                          onOpenReport={onSelectReport}
                        />
                      </Fragment>
                    ))}
                  </Card>
                )}
              </div>
            )}
          </div>
        </div>
      </DialogContent>
    </Dialog>
  );
}

function LibraryReportRow({
  show,
  onOpenReport,
}: {
  show: ShowListItem;
  onOpenReport: (showId: number) => void;
}) {
  const remove = useRejectShow();
  const [deleteOpen, setDeleteOpen] = useState(false);

  return (
    <>
      <div className="group flex w-full items-center transition-colors hover:bg-(--color-panel)/70">
        <button
          type="button"
          onClick={() => onOpenReport(show.id)}
          aria-label={`查看《${show.title}》拆解报告`}
          className="flex min-w-0 flex-1 items-center gap-3 px-4 py-3.5 text-left transition-colors focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:ring-inset focus-visible:outline-none sm:px-5"
        >
          <span className="flex size-8 shrink-0 items-center justify-center rounded-lg bg-(--color-panel) text-(--color-muted) transition-colors group-hover:text-(--color-text)">
            <FileText size={17} aria-hidden="true" />
          </span>
          <span className="min-w-0 flex-1">
            <span className="block truncate text-sm font-medium">
              {show.title}
            </span>
            <span className="mt-0.5 flex items-center gap-1.5 text-[11px] text-(--color-muted)">
              <span className="shrink-0 tabular-nums">
                {formatDateTime(show.created_at)}
              </span>
              {show.account && (
                <>
                  <span aria-hidden="true">·</span>
                  <span className="truncate">{show.account}</span>
                </>
              )}
              {show.partial && (
                <>
                  <span aria-hidden="true">·</span>
                  <span className="shrink-0 text-(--color-warning)">
                    单集样本
                  </span>
                </>
              )}
            </span>
          </span>
        </button>
        {/* 删除按钮与行入口相邻，拦截冒泡与键盘事件避免误开报告 */}
        <div
          className="shrink-0 pr-3 sm:pr-4"
          onClick={(event) => event.stopPropagation()}
          onKeyDown={(event) => event.stopPropagation()}
        >
          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            onClick={() => {
              remove.reset();
              setDeleteOpen(true);
            }}
            disabled={remove.isPending}
            aria-label="删除"
            className="text-(--color-danger) hover:bg-(--color-danger-soft) hover:text-(--color-danger)"
          >
            {remove.isPending ? <Spinner /> : <Trash2 />}
          </Button>
        </div>
      </div>

      <Dialog
        open={deleteOpen}
        onOpenChange={(open) => {
          if (!remove.isPending) setDeleteOpen(open);
        }}
      >
        <DialogContent showCloseButton={!remove.isPending}>
          <DialogHeader>
            <DialogTitle>删除报告？</DialogTitle>
            <DialogDescription>
              {`《${show.title}》删除后不可恢复。`}
            </DialogDescription>
          </DialogHeader>
          {remove.isError && <ErrorNotice message={errorMessage(remove.error)} />}
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              onClick={() => setDeleteOpen(false)}
              disabled={remove.isPending}
            >
              取消
            </Button>
            <Button
              type="button"
              variant="destructive"
              onClick={() =>
                remove.mutate(show.id, { onSuccess: () => setDeleteOpen(false) })
              }
              disabled={remove.isPending}
            >
              {remove.isPending ? <Spinner /> : <Trash2 />}
              确认删除
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}
