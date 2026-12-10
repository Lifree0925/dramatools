import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowLeft, Check, CircleAlert, FileCheck2, Pencil, Plus, SquarePen, Undo2 } from "lucide-react";
import { Link, Navigate, useNavigate, useParams } from "react-router-dom";
import { ApiError } from "../api/client";
import { showKeys } from "../api/reports";
import {
  confirmReviewBatch,
  createReviewAnchor,
  getReview,
  getReviewAnchorLibrary,
  renameReviewAnchor,
  reviewPath,
  submitReview,
  updateReview,
  updateReviewAnchor,
  type Review,
  type ReviewAnchor,
  type ReviewAnchorLibraryCharacter,
  type ReviewItem,
  type ReviewStatus,
  type ReviewValue,
} from "../api/review";
import { taskKeys } from "../api/tasks";
import { PageShell } from "../components/PageShell";
import { ShowReportDialog } from "../components/ShowReportDialog";
import { DetailSkeleton, EmptyState, ErrorNotice } from "../components/States";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Progress } from "@/components/ui/progress";
import { Textarea } from "@/components/ui/textarea";
import { errorMessage } from "../lib/format";
import { mediaUrl } from "../lib/media";
import { ReviewEvidence } from "../components/review/ReviewEvidence";
import { frameTime, reviewObject, reviewText } from "../components/review/reviewValue";

const statusLabels: Record<ReviewStatus, string> = {
  pending: "待复核",
  confirmed: "已确认",
  corrected: "已修正",
  rejected: "已打回",
};
const layerLabels = { L1: "画面", L2: "本集剧情", L3: "人物与冲突", L4: "全剧总结" };
type Draft = { base: string; value: ReviewValue };
type Drafts = Record<string, Draft>;

function canonical(value: ReviewValue): string {
  return JSON.stringify(value, (_, nested: unknown) =>
    reviewObject(nested)
      ? Object.fromEntries(Object.keys(nested).sort().map((key) => [key, nested[key]]))
      : nested,
  );
}

function itemDraft(item: ReviewItem): Draft {
  return { base: canonical(item.value), value: item.value };
}

function rebaseChanges(before: unknown, draft: unknown, latest: unknown): unknown {
  if (JSON.stringify(before) === JSON.stringify(draft)) return latest;
  if (reviewObject(before) && reviewObject(draft) && reviewObject(latest)) {
    return Object.fromEntries(Object.keys(latest).map((key) => [key, rebaseChanges(before[key], draft[key], latest[key])]));
  }
  if (Array.isArray(before) && Array.isArray(draft) && Array.isArray(latest) &&
    before.length === draft.length && draft.length === latest.length) {
    return latest.map((entry, index) => rebaseChanges(before[index], draft[index], entry));
  }
  return draft;
}

function rebaseDraft(item: ReviewItem, draft: Draft): Draft {
  const value = rebaseChanges(JSON.parse(draft.base), draft.value, item.value);
  return { base: canonical(item.value), value: reviewObject(value) ? value : draft.value };
}

function readDrafts(key: string): Drafts {
  try {
    const cached: unknown = JSON.parse(sessionStorage.getItem(key) ?? "{}");
    if (reviewObject(cached)) {
      return Object.fromEntries(Object.entries(cached).filter(([, draft]) =>
        reviewObject(draft) && typeof draft.base === "string" && reviewObject(draft.value),
      )) as Drafts;
    }
  } catch {
    // 浏览器禁用存储时，当前页面仍可在内存中保留草稿。
  }
  return {};
}

/** 锚点改名只影响展示；待审文本里的角色代号按映射替换，原始 value 保持不变。 */
function displayName(text: string, anchorNames?: Record<string, string>): string {
  if (!text || !anchorNames) return text;
  const direct = anchorNames[text];
  if (direct) return direct;
  return Object.entries(anchorNames)
    .filter(([key, value]) => key && value && key !== value)
    .sort(([left], [right]) => right.length - left.length)
    .reduce((result, [key, value]) => result.split(key).join(value), text);
}

function actionable(item: ReviewItem) {
  return item.status === "pending" || item.status === "rejected";
}

function risky(item: ReviewItem) {
  return item.original.review === true || item.original.conflict === true || item.needs_recheck === true;
}

function priority(item: ReviewItem): number {
  if (item.status === "rejected") return 0;
  if (item.status !== "pending") return 3;
  return risky(item) ? 1 : 2;
}

function reviewOrder(items: ReviewItem[]): ReviewItem[] {
  return [...items].sort((a, b) => priority(a) - priority(b));
}

function groupKey(item: ReviewItem): string {
  return item.ep == null ? layerLabels[item.layer] : `第 ${item.ep} 集 · ${layerLabels[item.layer]}`;
}

function anchorImage(taskId: number, item: ReviewItem, anchor: ReviewAnchor): string {
  return mediaUrl(`${reviewPath(taskId)}/items/${encodeURIComponent(item.id)}/frames/${encodeURIComponent(anchor.frame)}`);
}

function registryFrameImage(latest: { video_id: number; ref_frame: string }): string {
  return mediaUrl(`/videos/${latest.video_id}/frames/${encodeURIComponent(latest.ref_frame)}`);
}

