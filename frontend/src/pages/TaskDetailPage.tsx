/** 任务详情：概览、锚点确认与产物入口；产物点开后收进浮层查看。 */

import { useState } from "react";
import { ArrowLeft, FileQuestion, FileText, House } from "lucide-react";
import { Link, Navigate, useParams } from "react-router-dom";
import { useProjectVideoIndex } from "../api/projects";
import { ApiError } from "../api/client";
import { useTaskDetail } from "../api/artifacts";
import { PageShell } from "../components/PageShell";
import { ShowReportDialog } from "../components/ShowReportDialog";
import {
  DetailSkeleton,
  EmptyState,
  ErrorNotice,
} from "../components/States";
import { TaskDetailBody } from "../components/task-detail/TaskDetailBody";
import { Button } from "@/components/ui/button";
import { errorMessage } from "../lib/format";

export default function TaskDetailPage() {
  const { id } = useParams();
  const taskId = Number(id);
  const validId = Number.isInteger(taskId) && taskId > 0;
  const detailQuery = useTaskDetail(taskId, validId);
  const detail = detailQuery.data;
  const [reportOpen, setReportOpen] = useState(false);
  const { projectByVideoId } = useProjectVideoIndex();
  const videoId = detail?.video_id;
  const projectId = detail?.project_id ?? (videoId != null ? projectByVideoId.get(videoId) : undefined);
  const contextPath = projectId != null ? `/projects/${projectId}` : videoId != null ? `/videos/${videoId}` : "/";
  const backTo = detail && contextPath !== "/"
    ? `${contextPath}?task=${taskId}${detail.archived ? "&view=archived" : ""}#work-runs`
    : "/";
  const notFound =
    !validId ||
    (detailQuery.error instanceof ApiError && detailQuery.error.status === 404);

  const backButton = (
    <Button variant="ghost" size="icon-sm" asChild>
      <Link
        to={backTo}
        aria-label="返回拆解记录"
        title="返回拆解记录"
      >
        <ArrowLeft />
      </Link>
    </Button>
  );

  const homeButton = (
    <Button variant="ghost" size="sm" asChild aria-label="回到主页">
      <Link to="/">
        <House />
      </Link>
    </Button>
  );

  const headerLeading = (
    <>
      {backButton}
      {homeButton}
    </>
  );

  if (detailQuery.error instanceof ApiError && detailQuery.error.status === 409) {
    const data = detailQuery.error.detail as { show_id?: number } | undefined;
    if (data?.show_id) return <Navigate to={`/reports/${data.show_id}`} replace />;
  }

  if (notFound) {
    return (
      <PageShell title="任务详情" leading={headerLeading}>
        <EmptyState
          icon={FileQuestion}
          title="任务不存在"
          action={
            <Button type="button" variant="outline" asChild>
              <Link to="/">返回工作台</Link>
            </Button>
          }
        />
      </PageShell>
    );
  }

  if (detailQuery.isPending) {
    return (
      <PageShell title="任务详情" leading={headerLeading}>
        <DetailSkeleton />
      </PageShell>
    );
  }

  if (detailQuery.isError || !detail) {
    return (
      <PageShell title="任务详情" leading={headerLeading}>
        <div className="space-y-4">
          <ErrorNotice
            message={
              detailQuery.error ? errorMessage(detailQuery.error) : "任务加载失败"
            }
            onRetry={() => void detailQuery.refetch()}
          />
          <Button type="button" variant="outline" asChild>
            <Link to="/">
              <ArrowLeft />
              返回拆解记录
            </Link>
          </Button>
        </div>
      </PageShell>
    );
  }

  return (
    <>
      <PageShell
        title="任务详情"
        leading={headerLeading}
        actions={
          detail.show_id != null ? (
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => setReportOpen(true)}
            >
              <FileText />
              拆解报告
            </Button>
          ) : undefined
        }
      >
        <TaskDetailBody detail={detail} />
      </PageShell>
      {detail.show_id != null && (
        <ShowReportDialog
          showId={detail.show_id}
          open={reportOpen}
          onOpenChange={setReportOpen}
        />
      )}
    </>
  );
}
