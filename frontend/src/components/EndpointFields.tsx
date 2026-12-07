import { Field, SecretInput } from "./Field";
import { ModelPicker } from "./ModelPicker";
import { Input } from "@/components/ui/input";

export interface EndpointValue {
  baseUrl: string;
  apiKey: string;
  modelName: string;
}

interface EndpointFieldsProps {
  idPrefix: string;
  value: EndpointValue;
  onChange: (value: EndpointValue) => void;
  placeholders?: Partial<Record<keyof EndpointValue, string>>;
  apiKeyPlaceholder?: string;
  /** 当前 Base URL 下已保存过的模型名，并入模型下拉框 */
  modelOptions?: string[];
  /** 本次「获取模型」的结果，并入模型下拉框 */
  fetchedModels?: string[];
  onFetchModels?: () => void;
  fetchingModels?: boolean;
  fetchModelsError?: string | null;
  /** 删除当前选中的模型选项（已保存列表同步持久化由父级处理） */
  onDeleteModelOption?: (name: string) => void;
}

export function EndpointFields({
  idPrefix,
  value,
  onChange,
  placeholders,
  apiKeyPlaceholder = "输入或粘贴 API Key（只写不回显）",
  modelOptions = [],
  fetchedModels = [],
  onFetchModels,
  fetchingModels = false,
  fetchModelsError = null,
  onDeleteModelOption,
}: EndpointFieldsProps) {
  const options = Array.from(
    new Set([...fetchedModels, ...modelOptions, value.modelName.trim()].filter(Boolean)),
  );
  return (
    <div className="grid gap-4 sm:grid-cols-2">
      <div className="sm:col-span-2">
        <Field label="Base URL" htmlFor={`${idPrefix}-base-url`}>
          <Input
            id={`${idPrefix}-base-url`}
            value={value.baseUrl}
            onChange={(event) => onChange({ ...value, baseUrl: event.target.value })}
            placeholder={placeholders?.baseUrl ?? "https://open.bigmodel.cn/api/paas/v4"}
            autoComplete="url"
            spellCheck={false}
          />
        </Field>
      </div>
      <Field label="API Key" htmlFor={`${idPrefix}-api-key`}>
        <SecretInput
          id={`${idPrefix}-api-key`}
          value={value.apiKey}
          onChange={(event) => onChange({ ...value, apiKey: event.target.value })}
          placeholder={apiKeyPlaceholder}
          autoComplete="off"
          spellCheck={false}
        />
      </Field>
      <ModelPicker
        idPrefix={idPrefix}
        value={value.modelName}
        onChange={(modelName) => onChange({ ...value, modelName })}
        placeholder={placeholders?.modelName ?? "选择或输入模型名"}
        options={options}
        onFetch={onFetchModels}
        fetching={fetchingModels}
        fetchError={fetchModelsError}
        onDeleteOption={onDeleteModelOption}
      />
    </div>
  );
}
