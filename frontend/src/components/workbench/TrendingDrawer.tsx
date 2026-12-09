/** 热播榜抽屉：复用工作台已取的榜单缓存，点击剧目定位到热播榜对应行。 */

import { Link, useNavigate } from "react-router-dom";
import * as DialogPrimitive from "@radix-ui/react-dialog";
import { ChevronRight, Flame, X } from "lucide-react";
import { useTrendingDramas, type TrendingDrama } from "../../api/trending";
import { errorMessage } from "../../lib/format";
import { Button } from "@/components/ui/button";
import { ErrorNotice } from "../States";

function DrawerSkeleton() {
  return (
    <div className="space-y-2 p-1" aria-hidden="true">
      {Array.from({ length: 4 }, (_, index) => (
        <div key={index} className="rounded-lg px-2.5 py-3">
          <span className="block h-3 w-3/5 animate-pulse rounded bg-(--color-panel2)" />
          <span className="mt-2 block h-2.5 w-2/5 animate-pulse rounded bg-(--color-panel)" />
        </div>
      ))}
    </div>
  );
}

function EmptyTrending() {
  return (
    <div className="flex flex-col items-center gap-2 px-4 py-16 text-center">
      <Flame size={20} aria-hidden="true" className="text-(--color-muted)" />
      <p className="text-xs text-(--color-muted)">暂无热播数据</p>
    </div>
  );
}

interface TrendingDrawerProps {
  /** 默认按条件挂载即视为打开；需要复用实例控制开合时传 false。 */
  open?: boolean;
  onClose: () => void;
}

export function TrendingDrawer({ open = true, onClose }: TrendingDrawerProps) {
  const navigate = useNavigate();
  const dramasQuery = useTrendingDramas(open);
  const dramas = dramasQuery.data?.items ?? [];

  const handleSelect = (drama: TrendingDrama) => {
    // 先关抽屉再跳转，避免定位时遮罩仍覆盖页面
    onClose();
    navigate(`/trending?focus=${encodeURIComponent(drama.drama_id)}`);
  };

  return (
    <DialogPrimitive.Root open={open} onOpenChange={(next) => !next && onClose()}>
      <DialogPrimitive.Portal>
        <DialogPrimitive.Overlay className="fixed inset-0 z-50 bg-black/20 backdrop-blur-[1px] data-open:animate-in data-open:fade-in-0 data-closed:animate-out data-closed:fade-out-0 dark:bg-black/50" />
        <DialogPrimitive.Content className="fixed inset-y-0 right-0 z-50 flex w-full flex-col border-l border-(--color-border) bg-(--color-surface) shadow-2xl outline-none data-open:animate-in data-open:slide-in-from-right data-open:duration-200 data-closed:animate-out data-closed:slide-out-to-right data-closed:duration-150 sm:w-[440px]">
          <header className="flex shrink-0 items-start gap-3 border-b border-(--color-border) px-4 py-4">
            <div className="min-w-0 flex-1">
              <DialogPrimitive.Title className="flex items-center gap-2 text-[16px] font-semibold">
                热播榜
                {!dramasQuery.isPending && (
                  <span className="rounded-full bg-(--color-panel) px-1.5 py-0.5 font-mono text-[10px] font-normal tabular-nums text-(--color-muted)">
                    {dramas.length}
                  </span>
                )}
              </DialogPrimitive.Title>
              <DialogPrimitive.Description className="sr-only">
                TikTok 短剧美国榜
              </DialogPrimitive.Description>
            </div>
            <DialogPrimitive.Close asChild>
              <button
                type="button"
                aria-label="关闭"
                className="inline-flex size-8 shrink-0 items-center justify-center rounded-lg text-(--color-muted) transition-colors hover:bg-(--color-panel) hover:text-(--color-text) focus-visible:ring-2 focus-visible:ring-(--color-accent)/35 focus-visible:outline-none"
              >
                <X size={16} />
              </button>
            </DialogPrimitive.Close>
          </header>

          <div className="min-h-0 flex-1 overflow-y-auto p-3">
            {dramasQuery.isPending ? (
              <DrawerSkeleton />
            ) : dramasQuery.isError ? (
              <ErrorNotice
                message={errorMessage(dramasQuery.error)}
                onRetry={() => void dramasQuery.refetch()}
              />
            ) : dramas.length === 0 ? (
              <EmptyTrending />
            ) : (
              <ul className="space-y-0.5">
                {dramas.map((drama) => (
                  <li key={drama.drama_id}>
                    <button
                      type="button"
                      onClick={() => handleSelect(drama)}
                      className="flex w-full items-start gap-3 rounded-lg px-2.5 py-3 text-left transition-colors hover:bg-(--color-panel) focus-visible:ring-2 focus-visible:ring-(--color-accent)/35 focus-visible:outline-none"
                    >
                      <span
                        aria-label={`第 ${drama.rank} 名`}
                        className={`w-5 shrink-0 pt-px text-right text-[13px] font-semibold tabular-nums ${
                          drama.rank <= 3
                            ? "text-(--color-accent)"
                            : "text-(--color-muted)"
                        }`}
                      >
                        {drama.rank}
                      </span>
                      <span className="min-w-0 flex-1">
                        <span className="block truncate text-[13px] leading-snug font-medium">
                          {drama.title}
                        </span>
                        <span className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-[10px] text-(--color-muted)">
                          <span className="font-mono tabular-nums">
                            {drama.plays_label} 播放
                          </span>
                          <span aria-hidden="true">·</span>
                          <span>{drama.episodes} 集</span>
                        </span>
                      </span>
                      <ChevronRight
                        size={14}
                        aria-hidden="true"
                        className="mt-0.5 shrink-0 text-(--color-muted)"
                      />
                    </button>
                  </li>
                ))}
              </ul>
            )}
          </div>

          <footer className="flex shrink-0 items-center gap-2 border-t border-(--color-border) px-4 py-3">
            <Button variant="outline" className="flex-1" asChild>
              <Link to="/trending">打开热播榜</Link>
            </Button>
          </footer>
        </DialogPrimitive.Content>
      </DialogPrimitive.Portal>
    </DialogPrimitive.Root>
  );
}
