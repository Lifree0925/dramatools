/** 热播榜页：TikTok 短剧美国榜，支持选集下载到工作台。 */

import { useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { useNavigate, useSearchParams } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import {
  CheckCircle2,
  Clock3,
  Download,
  Flame,
  Globe2,
  ImageOff,
  LogIn,
  Maximize2,
  Database,
  RefreshCw,
  X,
  XCircle,
  type LucideIcon,
} from "lucide-react";
import {
  useClearTrendingCache,
  useDownloadJob,
  useSetTrendingBrowser,
  useRefreshTrending,
  useSetTrendingProxy,
  useStartTrendingDownload,
  useTrendingDramas,
  useTrendingEpisodes,
  useTrendingBrowser,
  useTrendingLogin,
  useTrendingProxy,
  useStartTrendingLogin,
  type DownloadJobItem,
  type TrendingBrowser,
  type TrendingDrama,
  type TrendingEpisode,
} from "../api/trending";
import { ApiError } from "../api/client";
import { projectKeys, useCreateProject, useProjects } from "../api/projects";
import { PageShell } from "../components/PageShell";
import { Tag } from "../components/Tag";
import {
  EmptyState,
  ErrorNotice,
  ListSkeleton,
  Spinner,
} from "../components/States";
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
import { Progress } from "@/components/ui/progress";
import { errorMessage, formatDateTime } from "../lib/format";
import { mediaUrl } from "../lib/media";

const MAX_DOWNLOAD_EPISODES = 10;

const JOB_ITEM_META: Record<
  DownloadJobItem["status"],
  { label: string; icon: LucideIcon; className: string }
> = {
  pending: { label: "等待中", icon: Clock3, className: "text-(--color-muted)" },
  downloading: { label: "下载中", icon: Download, className: "text-(--color-info)" },
  done: { label: "完成", icon: CheckCircle2, className: "text-(--color-success)" },
  failed: { label: "失败", icon: XCircle, className: "text-(--color-danger)" },
};

const DOWNLOAD_JOBS_KEY = "dramatools.trending-jobs";

function loadDownloadJobs(): Record<string, string> {
  try {
    const parsed = JSON.parse(sessionStorage.getItem(DOWNLOAD_JOBS_KEY) ?? "{}");
    return parsed && typeof parsed === "object"
      ? (parsed as Record<string, string>)
      : {};
  } catch {
    return {};
  }
}

function saveDownloadJobs(jobs: Record<string, string>) {
  try {
    sessionStorage.setItem(DOWNLOAD_JOBS_KEY, JSON.stringify(jobs));
  } catch {
    // 隐私模式等存储不可用时仅失去跨页面恢复能力，不影响下载
  }
}

export default function TrendingPage() {
  const navigate = useNavigate();
  const browserQuery = useTrendingBrowser();
  const proxyQuery = useTrendingProxy();
  const loginQuery = useTrendingLogin();
  const startLogin = useStartTrendingLogin();
  const settingsReady = browserQuery.isSuccess && proxyQuery.isSuccess;
  const dramasQuery = useTrendingDramas(settingsReady);
  // 下载按剧名复用项目；项目里已有足够集数时，榜单行改为「查看」入口
  const projectsQuery = useProjects();
  const projectsByTitle = useMemo(() => {
    const map = new Map<string, { id: number; count: number }>();
    for (const project of projectsQuery.data ?? []) {
      map.set(project.title, { id: project.id, count: project.video_count });
    }
    return map;
  }, [projectsQuery.data]);
  const refresh = useRefreshTrending();
  const setBrowser = useSetTrendingBrowser();
  const setProxy = useSetTrendingProxy();
  const clearCache = useClearTrendingCache();
  const [downloading, setDownloading] = useState<TrendingDrama | null>(null);
  // 按剧保存任务 ID：关闭弹窗后再点下载，能回到之前的进度界面
  const [downloadJobs, setDownloadJobs] =
    useState<Record<string, string>>(loadDownloadJobs);
  const rememberDownloadJob = (dramaId: string, jobId: string | null) => {
    setDownloadJobs((current) => {
      const next = { ...current };
      if (jobId !== null) next[dramaId] = jobId;
      else delete next[dramaId];
      saveDownloadJobs(next);
      return next;
    });
  };
  const [preview, setPreview] = useState<TrendingDrama | null>(null);
  const [proxyDraft, setProxyDraft] = useState("");
  const [proxyFocused, setProxyFocused] = useState(false);
  const [proxySaved, setProxySaved] = useState(false);
  const proxyDirty = useRef(false);
  const proxySaveTask = useRef<Promise<boolean> | null>(null);
  const proxySavedTimer = useRef<number | null>(null);
  const collectingRef = useRef(false);
  const browser: TrendingBrowser = browserQuery.data?.browser ?? "system";
  const savedProxy = proxyQuery.data?.proxy;
  const loginState = loginQuery.data;
  const loginWaiting =
    startLogin.isPending || loginState?.status === "waiting";
  // 登录态以 Cookie 是否落盘为准；status=ok 仅表示本次流程成功
  const loggedIn = loginState?.has_cookie === true || loginState?.status === "ok";
  // 重试期间先藏起上一轮错误，避免按钮已恢复加载态却仍显示旧提示
  const loginError = startLogin.isPending
    ? null
    : loginState?.status === "error" || loginState?.status === "timeout"
      ? loginState.message || "登录失败"
      : startLogin.isError
        ? errorMessage(startLogin.error)
        : loginQuery.isError
          ? errorMessage(loginQuery.error)
          : null;

  const data = dramasQuery.data;
  const items = data?.items ?? [];
  const collecting = refresh.isPending || setProxy.isPending;
  const [searchParams] = useSearchParams();
  const focusId = searchParams.get("focus");
  const [dismissedFocus, setDismissedFocus] = useState<string | null>(null);
  const handledFocus = useRef<string | null>(null);
  // 榜单里存在该剧才高亮；找不到时静默忽略，避免出现无对应行的定位状态
  const focusVisible =
    focusId !== null && items.some((drama) => drama.drama_id === focusId);
  const highlightId =
    focusVisible && dismissedFocus !== focusId ? focusId : null;

  // 从热播榜抽屉跳转进来时定位对应剧集；数据就绪后只滚动一次
  useEffect(() => {
    if (!focusId || !focusVisible || handledFocus.current === focusId) return;
    const target = document.getElementById(`trending-${focusId}`);
    if (!target) return;
    handledFocus.current = focusId;
    target.scrollIntoView({ behavior: "smooth", block: "center" });
  }, [focusId, focusVisible]);

  // 高亮保持 2 秒后移除，由行的颜色过渡自然淡出
  useEffect(() => {
    if (!highlightId) return;
    const timer = window.setTimeout(() => setDismissedFocus(highlightId), 2000);
    return () => window.clearTimeout(timer);
  }, [highlightId]);

  // 外部查询刷新时只在用户未聚焦且没有未保存修改时回填，避免打断正在输入的内容
  useEffect(() => {
    if (proxyFocused || proxyDirty.current) return;
    setProxyDraft(savedProxy ?? "");
  }, [savedProxy, proxyFocused]);

  useEffect(() => {
    return () => {
      if (proxySavedTimer.current !== null) {
        window.clearTimeout(proxySavedTimer.current);
      }
    };
  }, []);

  const flashProxySaved = () => {
    setProxySaved(true);
    if (proxySavedTimer.current !== null) {
      window.clearTimeout(proxySavedTimer.current);
    }
    proxySavedTimer.current = window.setTimeout(() => setProxySaved(false), 2000);
  };

  // 失焦与「开始采集」可能同时触发保存，复用同一请求避免重复 PUT
  const saveProxyDraft = (raw: string): Promise<boolean> => {
    const value = raw.trim();
    // PUT 成功后查询可能尚未回填，用最近一次写入的返回判断是否已持久化，避免重复保存
    const persisted = setProxy.data?.proxy ?? savedProxy ?? "";
    if (value === persisted) {
      proxyDirty.current = false;
      if (raw !== value) setProxyDraft(value);
      return Promise.resolve(true);
    }
    if (proxySaveTask.current !== null) return proxySaveTask.current;
    const task = setProxy
      .mutateAsync(value)
      .then((result) => {
        proxyDirty.current = false;
        // 后端会补全协议并规范化，用返回值回显避免输入框与已存值不一致
        setProxyDraft(result.proxy);
        flashProxySaved();
        return true;
      })
      .catch(() => false)
      .finally(() => {
        proxySaveTask.current = null;
      });
    proxySaveTask.current = task;
    return task;
  };

  const collect = async () => {
    if (!settingsReady || collectingRef.current || refresh.isPending) return;
    collectingRef.current = true;
    try {
      // 采集依赖代理设置，先确保输入框当前值已写入；保存失败时留在本页展示错误
      if (!(await saveProxyDraft(proxyDraft))) return;
      await refresh.mutateAsync();
    } catch {
      // 具体错误由下方状态提示展示
    } finally {
      collectingRef.current = false;
    }
  };

  return (
    <PageShell
      title="热播榜"
      description={
        data && data.items.length > 0 ? (
          <span className="inline-flex flex-wrap items-center gap-x-2">
            数据更新 {formatDateTime(data.fetched_at)}
            {data.from_cache && (
              <span className="text-[11px] text-(--color-muted)">缓存</span>
            )}
            {data.updated_label && (
              <span className="text-[11px] text-(--color-muted)">
                更新于 {data.updated_label}
              </span>
            )}
          </span>
        ) : (
          "TikTok 短剧美国榜 · 7 天缓存"
        )
      }
    >
      <div className="space-y-4">
        <div className="flex flex-col gap-2 rounded-xl border border-(--color-border) bg-(--color-surface) p-2.5 sm:flex-row sm:flex-wrap sm:items-center">
          <div className="flex flex-wrap items-center gap-2">
            <select
              aria-label="浏览器"
              value={browser}
              onChange={(event) => {
                const choice = event.target.value as TrendingBrowser;
                setBrowser.mutate(choice);
              }}
              className="h-8 rounded-lg border border-input bg-(--color-surface) px-2 text-[13px] outline-none focus-visible:border-ring focus-visible:ring-2 focus-visible:ring-ring/25"
              disabled={!settingsReady || setBrowser.isPending || collecting}
            >
              <option value="system">默认浏览器</option>
              <option value="chrome">Chrome</option>
              <option value="edge">Edge</option>
              <option value="firefox">Firefox</option>
            </select>
            <div className="relative min-w-0 flex-1 sm:flex-none">
              <Globe2 className="pointer-events-none absolute top-2 left-2 size-4 text-(--color-muted)" />
              <input
                aria-label="代理地址"
                value={proxyDraft}
                onChange={(event) => {
                  proxyDirty.current = true;
                  setProxySaved(false);
                  setProxyDraft(event.target.value);
                }}
                onFocus={() => setProxyFocused(true)}
                onBlur={() => {
                  setProxyFocused(false);
                  void saveProxyDraft(proxyDraft);
                }}
                placeholder="留空直连（如 http://127.0.0.1:7897）"
                className={`h-8 w-full rounded-lg border bg-(--color-surface) pr-2 pl-8 text-[13px] outline-none focus-visible:border-ring focus-visible:ring-2 focus-visible:ring-ring/25 sm:w-56 ${
                  proxySaved ? "border-(--color-success)" : "border-input"
                }`}
                disabled={!settingsReady || collecting}
                autoCapitalize="off"
                autoCorrect="off"
                spellCheck={false}
              />
            </div>
            {/* 窄屏用边框变色反馈，避免反馈文字挤占代理地址的显示空间 */}
            <span
              aria-hidden="true"
              className={`hidden shrink-0 text-[11px] text-(--color-success) transition-opacity duration-500 sm:inline ${
                proxySaved ? "opacity-100" : "opacity-0"
              }`}
            >
              已保存
            </span>
            <span className="sr-only" aria-live="polite">
              {proxySaved ? "代理已保存" : ""}
            </span>
            <Button
              type="button"
              variant={loggedIn ? "ghost" : "outline"}
              className="shrink-0"
              onClick={() => startLogin.mutate()}
              disabled={loginWaiting || !settingsReady}
              aria-busy={loginWaiting}
            >
              {loginWaiting ? (
                <Spinner />
              ) : loggedIn ? (
                <CheckCircle2 />
              ) : (
                <LogIn />
              )}
              {loginWaiting
                ? startLogin.isPending
                  ? "启动登录…"
                  : "等待登录…"
                : loggedIn
                  ? "已登录"
                  : "登录 TikTok"}
            </Button>
          </div>
          <div className="flex items-center gap-2 sm:ml-auto">
            <Button
              type="button"
              variant="outline"
              className="flex-1 sm:flex-none"
              onClick={() => void collect()}
              disabled={!settingsReady || refresh.isPending || clearCache.isPending}
            >
              {collecting ? <Spinner /> : <RefreshCw />}
              {refresh.isPending ? "正在采集…" : setProxy.isPending ? "保存代理…" : "开始采集"}
            </Button>
            <Button
              type="button"
              variant="ghost"
              onClick={() => clearCache.mutate()}
              disabled={clearCache.isPending || refresh.isPending || dramasQuery.isFetching}
            >
              {clearCache.isPending ? <Spinner /> : <Database />}
              {clearCache.isSuccess ? "缓存已清除" : "清除缓存"}
            </Button>
          </div>
        </div>

        {loginError !== null && (
          <p role="alert" className="text-[11px] break-words text-(--color-danger)">
            {loginError}
          </p>
        )}

        {(browserQuery.isError || proxyQuery.isError) && (
          <ErrorNotice
            message={errorMessage(browserQuery.error ?? proxyQuery.error)}
            onRetry={() => {
              if (browserQuery.isError) void browserQuery.refetch();
              if (proxyQuery.isError) void proxyQuery.refetch();
            }}
          />
        )}
        {(setBrowser.isError || setProxy.isError || clearCache.isError) && (
          <ErrorNotice
            message={errorMessage(setBrowser.error ?? setProxy.error ?? clearCache.error)}
          />
        )}
        {refresh.isError && (
          <ErrorNotice
            message={errorMessage(refresh.error)}
            onRetry={() => refresh.mutate()}
          />
        )}

        {dramasQuery.isPending ? (
          <ListSkeleton rows={6} />
        ) : dramasQuery.isError ? (
          <ErrorNotice
            message={errorMessage(dramasQuery.error)}
            onRetry={() => void dramasQuery.refetch()}
          />
        ) : items.length === 0 ? (
          <EmptyState icon={Flame} title="点击开始采集获取热播数据" />
        ) : (
          <Card className="gap-0 overflow-hidden py-0">
            {items.map((drama) => (
              <DramaRow
                key={drama.drama_id}
                drama={drama}
                highlighted={highlightId === drama.drama_id}
                onDownload={setDownloading}
                onPreview={setPreview}
                downloadedProject={completedProjectFor(
                  projectsByTitle.get(drama.title),
                  drama.episodes,
                )}
                onViewProject={(projectId) => navigate(`/projects/${projectId}`)}
              />
            ))}
          </Card>
        )}
      </div>

      {downloading && (
        <DownloadDialog
          // 换剧时强制重置选集与任务状态
          key={downloading.drama_id}
          drama={downloading}
          initialJobId={downloadJobs[downloading.drama_id] ?? null}
          onJobChange={(jobId) => rememberDownloadJob(downloading.drama_id, jobId)}
          onClose={() => setDownloading(null)}
        />
      )}

      {preview && (
        <CoverLightbox drama={preview} onClose={() => setPreview(null)} />
      )}
    </PageShell>
  );
}

/** 项目里已收齐前 10 集（或全剧不足 10 集时收齐全剧）才算下载完成。 */
function completedProjectFor(
  project: { id: number; count: number } | undefined,
  episodes: number,
): { id: number } | undefined {
  if (project === undefined || episodes <= 0) return undefined;
  return project.count >= Math.min(MAX_DOWNLOAD_EPISODES, episodes)
    ? { id: project.id }
    : undefined;
}

function DramaRow({
  drama,
  highlighted,
  onDownload,
  onPreview,
  downloadedProject,
  onViewProject,
}: {
  drama: TrendingDrama;
  highlighted: boolean;
  onDownload: (drama: TrendingDrama) => void;
  onPreview: (drama: TrendingDrama) => void;
  downloadedProject?: { id: number };
  onViewProject: (projectId: number) => void;
}) {
  const [coverError, setCoverError] = useState(false);
  const themes = drama.themes_zh ?? drama.themes ?? [];
  // 后端未缓存封面时接口返回 404，用首字占位避免破图留白
  const initial = drama.title.trim().charAt(0) || "剧";

  return (
    <div
      id={`trending-${drama.drama_id}`}
      className={`flex items-center gap-2 border-b border-(--color-border) px-2.5 py-3 transition-colors duration-500 last:border-b-0 hover:bg-(--color-panel) sm:gap-3 sm:px-4 ${
        highlighted ? "bg-(--color-accent-soft)" : ""
      }`}
    >
      <span
        aria-label={`第 ${drama.rank} 名`}
        className={`w-4 shrink-0 text-right text-[13px] font-semibold tabular-nums sm:w-5 ${
          drama.rank <= 3 ? "text-(--color-accent)" : "text-(--color-muted)"
        }`}
      >
        {drama.rank}
      </span>

      <button
        type="button"
        aria-label={`查看《${drama.title}》封面大图`}
        onClick={() => onPreview(drama)}
        className="group relative aspect-video w-16 shrink-0 overflow-hidden rounded-lg bg-(--color-panel2) focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none sm:w-32"
      >
        {coverError ? (
          <span className="flex h-full w-full items-center justify-center text-sm font-medium text-(--color-muted)">
            {initial}
          </span>
        ) : (
          <>
            <img
              src={mediaUrl(`/trending/cover/${drama.drama_id}`)}
              alt=""
              loading="lazy"
              decoding="async"
              onError={() => setCoverError(true)}
              className="h-full w-full object-cover transition-transform duration-300 group-hover:scale-[1.04]"
            />
            <span
              aria-hidden="true"
              className="absolute inset-0 flex items-center justify-center bg-black/0 opacity-0 transition-opacity duration-200 group-hover:bg-black/30 group-hover:opacity-100"
            >
              <Maximize2 size={18} className="text-white" />
            </span>
          </>
        )}
      </button>

      <div className="min-w-0 flex-1">
        <p className="truncate text-[15px] font-medium tracking-[-0.01em]">
          {drama.title}
        </p>
        <p className="truncate text-[11px] text-(--color-muted)">
          @{drama.author}
        </p>
        <p className="mt-0.5 flex items-center gap-1.5 text-[11px] text-(--color-muted) sm:hidden">
          <span className="font-medium tabular-nums text-(--color-text)">
            {drama.plays_label}
          </span>
          <span aria-hidden="true">·</span>
          <span>{drama.episodes} 集</span>
        </p>
        {themes.length > 0 && (
          <div className="mt-1.5 hidden flex-wrap items-center gap-1 sm:flex">
            {themes.slice(0, 2).map((theme) => (
              <Tag key={theme} tone="neutral" className="max-w-44 truncate">
                {theme}
              </Tag>
            ))}
            {themes.length > 2 && (
              <Tag tone="neutral">+{themes.length - 2}</Tag>
            )}
          </div>
        )}
      </div>

      <div className="hidden w-20 shrink-0 flex-col items-end text-right sm:flex">
        <span className="text-[15px] font-semibold tabular-nums">
          {drama.plays_label}
        </span>
        <span className="text-[11px] text-(--color-muted)">{drama.episodes} 集</span>
      </div>

      {downloadedProject ? (
        <Button
          type="button"
          variant="outline"
          size="sm"
          aria-label={`查看《${drama.title}》项目`}
          onClick={() => onViewProject(downloadedProject.id)}
          className="shrink-0 border-(--color-success-border) px-2 text-(--color-success) hover:bg-(--color-success-soft) hover:text-(--color-success) sm:px-2.5"
        >
          <CheckCircle2 />
          <span className="hidden sm:inline">查看</span>
        </Button>
      ) : (
        <Button
          type="button"
          variant="outline"
          size="sm"
          aria-label={`下载《${drama.title}》`}
          onClick={() => onDownload(drama)}
          className="shrink-0 px-2 sm:px-2.5"
        >
          <Download />
          <span className="hidden sm:inline">下载</span>
        </Button>
      )}
    </div>
  );
}

function CoverLightbox({
  drama,
  onClose,
}: {
  drama: TrendingDrama;
  onClose: () => void;
}) {
  // 缩略图本地缓存命中率最高，先渲染它保证浮层秒开；原图走独立接口，就绪后替换
  const thumb = mediaUrl(`/trending/cover/${drama.drama_id}`);
  const full = mediaUrl(`/trending/cover/${drama.drama_id}/full`);
  const [thumbFailed, setThumbFailed] = useState(false);
  const [fullReady, setFullReady] = useState(false);
  const [fullFailed, setFullFailed] = useState(false);

  useEffect(() => {
    // 用 Image 预加载而非直接切换 src：原图生成可能较慢，缩略图期间不阻塞显示
    let cancelled = false;
    const image = new Image();
    image.onload = () => {
      if (!cancelled) setFullReady(true);
    };
    image.onerror = () => {
      if (!cancelled) setFullFailed(true);
    };
    image.src = full;
    return () => {
      cancelled = true;
      image.onload = null;
      image.onerror = null;
    };
  }, [full]);

  const showPlaceholder = thumbFailed && !fullReady;

  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
    >
      {/* 默认遮罩仅 10% 黑，浅色页面下大图对比不足，补一层更深的全屏遮罩 */}
      {createPortal(
        <div
          aria-hidden="true"
          className="pointer-events-none fixed inset-0 z-40 bg-black/80"
        />,
        document.body,
      )}
      <DialogContent
        showCloseButton={false}
        onClick={(event) => {
          if (event.target === event.currentTarget) onClose();
        }}
        className="flex flex-col items-center gap-3 border-0 bg-transparent p-0 shadow-none ring-0 sm:max-w-[min(90vw,1100px)]"
      >
        <DialogDescription className="sr-only">官方封面大图</DialogDescription>

        <DialogClose asChild>
          <button
            type="button"
            aria-label="关闭大图"
            className="absolute top-2 right-2 z-10 flex size-9 items-center justify-center rounded-full bg-black/50 text-white backdrop-blur transition-colors hover:bg-black/70 focus-visible:ring-2 focus-visible:ring-white/70 focus-visible:outline-none"
          >
            <X size={18} aria-hidden="true" />
          </button>
        </DialogClose>

        <div className="relative flex items-center justify-center">
          {showPlaceholder ? (
            <div className="flex h-48 w-72 max-w-full flex-col items-center justify-center gap-2 rounded-lg bg-white/5 text-sm text-white/70">
              <ImageOff size={24} aria-hidden="true" />
              图片加载失败
            </div>
          ) : (
            <img
              src={fullReady ? full : thumb}
              alt={`${drama.title} 封面`}
              onError={() => {
                if (fullReady) {
                  // 原图预加载成功后仍可能因缓存失效加载失败，回退缩略图
                  setFullReady(false);
                  setFullFailed(true);
                } else {
                  setThumbFailed(true);
                }
              }}
              className={`max-h-[85vh] w-auto max-w-full rounded-lg object-contain ${
                // 缩略图原尺寸偏小，先放大铺满视觉区域，等原图到达再恢复自然尺寸
                fullReady ? "" : "min-h-[45vh]"
              }`}
            />
          )}
          {!fullReady && !fullFailed && (
            <span
              aria-hidden="true"
              className="absolute right-3 bottom-3 flex size-8 items-center justify-center rounded-full bg-black/45 backdrop-blur"
            >
              <Spinner size={16} className="text-white/90" />
            </span>
          )}
        </div>

        <div className="flex flex-col items-center gap-1">
          <DialogTitle className="max-w-[min(90vw,900px)] truncate text-sm font-medium text-white/90">
            {drama.title}
          </DialogTitle>
          {fullFailed && !showPlaceholder && (
            <p className="text-[11px] text-white/60">已显示缓存缩略图</p>
          )}
        </div>
      </DialogContent>
    </Dialog>
  );
}

