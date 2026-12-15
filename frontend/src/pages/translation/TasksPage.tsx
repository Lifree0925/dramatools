/** 翻译任务中心：任务步骤明细、进度与错误（中文）。 */

import { createPortal } from "react-dom";
import { useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useSearchParams } from "react-router-dom";
import { Archive, Circle, CheckCircle2, Clock, ListChecks, Loader2, RotateCcw, Trash2, Undo2, X, XCircle } from "lucide-react";
import { api } from "@/api/translation";
import { formatDateTime } from "@/lib/format";
import { toast, useConfirmStore } from "@/lib/translationFeedback";
import { EmptyState } from "@/components/States";
import type { TaskInfo } from "@/lib/translationTypes";
import { PageShell } from "@/components/PageShell";

const statusColor: Record<string, string> = {
  queued: "text-(--color-muted)",
  running: "text-(--color-text)",
  completed: "text-(--color-success)",
  failed: "text-(--color-danger)",
  paused: "text-(--color-warning)",
};

const taskTypeLabel: Record<string, string> = {
  express: "一键直出",
  translation: "翻译",
  translate: "全文翻译",
  trial: "自动风格基线",
  knowledge: "知识提取",
  parse: "解析",
  scene_cards: "场景卡",
  qa: "质量检查",
  analyze: "分析",
};
const statusLabel: Record<string, string> = {
  queued: "排队中",
  running: "执行中",
  completed: "已完成",
  failed: "失败",
  paused: "已暂停",
  cancelled: "已取消",
};

/** Express 流水线固定步骤（顺序展示）。 */
const EXPRESS_STEPS = [
  { key: "knowledge", label: "人物与术语提取" },
  { key: "profiles", label: "角色声音卡" },
  { key: "storylines", label: "章节剧情卡" },
  { key: "trial", label: "自动风格基线" },
  { key: "translation", label: "全文翻译" },
  { key: "qa", label: "自动质量检查" },
  { key: "approve", label: "自动定稿" },
];

function fmtSecs(secs?: number): string {
  if (secs == null) return "";
  if (secs < 60) return `${Math.round(secs)} 秒`;
  const m = Math.floor(secs / 60);
  const r = Math.round(secs % 60);
  return r ? `${m} 分 ${r} 秒` : `${m} 分钟`;
}

/** 后端时间为无时区后缀的 UTC，直接 new Date 会按本地时区解析，必须补 Z。 */
function parseUtc(raw?: string | null): number {
  if (!raw) return NaN;
  const hasZone = /(?:Z|[+-]\d{2}:?\d{2})$/i.test(raw);
  const t = new Date(hasZone ? raw : `${raw}Z`).getTime();
  return Number.isFinite(t) ? t : NaN;
}

/** 紧凑时长：12分34秒 / 1小时02分 / 45秒。 */
function fmtClock(totalSecs: number): string {
  const s = Math.max(0, Math.round(totalSecs));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const r = s % 60;
  if (h > 0) return `${h}小时${String(m).padStart(2, "0")}分`;
  if (m > 0) return `${m}分${String(r).padStart(2, "0")}秒`;
  return `${r}秒`;
}

/** 任务时长：运行/排队按创建时间实时起算；终态取 updated_at 与 created_at 差值，缺字段回退后端统计。 */
function taskDuration(
  t: TaskInfo,
  now: number,
): { label: "已用" | "用时" | "耗时"; secs: number } | null {
  const start = parseUtc(t.created_at);
  if (t.status === "running" || t.status === "queued") {
    const secs = Number.isFinite(start) ? (now - start) / 1000 : t.elapsed_seconds ?? t.active_seconds;
    return secs != null ? { label: "已用", secs } : null;
  }
  const end = parseUtc(t.updated_at ?? t.started_at);
  const secs =
    Number.isFinite(start) && Number.isFinite(end)
      ? (end - start) / 1000
      : t.elapsed_seconds ?? t.active_seconds;
  return secs != null ? { label: t.status === "completed" ? "用时" : "耗时", secs } : null;
}

