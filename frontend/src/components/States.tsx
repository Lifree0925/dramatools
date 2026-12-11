import { AlertCircle, Loader2, RotateCw, type LucideIcon } from "lucide-react";
import type { ReactNode } from "react";
import { cn } from "@/lib/utils";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";

export function Spinner({ size = 14, className }: { size?: number; className?: string }) {
  return (
    <Loader2
      size={size}
      aria-hidden="true"
      className={cn("animate-spin", className)}
    />
  );
}

/** 全站统一的红系错误提示；行内错误通过 className 去掉圆角贴合卡片边缘。 */
export function ErrorNotice({
  message,
  onRetry,
  action,
  className,
}: {
  message: string;
  onRetry?: () => void;
  action?: ReactNode;
  className?: string;
}) {
  return (
    <div
      role="alert"
      className={cn(
        "flex items-start gap-2 rounded-lg border border-(--color-danger-border) bg-(--color-danger-soft) px-3 py-2 text-xs text-(--color-danger)",
        className,
      )}
    >
      <AlertCircle size={14} aria-hidden="true" className="mt-px shrink-0" />
      <span className="min-w-0 flex-1 break-words">{message}</span>
      {action}
      {onRetry && (
        <Button
          type="button"
          variant="ghost"
          size="xs"
          onClick={onRetry}
          className="shrink-0 text-(--color-danger) hover:bg-(--color-danger-border)/50 hover:text-(--color-danger)"
        >
          <RotateCw />
          重试
        </Button>
      )}
    </div>
  );
}

/** 空状态统一为图标 + 一句话 + 可选主操作。 */
export function EmptyState({
  icon: Icon,
  title,
  className,
}: {
  icon: LucideIcon;
  title: string;
  className?: string;
}) {
  // 空状态只表达「没有数据」，不引导操作：操作入口在页面按钮与设置说明里；
  // 最小高度保证在可视区域内垂直居中，图标与文字固定间距统一排版
  return (
    <div
      className={cn(
        "flex min-h-[50vh] flex-col items-center justify-center gap-3 text-center text-(--color-muted)",
        className,
      )}
    >
      <Icon size={28} strokeWidth={1.5} aria-hidden="true" />
      <p className="text-sm">{title}</p>
    </div>
  );
}

export function ListSkeleton({ rows = 3 }: { rows?: number }) {
  return (
    <div className="space-y-4" aria-hidden="true">
      {Array.from({ length: rows }, (_, index) => (
        <Card key={index} className="gap-3 p-4">
          <div className="flex items-center gap-3">
            <Skeleton className="size-4 rounded" />
            <div className="min-w-0 flex-1 space-y-2">
              <Skeleton className="h-3.5 w-1/3" />
              <Skeleton className="h-3 w-2/3" />
            </div>
            <Skeleton className="h-5 w-16 rounded-full" />
          </div>
        </Card>
      ))}
    </div>
  );
}

export function DetailSkeleton() {
  return (
    <div className="space-y-5" aria-hidden="true">
      <div className="space-y-2">
        <Skeleton className="h-6 w-2/5" />
        <Skeleton className="h-3 w-1/3" />
      </div>
      <Card className="gap-3 p-6">
        {Array.from({ length: 10 }, (_, index) => (
          <Skeleton
            key={index}
            className={cn(
              "h-3",
              index % 3 === 0 ? "w-1/2" : index % 4 === 0 ? "w-5/6" : "w-full",
            )}
          />
        ))}
      </Card>
    </div>
  );
}
