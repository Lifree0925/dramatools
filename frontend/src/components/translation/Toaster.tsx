/** 翻译工作区消息渲染：Toast 通知与确认对话框（自包含，不复用拆解通知）。 */

import { AlertCircle, CheckCircle2, Info, X } from "lucide-react";
import { useConfirmStore, useToastStore } from "@/lib/translationFeedback";

const tone: Record<string, string> = {
  success: "border-(--color-success-border) bg-(--color-success-soft) text-(--color-success)",
  error: "border-(--color-danger-border) bg-(--color-danger-soft) text-(--color-danger)",
  info: "border-(--color-border) bg-(--color-panel) text-(--color-text)",
};

const icons = {
  success: CheckCircle2,
  error: AlertCircle,
  info: Info,
};

export default function Toaster() {
  const toasts = useToastStore((s) => s.toasts);
  const remove = useToastStore((s) => s.remove);
  const confirm = useConfirmStore();

  return (
    <>
      <div className="pointer-events-none fixed left-1/2 top-5 z-[60] flex w-96 max-w-[90vw] -translate-x-1/2 flex-col items-center gap-2">
        {toasts.map((t) => {
          const Icon = icons[t.type];
          return (
            <div
              key={t.id}
              className={`pointer-events-auto flex items-start gap-2 rounded-xl border px-3.5 py-2.5 text-sm shadow-lg ${tone[t.type]}`}
            >
              <Icon size={16} className="mt-0.5 shrink-0" />
              <span className="flex-1 break-words">{t.message}</span>
              <button
                type="button"
                onClick={() => remove(t.id)}
                className="shrink-0 rounded p-0.5 opacity-60 hover:opacity-100"
              >
                <X size={14} />
              </button>
            </div>
          );
        })}
      </div>

      {confirm.open && (
        <div
          className="fixed inset-0 z-[70] flex items-center justify-center bg-black/30 p-6"
          onClick={() => confirm.close(false)}
        >
          <div
            className="flex min-h-[180px] w-full max-w-sm flex-col rounded-2xl bg-(--color-surface) p-5 shadow-2xl"
            onClick={(e) => e.stopPropagation()}
          >
            <h3 className="text-base font-semibold">{confirm.title}</h3>
            {confirm.message && (
              <p className="mt-2 text-sm leading-6 text-(--color-muted)">{confirm.message}</p>
            )}
            <div className="mt-auto flex justify-end gap-2 pt-5">
              <button
                type="button"
                onClick={() => confirm.close(false)}
                className="rounded-lg border border-(--color-border) bg-(--color-surface) px-4 py-1.5 text-sm hover:bg-(--color-panel2)"
              >
                取消
              </button>
              <button
                type="button"
                onClick={() => confirm.close(true)}
                className={`rounded-lg px-4 py-1.5 text-sm ${
                  confirm.danger
                    ? "bg-(--color-danger-fill) text-(--color-on-danger) hover:bg-(--color-danger-fill-hover)"
                    : "bg-(--color-accent) text-(--color-on-accent) hover:bg-(--color-accent-hover)"
                }`}
              >
                确定
              </button>
            </div>
          </div>
        </div>
      )}
    </>
  );
}
