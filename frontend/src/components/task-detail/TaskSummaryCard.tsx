/** 任务详情顶部概览：阶段、进度、模型来源与错误；报告入口在页面头部。 */

import { Cpu, FileText } from "lucide-react";
import { Link } from "react-router-dom";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Progress } from "@/components/ui/progress";
import type { TaskDetail } from "../../api/artifacts";
import { useShow } from "../../api/reports";
import type { TaskStage } from "../../api/tasks";
import { formatDateTime, formatLayerModels } from "../../lib/format";
import { Tag, type TagTone } from "../Tag";
import { ErrorNotice } from "../States";

const ACTIVE_META: { tone: TagTone; bar: string } = {
  tone: "info",
  bar: "bg-(--color-info)",
};

const STAGE_META: Partial<Record<TaskStage, { tone: TagTone; bar: string }>> = {
  awaiting_report_review: { tone: "warning", bar: "bg-(--color-warning)" },
  awaiting_review: { tone: "warning", bar: "bg-(--color-warning)" },
  done: { tone: "success", bar: "bg-(--color-success)" },
  failed: { tone: "danger", bar: "bg-(--color-danger)" },
  canceled: { tone: "neutral", bar: "bg-(--color-border-strong)" },
};

function stageMeta(stage: TaskStage) {
  return STAGE_META[stage] ?? ACTIVE_META;
}

export function TaskSummaryCard({ detail }: { detail: TaskDetail }) {
  const meta = stageMeta(detail.stage);
  const percent = Number.isFinite(detail.progress)
    ? Math.min(100, Math.max(0, Math.round(detail.progress)))
    : 0;
  const progressText = detail.progress_detail?.message || detail.stage_label;
  // 拆解中显示当前 phase 的模型；拆解结束后的审核/完成态改为展示落库记录
  const activeModel =
    detail.stage === "analyzing" || detail.stage === "awaiting_review"
      ? detail.current_model?.trim() || ""
      : "";
  const recordedModels =
    detail.stage === "awaiting_report_review" || detail.stage === "done"
      ? formatLayerModels(detail.project?.analyzed_models)
      : "";
  const modelLine = activeModel
    ? `当前模型：${activeModel}`
    : recordedModels
      ? `拆解模型：${recordedModels}`
      : "";
  const showQuery = useShow(detail.show_id ?? 0);
  const show = showQuery.data;

  return (
    <Card className="gap-4 p-5">
      <div className="flex flex-wrap items-center gap-2">
        <h2 className="min-w-0 flex-1 truncate text-[17px] font-semibold tracking-[-0.01em]">
          {detail.video_title || "未命名视频"}
        </h2>
        <Tag tone={meta.tone}>{detail.stage_label}</Tag>
        {detail.archived && <Badge variant="outline">已归档</Badge>}
        {detail.stage === "awaiting_report_review" && (
          <Button size="sm" asChild>
            <Link to={`/tasks/${detail.id}/review`}>审核卡片</Link>
          </Button>
        )}
      </div>

      {/* 常驻占位：报告分类标签异步出现时不让卡片高度跳动 */}
      <div className="flex min-h-5 flex-wrap items-center gap-1.5">
        {show?.partial && <Tag tone="warning">单集样本</Tag>}
        {(show?.engines ?? []).map((engine) => (
          <Tag key={engine} tone="accent">
            {engine}
          </Tag>
        ))}
      </div>

      <div className="space-y-2">
        <div className="flex items-center justify-between gap-3">
          <span
            className="min-w-0 truncate text-[11px] text-(--color-muted)"
            title={progressText}
          >
            {progressText}
          </span>
          <span className="shrink-0 text-[13px] font-semibold tabular-nums">
            {percent}%
          </span>
        </div>
        <Progress
          value={percent}
          className="h-1.5 bg-(--color-panel2)"
          indicatorClassName={meta.bar}
        />
        <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-(--color-muted)">
          <span className="tabular-nums">{formatDateTime(detail.created_at)}</span>
          {detail.show_id != null && (
            <Button variant="link" size="xs" asChild className="h-auto px-0">
              <Link to={`/reports/${detail.show_id}`}>
                <FileText className="size-3.5" />
                查看报告
              </Link>
            </Button>
          )}
        </div>
        {modelLine && (
          <div
            className="flex min-w-0 items-center gap-1.5 text-[11px] text-(--color-muted)"
            title={modelLine}
          >
            <Cpu className="size-3.5 shrink-0" />
            <span className="truncate">{modelLine}</span>
          </div>
        )}
      </div>

      {detail.error && <ErrorNotice message={detail.error} />}
    </Card>
  );
}