/** 运行状态只用短标签表达：正常 / 等待 / 异常，不给用户堆说明文字。 */
function taskLiveState(t: TaskInfo): {
  label: string; textClass: string; dotClass: string; pulse: boolean; title: string;
} | null {
  if (t.status !== "running") return null;
  const activeCalls = t.live?.active_calls ?? 0;
  if (activeCalls > 0) {
    const stages = (t.live?.stages ?? []).join(" / ");
    const waited = t.live?.oldest_seconds ?? 0;
    return {
      label: "模型响应中",
      textClass: waited >= 180 ? "text-(--color-warning)" : "text-(--color-success)",
      dotClass: waited >= 180 ? "bg-(--color-warning)" : "bg-(--color-success)",
      pulse: true,
      title: `${stages || "模型请求"} · ${activeCalls} 个并发 · 最长等待 ${fmtSecs(waited)}`,
    };
  }
  // 后端不返回 last_activity_at；进度落库即更新 updated_at，以此作为最近活动时间
  const raw = t.last_activity_at ?? t.updated_at ?? t.started_at;
  const last = parseUtc(raw);
  if (!Number.isFinite(last)) {
    return {
      label: "运行正常", textClass: "text-(--color-success)", dotClass: "bg-(--color-success)",
      pulse: false, title: "任务进程运行中",
    };
  }
  const age = Math.max(0, (Date.now() - last) / 1000);
  if (age < 90) {
    return {
      label: "运行正常", textClass: "text-(--color-success)", dotClass: "bg-(--color-success)",
      pulse: false, title: `最近活动 ${fmtSecs(age)}前`,
    };
  }
  if (age < 300) {
    return {
      label: "进度暂缓", textClass: "text-(--color-warning)", dotClass: "bg-(--color-warning)",
      pulse: false, title: `最近活动 ${fmtSecs(age)}前，任务仍在运行`,
    };
  }
  return {
    label: "长时间无进度更新", textClass: "text-(--color-danger)", dotClass: "bg-(--color-danger)",
    pulse: false, title: `已超过 ${fmtSecs(age)}没有新进度，任务进程仍在运行`,
  };
}

function stepDetail(key: string, step: Record<string, unknown> | undefined): string {
  if (!step) return "";
  switch (key) {
    case "knowledge": {
      const s = step as { added?: number; failed_batches?: number };
      const parts = ["预处理完成"];
      if (s.added) parts.push(`新提取 ${s.added} 条`);
      if (s.failed_batches) parts.push(`${s.failed_batches} 批已跳过`);
      return parts.join(" · ");
    }
    case "profiles": {
      const s = step as { profiles?: number; characters?: number; error?: string };
      if (s.error) return `生成失败：${s.error}`;
      return `声音卡已生成 ${s.characters ?? s.profiles ?? 0} 个角色`;
    }
    case "storylines": {
      const s = step as { generated?: number; failed?: number };
      if (s.generated == null) return "";
      return `已生成 ${s.generated} 章剧情卡${s.failed ? `（${s.failed} 章失败，不阻塞）` : ""}`;
    }
    case "trial": {
      const s = step as { windows?: number; style_guide_id?: string };
      if (s.windows == null) return "";
      return s.style_guide_id ? "风格基线已建立" : `已生成 ${s.windows} 个样本`;
    }
    case "translation": {
      const s = step as {
        done?: number; total?: number; phase?: string; draft_done?: number; finalize_done?: number;
      };
      if (s.total == null) return "";
      if (s.phase === "draft") return `草稿 ${s.draft_done ?? 0} / ${s.total} 窗`;
      if (s.phase === "repair" || s.phase === "finalize") {
        return `校验与落库 ${s.finalize_done ?? 0} / ${s.total} 窗`;
      }
      return `润色 ${s.done ?? 0} / ${s.total} 窗`;
    }
    case "qa": {
      const s = step as { done?: number; total?: number; issues?: number; severity_counts?: Record<string, number>; semantic_done?: number; semantic_total?: number };
      const sem = s.semantic_total ? `语义质检 ${s.semantic_done ?? 0} / ${s.semantic_total}` : "";
      const base = s.total != null ? `已检查 ${s.done ?? 0} / ${s.total} 窗` : "";
      const sc = s.severity_counts ?? {};
      const severe = (sc.critical ?? 0) + (sc.high ?? 0);
      const issues = s.issues
        ? `问题 ${s.issues} 条${severe > 0 ? `（严重 ${severe}）` : ""}`
        : "未发现问题";
      return [sem, base, issues].filter(Boolean).join(" · ");
    }
    case "approve": {
      const s = step as { approved?: number };
      return s.approved != null ? `已自动定稿 ${s.approved} 条译文` : "";
    }
  }
  return "";
}

