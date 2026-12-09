/** 报告与爆款库共用视图：列表卡片、详情信息行与 markdown 正文。 */

import type { ReactNode } from "react";
import { Link, Navigate } from "react-router-dom";
import { ArrowLeft, ChevronRight } from "lucide-react";
import { ApiError } from "../api/client";
import { useShow, type ShowListItem } from "../api/reports";
import { ReportMarkdown } from "./ReportMarkdown";
import { Tag } from "./Tag";
import { PageShell } from "./PageShell";
import { DetailSkeleton, ErrorNotice } from "./States";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { errorMessage, formatDateTime } from "../lib/format";

export function ShowListCard({
  show,
  to,
  actions,
  onOpen,
}: {
  show: ShowListItem;
  to: string;
  actions?: ReactNode;
  /** 提供时拦截点击就地打开浮层，to 仅保留为深链兜底 */
  onOpen?: () => void;
}) {
  const hasTags =
    show.partial || show.hook_categories.length > 0 || show.engines.length > 0;

  const content = (
    <Card className="group min-h-0 justify-center gap-0 p-0 transition-colors hover:bg-(--color-panel)/60 hover:ring-(--color-border-strong)">
      <div className="flex items-center gap-3 p-4 sm:gap-4">
        <div className="min-w-0 flex-1">
          <h3 className="truncate text-[15px] font-medium tracking-[-0.01em]">
            {show.title}
          </h3>
          {hasTags && (
            <div className="mt-2 flex flex-wrap items-center gap-1.5">
              {show.partial && <Tag tone="warning">单集样本</Tag>}
              {show.hook_categories.map((category) => (
                <Tag key={`hook-${category}`} tone="info">
                  {category}
                </Tag>
              ))}
              {show.engines.map((engine) => (
                <Tag key={`engine-${engine}`} tone="accent">
                  {engine}
                </Tag>
              ))}
            </div>
          )}
        </div>
        <div className="flex shrink-0 items-center gap-2">
          <div className="hidden text-right text-[11px] text-(--color-muted) sm:block">
            {show.account && <div className="max-w-32 truncate">{show.account}</div>}
            <div className="whitespace-nowrap tabular-nums">
              {formatDateTime(show.created_at)}
            </div>
          </div>
          {actions && (
            // 操作区在整卡点击区内，拦截冒泡避免触发详情
            <div
              className="shrink-0"
              onClick={(event) => {
                event.preventDefault();
                event.stopPropagation();
              }}
            >
              {actions}
            </div>
          )}
          {!actions && (
            <ChevronRight
              size={16}
              aria-hidden="true"
              className="text-(--color-muted) transition-transform duration-200 group-hover:translate-x-0.5 group-hover:text-(--color-text)"
            />
          )}
        </div>
      </div>
    </Card>
  );

  return (
    <Link
      to={to}
      aria-haspopup={onOpen !== undefined ? "dialog" : undefined}
      onClick={(event) => {
        if (onOpen === undefined) return;
        event.preventDefault();
        onOpen();
      }}
      className="block rounded-xl focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:outline-none"
    >
      {content}
    </Link>
  );
}

function BackButton({ to }: { to: string }) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button variant="ghost" size="icon" asChild aria-label="返回列表">
          <Link to={to}>
            <ArrowLeft />
          </Link>
        </Button>
      </TooltipTrigger>
      <TooltipContent side="bottom">返回列表</TooltipContent>
    </Tooltip>
  );
}

export function ShowDetailBody({ showId }: { showId: number }) {
  const showQuery = useShow(showId);
  const error = showQuery.error;
  if (error instanceof ApiError && error.status === 409 && error.detail &&
    typeof error.detail === "object" && "task_id" in error.detail &&
    typeof error.detail.task_id === "number" && Number.isInteger(error.detail.task_id) &&
    error.detail.task_id > 0
  ) {
    return <Navigate to={`/tasks/${error.detail.task_id}/review`} replace />;
  }

  return (
    <>
      {showQuery.isPending ? (
        <DetailSkeleton />
      ) : showQuery.isError ? (
        <ErrorNotice
          message={errorMessage(showQuery.error)}
          onRetry={() => void showQuery.refetch()}
        />
      ) : (
        <div className="mx-auto max-w-3xl rounded-xl border border-(--color-border) bg-(--color-surface) px-5 py-6 sm:px-9 sm:py-8">
          <div className="mb-8 border-b border-(--color-border) pb-5">
            <h2 className="text-[24px] leading-tight font-semibold tracking-[-0.02em] break-words">
              {showQuery.data.title}
            </h2>
            <div className="mt-3 flex flex-wrap items-center gap-x-2 gap-y-1.5 text-[11px] text-(--color-muted)">
              <Tag tone="accent">分析报告</Tag>
              <span className="font-mono tabular-nums">
                {formatDateTime(showQuery.data.created_at)}
              </span>
              {showQuery.data.account && (
                <>
                  <span aria-hidden="true">·</span>
                  <span className="max-w-56 truncate">{showQuery.data.account}</span>
                </>
              )}
              {showQuery.data.partial && <Tag tone="warning">单集样本</Tag>}
            </div>
          </div>

          <article className="report-prose report-prose-detail pb-6">
            {showQuery.data.report.trim() ? (
              // 切换报告时重新挂载，避免复用上一份报告的折叠状态
              <ReportMarkdown
                key={showQuery.data.id}
                markdown={showQuery.data.report}
              />
            ) : (
              <p className="text-sm text-(--color-muted)">报告内容为空</p>
            )}
          </article>
        </div>
      )}
    </>
  );
}

export function ShowDetailView({ showId, backTo, preferTaskBack = false }: { showId: number; backTo: string; preferTaskBack?: boolean }) {
  const showQuery = useShow(showId);
  const show = showQuery.data;
  const reportBack = show?.project_id != null ? `/projects/${show.project_id}?view=reports`
    : show?.video_id != null ? `/videos/${show.video_id}?view=reports` : backTo;
  return (
    <PageShell title="拆解报告" leading={<BackButton to={preferTaskBack ? reportBack : backTo} />}>
      <ShowDetailBody showId={showId} />
    </PageShell>
  );
}
