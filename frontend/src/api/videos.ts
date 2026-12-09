/** 视频导入与预处理 API：类型严格对齐后端契约。 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { getJson, postForm, postJson } from "./client";

export type VideoSourceType = "url" | "local";
export type VideoStatus = "downloaded" | "preprocessed" | "failed";
export type CoverageLevel = "high" | "mid" | "low";
export type SubtitleSource = "cc" | "asr";

export interface Video {
  id: number;
  title: string;
  source_type: VideoSourceType;
  status: VideoStatus;
  duration_s: number | null;
  error: string | null;
  created_at: string;
  /** 所属项目与集号；未加入项目时为空，爆款库据此分组与排序 */
  project_id?: number | null;
  ep_no?: number | null;
}

export interface ImportResult {
  video_id: number;
  title: string;
  duration_s: number;
  meta: Record<string, unknown>;
}

export interface PreprocessScene {
  id: string;
  start: number;
  end: number;
  subtitle: string[];
  asr_text: string;
  frames: string[];
}

export interface PreprocessResult {
  ep: number;
  duration: number;
  video_id: number;
  coverage: number;
  coverage_level: CoverageLevel;
  subtitle_sources: SubtitleSource[];
  asr_pending_review: boolean;
  low_subtitle: boolean;
  asr_missing: boolean;
  scenes: PreprocessScene[];
}

export interface ImportUploadInput {
  file: File;
  title?: string;
}

export interface PreprocessInput {
  force?: boolean;
}

export const videoKeys = {
  list: ["videos"] as const,
  detail: (id: number) => ["videos", id] as const,
  preprocess: (id: number) => ["videos", id, "preprocess"] as const,
};

export function useVideos() {
  return useQuery({
    queryKey: videoKeys.list,
    queryFn: () => getJson<Video[]>("/videos"),
    // 下载在后台异步进行，轮询让列表状态无需手动刷新
    refetchInterval: 3000,
  });
}

export function useVideo(id: number, enabled = true) {
  return useQuery({
    queryKey: videoKeys.detail(id),
    queryFn: () => getJson<Video>(`/videos/${id}`),
    enabled,
  });
}

export function useImportUpload() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: ImportUploadInput) => {
      const form = new FormData();
      form.append("file", input.file);
      if (input.title) form.append("title", input.title);
      return postForm<ImportResult>("/import/upload", form);
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: videoKeys.list });
    },
  });
}

export function usePreprocess(videoId: number) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input?: PreprocessInput) =>
      postJson<PreprocessResult>(`/videos/${videoId}/preprocess`, input ?? {}),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: videoKeys.list });
      void queryClient.invalidateQueries({ queryKey: videoKeys.detail(videoId) });
    },
  });
}