type StepNode = {
  key: string;
  label: string;
  complete: boolean;
  active: boolean;
  error?: boolean;
  detail: string;
};

/** 统一任务卡节点渲染（一键直出与全文翻译共用同款样式）。 */
function StepNodes({ nodes }: { nodes: StepNode[] }) {
  return (
    <div className="mt-3 space-y-1.5">
      {nodes.map((n) => (
        <div key={n.key} className="flex items-start gap-2 text-xs">
          <span className="mt-0.5 shrink-0">
            {n.error ? (
              <XCircle size={13} className="text-(--color-danger)" />
            ) : n.active ? (
              <Loader2 size={13} className="animate-spin text-(--color-success)" />
            ) : n.complete ? (
              <CheckCircle2 size={13} className="text-(--color-success)" />
            ) : (
              <Circle size={13} className="text-(--color-border)" />
            )}
          </span>
          <div className="min-w-0">
            <span className={n.error ? "font-medium text-(--color-danger)" : n.complete ? "text-(--color-text)" : "text-(--color-muted)"}>
              {n.label}
            </span>
            <span className={`ml-2 ${n.error ? "text-(--color-danger)" : "text-(--color-muted)"}`}>{n.detail}</span>
            {n.active && <span className="ml-2 font-medium text-(--color-accent)">执行中…</span>}
          </div>
        </div>
      ))}
    </div>
  );
}

function ExpressSteps({ task }: { task: TaskInfo }) {
  const progress = task.progress as {
    steps?: Record<string, Record<string, unknown>>;
    current_step?: string;
  };
  const steps = progress.steps ?? {};
  // 单步完成判定：translation/qa 有进度字段，须 done>=total 才算完成；其余步骤写入即完成
  const stepDone = (key: string): boolean => {
    const step = steps[key];
    if (step === undefined) return false;
    if (key === "translation" || key === "qa") {
      const s = step as { done?: number; total?: number };
      return s.total != null && (s.done ?? 0) >= s.total;
    }
    return true;
  };
  const current = progress.current_step ?? (task.status === "running" ? EXPRESS_STEPS[0].key : "");
  const currentIndex = EXPRESS_STEPS.findIndex((s) => s.key === current);
  // 进行中步骤：运行状态下第一个未完成步骤
  const firstPending = EXPRESS_STEPS.findIndex((s) => !stepDone(s.key));
  // 并行阶段（Draft 与准备步骤并行、对齐与 QA 并行）：有部分进度的未完成步骤同时显示执行中
  const stepRunning = (key: string): boolean => {
    if (task.status !== "running") return false;
    if (stepDone(key)) return false;
    const step = steps[key];
    if (step !== undefined) return true; // 已写入进度数据的未完成步骤 = 正在执行
    return current === key;
  };
  const nodes: StepNode[] = EXPRESS_STEPS.map((s, i) => {
    const step = steps[s.key];
    const done = stepDone(s.key) || task.status === "completed";
    const running = stepRunning(s.key);
    const failedHere =
      task.status === "failed" &&
      !done &&
      i === (firstPending >= 0 ? firstPending : currentIndex >= 0 ? currentIndex : 0);
    return {
      key: s.key,
      label: s.label,
      complete: done,
      active: running,
      error: failedHere,
      detail: stepDetail(s.key, step),
    };
  });
  return <StepNodes nodes={nodes} />;
}