/** 参照帧按视频取，同一视频里任一审核项都能取到该帧；现有锚点帧也允许作为候选。 */
function videoFrameImage(taskId: number, items: ReviewItem[], frame: string): string {
  const owner = items.find((item) => item.frames.includes(frame)) ?? items[0];
  return mediaUrl(`${reviewPath(taskId)}/items/${encodeURIComponent(owner.id)}/frames/${encodeURIComponent(frame)}`);
}

export default function ReviewPage() {
  const { id, taskId: routeTaskId } = useParams();
  const taskId = Number(id ?? routeTaskId);
  const valid = Number.isInteger(taskId) && taskId > 0;
  const queryKey = ["task-review", taskId];
  const query = useQuery({
    queryKey,
    queryFn: () => getReview(taskId),
    enabled: valid,
    retry: false,
  });

  if (query.error instanceof ApiError && query.error.status === 409) {
    const detail = query.error.detail as { show_id?: number } | undefined;
    if (detail?.show_id) return <Navigate to={`/reports/${detail.show_id}`} replace />;
  }

  if (valid && query.data) {
    return <ReviewWorkspace key={taskId} review={query.data} refresh={() => query.refetch({ throwOnError: true })} />;
  }

  return (
    <PageShell
      title="人工终审"
      description={query.data?.title}
      contentClassName="max-w-7xl"
      leading={
        <Button variant="ghost" size="icon-sm" asChild>
          <Link to="/tasks" aria-label="返回任务">
            <ArrowLeft />
          </Link>
        </Button>
      }
    >
      {!valid && <EmptyState icon={FileCheck2} title="任务不存在" />}
      {valid && query.isPending && <DetailSkeleton />}
      {valid && !query.data && query.isError && (
        <ErrorNotice message={errorMessage(query.error)} onRetry={() => void query.refetch()} />
      )}
    </PageShell>
  );
}

