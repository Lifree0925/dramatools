/** 拆解任务 API：列表、创建、重试/取消、归档与删除，类型严格对齐后端契约。 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { getJson, postJson } from "./client";

export type TaskStage =
  | "preprocessing"
  | "analyzing"
  | "rendering"
  | "awaiting_review"
  | "awaiting_report_review"
  | "done"
  | "failed"
  | "canceled";

export interface ProgressAnchor {
  char_key: string;
  desc: string;
  ref_frame?: string;
  video_id?: number;
}

/** 主卡时间线用的最近阶段记录；后端旧数据可能没有该字段。 */
export interface ProgressRecent {
  phase?: string;
  message?: string;
  ep?: number;
}

/** Worker 落库的阶段明细，字段随阶段变化，页面按需读取。 */
export interface ProgressDetail {
  phase?: string;
  message?: string;
  ep?: number;
  ep_total?: number;
  done?: number;
  total?: number;
  video_id?: number;
  anchors?: ProgressAnchor[];
  recent?: ProgressRecent[];
  [key: string]: unknown;
}

export interface Task {
  id: number;
  video_id: number | null;
  video_title: string;
  show_id: number | null;
  project_id: number | null;
  archived: boolean;
  stage: TaskStage;
  stage_label: string;
  progress: number;
  error: string | null;
  created_at: string;
  updated_at?: string;
  status?: string;
  progress_detail?: ProgressDetail | null;
}

export const taskKeys = {
  all: ["tasks"] as const,
  list: (archived: boolean) => ["tasks", "list", archived] as const,
  detail: (id: number) => ["tasks", "detail", id] as const,
};

const TERMINAL_STAGES: readonly TaskStage[] = ["done", "failed", "canceled"];

// 按非终态判断而不是写死预处理/拆解/渲染，后端新增中间阶段时徽标与按钮依旧正确
export function isAwaitingTaskReview(task: Task): boolean {
  return task.stage === "awaiting_review" || task.stage === "awaiting_report_review";
}

export function isActiveTask(task: Task): boolean {
  return !TERMINAL_STAGES.includes(task.stage);
}

export function useTasks(archived = false) {
  return useQuery({
    queryKey: taskKeys.list(archived),
    queryFn: () => getJson<Task[]>(archived ? "/tasks?archived=true" : "/tasks"),
    // 归档列表不会再变化，无需轮询；活动列表有任务时快轮询，空闲时降频
    refetchInterval: archived
      ? false
      : (query) => {
          const rows = query.state.data;
          return rows?.some(isActiveTask) ? 1500 : 10000;
        },
  });
}

export function useCreateTask(videoId: number) {
  const queryClient = useQueryClient();
  return useMutation({
    // body 可选：reset=true 表示重新拆解，创建任务前清空既有产物
    mutationFn: (input?: { reset?: boolean }) =>
      postJson<{ task_id: number }>(`/videos/${videoId}/analyze-task`, input),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: taskKeys.all });
    },
  });
}

export function useRetryTask() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (taskId: number) => postJson<unknown>(`/tasks/${taskId}/retry`),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: taskKeys.all });
    },
  });
}

export function useCancelTask() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (taskId: number) => postJson<unknown>(`/tasks/${taskId}/cancel`),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: taskKeys.all });
    },
  });
}

export function useContinueTask() {
  const queryClient = useQueryClient();
  return useMutation({
    // 锚点确认后继续拆解：Worker 会从暂停点续跑，任务列表与详情都要刷新
    mutationFn: (taskId: number) => postJson<unknown>(`/tasks/${taskId}/continue`),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: taskKeys.all });
    },
  });
}