/** 全文翻译（重新翻译/章节重译）任务节点：从进度字段推导各阶段。 */
function TranslateSteps({ task }: { task: TaskInfo }) {
  const p = task.progress as {
    done?: number; total?: number; draft_done?: number;
    qa_issues?: number; qa_done?: number; failed?: number; phase?: string;
  };
  const total = p.total ?? 0;
  const draftDone = p.draft_done ?? 0;
  const done = p.done ?? 0;
  const running = task.status === "running" || task.status === "queued";
  const finished = task.status === "completed";
  const nodes: StepNode[] = [
    {
      key: "draft",
      label: "草稿",
      complete: finished || (total > 0 && draftDone >= total),
      active: running && draftDone < total,
      detail: total > 0 ? `${draftDone} / ${total} 窗` : "等待开始",
    },
    {
      key: "polish",
      label: "润色",
      complete: finished || (total > 0 && done >= total),
      active: running && draftDone > 0 && done < total,
      detail: total > 0 ? `${done} / ${total} 窗` : "等待草稿完成",
    },
    {
      key: "qa",
      label: "质检与修复",
      // QA 阶段整体延后（后端不写 qa_done），完成态兜底避免任务完成后显示未完成
      complete: finished || (total > 0 && (p.qa_done ?? 0) >= total),
      active: running && done >= total && (p.qa_done ?? 0) < total,
      detail:
        total > 0
          ? `${p.qa_done ?? 0} / ${total} 窗 · 问题 ${p.qa_issues ?? 0} 条`
          : "等待润色完成",
    },
  ];
  return (
    <>
      <StepNodes nodes={nodes} />
      {finished && (p.failed ?? 0) > 0 && (
        <p className="mt-2 text-xs text-(--color-warning)">
          有 {p.failed} 个窗口未成功，可在项目中按章节重新翻译
        </p>
      )}
    </>
  );
}

