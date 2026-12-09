/** 工作台爆款库抽屉：复用工作台已取的 approved 列表，行内直达详情或下载报告。 */

import { useState } from "react";
import { Link } from "react-router-dom";
import * as DialogPrimitive from "@radix-ui/react-dialog";
import { Download, Inbox, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { cn } from "@/lib/utils";
import type { ShowListItem } from "../../api/reports";
import { errorMessage } from "../../lib/format";
import {
  downloadShowReport,
  type ReportFormat,
} from "../../lib/reportDownload";
import { ErrorNotice, Spinner } from "../States";
import { Tag } from "../Tag";
import { ShowReportDialog } from "../ShowReportDialog";
import { shortTime } from "./workbench-data";

const FORMAT_OPTIONS: { value: ReportFormat; label: string }[] = [
  { value: "md", label: "Markdown" },
  { value: "txt", label: "纯文本" },
  { value: "docx", label: "Word" },
];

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

function EmptyLibrary() {
  return (
    <div className="flex flex-col items-center gap-2 px-4 py-16 text-center">
      <Inbox size={20} aria-hidden="true" className="text-(--color-muted)" />
      <p className="text-xs text-(--color-muted)">暂无爆款</p>
    </div>
  );
}

interface LibraryDrawerProps {
  shows: ShowListItem[];
  loading: boolean;
  error: unknown;
  onRetry: () => void;
  onClose: () => void;
}

export function LibraryDrawer({
  shows,
  loading,
  error,
  onRetry,
  onClose,
}: LibraryDrawerProps) {
  const [format, setFormat] = useState<ReportFormat>("md");
  const [downloadingId, setDownloadingId] = useState<number | null>(null);
  const [downloadError, setDownloadError] = useState<string | null>(null);
  const [viewingShow, setViewingShow] = useState<{
    id: number;
    title: string;
  } | null>(null);

  const handleDownload = async (show: ShowListItem) => {
    if (downloadingId !== null) return;
    setDownloadError(null);
    setDownloadingId(show.id);
    try {
      await downloadShowReport(show.id, show.title, format);
    } catch (cause) {
      setDownloadError(errorMessage(cause));
    } finally {
      setDownloadingId(null);
    }
  };

  return (
    <DialogPrimitive.Root open onOpenChange={(next) => !next && onClose()}>
      <DialogPrimitive.Portal>
        <DialogPrimitive.Overlay className="fixed inset-0 z-50 bg-black/20 backdrop-blur-[1px] data-open:animate-in data-open:fade-in-0 data-closed:animate-out data-closed:fade-out-0 dark:bg-black/50" />
        <DialogPrimitive.Content className="fixed inset-y-0 right-0 z-50 flex w-full flex-col border-l border-(--color-border) bg-(--color-surface) shadow-2xl outline-none data-open:animate-in data-open:slide-in-from-right data-open:duration-200 data-closed:animate-out data-closed:slide-out-to-right data-closed:duration-150 sm:w-[440px]">
          <header className="flex shrink-0 items-center gap-2 border-b border-(--color-border) px-4 py-4">
            <div className="min-w-0 flex-1">
              <DialogPrimitive.Title className="flex items-center gap-2 text-[16px] font-semibold">
                爆款库
                {!loading && (
                  <span className="rounded-full bg-(--color-panel) px-1.5 py-0.5 font-mono text-[10px] font-normal tabular-nums text-(--color-muted)">
                    {shows.length}
                  </span>
                )}
              </DialogPrimitive.Title>
              <DialogPrimitive.Description className="sr-only">
                已入库的拆解报告
              </DialogPrimitive.Description>
            </div>
            <div
              role="group"
              aria-label="下载格式"
              className="flex shrink-0 items-center rounded-lg bg-(--color-panel) p-0.5"
            >
              {FORMAT_OPTIONS.map((option) => {
                const active = format === option.value;
                return (
                  <button
                    key={option.value}
                    type="button"
                    aria-pressed={active}
                    disabled={downloadingId !== null}
                    onClick={() => setFormat(option.value)}
                    className={cn(
                      "rounded-md px-2 py-1 text-[11px] transition-colors focus-visible:ring-2 focus-visible:ring-(--color-accent)/35 focus-visible:outline-none disabled:opacity-50",
                      active
                        ? "bg-(--color-surface) font-medium text-(--color-text) shadow-sm"
                        : "text-(--color-muted) hover:text-(--color-text)",
                    )}
                  >
                    {option.label}
                  </button>
                );
              })}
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
            {downloadError && (
              <ErrorNotice className="mb-2" message={downloadError} />
            )}
            {loading ? (
              <DrawerSkeleton />
            ) : error ? (
              <ErrorNotice message={errorMessage(error)} onRetry={onRetry} />
            ) : shows.length === 0 ? (
              <EmptyLibrary />
            ) : (
              <ul className="space-y-0.5">
                {shows.map((show) => (
                  <li
                    key={show.id}
                    className="group flex items-start gap-1 rounded-lg pr-1 transition-colors hover:bg-(--color-panel)"
                  >
                    <button
                      type="button"
                      onClick={() =>
                        setViewingShow({ id: show.id, title: show.title })
                      }
                      className="min-w-0 flex-1 rounded-lg px-2.5 py-3 text-left focus-visible:ring-2 focus-visible:ring-(--color-accent)/35 focus-visible:outline-none"
                    >
                      <span className="block truncate text-[13px] leading-snug font-medium">
                        {show.title}
                      </span>
                      <span className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-[10px] text-(--color-muted)">
                        {show.partial && <Tag tone="warning">单集样本</Tag>}
                        {show.engines.slice(0, 1).map((engine) => (
                          <Tag key={engine} tone="accent">
                            {engine}
                          </Tag>
                        ))}
                        <span className="font-mono tabular-nums">
                          {shortTime(show.created_at)}
                        </span>
                      </span>
                    </button>
                    <div className="shrink-0 pt-2">
                      <Tooltip>
                        <TooltipTrigger asChild>
                          <Button
                            type="button"
                            variant="ghost"
                            size="icon-sm"
                            aria-label={`下载《${show.title}》报告`}
                            disabled={downloadingId !== null}
                            onClick={() => void handleDownload(show)}
                            className="text-(--color-muted) hover:text-(--color-text)"
                          >
                            {downloadingId === show.id ? (
                              <Spinner />
                            ) : (
                              <Download />
                            )}
                          </Button>
                        </TooltipTrigger>
                        <TooltipContent side="left">下载报告</TooltipContent>
                      </Tooltip>
                    </div>
                  </li>
                ))}
              </ul>
            )}
          </div>

          <footer className="flex shrink-0 items-center gap-2 border-t border-(--color-border) px-4 py-3">
            <Button variant="outline" className="flex-1" asChild>
              <Link to="/library">打开爆款库</Link>
            </Button>
          </footer>
        </DialogPrimitive.Content>
      </DialogPrimitive.Portal>
      {viewingShow && (
        <ShowReportDialog
          showId={viewingShow.id}
          title={viewingShow.title}
          open
          onOpenChange={(next) => {
            if (!next) setViewingShow(null);
          }}
        />
      )}
    </DialogPrimitive.Root>
  );
}
