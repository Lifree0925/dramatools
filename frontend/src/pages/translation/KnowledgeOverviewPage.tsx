/** 知识库总览：仅展示已有知识库数据的项目（一键直出后自动出现），支持整体硬删除。 */

import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { BookOpen, ChevronRight, Loader2, Trash2 } from "lucide-react";
import { api } from "@/api/translation";
import { formatDateTime } from "@/lib/format";
import { confirmAction, toast } from "@/lib/translationFeedback";
import { PageShell } from "@/components/PageShell";
import { EmptyState } from "@/components/States";

interface OverviewItem {
  project_id: string;
  project_name: string;
  filename?: string | null;
  characters: number;
  terms: number;
  rules: number;
  storylines: number;
  updated_at: string | null;
}

export default function KnowledgeOverviewPage() {
  const qc = useQueryClient();
  const overview = useQuery({
    queryKey: ["translation", "knowledge-overview"],
    queryFn: () => api<{ items: OverviewItem[] }>("/knowledge/overview"),
    refetchInterval: 8000,
    // 短时间重访直接吃缓存，避免每次进入都触发一轮网络请求
    staleTime: 30_000,
  });

  const remove = useMutation({
    mutationFn: (projectId: string) =>
      api(`/projects/${projectId}/knowledge`, { method: "DELETE" }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["translation", "knowledge-overview"] });
      toast.success("知识库已删除");
    },
    onError: (err) => toast.error(`删除失败：${String(err)}`),
  });

  const items = overview.data?.items ?? [];

  return (
    <PageShell>
      <>
        {/* 只在首次加载（无缓存）时转圈；再次进入直接用缓存渲染，后台静默刷新 */}
        {overview.isPending && (
          <div className="flex min-h-[50vh] items-center justify-center text-(--color-muted)">
            <Loader2 size={22} className="animate-spin" />
          </div>
        )}
        {!overview.isPending && overview.isError && !overview.data && (
          <div className="flex min-h-[50vh] items-center justify-center text-center text-sm text-(--color-muted)">
            知识库加载失败
          </div>
        )}
        {!overview.isPending && !overview.isError && items.length === 0 && (
          <EmptyState icon={BookOpen} title="暂无知识库" />
        )}

        <div className={`mt-6 grid grid-cols-1 gap-4 xl:grid-cols-2 ${items.length > 0 ? "" : "hidden"}`}>
          {items.map((item) => (
            <Link
              key={item.project_id}
              to={`/translation/knowledge/${item.project_id}`}
              className="group relative rounded-2xl border border-(--color-border) bg-(--color-bg) p-5 transition-colors hover:border-(--color-text)"
            >
              <div className="flex items-center gap-2 pr-10">
                <BookOpen size={16} className="shrink-0 text-(--color-accent)" />
                <span className="truncate text-[15px] font-medium">{item.project_name}</span>
              </div>

              <div className="mt-4 flex flex-wrap items-center gap-x-6 gap-y-2 text-sm">
                {[
                  { n: item.characters, label: "角色" },
                  { n: item.storylines, label: "章节剧情" },
                  { n: item.terms, label: "术语" },
                ].map((s) => (
                  <span key={s.label} className="flex items-baseline gap-1.5">
                    <span className="font-medium">{s.n}</span>
                    <span className="text-xs text-(--color-muted)">{s.label}</span>
                  </span>
                ))}
                <span className="ml-auto flex items-center gap-1 text-xs text-(--color-muted) opacity-0 transition-opacity group-hover:opacity-100">
                  查看 <ChevronRight size={14} />
                </span>
              </div>

              {item.updated_at && (
                <p className="mt-3 text-[11px] text-(--color-muted)">
                  更新于 {formatDateTime(item.updated_at)}
                </p>
              )}

              <button
                type="button"
                onClick={async (e) => {
                  e.preventDefault();
                  e.stopPropagation();
                  const ok = await confirmAction(
                    "删除知识库？",
                    "将清空该项目的角色档案、术语表、章节剧情与人物状态，且不可恢复。项目、原文与译文不受影响。",
                    true,
                  );
                  if (ok) remove.mutate(item.project_id);
                }}
                title="删除知识库"
                className="absolute right-4 top-4 rounded-lg p-1.5 text-(--color-muted) opacity-0 transition-colors hover:bg-(--color-danger-soft) hover:text-(--color-danger) group-hover:opacity-100"
              >
                <Trash2 size={15} />
              </button>
            </Link>
          ))}
        </div>
      </>
    </PageShell>
  );
}
