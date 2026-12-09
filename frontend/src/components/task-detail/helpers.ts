/** 任务详情的时间格式化与预处理产物判定。 */

import type {
  AnchorAppearance,
  AnchorItem,
  TaskDetailVideo,
} from "../../api/artifacts";

export function formatSeconds(value: unknown): string {
  return typeof value === "number" && Number.isFinite(value) ? value.toFixed(1) : "—";
}

export function hasPreprocessOutput(video: TaskDetailVideo): boolean {
  if (video.has_episodes === false) return false;
  return (
    video.has_episodes === true ||
    video.preprocess_status === "preprocessed" ||
    (video.scene_count ?? 0) > 0
  );
}

/** 与后端注册表一致：取集号最大的 appearance，缺集号时按列表顺序兜底。 */
export function latestAppearance(
  appearances: AnchorAppearance[] | undefined,
): AnchorAppearance | undefined {
  return (appearances ?? []).reduce<AnchorAppearance | undefined>(
    (latest, item) => {
      if (!latest) return item;
      const latestEp =
        typeof latest.ep_no === "number" ? latest.ep_no : Number.NEGATIVE_INFINITY;
      const itemEp =
        typeof item.ep_no === "number" ? item.ep_no : Number.NEGATIVE_INFINITY;
      return itemEp >= latestEp ? item : latest;
    },
    undefined,
  );
}

interface AnchorRefFrame {
  frame: string;
  videoId: number;
}

/** L1 角色 Badge 对照锚点帧核对身份；角色未入锚点库时返回 null，卡片只显示名字。 */
export function anchorRefFrame(
  anchors: AnchorItem[],
  charKey: string,
  fallbackVideoId: number,
): AnchorRefFrame | null {
  const anchor = anchors.find((item) => item.char_key === charKey);
  if (!anchor) return null;
  const appearance = latestAppearance(anchor.appearances);
  const frame = appearance?.ref_frame ?? anchor.ref_frame;
  if (!frame) return null;
  return {
    frame,
    videoId: appearance?.video_id ?? anchor.video_id ?? fallbackVideoId,
  };
}
