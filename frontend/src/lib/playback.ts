/** 播放进度与会话恢复点：localStorage 跨重启保留进度，sessionStorage 只在本次会话内恢复播放现场。 */

export interface VideoProgress {
  time: number;
  duration: number;
  updatedAt: number;
}

export interface LastVideo {
  videoId: number;
  updatedAt: number;
}

export interface LibraryResume {
  videoId: number;
  time: number;
  duration: number;
  volume: number;
  muted: boolean;
  updatedAt: number;
}

const PROGRESS_PREFIX = "dramatools.playback.";
const LAST_VIDEO_KEY = "dramatools.playback.last-video";
const LIBRARY_KEY = "dramatools.playback.library";
const NEAR_END_SECONDS = 5;

/** 隐私模式下读取 storage 本身也可能抛错，统一降级为不可用。 */
function getStorage(kind: "local" | "session"): Storage | null {
  try {
    return kind === "local" ? window.localStorage : window.sessionStorage;
  } catch {
    return null;
  }
}

function readJson(
  storage: Storage,
  key: string,
): Record<string, unknown> | null {
  try {
    const raw = storage.getItem(key);
    if (raw === null) return null;
    const parsed: unknown = JSON.parse(raw);
    return typeof parsed === "object" && parsed !== null
      ? (parsed as Record<string, unknown>)
      : null;
  } catch {
    return null;
  }
}

function isPositiveNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value) && value > 0;
}

function numberOrZero(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value) ? value : 0;
}

export function readVideoProgress(videoId: number): VideoProgress | null {
  const storage = getStorage("local");
  if (storage === null) return null;
  const value = readJson(storage, `${PROGRESS_PREFIX}${videoId}`);
  if (value === null) return null;
  if (!isPositiveNumber(value.time) || !isPositiveNumber(value.duration)) {
    return null;
  }
  return {
    time: value.time,
    duration: value.duration,
    updatedAt: numberOrZero(value.updatedAt),
  };
}

export function writeVideoProgress(
  videoId: number,
  time: number,
  duration: number,
): void {
  const storage = getStorage("local");
  if (storage === null) return;
  if (!isPositiveNumber(time) || !isPositiveNumber(duration)) return;
  const key = `${PROGRESS_PREFIX}${videoId}`;
  try {
    if (duration - time <= NEAR_END_SECONDS) {
      storage.removeItem(key);
      return;
    }
    const progress: VideoProgress = { time, duration, updatedAt: Date.now() };
    storage.setItem(key, JSON.stringify(progress));
  } catch {
    // 配额不足或被禁用时静默放弃，不影响播放
  }
}

export function clearVideoProgress(videoId: number): void {
  const storage = getStorage("local");
  if (storage === null) return;
  try {
    storage.removeItem(`${PROGRESS_PREFIX}${videoId}`);
  } catch {
    // 忽略
  }
}

export function readLastVideo(): LastVideo | null {
  const storage = getStorage("session");
  if (storage === null) return null;
  const value = readJson(storage, LAST_VIDEO_KEY);
  if (value === null || !isPositiveNumber(value.videoId)) return null;
  return {
    videoId: value.videoId,
    updatedAt: numberOrZero(value.updatedAt),
  };
}

export function writeLastVideo(videoId: number): void {
  const storage = getStorage("session");
  if (storage === null || !isPositiveNumber(videoId)) return;
  try {
    const last: LastVideo = { videoId, updatedAt: Date.now() };
    storage.setItem(LAST_VIDEO_KEY, JSON.stringify(last));
  } catch {
    // 忽略
  }
}

export function clearLastVideo(): void {
  const storage = getStorage("session");
  if (storage === null) return;
  try {
    storage.removeItem(LAST_VIDEO_KEY);
  } catch {
    // 忽略
  }
}

export function readLibraryResume(): LibraryResume | null {
  const storage = getStorage("session");
  if (storage === null) return null;
  const value = readJson(storage, LIBRARY_KEY);
  if (value === null) return null;
  if (
    !isPositiveNumber(value.videoId) ||
    !isPositiveNumber(value.time) ||
    !isPositiveNumber(value.duration) ||
    typeof value.volume !== "number" ||
    !Number.isFinite(value.volume) ||
    typeof value.muted !== "boolean"
  ) {
    return null;
  }
  return {
    videoId: value.videoId,
    time: value.time,
    duration: value.duration,
    volume: Math.min(1, Math.max(0, value.volume)),
    muted: value.muted,
    updatedAt: numberOrZero(value.updatedAt),
  };
}

export function writeLibraryResume(
  state: Omit<LibraryResume, "updatedAt">,
): void {
  const storage = getStorage("session");
  if (storage === null) return;
  // 换集瞬间 currentTime 还是 0，这类写入没有恢复价值
  if (
    !isPositiveNumber(state.videoId) ||
    !isPositiveNumber(state.time) ||
    !isPositiveNumber(state.duration)
  ) {
    return;
  }
  try {
    storage.setItem(
      LIBRARY_KEY,
      JSON.stringify({ ...state, updatedAt: Date.now() }),
    );
  } catch {
    // 忽略
  }
}

export function clearLibraryResume(): void {
  const storage = getStorage("session");
  if (storage === null) return;
  try {
    storage.removeItem(LIBRARY_KEY);
  } catch {
    // 忽略
  }
}