function ReviewWorkspace({ review, refresh }: { review: Review; refresh: () => Promise<unknown> }) {
  const navigate = useNavigate();
  const client = useQueryClient();
  const queryKey = ["task-review", review.task_id];
  const storageKey = `dramatools:review-drafts:${review.task_id}`;
  const anchorLibrary = useQuery({
    queryKey: ["task-review-anchor-library", review.task_id],
    queryFn: () => getReviewAnchorLibrary(review.task_id),
    enabled: !review.approved,
    staleTime: 60_000,
  });
  const [drafts, setDrafts] = useState(() => readDrafts(storageKey));
  const [selectedId, setSelectedId] = useState<string>();
  const [busy, setBusy] = useState(false);
  const [batchMode, setBatchMode] = useState(false);
  const [checked, setChecked] = useState<string[]>([]);
  const [frameChoice, setFrameChoice] = useState<{ itemId: string; index: number }>();
  const [videoChoice, setVideoChoice] = useState<{ itemId: string; playing: boolean }>();
  const [rejectTarget, setRejectTarget] = useState<ReviewItem>();
  const [rejectReason, setRejectReason] = useState("");
  // 按审核项保存修改意见，切换项时不串到别的条目
  const [opinions, setOpinions] = useState<Record<string, string>>({});
  const [renameTarget, setRenameTarget] = useState<ReviewAnchor>();
  const [renameName, setRenameName] = useState("");
  const [editTarget, setEditTarget] = useState<ReviewAnchor>();
  const [editDesc, setEditDesc] = useState("");
  const [editFrame, setEditFrame] = useState("");
  const [addOpen, setAddOpen] = useState(false);
  const [reportOpen, setReportOpen] = useState(false);
  const [addName, setAddName] = useState("");
  const [addDesc, setAddDesc] = useState("");
  const [addFrame, setAddFrame] = useState("");
  const [anchorError, setAnchorError] = useState("");
  const [notice, setNotice] = useState("");

  const ordered = reviewOrder(review.items);
  const pendingCount = ordered.filter((item) => item.status === "pending").length;
  const rejectedCount = ordered.filter((item) => item.status === "rejected").length;
  const anchorNames = review.anchor_names;
  const libraryCharacters = anchorLibrary.data?.characters ?? [];
  const active = ordered.find((item) => item.id === selectedId) ?? ordered[0];
  const group = active ? groupKey(active) : "";
  const groups = [...new Set(ordered.map(groupKey))];
  const activeDraft = active && !review.approved ? drafts[active.id] : undefined;
  const activeConflict = !!activeDraft && !!active && activeDraft.base !== canonical(active.value);
  const hasDrafts = ordered.some((item) => drafts[item.id]);
  const editorChanged = !!active && canonical(activeDraft?.value ?? active.value) !== canonical(active.original);
  const frameIndex = active && frameChoice?.itemId === active.id ? frameChoice.index : 0;
  const playingVideo = active && videoChoice?.itemId === active.id
    ? videoChoice.playing
    : (active?.frames.length ?? 0) === 0;
  const batchItems = active
    ? ordered.filter((item) => groupKey(item) === group && item.layer === "L1" &&
      item.status === "pending" && !risky(item) && !drafts[item.id] &&
      canonical(item.value) === canonical(item.original))
    : [];
  const videoItems = active?.video_id != null
    ? review.items.filter((item) => item.video_id === active.video_id)
    : [];
  const videoFrames = [...new Set(videoItems.flatMap((item) => item.frames))];
  const editFrames = editTarget && !videoFrames.includes(editTarget.frame)
    ? [editTarget.frame, ...videoFrames]
    : videoFrames;

  function anchorExistsInActiveVideo(charKey: string): boolean {
    return (active?.anchors ?? []).some((anchor) =>
      anchor.char_key === charKey || displayName(anchor.char_key, anchorNames) === charKey
    );
  }

  function changeDraft(itemId: string, draft?: Draft) {
    const next = { ...drafts };
    if (draft) next[itemId] = draft;
    else delete next[itemId];
    setDrafts(next);
    try {
      sessionStorage.setItem(storageKey, JSON.stringify(next));
    } catch {
      setNotice("当前浏览器无法保存会话草稿，离开前请保存修改");
    }
  }

  async function handleError(error: unknown) {
    if (error instanceof ApiError && error.status === 409) {
      try {
        await refresh();
      } catch (refreshError) {
        setNotice(errorMessage(refreshError));
        return;
      }
    }
    setNotice(errorMessage(error));
  }

  function nextSelection(items: ReviewItem[], excludeId: string): string {
    const next = reviewOrder(items).find((item) => item.id !== excludeId && actionable(item));
    return next?.id ?? excludeId;
  }

  async function save(item: ReviewItem, draft: Draft, status: "pending" | "confirmed" | "corrected") {
    setNotice("");
    setBusy(true);
    try {
      const saved = await updateReview(review.task_id, {
        revision: review.revision,
        item_id: item.id,
        value: draft.value,
        status,
      });
      client.setQueryData(queryKey, saved);
      const reopened = saved.items.filter((entry) =>
        entry.id !== item.id && entry.status === "pending" &&
        review.items.some((before) => before.id === entry.id && before.status !== "pending")
      ).length;
      if (reopened) setNotice(`修正已保存，有 ${reopened} 条分析需要重新核对`);
      changeDraft(item.id);
      setSelectedId(status === "pending" ? item.id : nextSelection(saved.items, item.id));
    } catch (error) {
      await handleError(error);
    } finally {
      setBusy(false);
    }
  }

  async function reject() {
    if (!rejectTarget) return;
    setBusy(true);
    setNotice("");
    const reason = rejectReason.trim() || opinions[rejectTarget.id]?.trim() || "";
    try {
      const saved = await updateReview(review.task_id, {
        revision: review.revision,
        item_id: rejectTarget.id,
        // 后端要求打回项的 value 与 original 一致，草稿修改不随打回提交。
        value: rejectTarget.original,
        status: "rejected",
        reason: reason || null,
      });
      client.setQueryData(queryKey, saved);
      changeDraft(rejectTarget.id);
      setSelectedId(rejectTarget.id);
      setRejectTarget(undefined);
      setOpinions((current) => ({ ...current, [rejectTarget.id]: reason }));
      setNotice("已打回，提交审核后将按意见重新生成");
    } catch (error) {
      await handleError(error);
      setRejectTarget(undefined);
    } finally {
      setBusy(false);
    }
  }

  function openRename(anchor: ReviewAnchor) {
    setNotice("");
    setRenameTarget(anchor);
    setRenameName(anchorNames?.[anchor.char_key] ?? anchor.char_key);
  }

  async function rename() {
    if (!renameTarget) return;
    const name = renameName.trim();
    if (!name) return;
    setBusy(true);
    setNotice("");
    try {
      const saved = await renameReviewAnchor(review.task_id, renameTarget.char_key, review.revision, name);
      client.setQueryData(queryKey, saved);
      setRenameTarget(undefined);
    } catch (error) {
      await handleError(error);
      setRenameTarget(undefined);
    } finally {
      setBusy(false);
    }
  }

  function openEdit(anchor: ReviewAnchor) {
    setNotice("");
    setAnchorError("");
    setEditTarget(anchor);
    setEditDesc(anchor.desc ?? "");
    setEditFrame(anchor.frame);
  }

  function openAddAnchor() {
    setNotice("");
    setAnchorError("");
    setAddName("");
    setAddDesc("");
    setAddFrame(videoFrames[0] ?? "");
    setAddOpen(true);
  }

  function chooseLibraryCharacter(character: ReviewAnchorLibraryCharacter) {
    setAddName(character.char_key);
    // 注册表描述没有长度上限，新增锚点接口限制 200 字。
    setAddDesc(character.desc.slice(0, 200));
    // 该角色在本集已有参照帧时直接沿用它，否则先取本集首帧，用户仍可切换。
    const sameVideo = character.appearances.find(
      (appearance) => appearance.video_id === active?.video_id && videoFrames.includes(appearance.ref_frame),
    );
    setAddFrame(sameVideo?.ref_frame ?? videoFrames[0] ?? "");
  }

  async function saveAnchor() {
    if (!editTarget || !editFrame) return;
    setBusy(true);
    setAnchorError("");
    try {
      const saved = await updateReviewAnchor(review.task_id, editTarget.char_key, {
        revision: review.revision,
        desc: editDesc.trim(),
        frame: editFrame,
      });
      client.setQueryData(queryKey, saved);
      setEditTarget(undefined);
    } catch (error) {
      setAnchorError(errorMessage(error));
      if (error instanceof ApiError && error.status === 409) {
        try {
          await refresh();
        } catch {
          // 刷新失败时保留弹窗内容，用户可再次保存。
        }
      }
    } finally {
      setBusy(false);
    }
  }

  async function createAnchor() {
    const name = addName.trim();
    if (!name || !addFrame || active?.video_id == null) return;
    setBusy(true);
    setAnchorError("");
    try {
      const saved = await createReviewAnchor(review.task_id, {
        revision: review.revision,
        video_id: active.video_id,
        name,
        frame: addFrame,
        desc: addDesc.trim() || undefined,
      });
      client.setQueryData(queryKey, saved);
      setAddOpen(false);
    } catch (error) {
      setAnchorError(errorMessage(error));
      if (error instanceof ApiError && error.status === 409) {
        try {
          await refresh();
        } catch {
          // 刷新失败时保留弹窗内容，用户可再次提交。
        }
      }
    } finally {
      setBusy(false);
    }
  }

  async function submit() {
    setBusy(true);
    setNotice("");
    try {
      const result = await submitReview(review.task_id, review.revision);
      try {
        sessionStorage.removeItem(storageKey);
      } catch {
        // 浏览器禁用存储时仍需打开提交后的页面。
      }
      client.removeQueries({ queryKey });
      void client.invalidateQueries({ queryKey: taskKeys.all });
      void client.invalidateQueries({ queryKey: showKeys.all });
      if (result.mode === "published") {
        navigate(`/reports/${result.show_id}`, { replace: true });
        return;
      }
      setNotice("已提交修复，正在重新生成对应内容");
      // 保留片刻提示再跳转，工作台主卡会接管进度展示。
      await new Promise((resolve) => setTimeout(resolve, 700));
      navigate("/tasks");
    } catch (error) {
      await handleError(error);
    } finally {
      setBusy(false);
    }
  }

  async function submitBatch(ids: string[]) {
    setNotice("");
    setBusy(true);
    try {
      const saved = await confirmReviewBatch(review.task_id, review.revision, ids);
      client.setQueryData(queryKey, saved);
      setSelectedId(reviewOrder(saved.items).find(actionable)?.id);
      setBatchMode(false);
      setChecked([]);
    } catch (error) {
      setChecked([]);
      await handleError(error);
    } finally {
      setBusy(false);
    }
  }

  function select(itemId: string) {
    setNotice("");
    setBatchMode(false);
    setChecked([]);
    setSelectedId(itemId);
  }

  return (
    <div className="flex h-full min-h-0 flex-col overflow-auto bg-background min-[900px]:overflow-hidden">
      <header className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b px-3 py-2 sm:px-4">
        <div className="flex min-w-0 items-center gap-2">
          <Button variant="ghost" size="icon-sm" asChild>
            <Link to="/tasks" aria-label="返回任务"><ArrowLeft /></Link>
          </Button>
          <div className="min-w-0">
            <h1 className="text-sm font-semibold">人工终审</h1>
            <p className="max-w-[28rem] truncate text-xs text-muted-foreground">{review.title}</p>
          </div>
        </div>
        <div className="flex shrink-0 items-center gap-2">
          <span className="text-sm font-medium tabular-nums" aria-live="polite">待复核 {pendingCount}</span>
          {rejectedCount > 0 && <span className="text-sm font-medium text-(--color-danger)">已打回 {rejectedCount}</span>}
          <Progress className="hidden w-16 sm:block" value={ordered.length ? 100 * (ordered.length - pendingCount) / ordered.length : 0} />
          {review.approved && (
            review.show_id != null ? (
              <Button size="sm" onClick={() => setReportOpen(true)}>查看已批准报告</Button>
            ) : <span className="text-sm font-medium">已批准</span>
          )}
        </div>
      </header>
      <div className="flex shrink-0 flex-wrap items-center gap-2 px-3 py-2 sm:px-4">
        {active ? (
          <>
            <select aria-label="选择分集和内容" value={group} disabled={busy} className="max-w-full rounded border bg-background px-2 py-1.5 text-sm"
              onChange={(event) => {
                const item = ordered.find((entry) => groupKey(entry) === event.target.value);
                if (item) select(item.id);
              }}
            >
              {groups.map((entry) => <option key={entry}>{entry}</option>)}
            </select>
            <select aria-label="选择待审内容" value={active.id} disabled={busy} className="max-w-full rounded border bg-background px-2 py-1.5 text-sm"
              onChange={(event) => select(event.target.value)}
            >
              {ordered.filter((item) => groupKey(item) === group).map((item) => (
                <option key={item.id} value={item.id}>
                  {item.layer === "L1" ? item.label.replace(/^EP\d+-S/i, "场景 ") : layerLabels[item.layer]} · {drafts[item.id] && !review.approved ? "草稿" : statusLabels[item.status]}{item.status === "rejected" && item.reason ? ` · ${item.reason}` : ""}{risky(item) && item.status === "pending" ? " · 重点" : ""}
                </option>
              ))}
            </select>
          </>
        ) : (
          <span className="text-sm text-muted-foreground">暂无审核项</span>
        )}
        {!review.approved && (batchMode || batchItems.length > 1) && (
          <Button size="sm" variant="ghost" onClick={() => { setBatchMode(!batchMode); setChecked([]); }}>
            {batchMode ? "返回逐项核对" : "一组核对"}
          </Button>
        )}
        {!review.approved && hasDrafts && <span className="text-xs text-muted-foreground">有未提交草稿</span>}
      </div>
      {!!notice && <p className="mx-3 mb-2 shrink-0 rounded-lg border bg-ui-muted px-3 py-2 text-xs sm:mx-4" role="status">{notice}</p>}
      {active ? (
        <div className="grid min-h-0 flex-1 gap-2 px-3 pb-3 sm:px-4 min-[900px]:grid-cols-[minmax(0,.8fr)_minmax(0,1fr)_minmax(0,1fr)]">
          <section aria-label="角色参照" className="flex min-h-0 min-w-0 flex-col gap-2 rounded-xl border bg-card p-3">
            <div className="flex items-center justify-between gap-2">
              <h2 className="font-semibold">角色参照</h2>
              {!review.approved && active.video_id != null && (
                <Button size="xs" variant="outline" disabled={busy} onClick={openAddAnchor}>
                  <Plus />新增角色
                </Button>
              )}
            </div>
            {active.anchors.length > 0 ? (
              <div className="min-h-0 flex-1 space-y-2 overflow-y-auto pr-1 max-[899px]:max-h-72">
                {active.anchors.map((anchor, index) => {
                  const name = displayName(anchor.char_key, anchorNames);
                  return (
                    <div key={`${anchor.char_key}-${anchor.frame}-${index}`} className="rounded-lg border p-2">
                      <div className="flex items-center justify-between gap-2">
                        <span className="min-w-0 truncate text-sm font-medium">{name}</span>
                        {!review.approved && (
                          <div className="flex shrink-0 items-center">
                            <Button size="xs" variant="ghost" disabled={busy} onClick={() => openEdit(anchor)}>
                              <SquarePen />编辑
                            </Button>
                            <Button size="xs" variant="ghost" disabled={busy} onClick={() => openRename(anchor)}>
                              <Pencil />改名
                            </Button>
                          </div>
                        )}
                      </div>
                      {anchor.desc && (
                        <p className="mt-1 line-clamp-2 text-xs text-muted-foreground">{anchor.desc}</p>
                      )}
                      <img src={anchorImage(review.task_id, active, anchor)} alt={`${name}参照图`} loading="lazy"
                        className="mt-1 max-h-40 w-full rounded-md bg-ui-muted object-contain" />
                      <p className="mt-1 truncate text-center text-xs text-muted-foreground">{name}</p>
                    </div>
                  );
                })}
              </div>
            ) : <p className="text-sm text-muted-foreground">这项没有角色参照图。</p>}
          </section>
          <ReviewEvidence key={`evidence-${active.id}`} taskId={review.task_id} item={active} selectedFrame={frameIndex}
            onSelectFrame={(index) => setFrameChoice({ itemId: active.id, index })} playingVideo={playingVideo}
            onVideoMode={(playing) => setVideoChoice({ itemId: active.id, playing })} />
          <section aria-label="核对内容" className="flex min-h-0 min-w-0 flex-col rounded-xl border bg-card">
            <div className="min-h-0 flex-1 overflow-y-auto p-3">
              {batchMode ? (
                <div className="space-y-3">
                  {batchItems.map((item) => (
                    <details key={item.id} className="rounded-lg border p-2" open={active.id === item.id}
                      onToggle={(event) => {
                        if (event.currentTarget.open && active.id !== item.id) setSelectedId(item.id);
                      }}>
                      <summary className="cursor-pointer text-sm">{item.label.replace(/^EP\d+-S/i, "场景 ")} · {displayName(reviewText(item.value.who), anchorNames)}</summary>
                      <div className="mt-3"><ReviewSummary item={item} value={item.value} frameIndex={0} anchorNames={anchorNames} /></div>
                      <label className="mt-3 flex items-center gap-2 text-sm">
                        <input type="checkbox" checked={checked.includes(item.id)} disabled={busy}
                          onChange={(event) => setChecked(event.target.checked ? [...checked, item.id] : checked.filter((id) => id !== item.id))} />
                        我已核对这条内容
                      </label>
                    </details>
                  ))}
                </div>
              ) : (
                <div className="space-y-3">
                  <ReviewSummary item={active} value={activeDraft?.value ?? active.value} frameIndex={frameIndex} anchorNames={anchorNames} />
                  <div className="flex flex-wrap items-center gap-2">
                    <h3 className="text-sm font-semibold">{question(active)}</h3>
                    {risky(active) && active.status === "pending" && (
                      <span className="inline-flex items-center gap-1 rounded bg-(--color-warning-soft) px-2 py-1 text-xs text-(--color-warning)">
                        <CircleAlert className="size-3" />{active.needs_recheck ? "需要重看" : "重点核对"}
                      </span>
                    )}
                  </div>
                  {active.status === "rejected" && (
                    <div className="space-y-1 rounded-lg border border-(--color-danger-border) bg-(--color-danger-soft) p-3 text-sm text-(--color-danger)">
                      <p className="font-medium">已打回</p>
                      {active.reason && <p className="whitespace-pre-wrap break-words">{active.reason}</p>}
                    </div>
                  )}
                  {!review.approved && (
                    <label className="block space-y-1 text-sm">
                      <span className="font-medium">修改意见</span>
                      <Textarea rows={4} className="min-h-32" value={opinions[active.id] ?? ""} disabled={busy}
                        placeholder="例如：左缘人物是角色A，不是未知角色"
                        onChange={(event) => setOpinions((current) => ({ ...current, [active.id]: event.target.value }))} />
                    </label>
                  )}
                  {activeConflict && (
                    <div className="space-y-2 rounded border bg-ui-muted p-3 text-sm">
                      <p>该项已有更新，请确认要保留的版本。</p>
                      <div className="flex flex-wrap gap-2">
                        <Button size="sm" variant="outline" onClick={() => changeDraft(active.id)}>使用最新版本</Button>
                        <Button size="sm" variant="outline" onClick={() => changeDraft(active.id, rebaseDraft(active, activeDraft ?? itemDraft(active)))}>继续编辑草稿</Button>
                      </div>
                    </div>
                  )}
                </div>
              )}
            </div>
            {!review.approved && (
              <footer className="sticky bottom-0 z-10 flex shrink-0 flex-wrap items-center justify-end gap-1.5 rounded-b-xl border-t bg-card p-2 sm:p-3">
                {batchMode ? (
                  <Button size="sm" disabled={busy || checked.length === 0}
                    onClick={() => void submitBatch(checked.filter((id) => batchItems.some((item) => item.id === id)))}>
                    确认已勾选 {checked.length} 项
                  </Button>
                ) : (
                  <>
                    {activeDraft && <Button size="sm" variant="ghost" disabled={busy} onClick={() => changeDraft(active.id)}>放弃草稿</Button>}
                    {active.status !== "rejected" && (
                      <Button size="sm" variant="outline" disabled={busy} className="text-(--color-danger) hover:text-(--color-danger-hover)"
                        onClick={() => { setNotice(""); setRejectTarget(active); setRejectReason(opinions[active.id] ?? ""); }}>
                        <Undo2 />打回
                      </Button>
                    )}
                    {active.status === "pending" && (
                      <Button size="sm" variant="ghost" disabled={busy} onClick={() => {
                        if (!activeDraft) {
                          const next = ordered.find((item) => item.id !== active.id && actionable(item));
                          if (next) select(next.id);
                        } else void save(active, activeDraft, "pending");
                      }}>稍后再看</Button>
                    )}
                    {editorChanged ? (
                      <Button size="sm" disabled={busy || activeConflict}
                        onClick={() => void save(active, activeDraft ?? itemDraft(active), "corrected")}>
                        保存修正
                      </Button>
                    ) : (
                      <Button size="sm" disabled={busy || activeConflict}
                        onClick={() => void save(active, activeDraft ?? itemDraft(active), "confirmed")}>
                        {active.status === "rejected" ? "确认并撤销打回" : "确认"}
                      </Button>
                    )}
                  </>
                )}
              </footer>
            )}
          </section>
        </div>
      ) : (
        <div className="flex min-h-0 flex-1 items-center justify-center px-3 pb-3">
          <EmptyState icon={FileCheck2}
            title={review.approved ? "本次审核没有可查看的内容" : "暂无审核内容"} />
        </div>
      )}
      {!review.approved && (
        <footer className="sticky bottom-0 z-20 flex shrink-0 flex-wrap items-center justify-end gap-2 border-t bg-card px-3 py-2 sm:px-4">
          <span className="mr-auto text-xs text-muted-foreground">
            {pendingCount > 0
              ? `还有 ${pendingCount} 项待复核`
              : rejectedCount > 0 ? `已打回 ${rejectedCount} 项，提交后重新生成` : "全部项已处理"}
          </span>
          {hasDrafts && <span className="text-xs text-muted-foreground">有未提交草稿</span>}
          <Button size="sm" disabled={busy || hasDrafts || pendingCount > 0} onClick={() => void submit()}>
            <FileCheck2 />提交审核
          </Button>
        </footer>
      )}

      <Dialog open={!!rejectTarget} onOpenChange={(open) => { if (!open && !busy) setRejectTarget(undefined); }}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>打回这项</DialogTitle>
            <DialogDescription className="sr-only">填写打回原因</DialogDescription>
          </DialogHeader>
          <Textarea autoFocus rows={3} value={rejectReason} disabled={busy} placeholder="打回原因（可留空）"
            onChange={(event) => {
              setRejectReason(event.target.value);
              // 弹窗里的原因与核对区意见保持同一份内容，取消后也不丢
              if (rejectTarget) setOpinions((current) => ({ ...current, [rejectTarget.id]: event.target.value }));
            }} />
          <DialogFooter>
            <Button size="sm" variant="ghost" disabled={busy} onClick={() => setRejectTarget(undefined)}>取消</Button>
            <Button size="sm" variant="destructive" disabled={busy} onClick={() => void reject()}>确认打回</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={!!renameTarget} onOpenChange={(open) => { if (!open && !busy) setRenameTarget(undefined); }}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>角色改名</DialogTitle>
            <DialogDescription className="sr-only">修改角色显示名称</DialogDescription>
          </DialogHeader>
          <Input autoFocus value={renameName} disabled={busy} maxLength={20}
            onChange={(event) => setRenameName(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter") {
                event.preventDefault();
                void rename();
              }
            }} />
          <DialogFooter>
            <Button size="sm" variant="ghost" disabled={busy} onClick={() => setRenameTarget(undefined)}>取消</Button>
            <Button size="sm" disabled={busy || !renameName.trim()} onClick={() => void rename()}>保存</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={!!editTarget} onOpenChange={(open) => {
        if (!open && !busy) {
          setEditTarget(undefined);
          setAnchorError("");
        }
      }}>
        <DialogContent className="max-h-[85vh] overflow-y-auto sm:max-w-xl">
          <DialogHeader>
            <DialogTitle>编辑角色</DialogTitle>
            <DialogDescription className="sr-only">修改角色描述与参照帧</DialogDescription>
          </DialogHeader>
          {editTarget && (
            <div className="space-y-3">
              <p className="text-sm font-medium">{displayName(editTarget.char_key, anchorNames)}</p>
              <label className="block space-y-1 text-sm">
                <span className="font-medium">描述</span>
                <Textarea rows={3} maxLength={200} value={editDesc} disabled={busy}
                  onChange={(event) => setEditDesc(event.target.value)} />
              </label>
              <div className="space-y-1 text-sm">
                <span className="font-medium">参照帧</span>
                <FramePicker taskId={review.task_id} items={videoItems} frames={editFrames}
                  selected={editFrame} disabled={busy} onSelect={setEditFrame}
                  label={displayName(editTarget.char_key, anchorNames)} />
              </div>
              {anchorError && <p className="text-sm text-(--color-danger)">{anchorError}</p>}
            </div>
          )}
          <DialogFooter>
            <Button size="sm" variant="ghost" disabled={busy} onClick={() => setEditTarget(undefined)}>取消</Button>
            <Button size="sm" disabled={busy || !editFrame}
              onClick={() => void saveAnchor()}>
              保存
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={addOpen} onOpenChange={(open) => {
        if (!busy) {
          setAddOpen(open);
          if (!open) setAnchorError("");
        }
      }}>
        <DialogContent className="max-h-[85vh] overflow-y-auto sm:max-w-xl">
          <DialogHeader>
            <DialogTitle>新增角色</DialogTitle>
            <DialogDescription className="sr-only">从项目角色库选择角色并指定本集参照帧</DialogDescription>
          </DialogHeader>
          <div className="space-y-3">
            <div className="space-y-1">
              <span className="text-sm font-medium">项目角色</span>
              {anchorLibrary.isPending ? (
                <p className="rounded-lg border p-3 text-sm text-muted-foreground">正在读取项目角色…</p>
              ) : anchorLibrary.isError ? (
                <div className="flex items-center justify-between gap-2 rounded-lg border p-3 text-sm text-(--color-danger)">
                  <span className="min-w-0 truncate">{errorMessage(anchorLibrary.error)}</span>
                  <Button size="xs" variant="outline" disabled={anchorLibrary.isFetching}
                    onClick={() => void anchorLibrary.refetch()}>重试</Button>
                </div>
              ) : libraryCharacters.length === 0 ? (
                <p className="rounded-lg border p-3 text-sm text-muted-foreground">项目角色库还是空的</p>
              ) : (
                <div className="grid max-h-64 gap-2 overflow-y-auto rounded-lg border p-2 sm:grid-cols-2">
                  {libraryCharacters.map((character) => {
                    const exists = anchorExistsInActiveVideo(character.char_key);
                    const selected = addName === character.char_key;
                    return (
                      <button key={character.char_key} type="button" disabled={busy || exists}
                        aria-pressed={selected} onClick={() => chooseLibraryCharacter(character)}
                        className={`flex min-w-0 items-start gap-2 rounded-md border p-2 text-left outline-offset-2 transition-colors focus-visible:outline-2 disabled:cursor-not-allowed disabled:opacity-50 ${
                          selected ? "border-foreground bg-ui-muted" : "hover:bg-ui-muted"
                        }`}>
                        {character.latest ? (
                          <img src={registryFrameImage(character.latest)} alt="" loading="lazy"
                            className="size-12 shrink-0 rounded bg-ui-muted object-cover" />
                        ) : (
                          <span className="size-12 shrink-0 rounded bg-ui-muted" aria-hidden="true" />
                        )}
                        <span className="min-w-0 flex-1">
                          <span className="flex min-w-0 items-center gap-1">
                            <span className="truncate text-sm font-medium">{character.char_key}</span>
                            {exists ? (
                              <span className="shrink-0 text-[10px] text-muted-foreground">本集已有</span>
                            ) : selected ? (
                              <Check className="size-3.5 shrink-0" />
                            ) : null}
                          </span>
                          {character.desc && (
                            <span className="mt-0.5 line-clamp-2 block text-xs text-muted-foreground">{character.desc}</span>
                          )}
                          {character.states.length > 0 && (
                            <span className="mt-1 block space-y-0.5">
                              {character.states.map((state) => (
                                <span key={`${state.video_id}-${state.ep_no}`}
                                  className="flex min-w-0 items-center gap-1 text-[11px] text-muted-foreground">
                                  <img src={registryFrameImage(state)} alt="" loading="lazy"
                                    className="size-5 shrink-0 rounded object-cover" />
                                  <span className="truncate">Ep{state.ep_no} 起 · {state.desc}</span>
                                </span>
                              ))}
                            </span>
                          )}
                        </span>
                      </button>
                    );
                  })}
                </div>
              )}
            </div>
            <div className="space-y-1 text-sm">
              <span className="font-medium">参照帧</span>
              <FramePicker taskId={review.task_id} items={videoItems} frames={videoFrames}
                selected={addFrame} disabled={busy} onSelect={setAddFrame}
                label={displayName(addName, anchorNames)} />
            </div>
            {anchorError && <p className="text-sm text-(--color-danger)">{anchorError}</p>}
          </div>
          <DialogFooter>
            <Button size="sm" variant="ghost" disabled={busy} onClick={() => setAddOpen(false)}>取消</Button>
            <Button size="sm" disabled={busy || !addName.trim() || !addFrame}
              onClick={() => void createAnchor()}>
              添加
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {review.show_id != null && (
        <ShowReportDialog
          showId={review.show_id}
          open={reportOpen}
          onOpenChange={setReportOpen}
        />
      )}
    </div>
  );
}

