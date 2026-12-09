import { useEffect, useRef, useState, type RefObject } from "react";

/**
 * 工作台 2.5D 倾斜：场景级随鼠标整体微转（桌面视差），卡片级随指针局部倾斜。
 * 全部只写 CSS 变量 + transform，不触发布局；reduced-motion 下完全不启用。
 */

const REDUCE_QUERY = "(prefers-reduced-motion: reduce)";

function motionAllowed(): boolean {
  return typeof window !== "undefined" && !window.matchMedia(REDUCE_QUERY).matches;
}

/**
 * 场景倾斜：指针在容器内移动时，容器按偏移量绕 X/Y 微转（±1.1°），
 * 指针离开后平滑回正。rAF 循环内用 lerp 收敛，避免每帧跟随指针抖动。
 */

export interface CardTilt {
  onPointerMove: (event: React.PointerEvent) => void;
  onPointerLeave: (event: React.PointerEvent) => void;
}

/**
 * 卡片局部倾斜：指针在卡片内移动时按偏移 ±maxDegrees 倾斜，
 * 浮起与回正由 CSS 的 .tilt-card hover 状态负责。变量直接写在
 * 卡片元素上，离开时清除，由 CSS transition 平滑回正。
 */
export function useCardTilt(maxDegrees = 7): CardTilt {
  const enabled = useRef(motionAllowed());

  const update = (element: HTMLElement, event: React.PointerEvent) => {
    const rect = element.getBoundingClientRect();
    const nx = ((event.clientX - rect.left) / rect.width - 0.5) * 2;
    const ny = ((event.clientY - rect.top) / rect.height - 0.5) * 2;
    element.style.setProperty("--tilt-rx", `${(-ny * maxDegrees).toFixed(2)}deg`);
    element.style.setProperty("--tilt-ry", `${(nx * maxDegrees).toFixed(2)}deg`);
    // 镜面高光跟随指针：百分比坐标交给 CSS 径向渐变
    const px = ((event.clientX - rect.left) / rect.width) * 100;
    const py = ((event.clientY - rect.top) / rect.height) * 100;
    element.style.setProperty("--glare-x", `${px.toFixed(1)}%`);
    element.style.setProperty("--glare-y", `${py.toFixed(1)}%`);
  };

  const clear = (element: HTMLElement) => {
    element.style.removeProperty("--tilt-rx");
    element.style.removeProperty("--tilt-ry");
    element.style.removeProperty("--glare-x");
    element.style.removeProperty("--glare-y");
  };

  return {
    onPointerMove: (event) => {
      if (!enabled.current) return;
      update(event.currentTarget as HTMLElement, event);
    },
    onPointerLeave: (event) => {
      if (!enabled.current) return;
      clear(event.currentTarget as HTMLElement);
    },
  };
}

export interface DragFloat {
  dragging: boolean;
  style: Record<string, string>;
  onHandlePointerDown: (event: React.PointerEvent<HTMLElement>) => void;
  onClickCapture: (event: React.MouseEvent) => void;
}

/**
 * 手柄长按拖拽漂浮：只有按住右下角手柄超过 holdMs 才进入拖拽，
 * 元素按指针偏移平移（±maxPx 内），松开后回到原位（CSS transition 回弹）。
 * move/up 监听挂在 window 上，指针离开手柄后仍能持续跟手。
 */
export function useDragFloat(
  elementRef: RefObject<HTMLElement | null>,
  maxPx = 48,
  holdMs = 250,
): DragFloat {
  const [dragging, setDragging] = useState(false);
  const start = useRef<{ x: number; y: number } | null>(null);
  const armed = useRef(false);
  const moved = useRef(false);
  const timer = useRef<number | null>(null);

  useEffect(() => {
    return () => {
      if (timer.current !== null) window.clearTimeout(timer.current);
      window.removeEventListener("pointermove", handleMove);
      window.removeEventListener("pointerup", handleUp);
      window.removeEventListener("pointercancel", handleCancel);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const clamp = (value: number) => Math.min(maxPx, Math.max(-maxPx, value));

  const release = () => {
    if (timer.current !== null) {
      window.clearTimeout(timer.current);
      timer.current = null;
    }
    armed.current = false;
    start.current = null;
    const element = elementRef.current;
    if (element) {
      element.style.removeProperty("--drag-x");
      element.style.removeProperty("--drag-y");
    }
    setDragging(false);
    window.removeEventListener("pointermove", handleMove);
    window.removeEventListener("pointerup", handleUp);
    window.removeEventListener("pointercancel", handleCancel);
  };

  const handleMove = (event: PointerEvent) => {
    if (start.current === null || !armed.current) return;
    const element = elementRef.current;
    if (element === null) return;
    const offsetX = clamp(event.clientX - start.current.x);
    const offsetY = clamp(event.clientY - start.current.y);
    if (!moved.current && Math.hypot(offsetX, offsetY) > 4) {
      moved.current = true;
      setDragging(true);
    }
    if (moved.current) {
      element.style.setProperty("--drag-x", `${offsetX}px`);
      element.style.setProperty("--drag-y", `${offsetY}px`);
    }
  };
  const handleUp = () => release();
  const handleCancel = () => release();

  return {
    dragging,
    style: { "--drag-x": "0px", "--drag-y": "0px" },
    onHandlePointerDown: (event) => {
      if (!motionAllowed()) return;
      start.current = { x: event.clientX, y: event.clientY };
      moved.current = false;
      window.addEventListener("pointermove", handleMove);
      window.addEventListener("pointerup", handleUp);
      window.addEventListener("pointercancel", handleCancel);
      timer.current = window.setTimeout(() => {
        armed.current = true;
      }, holdMs);
    },
    onClickCapture: (event) => {
      // 拖拽结束后的 click 不能误触内部按钮
      if (moved.current) {
        event.stopPropagation();
        event.preventDefault();
        moved.current = false;
      }
    },
  };
}
