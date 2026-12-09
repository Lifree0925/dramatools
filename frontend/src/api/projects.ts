/** 项目（剧集聚合）API：类型严格对齐后端契约。 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { deleteJson, getJson, patchJson, postJson } from "./client";
import type { LayerModelMap } from "../lib/format";
import { useVideos, type VideoStatus } from "./videos";

// 与后端 Project.status 取值一致：draft | ready | analyzing | done
export type ProjectStatus = "draft" | "ready" | "analyzing" | "done";

export interface ProjectVideo {
  id: number;
  title: string;
  ep_no: number | null;
  status: VideoStatus;
  duration_s: number | null;
  created_at: string;
}

export interface ProjectSummary {
  id: number;
  title: string;
  status: ProjectStatus;
  archived: boolean;
  /** 由热播榜一键创建：视频来自平台导入，项目内不再提供手动导入 */
  from_trending: boolean;
  video_count: number;
  created_at: string;
}

export interface ProjectDetail {
  id: number;
  title: string;
  status: ProjectStatus;
  /** 成功拆解后记录的各层模型；历史项目可能为空 */
  analyzed_models?: LayerModelMap | null;
  archived: boolean;
  from_trending: boolean;
  videos: ProjectVideo[];
  created_at: string;
}

export type ProjectCreated = Pick<
  ProjectDetail,
  "id" | "title" | "status" | "created_at"
>;

/** 后端硬限制：一个项目最多 10 集。 */
export const PROJECT_CAPACITY = 10;

export const projectKeys = {
  all: ["projects"] as const,
  list: (archived = false) => ["projects", "list", archived] as const,
  detail: (id: number) => ["projects", id] as const,
};

export function useProjects(archived = false) {
  return useQuery({
    queryKey: projectKeys.list(archived),
    queryFn: () =>
      getJson<ProjectSummary[]>(archived ? "/projects?archived=true" : "/projects"),
    // 项目状态随预处理/拆解任务变化，轮询让卡片无需手动刷新；
    // 归档列表只由归档/删除操作驱动，无需轮询。
    refetchInterval: archived ? false : 3000,
  });
}

export function useProject(id: number, enabled = true) {
  return useQuery({
    queryKey: projectKeys.detail(id),
    queryFn: () => getJson<ProjectDetail>(`/projects/${id}`),
    enabled,
    refetchInterval: 3000,
  });
}

export function useCreateProject() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: {
      title: string;
      reuse_existing?: boolean;
      from_trending?: boolean;
    }) => postJson<ProjectCreated>("/projects", input),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: projectKeys.all });
    },
  });
}

export function useRenameProject(projectId: number) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (title: string) =>
      patchJson<ProjectDetail>(`/projects/${projectId}`, { title }),
    onSuccess: (project) => {
      queryClient.setQueryData(projectKeys.detail(projectId), project);
      void queryClient.invalidateQueries({ queryKey: projectKeys.all });
    },
  });
}

export function useDeleteProject(projectId: number) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => deleteJson(`/projects/${projectId}`),
    onSuccess: () => {
      // 归档项目的删除是硬清理，任务、视频与报告缓存都要同步失效；
      // 未归档项目只解除归属，刷新后也能及时反映。
      void queryClient.invalidateQueries({ queryKey: projectKeys.all });
      void queryClient.invalidateQueries({ queryKey: ["tasks"] });
      void queryClient.invalidateQueries({ queryKey: ["videos"] });
      void queryClient.invalidateQueries({ queryKey: ["shows"] });
    },
  });
}

export function useArchiveProject(projectId: number) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () =>
      postJson<{ id: number; archived: boolean }>(
        `/projects/${projectId}/archive`,
      ),
    onSuccess: () => {
      // 活跃与已归档两个项目列表都要刷新，避免归档后卡片仍留在工作台
      void queryClient.invalidateQueries({ queryKey: projectKeys.list(false) });
      void queryClient.invalidateQueries({ queryKey: projectKeys.list(true) });
      void queryClient.invalidateQueries({
        queryKey: projectKeys.detail(projectId),
      });
      void queryClient.invalidateQueries({ queryKey: ["tasks"] });
    },
  });
}

export function useCleanupLibrary() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: { projectIds: number[]; sourceTypes: string[] }) =>
      postJson<{ deleted_projects: number; deleted_videos: number }>(
        "/projects/cleanup",
        {
          project_ids: input.projectIds,
          source_types: input.sourceTypes,
        },
      ),
    onSuccess: () => {
      // 硬删除会连带视频、报告与任务；四类缓存一起失效。
      void queryClient.invalidateQueries({ queryKey: projectKeys.all });
      void queryClient.invalidateQueries({ queryKey: ["videos"] });
      void queryClient.invalidateQueries({ queryKey: ["shows"] });
      void queryClient.invalidateQueries({ queryKey: ["tasks"] });
    },
  });
}

export interface ProjectAnalyzeTaskInput {
  /** true：拆解后 AI 自动审核放行；false：进入人工终审 */
  auto_review: boolean;
  /** true：重新拆解，创建任务前清空既有产物，真正从零开始 */
  reset?: boolean;
}

export function useCreateProjectTask(projectId: number) {
  const queryClient = useQueryClient();
  return useMutation({
    // body 可选，保留旧调用方不传审核方式时的后端默认（人工终审）
    mutationFn: (input?: ProjectAnalyzeTaskInput) =>
      postJson<{ task_id: number }>(
        `/projects/${projectId}/analyze-task`,
        input,
      ),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: projectKeys.detail(projectId) });
      void queryClient.invalidateQueries({ queryKey: ["tasks"] });
    },
  });
}

export function useAddVideoToProject() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: { projectId: number; videoId: number }) =>
      postJson<ProjectDetail>(`/projects/${input.projectId}/videos`, {
        video_id: input.videoId,
      }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: projectKeys.all });
    },
  });
}

export interface EpisodeUpdate {
  videoId: number;
  epNo: number | null;
}

/**
 * 归属关系直接读视频列表的 project_id 字段，一次查询替代逐项目拉详情（N+1）。
 */
export function useProjectVideoIndex() {
  const videosQuery = useVideos();

  const assignedIds = new Set<number>();
  const projectByVideoId = new Map<number, number>();
  for (const video of videosQuery.data ?? []) {
    if (video.project_id != null) {
      assignedIds.add(video.id);
      projectByVideoId.set(video.id, video.project_id);
    }
  }

  return {
    assignedIds,
    projectByVideoId,
    isPending: videosQuery.isPending,
    error: videosQuery.error,
    refetch: () => {
      void videosQuery.refetch();
    },
  };
}