function question(item: ReviewItem): string {
  if (item.layer === "L1") return risky(item) ? "画面里是谁？" : "画面里发生了什么？";
  if (item.layer === "L2") return "这一集讲了什么？";
  if (item.layer === "L3") return "人物之间的矛盾怎么发展？";
  return "整部剧靠什么吸引观众？";
}

function sceneAction(value: ReviewValue, item: ReviewItem, frameIndex: number): string {
  const actions = reviewText(value.physical_action).split(/(?:[；;。]\s*)(?=第\s*[\d一二三四五]+\s*帧)/);
  const frame = item.frames[frameIndex];
  const matching = frame && actions.find((entry) => entry.includes(frame));
  return (matching || actions[frameIndex] || actions[0])
    .replace(/^第[\d一二三四五]+帧[（(][^）)]+[）)](?:可见)?[：:]?/, "");
}

function FramePicker({ taskId, items, frames, selected, disabled, onSelect, label }: {
  taskId: number;
  items: ReviewItem[];
  frames: string[];
  selected: string;
  disabled: boolean;
  onSelect: (frame: string) => void;
  label: string;
}) {
  if (!frames.length) return null;
  return (
    <div className="grid max-h-60 grid-cols-4 gap-2 overflow-y-auto rounded-lg border p-2">
      {frames.map((frame, index) => {
        const time = frameTime(frame);
        return (
          <button key={frame} type="button" disabled={disabled} onClick={() => onSelect(frame)}
            aria-pressed={selected === frame}
            aria-label={time ? `选择第 ${time} 秒的帧` : `选择第 ${index + 1} 帧`}
            className={`rounded-md outline-offset-2 focus-visible:outline-2 ${selected === frame ? "ring-2 ring-foreground" : "hover:opacity-80"}`}>
            <img src={videoFrameImage(taskId, items, frame)} alt="" loading="lazy"
              className="h-16 w-full rounded bg-ui-muted object-contain" />
            {label && (
              <span className="mt-1 block truncate text-center text-[10px] text-muted-foreground">{label}</span>
            )}
          </button>
        );
      })}
    </div>
  );
}

