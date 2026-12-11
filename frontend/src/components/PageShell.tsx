import type { ReactNode } from "react";
import { cn } from "@/lib/utils";

interface PageShellProps {
  title?: string;
  description?: ReactNode;
  leading?: ReactNode;
  actions?: ReactNode;
  children: ReactNode;
  contentClassName?: string;
}

/** 全站页面骨架：页头与内容共用同一最大宽度，保证列表、详情、设置页对齐。
 *
 * 顶部横向栏的导航按钮已表达页面名，列表页不再传 title（避免同名标题
 * 重复出现）；仍传 description/actions 时页头保留，只隐藏 h1。
 */
export function PageShell({
  title,
  description,
  leading,
  actions,
  children,
  contentClassName,
}: PageShellProps) {
  const hasTitle = title !== undefined && title !== null && title !== "";
  const hasDescription = description !== undefined && description !== null;
  const hasActions = actions !== undefined && actions !== null;
  const hasLeading = leading !== undefined && leading !== null;
  const showHeader = hasTitle || hasDescription || hasActions || hasLeading;
  return (
    <div className="flex h-full min-h-0 flex-col">
      {showHeader && (
        <header className="shrink-0 border-b border-(--color-border)">
          <div className="mx-auto flex min-h-14 w-full max-w-6xl flex-wrap items-center gap-x-3 gap-y-2 px-4 py-2.5 sm:px-6 lg:min-h-16 lg:px-8 lg:py-3">
            {leading}
            <div className="min-w-0 flex-1">
              {hasTitle && (
                <h1 className="truncate text-[18px] font-semibold tracking-[-0.015em]">{title}</h1>
              )}
              {hasDescription && (
                <p className="truncate text-[11px] text-(--color-muted)">{description}</p>
              )}
            </div>
            {hasActions && (
              <div className="flex shrink-0 flex-wrap items-center justify-end gap-2">{actions}</div>
            )}
          </div>
        </header>
      )}
      <div className="min-h-0 flex-1 overflow-y-auto">
        <div
          className={cn(
            "animate-page-in mx-auto w-full max-w-6xl px-4 py-6 pb-12 sm:px-6 lg:px-8 lg:py-8",
            contentClassName,
          )}
        >
          {children}
        </div>
      </div>
    </div>
  );
}
