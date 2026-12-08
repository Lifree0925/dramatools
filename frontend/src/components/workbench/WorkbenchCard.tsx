import type { CSSProperties, ReactNode } from "react";
import { Link } from "react-router-dom";
import { ArrowUpRight, type LucideIcon } from "lucide-react";
import { cn } from "@/lib/utils";
import { useCardTilt } from "@/lib/sceneTilt";

export type CardTone = "neutral" | "warning" | "success" | "accent" | "info";

const TONE_ICON: Record<CardTone, string> = {
  neutral: "text-(--color-muted)",
  warning: "text-(--color-warning)",
  success: "text-(--color-success)",
  accent: "text-(--color-accent)",
  info: "text-(--color-info)",
};

const TONE_BADGE: Record<CardTone, string> = {
  neutral: "bg-(--color-panel) text-(--color-muted)",
  warning: "bg-(--color-warning-soft) text-(--color-warning)",
  success: "bg-(--color-success-soft) text-(--color-success)",
  accent: "bg-(--color-accent-soft) text-(--color-accent-strong)",
  info: "bg-(--color-info-soft) text-(--color-info)",
};

interface WorkbenchCardProps {
  label: string;
  icon: LucideIcon;
  count?: number;
  detail: string;
  meta?: ReactNode;
  tone?: CardTone;
  onClick?: () => void;
  to?: string;
  opensDrawer?: boolean;
  loading?: boolean;
  style?: CSSProperties;
  /** 接入中央灯台的支线方向；仅桌面 3D 场景传入 */
  beam?: "left" | "right";
}

export function WorkbenchCard({
  label,
  icon: Icon,
  count,
  detail,
  meta,
  tone = "neutral",
  onClick,
  to,
  opensDrawer = true,
  loading = false,
  style,
  beam,
}: WorkbenchCardProps) {
  const tilt = useCardTilt(7);
  const body = (
    <>
      <span className="card-light" aria-hidden="true" />
      <span className="card-glare" aria-hidden="true" />
      {beam && (
        <>
          <span
            className={`workbench-beam workbench-beam-${beam}`}
            aria-hidden="true"
          />
          <span
            className={`workbench-beam-node workbench-beam-node-${beam}`}
            aria-hidden="true"
          />
        </>
      )}
      <div className="relative transition-transform duration-200 ease-out [transform:translateZ(0px)] group-hover:[transform:translateZ(22px)] group-active:[transform:translateZ(0px)] group-active:duration-75">
      <div className="flex items-center gap-2">
        <Icon
          size={14}
          strokeWidth={1.9}
          aria-hidden="true"
          className={cn(
            TONE_ICON[tone],
            "transition-transform duration-200 group-hover:scale-110",
          )}
        />
        <span className="min-w-0 flex-1 truncate text-[11px] font-medium text-(--color-muted)">
          {label}
        </span>
        {loading ? (
          <span className="h-4 w-6 animate-pulse rounded-full bg-(--color-panel)" />
        ) : count !== undefined ? (
          <span
            className={cn(
              "shrink-0 rounded-full px-1.5 py-0.5 font-mono text-[10px] leading-none tabular-nums",
              TONE_BADGE[tone],
            )}
          >
            {count}
          </span>
        ) : null}
        <ArrowUpRight
          size={13}
          aria-hidden="true"
          className="shrink-0 text-(--color-muted) opacity-40 transition-[opacity,transform] duration-200 group-hover:translate-x-0.5 group-hover:-translate-y-0.5 group-hover:opacity-100"
        />
      </div>

      {loading ? (
        <div className="mt-3 space-y-2">
          <span className="block h-3 w-4/5 animate-pulse rounded bg-(--color-panel2)" />
          <span className="block h-2.5 w-1/2 animate-pulse rounded bg-(--color-panel)" />
        </div>
      ) : (
        <div className="mt-3 min-w-0">
          <p className="truncate text-[13px] leading-snug font-medium text-(--color-text)">
            {detail}
          </p>
          {meta && (
            <p className="mt-1 truncate text-[10px] text-(--color-muted)">{meta}</p>
          )}
        </div>
      )}
      </div>
    </>
  );

  const className = cn(
    "group tilt-card flex h-full min-h-[108px] w-full flex-col rounded-xl border border-(--color-border) bg-(--color-surface) p-3.5 text-left transition-[border-color,box-shadow,background-color] duration-200",
    // 默认带轻底座，hover 时阴影加深但容器不动：内层前移，避免卡片边缘滑出指针
    "shadow-[0_6px_16px_-10px_rgba(23,21,29,0.32),0_1px_0_rgba(255,255,255,0.6)_inset]",
    "hover:border-(--color-border-strong) hover:bg-(--color-surface-raised) hover:shadow-[0_26px_48px_-20px_rgba(23,21,29,0.45),0_1px_0_rgba(255,255,255,0.7)_inset]",
    "active:shadow-[0_3px_8px_-6px_rgba(23,21,29,0.3)]",
    "focus-visible:ring-2 focus-visible:ring-(--color-accent)/35 focus-visible:outline-none",
  );

  if (to) {
    return (
      <Link
        to={to}
        className={className}
        style={style}
        onPointerMove={tilt.onPointerMove}
        onPointerLeave={tilt.onPointerLeave}
      >
        {body}
      </Link>
    );
  }

  return (
    <button
      type="button"
      onClick={onClick}
      aria-haspopup={opensDrawer ? "dialog" : undefined}
      className={className}
      style={style}
      onPointerMove={tilt.onPointerMove}
      onPointerLeave={tilt.onPointerLeave}
    >
      {body}
    </button>
  );
}
