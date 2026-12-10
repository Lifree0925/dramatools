/** 拆解产物 API：任务详情、预处理场景、角色锚点与四层卡片的读取。 */

import { useQuery } from "@tanstack/react-query";
import { ApiError, getJson } from "./client";
import type { LayerModelMap } from "../lib/format";
import { taskKeys, type ProgressDetail, type TaskStage } from "./tasks";

const ARTIFACT_STALE_TIME = 30_000;
const ACTIVE_POLL_MS = 2000;
// 等待人工确认或任务已结束时仍轮询，但从 2s 降频，避免页面一直高频请求
const SETTLED_POLL_MS = 3000;
const TERMINAL_STAGES: readonly TaskStage[] = ["done", "failed", "canceled"];

export interface TaskDetailVideo {
  id: number;
  title: string;
  ep_no: number | null;
  preprocess_status?: string;
  has_episodes?: boolean;
  scene_count?: number;
  frame_count?: number;
  has_anchors?: boolean;
  anchor_count?: number;
  has_l1?: boolean;
  l1_count?: number;
  l1_ep?: number | null;
  has_l2?: boolean;
  [key: string]: unknown;
}

export interface TaskDetailProject {
  id: number;
  title: string;
  status?: string;
  analyzed_models?: LayerModelMap | null;
  [key: string]: unknown;
}

export interface ProjectCardsState {
  has_l3?: boolean;
  has_l4?: boolean;
  [key: string]: unknown;
}

export interface TaskDetail {
  id: number;
  video_id: number | null;
  project_id: number | null;
  video_title: string;
  status?: string;
  stage: TaskStage;
  stage_label: string;
  archived: boolean;
  progress: number;
  error: string | null;
  created_at: string;
  progress_detail?: ProgressDetail | null;
  videos: TaskDetailVideo[];
  project: TaskDetailProject | null;
  project_cards: ProjectCardsState | null;
  show_id: number | null;
  /** 各层模型名（L1–L4），用于完成后追溯 */
  current_models?: LayerModelMap | null;
  current_layer?: string | null;
  /** 当前 phase 实际在工作层的模型名 */
  current_model?: string | null;
  [key: string]: unknown;
}

export interface EpisodeScene {
  id: string;
  start: number;
  end: number;
  subtitle?: string[];
  asr_text?: string;
  frames?: string[];
  [key: string]: unknown;
}

export interface EpisodesPayload {
  ep: number;
  duration?: number;
  coverage?: number;
  coverage_level?: string;
  subtitle_sources?: string[];
  asr_missing?: boolean;
  scenes: EpisodeScene[];
  cover_frame?: string | null;
  [key: string]: unknown;
}

export interface AnchorAppearance {
  video_id?: number;
  ep_no?: number;
  ref_frame?: string;
  [key: string]: unknown;
}

export interface AnchorItem {
  char_key: string;
  desc: string;
  appearances?: AnchorAppearance[];
  // 旧格式把参照帧放在顶层，读取时需兼容
  ref_frame?: string;
  video_id?: number;
  [key: string]: unknown;
}

export interface AnchorLibraryPayload {
  anchors: AnchorItem[];
  missing?: boolean;
  [key: string]: unknown;
}

export interface OnScreenText {
  burned_subtitle?: string;
  ui_overlay?: string;
  conflict_with_dialog?: boolean;
  [key: string]: unknown;
}

export interface EvidenceRef {
  ep?: number;
  t?: [number, number];
  frames?: string[];
  [key: string]: unknown;
}

export interface SceneCard {
  scene_id: string;
  who?: string[];
  location?: string;
  physical_action?: string;
  emotion?: string[];
  wardrobe_props?: string[];
  shot_type?: string;
  on_screen_text?: OnScreenText;
  review?: boolean;
  evidence?: EvidenceRef;
  [key: string]: unknown;
}

export interface L1CardsPayload {
  video_id?: number;
  ep?: number;
  cards: SceneCard[];
  skipped?: boolean;
  skip_reason?: string | null;
  warnings?: unknown[];
  [key: string]: unknown;
}

export interface Beat {
  seq?: number;
  summary?: string;
  scene_refs?: string[];
  t?: [number, number];
  // 当前 schema 的 beat 不带钩子分类，部分版本会附带，读取时做兼容
  hook_category?: string;
  hook?: string;
  [key: string]: unknown;
}

export interface EndingHook {
  category?: string;
  strength?: number;
  evidence?: EvidenceRef;
  [key: string]: unknown;
}

export interface DebtSugarNet {
  type?: string;
  content?: string;
  public_witness?: boolean;
  evidence?: EvidenceRef;
  [key: string]: unknown;
}

export interface EpisodeCard {
  ep: number;
  beats?: Beat[];
  ep_function?: string;
  ending_hook?: EndingHook;
  debt_sugar_net?: DebtSugarNet;
  reversal_count?: number;
  reversal_positions?: number[];
  conflict?: boolean;
  hook_stats?: Record<string, number>;
  [key: string]: unknown;
}