function ReviewSummary({ item, value, frameIndex, anchorNames }: {
  item: ReviewItem;
  value: ReviewValue;
  frameIndex: number;
  anchorNames?: Record<string, string>;
}) {
  if (item.layer === "L1") {
    const action = displayName(sceneAction(value, item, frameIndex), anchorNames);
    const summary = risky(item) ? displayName(reviewText(value.who), anchorNames) : action;
    return <div className="space-y-2 rounded-lg bg-ui-muted p-3">
      <p className="text-xs font-medium text-muted-foreground">待核对描述</p>
      <p className="whitespace-pre-wrap break-words text-sm leading-relaxed">{summary}</p>
      {risky(item) && <p className="text-xs text-muted-foreground">{action}</p>}
    </div>;
  }
  const sample = item.layer === "L2" ? value.beats : item.layer === "L3" ? value.debts : value.engines;
  const contentKey = item.layer === "L2" ? "summary" : item.layer === "L3" ? "content" : "engine";
  const snippets = Array.isArray(sample)
    ? sample.filter(reviewObject).map((entry) => displayName(reviewText(entry[contentKey]), anchorNames))
    : [];
  const ending = reviewObject(value.ending_hook) ? value.ending_hook.category : undefined;
  const note = reviewObject(value.hook_analysis) ? value.hook_analysis.intensity_curve_note : undefined;
  return <div className="space-y-2 rounded-lg bg-ui-muted p-3 text-sm leading-relaxed">
    {snippets.map((entry, index) => <p key={index}>{entry}</p>)}
    {ending != null && <p className="font-medium">结尾悬念 · {displayName(reviewText(ending), anchorNames)}</p>}
    {note != null && <p>{displayName(reviewText(note), anchorNames)}</p>}
    {!snippets.length && ending == null && note == null && <p>暂未生成可核对的总结。</p>}
  </div>;
}