function DownloadDialog({
  drama,
  initialJobId,
  onJobChange,
  onClose,
}: {
  drama: TrendingDrama;
  initialJobId: string | null;
  onJobChange: (jobId: string | null) => void;
  onClose: () => void;
}) {
  const navigate = useNavigate();
  const episodesQuery = useTrendingEpisodes(drama);
  const startDownload = useStartTrendingDownload();
  const createProject = useCreateProject();
  const [selected, setSelected] = useState<Set<number>>(new Set());
  const [jobId, setJobId] = useState<string | null>(initialJobId);
  const [projectId, setProjectId] = useState<number | null>(null);
  const submitting = useRef(false);
  const jobQuery = useDownloadJob(jobId);

  // 后端重启后任务只存在内存里，恢复的旧任务会 404：回到选集界面重新开始
  useEffect(() => {
    // 404 是查询结果驱动的状态重置，只能在响应到达后执行
    if (jobId === null || !jobQuery.isError) return;
    if (jobQuery.error instanceof ApiError && jobQuery.error.status === 404) {
      // oxlint-disable-next-line react/set-state-in-effect
      setJobId(null);
      onJobChange(null);
    }
  }, [jobId, jobQuery.isError, jobQuery.error, onJobChange]);

  const episodes = [...(episodesQuery.data?.episodes ?? [])].sort((a, b) => a.ep - b.ep);
  const available = new Set(episodes.map(({ ep }) => ep));
  const firstTen = episodes.filter(({ ep }) => ep >= 1 && ep <= MAX_DOWNLOAD_EPISODES);
  const firstTenExpected = Math.min(MAX_DOWNLOAD_EPISODES, Math.max(drama.episodes, ...firstTen.map(({ ep }) => ep)));
  const missingFirstTen = Array.from({ length: firstTenExpected }, (_, index) => index + 1)
    .filter((ep) => !available.has(ep));
  const sourceUnavailable = episodesQuery.isError || !drama.author_unique_id;
  const busy = startDownload.isPending || createProject.isPending;
  const allSelected = episodes.length > 0 && selected.size === episodes.length;
  const selectedEpisodes = episodes.filter((episode) => selected.has(episode.ep));

  const toggleAll = () => {
    setSelected(
      allSelected
        ? new Set()
        : new Set(episodes.slice(0, MAX_DOWNLOAD_EPISODES).map((episode) => episode.ep)),
    );
  };

  const toggleEpisode = (ep: number) => {
    setSelected((current) => {
      const next = new Set(current);
      if (next.has(ep)) next.delete(ep);
      else if (next.size < MAX_DOWNLOAD_EPISODES) next.add(ep);
      return next;
    });
  };

  const handleDownload = (batch: TrendingEpisode[]) => {
    if (batch.length === 0 || batch.length > MAX_DOWNLOAD_EPISODES || sourceUnavailable || busy || submitting.current) return;
    submitting.current = true;
    const payload = {
      drama_id: drama.drama_id,
      title: drama.title,
      episodes: batch.map((episode) => ({
        ep: episode.ep,
        item_id: episode.item_id,
        author_unique_id: drama.author_unique_id,
      })),
    };
    const submit = (id: number) =>
      startDownload.mutate(
        { ...payload, project_id: id },
        {
          onSuccess: (result) => {
            setJobId(result.job_id);
            onJobChange(result.job_id);
          },
          onError: () => { submitting.current = false; },
        },
      );

    // 重试时复用已建项目，避免重复创建
    if (projectId !== null) {
      submit(projectId);
      return;
    }
    // 先建项目再下载，完成后「查看项目」有明确落点；
    // 同名项目已存在时复用（页面刷新后 projectId 丢失也不重复建项目）
    createProject.mutate(
      { title: drama.title, reuse_existing: true, from_trending: true },
      {
        onSuccess: (project) => {
          setProjectId(project.id);
          submit(project.id);
        },
        onError: () => { submitting.current = false; },
      },
    );
  };

  const job = jobQuery.data;
  const started = jobId !== null;
  const completed = job?.status === "done";
  const failed = job?.status === "failed";
  const queryClient = useQueryClient();
  // 下载完成后项目集数变化，刷新榜单行的「查看」完成态
  useEffect(() => {
    if (completed) {
      void queryClient.invalidateQueries({ queryKey: projectKeys.all });
    }
  }, [completed, queryClient]);
  const progress =
    job && job.total > 0 ? Math.round((job.done / job.total) * 100) : 0;
  const jobItems = [...(job?.items ?? [])].sort((a, b) => a.ep - b.ep);

  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open && !busy) onClose();
      }}
    >
      <DialogContent className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle className="truncate pr-6">{drama.title}</DialogTitle>
          <DialogDescription className="truncate">
            @{drama.author}
          </DialogDescription>
        </DialogHeader>

        {started ? (
          <>
            <div className="space-y-2">
              <div className="flex items-center justify-between text-xs text-(--color-muted)">
                <span>
                  {job ? `已完成 ${job.done}/${job.total}` : "正在获取进度"}
                </span>
                <span className="tabular-nums">{progress}%</span>
              </div>
              <Progress
                value={progress}
                className="h-1.5"
                indicatorClassName={
                  failed
                    ? "bg-(--color-danger)"
                    : completed
                      ? "bg-(--color-success)"
                      : "bg-(--color-info)"
                }
              />
            </div>

            {jobQuery.isError ? (
              <ErrorNotice
                message={errorMessage(jobQuery.error)}
                onRetry={() => void jobQuery.refetch()}
              />
            ) : jobQuery.isPending ? (
              <div className="flex h-32 items-center justify-center gap-2 text-sm text-(--color-muted)">
                <Spinner />
                加载下载进度
              </div>
            ) : (
              <div className="-mx-1 max-h-64 space-y-0.5 overflow-y-auto pr-1">
                {jobItems.map((item) => (
                  <JobItemRow key={item.ep} item={item} />
                ))}
              </div>
            )}

            <DialogFooter>
              {failed ? (
                <>
                  <Button type="button" variant="outline" onClick={onClose}>
                    关闭
                  </Button>
                  <Button
                    type="button"
                    onClick={() => {
                      submitting.current = false;
                      startDownload.reset();
                      setJobId(null);
                      onJobChange(null);
                    }}
                  >
                    重新下载
                  </Button>
                </>
              ) : completed ? (
                <>
                  <span className="flex items-center gap-1.5 text-xs text-(--color-success) sm:mr-auto">
                    <CheckCircle2 size={14} aria-hidden="true" />
                    已加入项目
                  </span>
                  <Button type="button" variant="outline" onClick={onClose}>
                    关闭
                  </Button>
                  <Button
                    type="button"
                    onClick={() =>
                      navigate(
                        (projectId ?? job?.project_id) != null
                          ? `/projects/${projectId ?? job?.project_id}`
                          : "/",
                      )
                    }
                  >
                    查看项目
                  </Button>
                </>
              ) : (
                <Button type="button" variant="outline" onClick={onClose}>
                  关闭
                </Button>
              )}
            </DialogFooter>
          </>
        ) : (
          <>
            <div className="flex items-center justify-between">
              <span className="text-xs text-(--color-muted)">
                {episodes.length > 0
                  ? `${episodes.length} 集可选`
                  : "选择剧集"}
              </span>
              {episodes.length > 0 && (
                <Button
                  type="button"
                  variant="ghost"
                  size="xs"
                  onClick={toggleAll}
                >
                  {allSelected ? "取消全选" : episodes.length > MAX_DOWNLOAD_EPISODES ? "选择列表前十集" : "全选"}
                </Button>
              )}
            </div>

            {episodesQuery.isPending ? (
              <div className="flex h-32 items-center justify-center gap-2 text-sm text-(--color-muted)">
                <Spinner />
                加载选集
              </div>
            ) : episodesQuery.isError ? (
              <ErrorNotice
                message={errorMessage(episodesQuery.error)}
                onRetry={() => void episodesQuery.refetch()}
              />
            ) : episodes.length === 0 ? (
              <p className="py-8 text-center text-sm text-(--color-muted)">
                暂无可下载剧集
              </p>
            ) : (
              <div className="space-y-3">
                <div className="flex flex-wrap items-center gap-2">
                  <Button type="button" size="sm" variant="outline"
                    disabled={busy || sourceUnavailable || firstTen.length === 0}
                    onClick={() => handleDownload(firstTen)}>
                    <Download />
                    {missingFirstTen.length ? `下载前十集中的可用 ${firstTen.length} 集` : "一键下载前十集"}
                  </Button>
                  {missingFirstTen.length > 0 && (
                    <span className="text-xs text-muted-foreground">第{missingFirstTen.join("、")}集不可用</span>
                  )}
                </div>
                <div className="-mx-1 max-h-48 space-y-0.5 overflow-y-auto pr-1">
                  {episodes.map((episode) => (
                    <label
                      key={episode.item_id}
                      className="flex cursor-pointer items-center gap-2.5 rounded-lg px-2 py-1.5 text-sm hover:bg-(--color-panel)"
                    >
                      <input
                        type="checkbox"
                        checked={selected.has(episode.ep)}
                        disabled={busy || (!selected.has(episode.ep) && selectedEpisodes.length >= MAX_DOWNLOAD_EPISODES)}
                        onChange={() => toggleEpisode(episode.ep)}
                        className="size-4 accent-(--color-accent)"
                      />
                      第{episode.ep}集
                    </label>
                  ))}
                </div>
              </div>
            )}

            {(createProject.error || startDownload.error) && (
              <ErrorNotice
                message={errorMessage(createProject.error ?? startDownload.error)}
              />
            )}

            <DialogFooter>
              <Button type="button" variant="outline" onClick={onClose} disabled={busy}>
                取消
              </Button>
              <Button
                type="button"
                onClick={() => handleDownload(selectedEpisodes)}
                disabled={
                  selectedEpisodes.length === 0 || sourceUnavailable || busy
                }
              >
                {busy ? <Spinner /> : <Download />}
                下载选中 {selectedEpisodes.length} 集
              </Button>
            </DialogFooter>
          </>
        )}
      </DialogContent>
    </Dialog>
  );
}

function JobItemRow({ item }: { item: DownloadJobItem }) {
  const meta = JOB_ITEM_META[item.status];
  const Icon = meta.icon;

  return (
    <div className="flex items-center gap-2.5 rounded-lg px-2 py-1.5 text-sm">
      <span className="w-14 shrink-0 text-(--color-muted)">第{item.ep}集</span>
      <span
        className={`flex shrink-0 items-center gap-1.5 text-xs ${meta.className}`}
      >
        {item.status === "downloading" ? (
          <Spinner size={12} />
        ) : (
          <Icon size={12} aria-hidden="true" />
        )}
        {meta.label}
      </span>
      {item.error && (
        <span
          className="min-w-0 flex-1 truncate text-right text-xs text-(--color-danger)"
          title={item.error}
        >
          {item.error}
        </span>
      )}
    </div>
  );
}