export default function TasksPage() {
  const qc = useQueryClient();
  const [searchParams, setSearchParams] = useSearchParams();
  const focusedTaskId = searchParams.get("task");
  const focusedOnceRef = useRef(false);
  const [showHistory, setShowHistory] = useState(false);

  useEffect(() => {
    // 顶部横向栏的历史记录按钮通过查询参数唤起本浮层
    if (searchParams.get("history") === "1") {
      setSearchParams({}, { replace: true });
      // oxlint-disable-next-line react/set-state-in-effect
      setShowHistory(true);
    }
  }, [searchParams, setSearchParams]);
  // 取消（cancel）后端已实现，作为运行中任务的停止入口。
  const tasks = useQuery({
    queryKey: ["translation", "tasks"],
    queryFn: () => api<TaskInfo[]>("/tasks"),
    // 有活动任务时快速刷新；全部结束后降频，避免空转轮询。
    refetchInterval: (query) => {
      const rows = query.state.data as TaskInfo[] | undefined;
      return rows?.some((t) => t.status === "running" || t.status === "queued") ? 1500 : 10000;
    },
  });
  // 列表轮询只更新进度数据；运行中任务的「已用」时长本地每秒走表
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!tasks.data?.some((t) => t.status === "running" || t.status === "queued")) return;
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [tasks.data]);

  useEffect(() => {
    if (!focusedTaskId || focusedOnceRef.current || !tasks.data) return;
    const el = document.getElementById(`task-${focusedTaskId}`);
    if (el) {
      el.scrollIntoView({ block: "center", behavior: "smooth" });
      focusedOnceRef.current = true;
    }
  }, [focusedTaskId, tasks.data]);

  const cancelTask = useMutation({
    mutationFn: (id: string) => api(`/tasks/${id}/cancel`, { method: "POST", body: "{}" }),
    onSuccess: () => {
      toast.success("任务已取消");
      qc.invalidateQueries({ queryKey: ["translation", "tasks"] });
      qc.invalidateQueries({ queryKey: ["translation", "project-tasks"] });
    },
    onError: (err) => toast.error(`取消失败：${String(err)}`),
  });
  const removeTask = useMutation({
    mutationFn: (taskId: string) => api(`/tasks/${taskId}`, { method: "DELETE" }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["translation", "tasks"] });
      qc.invalidateQueries({ queryKey: ["translation", "tasks", "archived"] });
      toast.success("任务记录已删除");
    },
    onError: (err) => toast.error(`删除失败：${String(err)}`),
  });

  const confirm = useConfirmStore((s) => s.show);

  const archivedTasks = useQuery({
    queryKey: ["translation", "tasks", "archived"],
    queryFn: () => api<TaskInfo[]>("/tasks?archived=true"),
    enabled: showHistory,
    refetchInterval: 3000,
  });

  const archiveTask = useMutation({
    mutationFn: ({ taskId, archived }: { taskId: string; archived: boolean }) =>
      api(`/tasks/${taskId}/archive`, { method: "POST", body: JSON.stringify({ archived }) }),
    onSuccess: (_data, variables) => {
      qc.invalidateQueries({ queryKey: ["translation", "tasks"] });
      qc.invalidateQueries({ queryKey: ["translation", "tasks", "archived"] });
      toast.success(
        variables.archived ? "已归档，可在历史记录中查看" : "已取消归档，回到任务中心",
      );
    },
    onError: (err) => toast.error(`归档失败：${String(err)}`),
  });

  const retry = useMutation({
    mutationFn: (taskId: string) => api(`/tasks/${taskId}/retry`, { method: "POST" }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["translation", "tasks"] });
      toast.success("已重新调度该任务");
    },
    onError: (err) => toast.error(`重试失败：${String(err)}`),
  });

  return (
    <PageShell>
      <div className="space-y-3">
          {tasks.data !== undefined && tasks.data.length === 0 && (
            <EmptyState icon={ListChecks} title="暂无任务" />
          )}
          {tasks.data?.map((t) => {
            const prog = t.progress as {
              done?: number; total?: number; phase?: string; draft_done?: number;
              lines?: number; discarded?: number; failed_batches?: number;
              steps?: Record<string, {
                done?: number; total?: number; phase?: string; draft_done?: number;
                base_done?: number; model_done?: number; model_total?: number;
              }>;
            };
            const trStep = prog.steps?.translation;
            const doneN = trStep?.total != null ? trStep.done ?? 0 : prog.done ?? 0;
            const totalN = trStep?.total != null ? trStep.total : prog.total ?? 0;
            const draftN = trStep?.draft_done ?? prog.draft_done ?? 0;
            // 只按已经通过结构校验并落库的窗口推进，避免模型“已返回但未落库”被误显示为完成。
            const livePolish = doneN;
            const combinedTotal = totalN > 0 ? totalN * 2 : 0;
            const pct = t.status === "completed"
              ? 100
              : combinedTotal
                ? Math.min(100, Math.round(((Math.min(totalN, draftN) + Math.min(totalN, livePolish)) / combinedTotal) * 100))
                : null;
            return (
              <div
                key={t.id}
                id={`task-${t.id}`}
                className={`rounded-xl border bg-(--color-panel) px-4 py-3 transition-colors ${
                  focusedTaskId === t.id
                    ? "border-(--color-accent) ring-2 ring-(--color-accent)"
                    : "border-(--color-border)"
                }`}
              >
                <div className="flex items-center gap-3">
                  <span className="rounded-md bg-(--color-panel2) px-2 py-0.5 text-xs font-medium">
                    {taskTypeLabel[t.task_type] ?? t.task_type}
                  </span>
                  {t.project_name && t.project_id && (
                    t.status === "running" || t.status === "queued" ? (
                      <Link
                        to={`/translation/projects/${t.project_id}`}
                        title="返回该项目"
                        className="text-sm font-medium text-(--color-text) hover:text-(--color-accent)"
                      >
                        {t.project_name}
                      </Link>
                    ) : (
                      <span className="text-sm font-medium text-(--color-text)">{t.project_name}</span>
                    )
                  )}
                  {t.status === "running" ? (
                    <span className="flex items-center gap-1 text-sm font-medium text-(--color-success)">
                      <Loader2 size={13} className="animate-spin" /> 运行中
                    </span>
                  ) : t.status === "queued" ? (
                    <span className="flex items-center gap-1 text-sm font-medium text-(--color-muted)">
                      <Circle size={11} /> 排队中
                    </span>
                  ) : (
                    <span className={`text-sm font-medium ${statusColor[t.status] ?? ""}`}>
                      {statusLabel[t.status] ?? t.status}
                    </span>
                  )}
                  {t.model && (
                    <span className="rounded-md bg-(--color-panel2) px-2 py-0.5 font-mono text-xs text-(--color-muted)">
                      {t.model}
                    </span>
                  )}
                  <div className="ml-auto flex items-center gap-2">
                    {(t.status === "running" || t.status === "queued") && (
                      <button
                        type="button"
                        onClick={() => cancelTask.mutate(t.id)}
                        disabled={cancelTask.isPending}
                        className="flex items-center gap-1 rounded-lg border border-(--color-border) px-2 py-1 text-xs text-(--color-muted) hover:bg-(--color-danger-soft) hover:text-(--color-danger) disabled:opacity-50"
                        title="取消任务（当前窗口完成后停止）"
                      >
                        <XCircle size={12} /> 取消
                      </button>
                    )}
                    {(t.status === "failed" || t.status === "cancelled") && (
                      <button
                        type="button"
                        onClick={() => retry.mutate(t.id)}
                        className="flex items-center gap-1 rounded-lg border border-(--color-border) px-2 py-1 text-xs hover:bg-(--color-panel2)"
                        title="重新执行（已完成的步骤会保留）"
                      >
                        <RotateCcw size={12} /> 重试
                      </button>
                    )}
                    {t.status === "completed" && (
                      <button
                        type="button"
                        onClick={() => archiveTask.mutate({ taskId: t.id, archived: true })}
                        className="flex items-center gap-1 rounded-lg border border-(--color-border) px-2 py-1 text-xs text-(--color-muted) hover:bg-(--color-panel2)"
                        title="归档到历史记录"
                      >
                        <Archive size={12} /> 归档
                      </button>
                    )}
                    {["failed", "cancelled", "completed"].includes(t.status) && (
                      <button
                        type="button"
                        onClick={() => removeTask.mutate(t.id)}
                        className="flex items-center gap-1 rounded-lg border border-(--color-border) px-2 py-1 text-xs text-(--color-muted) hover:bg-(--color-danger-soft) hover:text-(--color-danger)"
                        title="删除这条任务记录（不影响译文；重新导入新版剧本前需先删除）"
                      >
                        <Trash2 size={12} /> 删除
                      </button>
                    )}
                  </div>
                </div>

                <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs">
                  {t.status === "running" && t.stage_label && (
                    <span className="inline-flex items-center gap-1.5 rounded-md bg-(--color-accent-soft) px-2 py-0.5 font-medium text-(--color-accent-strong)">
                      <span className="relative flex h-1.5 w-1.5" aria-hidden="true">
                        <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-(--color-accent) opacity-60" />
                        <span className="relative inline-flex h-1.5 w-1.5 rounded-full bg-(--color-accent)" />
                      </span>
                      {t.stage_label}
                    </span>
                  )}
                  {t.status === "running" && (() => {
                    const live = taskLiveState(t);
                    return live ? (
                      <span
                        title={live.title}
                        className={`inline-flex items-center gap-1.5 font-medium ${live.textClass}`}
                      >
                        <span className="relative flex h-1.5 w-1.5">
                          {live.pulse && <span className={`absolute inline-flex h-full w-full animate-ping rounded-full opacity-70 ${live.dotClass}`} />}
                          <span className={`relative inline-flex h-1.5 w-1.5 rounded-full ${live.dotClass}`} />
                        </span>
                        {live.label}
                      </span>
                    ) : null;
                  })()}
                  {(() => {
                    const dur = taskDuration(t, now);
                    return dur ? (
                      <span
                        className="inline-flex items-center gap-1 text-(--color-muted)"
                        title={t.created_at ? `创建于 ${formatDateTime(t.created_at)}` : undefined}
                      >
                        <Clock size={12} aria-hidden="true" />
                        {dur.label} {fmtClock(dur.secs)}
                      </span>
                    ) : null;
                  })()}
                </div>

                {pct != null && (
                  <div className="mt-2 flex items-center gap-2">
                    <div
                      className="relative h-1.5 flex-1 overflow-hidden rounded-full bg-(--color-panel2)"
                      role="progressbar"
                      aria-valuemin={0}
                      aria-valuemax={100}
                      aria-valuenow={pct}
                    >
                      <div
                        className={`h-full rounded-full transition-all duration-500 ${
                          t.status === "completed" ? "bg-(--color-success)" : "bg-(--color-accent)"
                        }`}
                        style={{ width: `${pct}%` }}
                      />
                      {t.status === "running" && (
                        <div className="absolute inset-y-0 right-0 w-16 animate-pulse bg-white/45" />
                      )}
                    </div>
                    <span
                      className={`w-10 shrink-0 text-right text-xs font-semibold tabular-nums ${
                        t.status === "completed" ? "text-(--color-success)" : "text-(--color-accent)"
                      }`}
                    >
                      {pct}%
                    </span>
                  </div>
                )}

                {t.task_type === "express" && <ExpressSteps task={t} />}
                {(t.task_type === "translate" || t.task_type === "translation") && (
                  <TranslateSteps task={t} />
                )}
                {t.error_message && (
                  <p className="mt-2 break-all rounded-lg bg-(--color-danger-soft) px-3 py-2 text-xs leading-5 text-(--color-danger)">
                    失败原因：{t.error_message}
                  </p>
                )}
                {t.usage && (t.usage.requests ?? 0) > 0 && (() => {
                  const cachedInput = t.usage?.cached_tokens ?? 0;
                  const totalInput = t.usage?.prompt_tokens ?? 0;
                  const uncachedInput = Math.max(0, totalInput - cachedInput);
                  const output = t.usage?.completion_tokens ?? 0;
                  return (
                    <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 rounded-lg bg-(--color-panel2) px-3 py-2 text-xs text-(--color-muted)">
                      <span>缓存输入 {cachedInput.toLocaleString()} tokens</span>
                      <span>未缓存输入 {uncachedInput.toLocaleString()} tokens</span>
                      <span>输出 {output.toLocaleString()} tokens</span>
                    </div>
                  );
                })()}
                {t.task_type === "parse" && (() => {
                  const p = t.progress as {
                    coverage_ok?: boolean; total_chars?: number; covered_chars?: number;
                    chapter_count?: number; scene_count?: number; dialogue_count?: number;
                    narrative_count?: number; anomalies?: string[];
                  };
                  if (p.total_chars == null) return null;
                  return (
                    <div className="mt-2 rounded-lg bg-(--color-panel) px-3 py-2 text-xs leading-5 text-(--color-muted)">
                      <p className={p.coverage_ok ? "text-(--color-success)" : "text-(--color-danger)"}>
                        覆盖：{p.covered_chars}/{p.total_chars} 字符{" "}
                        {p.coverage_ok ? (
                          <span className="inline-flex items-center gap-1">
                            <CheckCircle2 size={12} aria-hidden="true" /> 完整
                          </span>
                        ) : (
                          <span className="inline-flex items-center gap-1">
                            <XCircle size={12} aria-hidden="true" /> 有缺口
                          </span>
                        )}
                      </p>
                      <p className="mt-1">
                        章节 {p.chapter_count} · 场景 {p.scene_count} · 对白 {p.dialogue_count} · 叙述 {p.narrative_count}
                      </p>
                      {(p.anomalies ?? []).length > 0 && (
                        <div className="mt-1">
                          <p className="text-(--color-warning)">异常 {p.anomalies!.length} 项</p>
                          {p.anomalies!.slice(0, 10).map((a, i) => (
                            <p key={i} className="break-all">{a}</p>
                          ))}
                        </div>
                      )}
                    </div>
                  );
                })()}

              </div>
            );
          })}
      </div>

      {/* PageShell 内容区带 transform 入场动画，fixed 浮层必须挂到 body 上才按视口定位 */}
      {showHistory && createPortal(
        <div
          className="fixed inset-0 z-[70] flex items-center justify-center bg-black/30 p-6"
          onClick={() => setShowHistory(false)}
        >
          <div
            className="flex h-[560px] max-h-[calc(100vh-3rem)] w-full max-w-3xl flex-col rounded-2xl bg-(--color-surface) p-5 shadow-2xl"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between">
              <h2 className="text-base font-semibold">历史记录</h2>
              <button
                type="button"
                onClick={() => setShowHistory(false)}
                className="rounded-lg p-1.5 text-(--color-muted) hover:bg-(--color-panel2)"
                title="关闭"
              >
                <X size={18} />
              </button>
            </div>
            <div className="mt-4 flex-1 space-y-2 overflow-auto">
              {archivedTasks.data?.length === 0 && (
                <div className="flex flex-col items-center gap-2 py-12 text-center text-(--color-muted)">
                  <Archive size={22} strokeWidth={1.5} aria-hidden="true" />
                  <p className="text-sm">暂无历史记录</p>
                </div>
              )}
              {archivedTasks.data?.map((t) => (
                <div key={t.id} className="flex items-center gap-3 rounded-xl border border-(--color-border) bg-(--color-panel) px-4 py-2.5">
                  <span className="rounded-md bg-(--color-panel2) px-2 py-0.5 text-xs font-medium">
                    {taskTypeLabel[t.task_type] ?? t.task_type}
                  </span>
                  <span className="text-sm font-medium">{t.project_name ?? "已删除项目"}</span>
                  <span className={`text-xs ${t.status === "completed" ? "text-(--color-success)" : "text-(--color-danger)"}`}>
                    {statusLabel[t.status] ?? t.status}
                  </span>
                  {t.created_at && (
                    <span className="text-xs text-(--color-muted)">{formatDateTime(t.created_at)}</span>
                  )}
                  <button
                    type="button"
                    onClick={() => archiveTask.mutate({ taskId: t.id, archived: false })}
                    className="ml-auto flex items-center gap-1 rounded-lg border border-(--color-border) px-2 py-1 text-xs hover:bg-(--color-panel2)"
                    title="取消归档，回到任务中心"
                  >
                    <Undo2 size={12} /> 取消归档
                  </button>
                  <button
                    type="button"
                    onClick={async () => {
                      const ok = await confirm(
                        "永久删除任务记录？",
                        "删除后不可恢复（不影响已生成的译文）。",
                        true,
                      );
                      if (ok) removeTask.mutate(t.id);
                    }}
                    className="flex items-center gap-1 rounded-lg border border-(--color-border) px-2 py-1 text-xs text-(--color-muted) hover:bg-(--color-danger-soft) hover:text-(--color-danger)"
                    title="永久删除这条任务记录"
                  >
                    <Trash2 size={12} /> 删除
                  </button>
                </div>
              ))}
            </div>
          </div>
        </div>
      , document.body)}
    </PageShell>
  );
}
