import { useState } from "react";
import { RefreshCw, X } from "lucide-react";
import { Field } from "./Field";
import { Spinner } from "./States";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";

const CUSTOM_VALUE = "__custom__";

const SELECT_CLASS =
  "h-8 flex-1 min-w-0 rounded-lg border border-input bg-transparent px-2 text-sm outline-none focus-visible:border-ring focus-visible:ring-2 focus-visible:ring-ring/25";

interface ModelPickerProps {
  idPrefix: string;
  value: string;
  onChange: (name: string) => void;
  /** 下拉框可选项（已获取 + 已保存）；当前值不在列表中时自动切换为自定义输入 */
  options?: string[];
  placeholder?: string;
  /** 传入后显示「获取模型」按钮；获取结果由父级并入 options */
  onFetch?: () => void;
  fetching?: boolean;
  fetchError?: string | null;
  /** 删除当前选中的可选项；父级负责从 options 与持久化列表中移除 */
  onDeleteOption?: (name: string) => void;
}

/** 模型选择：下拉框展示已获取/已保存的模型，可删除选项，也允许输入自定义名称。 */
export function ModelPicker({
  idPrefix,
  value,
  onChange,
  options = [],
  placeholder = "选择或输入模型名",
  onFetch,
  fetching = false,
  fetchError = null,
  onDeleteOption,
}: ModelPickerProps) {
  const [pickedCustom, setPickedCustom] = useState(false);
  const trimmed = value.trim();
  const listed = Array.from(new Set(options.map((name) => name.trim()).filter(Boolean)));
  const listedHasValue = listed.includes(trimmed);
  // 值不在列表中时用输入框承接（含「自定义…」入口）；获取模型自动回填后回落为下拉框
  const usingCustom =
    (trimmed !== "" && !listedHasValue) || (pickedCustom && trimmed === "");

  return (
    <Field label="模型" htmlFor={`${idPrefix}-model`}>
      <div className="flex items-center gap-2">
        {usingCustom ? (
          <Input
            id={`${idPrefix}-model`}
            value={value}
            onChange={(event) => onChange(event.target.value)}
            placeholder={placeholder}
            autoComplete="off"
            spellCheck={false}
            className="min-w-0 flex-1"
          />
        ) : (
          <select
            id={`${idPrefix}-model`}
            value={trimmed}
            onChange={(event) => {
              const next = event.target.value;
              if (next === CUSTOM_VALUE) {
                // 进入自定义输入：清空当前值，避免选中项与输入框语义冲突
                setPickedCustom(true);
                onChange("");
                return;
              }
              setPickedCustom(false);
              onChange(next);
            }}
            className={SELECT_CLASS}
          >
            {trimmed === "" && <option value="">{placeholder}</option>}
            {listed.map((name) => (
              <option key={name} value={name}>
                {name}
              </option>
            ))}
            <option value={CUSTOM_VALUE}>自定义…</option>
          </select>
        )}
        {onFetch !== undefined && (
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="shrink-0"
            disabled={fetching}
            onClick={onFetch}
          >
            {fetching ? <Spinner size={12} /> : <RefreshCw size={12} />}
            获取模型
          </Button>
        )}
        {onDeleteOption !== undefined && !usingCustom && trimmed !== "" && (
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            className="shrink-0 text-(--color-muted) hover:bg-(--color-danger-soft) hover:text-(--color-danger)"
            aria-label={`删除模型 ${trimmed}`}
            title="删除该模型"
            onClick={() => onDeleteOption(trimmed)}
          >
            <X />
          </Button>
        )}
      </div>
      {fetchError !== null && (
        <p role="alert" className="mt-1 text-[11px] break-words text-(--color-danger)">
          {fetchError}
        </p>
      )}
    </Field>
  );
}
