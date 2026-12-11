/** 拆解报告浮层：顶栏「拆解报告」按钮直接唤起，列表与详情共用同一容器。 */

import { Fragment, useEffect, useState } from "react";
import { ArrowLeft, FileText, Library, Search, SearchX, Trash2, X } from "lucide-react";
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Separator } from "@/components/ui/separator";
import { EmptyState, ErrorNotice, ListSkeleton, Spinner } from "@/components/States";
import { Tag } from "@/components/Tag";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { ReportMarkdown } from "@/components/ReportMarkdown";
import { useRejectShow, useShow, useShows, type ShowListItem } from "../../api/reports";
import { errorMessage, formatDateTime } from "../../lib/format";

function ReportRow({
  show,
  onOpenReport,
}: {
  show: ShowListItem;
  onOpenReport: (showId: number) => void;
}) {
  const remove = useRejectShow();
  const [deleteOpen, setDeleteOpen] = useState(false);

  return (
    <>
      <div className="group flex w-full items-center transition-colors hover:bg-(--color-panel)/70">
        <button
          type="button"
          onClick={() => onOpenReport(show.id)}
          aria-label={`查看《${show.title}》拆解报告`}
          className="flex min-w-0 flex-1 items-center gap-3 px-4 py-3.5 text-left transition-colors focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:ring-inset focus-visible:outline-none sm:px-5"
        >
          <span className="flex size-8 shrink-0 items-center justify-center rounded-lg bg-(--color-panel) text-(--color-muted) transition-colors group-hover:text-(--color-text)">
            <FileText size={17} aria-hidden="true" />
          </span>
          <span className="min-w-0 flex-1">
            <span className="block truncate text-sm font-medium">
              {show.title}
            </span>
            <span className="mt-0.5 flex items-center gap-1.5 text-[11px] text-(--color-muted)">
              <span className="shrink-0 tabular-nums">
                {formatDateTime(show.created_at)}
              </span>
              {show.account && (
                <>
                  <span aria-hidden="true">·</span>
                  <span className="truncate">{show.account}</span>
                </>
              )}
              {show.partial && (
                <>
                  <span aria-hidden="true">·</span>
                  <span className="shrink-0 text-(--color-warning)">
                    单集样本
                  </span>
                </>
              )}
            </span>
          </span>
        </button>
        {/* 删除按钮与行入口相邻，拦截冒泡与键盘事件避免误开报告 */}
        <div
          className="shrink-0 pr-3 sm:pr-4"
          onClick={(event) => event.stopPropagation()}
          onKeyDown={(event) => event.stopPropagation()}
        >
          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            onClick={() => {
              remove.reset();
              setDeleteOpen(true);
            }}
            disabled={remove.isPending}
            aria-label="删除"
            className="text-(--color-danger) hover:bg-(--color-danger-soft) hover:text-(--color-danger)"
          >
            {remove.isPending ? <Spinner /> : <Trash2 />}
          </Button>
        </div>
      </div>

      <Dialog
        open={deleteOpen}
        onOpenChange={(open) => {
          if (!remove.isPending) setDeleteOpen(open);
        }}
      >
        <DialogContent showCloseButton={!remove.isPending}>
          <DialogHeader>
            <DialogTitle>删除报告？</DialogTitle>
            <DialogDescription>
              {`《${show.title}》删除后不可恢复。`}
            </DialogDescription>
          </DialogHeader>
          {remove.isError && <ErrorNotice message={errorMessage(remove.error)} />}
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              onClick={() => setDeleteOpen(false)}
              disabled={remove.isPending}
            >
              取消
            </Button>
            <Button
              type="button"
              variant="destructive"
              onClick={() =>
                remove.mutate(show.id, { onSuccess: () => setDeleteOpen(false) })
              }
              disabled={remove.isPending}
            >
              {remove.isPending ? <Spinner /> : <Trash2 />}
              确认删除
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}

/** 浮层自管理详情导航：关闭时重置，下次打开回到列表。 */
export default function LibraryReportsDialog({
  open,
  onClose,
}: {
  open: boolean;
  onClose: () => void;
}) {
  const [input, setInput] = useState("");
  const [keyword, setKeyword] = useState("");
  const [detailId, setDetailId] = useState<number | null>(null);
  const showsQuery = useShows(keyword, "approved");
  const shows = showsQuery.data ?? [];
  const detailQuery = useShow(open && detailId !== null ? detailId : 0);
  const detail = detailQuery.data;

  useEffect(() => {
    const timer = window.setTimeout(() => setKeyword(input.trim()), 300);
    return () => window.clearTimeout(timer);
  }, [input]);

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (!next) {
          setDetailId(null);
          onClose();
        }
      }}
    >
      <DialogContent
        showCloseButton={false}
        className="max-h-[calc(100vh-2rem)] gap-0 overflow-hidden p-0 sm:max-w-2xl"
      >
        <div className="flex h-[600px] max-h-[calc(100vh-2rem)] w-full flex-col">
          <div className="flex shrink-0 items-center justify-between gap-3 border-b border-(--color-border) px-6 py-4">
            <div className="flex min-w-0 items-center gap-2">
              {detailId !== null && (
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-sm"
                  onClick={() => setDetailId(null)}
                  aria-label="返回报告列表"
                  className="-ml-2 shrink-0 text-(--color-muted)"
                >
                  <ArrowLeft />
                </Button>
              )}
              <div className="min-w-0">
                <DialogTitle className="text-base font-semibold">
                  拆解报告
                </DialogTitle>
                <DialogDescription className="sr-only">
                  查看已入库的拆解报告
                </DialogDescription>
              </div>
            </div>
            <DialogClose asChild>
              <Button
                type="button"
                variant="ghost"
                size="icon-sm"
                aria-label="关闭"
                className="shrink-0 text-(--color-muted)"
              >
                <X size={18} aria-hidden="true" />
              </Button>
            </DialogClose>
          </div>

          <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-6 py-4">
            {detailId !== null ? (
              detailQuery.isPending ? (
                <div className="flex items-center justify-center gap-2 py-16 text-xs text-(--color-muted)">
                  <Spinner size={18} />
                  读取报告…
                </div>
              ) : detailQuery.isError ? (
                <ErrorNotice
                  message={errorMessage(detailQuery.error)}
                  onRetry={() => void detailQuery.refetch()}
                />
              ) : detail === undefined ? (
                <p className="text-sm text-(--color-muted)">报告内容为空</p>
              ) : (
                <div className="space-y-4">
                  <div>
                    <h2 className="text-[17px] leading-snug font-medium tracking-[-0.01em] break-words">
                      {detail.title}
                    </h2>
                    <div className="mt-2 flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-(--color-muted)">
                      <span className="shrink-0 tabular-nums">
                        {formatDateTime(detail.created_at)}
                      </span>
                      {detail.account && (
                        <>
                          <span aria-hidden="true">·</span>
                          <span className="max-w-60 truncate">
                            {detail.account}
                          </span>
                        </>
                      )}
                      {detail.partial && <Tag tone="warning">单集样本</Tag>}
                    </div>
                  </div>
                  {detail.report.trim() ? (
                    <article className="report-prose report-prose-detail">
                      {/* 切换报告时重新挂载，避免复用上一份报告的折叠状态 */}
                      <ReportMarkdown key={detail.id} markdown={detail.report} />
                    </article>
                  ) : (
                    <p className="text-sm text-(--color-muted)">报告内容为空</p>
                  )}
                </div>
              )
            ) : (
              <div className="space-y-3">
                <div className="relative w-full">
                  <Search
                    size={16}
                    aria-hidden="true"
                    className="pointer-events-none absolute top-1/2 left-3 -translate-y-1/2 text-(--color-muted)"
                  />
                  <Input
                    value={input}
                    onChange={(event) => setInput(event.target.value)}
                    placeholder="搜索拆解报告"
                    aria-label="搜索拆解报告"
                    autoComplete="off"
                    spellCheck={false}
                    className="h-9 bg-(--color-surface) pr-9 pl-9"
                  />
                  {input && (
                    <Tooltip>
                      <TooltipTrigger asChild>
                        <Button
                          type="button"
                          variant="ghost"
                          size="icon-xs"
                          onClick={() => setInput("")}
                          aria-label="清空搜索"
                          className="absolute top-1/2 right-1 -translate-y-1/2 text-(--color-muted) hover:text-(--color-text)"
                        >
                          <X />
                        </Button>
                      </TooltipTrigger>
                      <TooltipContent side="left">清空搜索</TooltipContent>
                    </Tooltip>
                  )}
                </div>

                {showsQuery.isPending ? (
                  <ListSkeleton rows={3} />
                ) : showsQuery.isError ? (
                  <ErrorNotice
                    message={errorMessage(showsQuery.error)}
                    onRetry={() => void showsQuery.refetch()}
                  />
                ) : shows.length === 0 ? (
                  <EmptyState
                    icon={keyword ? SearchX : Library}
                    title={keyword ? "没有匹配结果" : "暂无拆解报告"}
                  />
                ) : (
                  <Card className="gap-0 p-0">
                    {shows.map((show, index) => (
                      <Fragment key={show.id}>
                        {index > 0 && <Separator />}
                        <ReportRow
                          show={show}
                          onOpenReport={setDetailId}
                        />
                      </Fragment>
                    ))}
                  </Card>
                )}
              </div>
            )}
          </div>
        </div>
      </DialogContent>
    </Dialog>
  );
}
