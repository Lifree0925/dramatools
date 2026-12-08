/** 视频播放器：置于统一浮层内播放。 */

import { useRef, useState, type SyntheticEvent } from "react";
import type { TaskDetailVideo } from "../../api/artifacts";
import { mediaUrl } from "../../lib/media";
import {
  clearVideoProgress,
  readVideoProgress,
  writeVideoProgress,
} from "../../lib/playback";

const SAVE_INTERVAL_MS = 3000;

export function VideoPlayerCard({ video }: { video: TaskDetailVideo }) {
  const [failed, setFailed] = useState(false);
  const lastSaveRef = useRef(0);

  const handleLoadedMetadata = (event: SyntheticEvent<HTMLVideoElement>) => {
    lastSaveRef.current = 0;
    const progress = readVideoProgress(video.id);
    if (progress === null) return;
    if (progress.time > 3 && progress.duration - progress.time > 5) {
      event.currentTarget.currentTime = progress.time;
    }
  };

  const handleTimeUpdate = (event: SyntheticEvent<HTMLVideoElement>) => {
    const now = Date.now();
    if (now - lastSaveRef.current < SAVE_INTERVAL_MS) return;
    lastSaveRef.current = now;
    const { currentTime, duration } = event.currentTarget;
    writeVideoProgress(video.id, currentTime, duration);
  };

  const handlePause = (event: SyntheticEvent<HTMLVideoElement>) => {
    const { currentTime, duration } = event.currentTarget;
    writeVideoProgress(video.id, currentTime, duration);
  };

  if (failed) {
    return <p className="text-sm text-(--color-muted)">视频加载失败</p>;
  }

  return (
    <video
      controls
      preload="metadata"
      className="mx-auto max-h-[60vh] w-full rounded-lg bg-black object-contain"
      src={mediaUrl(`/videos/${video.id}/file`)}
      onError={() => setFailed(true)}
      onLoadedMetadata={handleLoadedMetadata}
      onTimeUpdate={handleTimeUpdate}
      onPause={handlePause}
      onEnded={() => clearVideoProgress(video.id)}
    />
  );
}
