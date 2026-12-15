/** 热播榜 API：TikTok 短剧美国榜、选集与下载任务进度。 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiError, deleteJson, getJson, postJson, putJson } from "./client";

const TRENDING_STALE_TIME = 5 * 60_000;
const JOB_POLL_MS = 1000;

export interface TrendingDrama {
  rank: number;
  drama_id: string;
  title: string;
  episodes: number;
  plays: number;
  plays_label: string;
  themes: string[];
  themes_zh?: string[];
  cover: string;
  author: string;
  author_unique_id: string;
  first_item_id: string;
}

export interface TrendingListPayload {
  fetched_at: string;
  updated_label: string | null;
  from_cache: boolean;
  items: TrendingDrama[];
}

export type TrendingBrowser = "system" | "chrome" | "edge" | "firefox";
export interface TrendingBrowserPayload { browser: TrendingBrowser; }
export interface TrendingProxyPayload { proxy: string; }

export type TrendingLoginStatus = "idle" | "waiting" | "ok" | "error" | "timeout";

export type TrendingLoginMode = "browser" | "import" | "manual" | null;

export interface TrendingLoginState {
  status: TrendingLoginStatus;
  message: string;
  has_cookie: boolean;
  // 正在运行的登录流程：browser=应用内浏览器登录，import=导入本机 Chrome
  mode: TrendingLoginMode;
}

export interface TrendingEpisode {
  ep: number;
  item_id: string;
  title: string;
}

export interface TrendingEpisodesPayload {
  episodes: TrendingEpisode[];
  fallback: boolean;
}

export interface DownloadEpisodeInput {
  ep: number;
  item_id: string;
  author_unique_id: string;
}

export interface StartTrendingDownloadPayload {
  drama_id: string;
  title: string;
  episodes: DownloadEpisodeInput[];
  // 下载前先建项目，任务完成后剧集直接归属该项目
  project_id?: number;
}

export type DownloadItemStatus = "pending" | "downloading" | "done" | "failed";
export type DownloadJobStatus = "running" | "done" | "failed";

export interface DownloadJobItem {
  ep: number;
  status: DownloadItemStatus;
  error: string | null;
  video_id: number | null;
}

export interface DownloadJob {
  job_id: string;
  status: DownloadJobStatus;
  total: number;
  done: number;
  items: DownloadJobItem[];
  // 恢复历史任务时用于「查看项目」落点
  project_id?: number | null;
}

const trendingKeys = {
  shortdrama: ["trending", "shortdrama"] as const,
  browser: ["trending", "browser"] as const,
  proxy: ["trending", "proxy"] as const,
  login: ["trending", "login"] as const,
  episodes: (dramaId: string, firstItemId: string, authorUniqueId: string) =>
    [
      "trending",
      "shortdrama",
      dramaId,
      "episodes",
      firstItemId,
      authorUniqueId,
    ] as const,
  downloadJob: (jobId: string) => ["trending", "download", jobId] as const,
};

export function useTrendingBrowser() {
  return useQuery({
    queryKey: trendingKeys.browser,
    queryFn: () => getJson<TrendingBrowserPayload>("/trending/browser"),
    retry: (failureCount, error) =>
      !(error instanceof ApiError && error.status < 500) && failureCount < 2,
  });
}

export function useSetTrendingBrowser() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (browser: TrendingBrowser) =>
      putJson<TrendingBrowserPayload>("/trending/browser", { browser }),
    onMutate: (browser) => {
      queryClient.setQueryData<TrendingBrowserPayload>(trendingKeys.browser, { browser });
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: trendingKeys.browser });
      void queryClient.invalidateQueries({ queryKey: trendingKeys.shortdrama });
    },
    onError: () => {
      void queryClient.invalidateQueries({ queryKey: trendingKeys.browser });
    },
  });
}

export function useTrendingProxy() {
  return useQuery({
    queryKey: trendingKeys.proxy,
    queryFn: () => getJson<TrendingProxyPayload>("/trending/proxy"),
  });
}

export function useSetTrendingProxy() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (proxy: string) =>
      putJson<TrendingProxyPayload>("/trending/proxy", { proxy }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: trendingKeys.proxy });
    },
  });
}

const LOGIN_POLL_MS = 1500;

export function useTrendingLogin() {
  return useQuery({
    queryKey: trendingKeys.login,
    queryFn: () => getJson<TrendingLoginState>("/trending/login"),
    // 登录由用户在外部浏览器完成，只有等待态需要轮询；其余状态停止避免空闲请求
    refetchInterval: (query) =>
      query.state.data?.status === "waiting" ? LOGIN_POLL_MS : false,
  });
}

export function useStartTrendingLogin() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => postJson<TrendingLoginState>("/trending/login"),
    onSuccess: (data) => {
      // 先把 waiting 写入缓存，后续进度交给轮询；同时 invalidate 兼容后端异步启动
      queryClient.setQueryData(trendingKeys.login, data);
      void queryClient.invalidateQueries({ queryKey: trendingKeys.login });
    },
  });
}

export function useStartLoginImport() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => postJson<TrendingLoginState>("/trending/login/import"),
    onSuccess: (data) => {
      queryClient.setQueryData(trendingKeys.login, data);
      void queryClient.invalidateQueries({ queryKey: trendingKeys.login });
    },
  });
}

export function useStartLoginManual() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (text: string) =>
      postJson<TrendingLoginState>("/trending/login/manual", { text }),
    onSuccess: (data) => {
      queryClient.setQueryData(trendingKeys.login, data);
      void queryClient.invalidateQueries({ queryKey: trendingKeys.login });
    },
  });
}

export function useStartLoginClipboard() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => postJson<TrendingLoginState>("/trending/login/clipboard"),
    onSuccess: (data) => {
      queryClient.setQueryData(trendingKeys.login, data);
      void queryClient.invalidateQueries({ queryKey: trendingKeys.login });
    },
  });
}

export function useClearTrendingCache() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => deleteJson<{ removed: number }>("/trending/cache"),
    onSuccess: () => {
      queryClient.setQueryData<TrendingListPayload>(trendingKeys.shortdrama, {
        fetched_at: "",
        updated_label: null,
        from_cache: true,
        items: [],
      });
    },
  });
}

export function useTrendingDramas(enabled = true) {
  return useQuery({
    queryKey: trendingKeys.shortdrama,
    // 页面加载只读取本地缓存；联网采集必须由用户点击“开始采集”触发。
    queryFn: () => getJson<TrendingListPayload>("/trending/shortdrama?cache_only=true"),
    staleTime: TRENDING_STALE_TIME,
    enabled,
  });
}

export function useRefreshTrending() {
  const queryClient = useQueryClient();
  return useMutation({
    // 刷新请求与首屏共用 queryKey，结果直接写回缓存，页面无需再发一次普通 GET
    mutationFn: () =>
      getJson<TrendingListPayload>("/trending/shortdrama?refresh=true"),
    onSuccess: (data) => {
      queryClient.setQueryData(trendingKeys.shortdrama, data);
      void queryClient.invalidateQueries({
        queryKey: trendingKeys.shortdrama,
        refetchType: "none",
      });
    },
  });
}

export function useTrendingEpisodes(drama: TrendingDrama | null) {
  const dramaId = drama?.drama_id ?? "";
  const firstName = drama?.first_item_id ?? "";
  const authorId = drama?.author_unique_id ?? "";
  return useQuery({
    queryKey: trendingKeys.episodes(dramaId, firstName, authorId),
    queryFn: () => {
      const params = new URLSearchParams();
      if (firstName) params.set("first_item_id", firstName);
      if (authorId) params.set("author_unique_id", authorId);
      const search = params.toString();
      return getJson<TrendingEpisodesPayload>(
        `/trending/shortdrama/${encodeURIComponent(dramaId)}/episodes${
          search ? `?${search}` : ""
        }`,
      );
    },
    enabled: drama !== null,
    // 同一部剧的选集在弹窗关闭后保留，重复打开不再等待接口
    staleTime: TRENDING_STALE_TIME,
    gcTime: 30 * 60_000,
  });
}

export function useStartTrendingDownload() {
  return useMutation({
    mutationFn: (payload: StartTrendingDownloadPayload) =>
      postJson<{ job_id: string }>("/trending/download", payload),
  });
}

export function useDownloadJob(jobId: string | null) {
  return useQuery({
    queryKey: trendingKeys.downloadJob(jobId ?? ""),
    queryFn: () =>
      getJson<DownloadJob>(`/trending/download/${encodeURIComponent(jobId ?? "")}`),
    enabled: jobId !== null,
    // 任务结束后停止轮询；后端重启后内存任务表清空返回 404，同样停摆
    // 避免弹窗停留期间每秒一次 404 空转
    refetchInterval: (query) => {
      if (query.state.error) return false;
      const job = query.state.data;
      return job && (job.status === "done" || job.status === "failed")
        ? false
        : JOB_POLL_MS;
    },
  });
}
