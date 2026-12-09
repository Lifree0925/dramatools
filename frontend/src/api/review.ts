import { getJson, patchJson, postJson } from "./client";

export type ReviewValue = Record<string, unknown>;
export type ReviewLayer = "L1" | "L2" | "L3" | "L4";
export type ReviewStatus = "pending" | "confirmed" | "corrected" | "rejected";

export interface ReviewAnchor {
  char_key: string;
  frame: string;
  desc?: string;
  confirmed?: boolean;
}

export interface ReviewAnchorUpdate {
  revision: number;
  name?: string;
  desc?: string;
  frame?: string;
}

export interface ReviewAnchorCreate {
  revision: number;
  video_id: number;
  name: string;
  frame: string;
  desc?: string;
}

export interface ReviewItem {
  id: string;
  layer: ReviewLayer;
  label: string;
  video_id: number | null;
  ep: number | null;
  original: ReviewValue;
  value: ReviewValue;
  status: ReviewStatus;
  reason?: string | null;
  frames: string[];
  t: number[];
  anchors: ReviewAnchor[];
  media?: boolean;
  needs_recheck?: boolean;
}

export interface Review {
  task_id: number;
  title: string;
  revision: number;
  approved: boolean;
  show_id: number | null;
  items: ReviewItem[];
  anchor_names?: Record<string, string>;
  legacy: boolean;
}

export interface ReviewAnchorAppearance {
  video_id: number;
  ep_no?: number | null;
  ref_frame: string;
}

export interface ReviewAnchorState {
  ep_no: number;
  video_id: number;
  desc: string;
  ref_frame: string;
}

export interface ReviewAnchorLibraryCharacter {
  char_key: string;
  desc: string;
  appearances: ReviewAnchorAppearance[];
  states: ReviewAnchorState[];
  latest: { video_id: number; ref_frame: string } | null;
}

export interface ReviewAnchorLibrary {
  characters: ReviewAnchorLibraryCharacter[];
}

export type ReviewSubmitResult =
  | { mode: "repair"; task_id: number }
  | { mode: "published"; show_id: number };

interface ReviewUpdate {
  revision: number;
  item_id: string;
  value: ReviewValue;
  status: ReviewStatus;
  reason?: string | null;
}

export function reviewPath(taskId: number): string {
  return `/tasks/${taskId}/review`;
}

export function getReview(taskId: number): Promise<Review> {
  return getJson(reviewPath(taskId));
}

export function getReviewAnchorLibrary(taskId: number): Promise<ReviewAnchorLibrary> {
  return getJson(`${reviewPath(taskId)}/anchor-library`);
}

export function updateReview(taskId: number, update: ReviewUpdate): Promise<Review> {
  return patchJson(reviewPath(taskId), update);
}

export function submitReview(taskId: number, revision: number): Promise<ReviewSubmitResult> {
  return postJson(`${reviewPath(taskId)}/submit`, { revision });
}

export function renameReviewAnchor(
  taskId: number,
  charKey: string,
  revision: number,
  name: string,
): Promise<Review> {
  return updateReviewAnchor(taskId, charKey, { revision, name });
}

export function updateReviewAnchor(
  taskId: number,
  charKey: string,
  update: ReviewAnchorUpdate,
): Promise<Review> {
  return patchJson(`${reviewPath(taskId)}/anchors/${encodeURIComponent(charKey)}`, update);
}

export function createReviewAnchor(taskId: number, anchor: ReviewAnchorCreate): Promise<Review> {
  return postJson(`${reviewPath(taskId)}/anchors`, anchor);
}

export function confirmReviewBatch(taskId: number, revision: number, itemIds: string[]): Promise<Review> {
  return postJson(`${reviewPath(taskId)}/confirm-batch`, { revision, item_ids: itemIds });
}

