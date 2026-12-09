/** 视频播放器：置于统一浮层内播放。 */

import {
  useEffect,
  useRef,
  useState,
  type MouseEvent,
  type SyntheticEvent,
} from "react";
import type { TaskDetailVideo } from "../../api/artifacts";
import { mediaUrl } from "../../lib/media";
import {
  clearVideoProgress,
  readVideoProgress,
  writeVideoProgress,
} from "../../lib/playback";

// 1 秒节流：面板关闭/换集卸载不会触发 pause，节流窗口就是最多丢失的进度
const SAVE_INTERVAL_MS = 1000;

export function VideoPlayerCard({ video }: { video: TaskDetailVideo }) {
  const [failed, setFailed] = useState(false);
  const videoRef = useRef<HTMLVideoElement>(null);
  const lastSaveRef = useRef(0);

  const togglePlay = () => {
    const element = videoRef.current;
    if (!element) return;
    if (element.paused) {
      void element.play().catch(() => {});
    } else {
      element.pause();
    }
  };

  const handleVideoClick = (event: MouseEvent<HTMLVideoElement>) => {
    // 底部约 48px 是原生控件栏，点击进度条或按钮时不再重复切换
    const rect = event.currentTarget.getBoundingClientRect();
    if (rect.bottom - event.clientY > 48) togglePlay();
  };

  useEffect(() => {
    const handler = (event: KeyboardEvent) => {
      if (event.code !== "Space" && event.code !== "Spacebar") return;
      const target = event.target as HTMLElement | null;
      if (
        target &&
        (target.tagName === "INPUT" ||
          target.tagName === "TEXTAREA" ||
          target.tagName === "SELECT" ||
          target.tagName === "BUTTON" ||
          target.isContentEditable)
      )
        return;
      // 视频聚焦时原生 controls 已处理空格，避免双触发
      if (document.activeElement === videoRef.current) return;
      event.preventDefault(); // 阻止页面滚动
      togglePlay();
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, []);

  const handleLoadedMetadata = (event: SyntheticEvent<HTMLVideoElement>) => {
    lastSaveRef.current = 0;
    const progress = readVideoProgress(video.id);
    if (progress === null) return;
    // 阈值 1 秒：短试播也恢复，避免从头播放
    if (progress.time > 1 && progress.duration - progress.time > 5) {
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
      ref={videoRef}
      controls
      preload="metadata"
      className="mx-auto max-h-[60vh] w-full cursor-pointer rounded-lg bg-black object-contain"
      src={mediaUrl(`/videos/${video.id}/file`)}
      onClick={handleVideoClick}
      onError={() => setFailed(true)}
      onLoadedMetadata={handleLoadedMetadata}
      onTimeUpdate={handleTimeUpdate}
      onPause={handlePause}
      onEnded={() => clearVideoProgress(video.id)}
    />
  );
}
