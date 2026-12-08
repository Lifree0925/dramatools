/** 拆解报告与爆款库 API：审核状态、入库/删除操作，类型严格对齐后端契约。 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiError, getJson, postJson } from "./client";

export type ShowReviewStatus = "pending" | "approved";

export interface GenerateReportResult {
  show_id: number;
  report: string;
  partial: boolean;
  title: string;
}

export interface ShowListItem {
  project_id?: number | null;
  video_id?: number | null;
  id: number;
  title: string;
  account: string | null;
  partial: boolean;
  hook_categories: string[];
  engines: string[];
  created_at: string;
  review_status: ShowReviewStatus;
}

export interface ShowDetail {
  project_id?: number | null;
  video_id?: number | null;
  id: number;
  task_id?: number | null;
  has_review?: boolean;
  title: string;
  account: string | null;
  meta: Record<string, unknown>;
  partial: boolean;
  /** 报告分类标签（L4 引擎） */
  engines: string[];
  report: string;
  created_at: string;
}

export const showKeys = {
  all: ["shows"] as const,
  list: (q: string, status: ShowReviewStatus = "approved") =>
    ["shows", "list", status, q] as const,
  detail: (id: number) => ["shows", "detail", id] as const,
};

/**
 * GET /api/shows 默认只返回 approved；待审核必须显式带 status=pending。
 * approved 不额外传 status，保证与爆款库共用同一份缓存。
 */
export function useShows(q = "", status: ShowReviewStatus = "approved") {
  const keyword = q.trim();
  return useQuery({
    queryKey: showKeys.list(keyword, status),
    queryFn: () => {
      const params = new URLSearchParams();
      if (keyword) params.set("q", keyword);
      if (status === "pending") params.set("status", "pending");
      const query = params.toString();
      return getJson<ShowListItem[]>(query ? `/shows?${query}` : "/shows");
    },
  });
}

export function useShow(id: number) {
  return useQuery({
    queryKey: showKeys.detail(id),
    queryFn: () => getJson<ShowDetail>(`/shows/${id}`),
    enabled: Number.isInteger(id) && id > 0,
    retry: (count, error) =>
      !(error instanceof ApiError && error.status === 409) && count < 3,
  });
}

export function useGenerateReport(videoId: number) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => postJson<GenerateReportResult>(`/videos/${videoId}/report`),
    onSuccess: () => {
      // 报告入库后列表/详情都应反映最新数据
      void queryClient.invalidateQueries({ queryKey: showKeys.all });
    },
  });
}

export function useApproveShow() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (showId: number) =>
      postJson<{ id: number; review_status: "approved" }>(`/shows/${showId}/approve`),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: showKeys.all });
    },
  });
}

export function useRejectShow() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (showId: number) => postJson<void>(`/shows/${showId}/reject`),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: showKeys.all });
    },
  });
}
