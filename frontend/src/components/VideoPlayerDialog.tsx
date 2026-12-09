import {
  useEffect,
  useRef,
  type MouseEvent,
  type SyntheticEvent,
} from "react";
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { mediaUrl } from "../lib/media";
import {
  clearLastVideo,
  clearVideoProgress,
  readVideoProgress,
  writeLastVideo,
  writeVideoProgress,
} from "../lib/playback";

interface VideoPlayerDialogProps {
  videoId: number | null;
  title?: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}

// 1 秒节流：SPA 切页卸载不会触发 pause，节流窗口就是最多丢失的进度
const SAVE_INTERVAL_MS = 1000;

/** 内嵌播放本地视频；关闭时随 open 卸载 video，避免后台继续播放。 */
export function VideoPlayerDialog({
  videoId,
  title,
  open,
  onOpenChange,
}: VideoPlayerDialogProps) {
  const videoRef = useRef<HTMLVideoElement>(null);
  const lastSaveRef = useRef(0);

  const handleLoadedMetadata = (event: SyntheticEvent<HTMLVideoElement>) => {
    if (videoId === null) return;
    const element = event.currentTarget;
    // 换集后重置节流，保证新片源的首个 timeupdate 就能落下进度
    lastSaveRef.current = 0;
    const progress = readVideoProgress(videoId);
    if (
      progress !== null &&
      // 阈值降到 1 秒：短试播也有恢复价值，避免被误判成新片从头播放
      progress.time > 1 &&
      progress.duration - progress.time > 5
    ) {
      // 有历史进度时停在原处，由用户决定何时继续
      element.currentTime = progress.time;
      return;
    }
    void element.play().catch(() => {
      // 浏览器拦截自动播放时保留原生控件，由用户手动继续
    });
  };

  const handleTimeUpdate = (event: SyntheticEvent<HTMLVideoElement>) => {
    if (videoId === null) return;
    const now = Date.now();
    if (now - lastSaveRef.current < SAVE_INTERVAL_MS) return;
    lastSaveRef.current = now;
    const { currentTime, duration } = event.currentTarget;
    writeVideoProgress(videoId, currentTime, duration);
  };

  const handlePause = (event: SyntheticEvent<HTMLVideoElement>) => {
    if (videoId === null) return;
    const { currentTime, duration } = event.currentTarget;
    writeVideoProgress(videoId, currentTime, duration);
  };

  const handleEnded = () => {
    if (videoId === null) return;
    clearVideoProgress(videoId);
  };

  const handlePlay = () => {
    if (videoId === null) return;
    writeLastVideo(videoId);
  };

  const handleOpenChange = (next: boolean) => {
    if (!next) {
      // 用户主动关闭才清会话标记；页面跳转导致的卸载不会触发这里
      clearLastVideo();
      // 关闭瞬间补写进度：元素随 open 卸载后 ref 置空，这里还能拿到最后位置
      const element = videoRef.current;
      if (videoId !== null && element) {
        const { currentTime, duration } = element;
        if (currentTime > 0 && Number.isFinite(duration) && duration > 0) {
          writeVideoProgress(videoId, currentTime, duration);
        }
      }
    }
    onOpenChange(next);
  };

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
    if (!open) return;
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
  }, [open]);

  return (
    <Dialog open={open} onOpenChange={handleOpenChange}>
      <DialogContent className="sm:max-w-3xl">
        <DialogHeader>
          <DialogTitle className="truncate pr-8">{title ?? "视频预览"}</DialogTitle>
        </DialogHeader>
        {open && videoId !== null && (
          <video
            key={videoId}
            ref={videoRef}
            controls
            className="aspect-video w-full cursor-pointer rounded-lg bg-black"
            src={mediaUrl(`/videos/${videoId}/file`)}
            onClick={handleVideoClick}
            onLoadedMetadata={handleLoadedMetadata}
            onTimeUpdate={handleTimeUpdate}
            onPause={handlePause}
            onEnded={handleEnded}
            onPlay={handlePlay}
          />
        )}
      </DialogContent>
    </Dialog>
  );
}