export interface DebtItem {
  content?: string;
  established_at?: { ep?: number; t?: number; [key: string]: unknown };
  witnesses?: string[];
  escalations?: Array<{
    content?: string;
    ep?: number;
    t?: number;
    [key: string]: unknown;
  }>;
  expected_payoff_episode?: number | null;
  [key: string]: unknown;
}

export interface InfoGap {
  who_knows_what?: string;
  when?: { ep?: number; t?: number; [key: string]: unknown };
  audience_knows_more?: boolean;
  [key: string]: unknown;
}

export interface ArcCard {
  debts?: DebtItem[];
  info_gaps?: InfoGap[];
  villain_escalations?: Array<Record<string, unknown>>;
  victory_rhythm?: Array<Record<string, unknown>>;
  partial?: boolean;
  [key: string]: unknown;
}

export interface EngineMatch {
  engine?: string;
  evidence_eps?: number[];
  [key: string]: unknown;
}

export interface HookSample {
  ep?: number;
  category?: string;
  strength?: number;
  [key: string]: unknown;
}

export interface HookAnalysis {
  per_episode?: HookSample[];
  intensity_curve_note?: string;
  [key: string]: unknown;
}

export interface BorrowItem {
  q_no?: number;
  question?: string;
  answer?: string;
  evidence?: EvidenceRef;
  [key: string]: unknown;
}

export interface ShowCard {
  engines?: EngineMatch[];
  hook_analysis?: HookAnalysis;
  hook_distribution?: Record<string, number>;
  hook_distribution_note?: string;
  borrow_checklist?: BorrowItem[];
  partial?: boolean;
  [key: string]: unknown;
}

const artifactKeys = {
  episodes: (videoId: number) => ["videos", videoId, "episodes"] as const,
  anchors: (videoId: number) => ["videos", videoId, "anchors"] as const,
  videoCards: (videoId: number, layer: "l1" | "l2") =>
    ["videos", videoId, "cards", layer] as const,
  projectCards: (projectId: number, layer: "l3" | "l4") =>
    ["projects", projectId, "cards", layer] as const,
};

export function useTaskDetail(taskId: number, enabled = true) {
  return useQuery({
    queryKey: taskKeys.detail(taskId),
    queryFn: () => getJson<TaskDetail>(`/tasks/${taskId}/detail`),
    enabled: enabled && Number.isInteger(taskId) && taskId > 0,
    // 404 是确定性结果，重试只会推迟「任务不存在」的展示
    retry: (failureCount, error) =>
      !(error instanceof ApiError && error.status === 404) && failureCount < 2,
    // 任务不存在时轮询没有意义；其余任务即使完成也低频轮询，
    // 让重新拆解或人工确认后的状态无需手动刷新
    refetchInterval: (query) => {
      if (query.state.error instanceof ApiError && query.state.error.status === 404) {
        return false;
      }
      const detail = query.state.data;
      if (!detail) return ACTIVE_POLL_MS;
      return TERMINAL_STAGES.includes(detail.stage) || detail.status === "waiting"
        ? SETTLED_POLL_MS
        : ACTIVE_POLL_MS;
    },
  });
}

export function useVideoEpisodes(videoId: number, enabled = true) {
  return useQuery<EpisodesPayload>({
    queryKey: artifactKeys.episodes(videoId),
    queryFn: () => getJson<EpisodesPayload>(`/videos/${videoId}/episodes`),
    enabled: enabled && videoId > 0,
    staleTime: ARTIFACT_STALE_TIME,
  });
}

export function useVideoAnchors(videoId: number, enabled = true) {
  return useQuery<AnchorLibraryPayload>({
    queryKey: artifactKeys.anchors(videoId),
    queryFn: () => getJson<AnchorLibraryPayload>(`/videos/${videoId}/anchors`),
    enabled: enabled && videoId > 0,
    staleTime: ARTIFACT_STALE_TIME,
  });
}

type VideoCardMap = {
  l1: L1CardsPayload;
  l2: EpisodeCard;
};

export function useVideoCards<K extends keyof VideoCardMap>(
  videoId: number,
  layer: K,
  enabled = true,
) {
  return useQuery<VideoCardMap[K]>({
    queryKey: artifactKeys.videoCards(videoId, layer),
    queryFn: () => getJson<VideoCardMap[K]>(`/videos/${videoId}/cards/${layer}`),
    enabled: enabled && videoId > 0,
    staleTime: ARTIFACT_STALE_TIME,
  });
}

type ProjectCardMap = {
  l3: ArcCard;
  l4: ShowCard;
};

export function useProjectCards<K extends keyof ProjectCardMap>(
  projectId: number,
  layer: K,
  enabled = true,
) {
  return useQuery<ProjectCardMap[K]>({
    queryKey: artifactKeys.projectCards(projectId, layer),
    queryFn: () => getJson<ProjectCardMap[K]>(`/projects/${projectId}/cards/${layer}`),
    enabled: enabled && projectId > 0,
    staleTime: ARTIFACT_STALE_TIME,
  });
}
