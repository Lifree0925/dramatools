import { Field, SecretInput } from "./Field";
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
  /** 当前 Base URL 下已添加过的模型名，作为模型名下拉的可选项 */
  modelOptions?: string[];
}

export function EndpointFields({
  idPrefix,
  value,
  onChange,
  placeholders,
  apiKeyPlaceholder = "输入或粘贴 API Key（只写不回显）",
  modelOptions = [],
}: EndpointFieldsProps) {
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
      <Field label="模型名" htmlFor={`${idPrefix}-model-name`}>
        <Input
          id={`${idPrefix}-model-name`}
          value={value.modelName}
          onChange={(event) => onChange({ ...value, modelName: event.target.value })}
          placeholder={placeholders?.modelName ?? "GLM-5.3-Flash"}
          autoComplete="off"
          spellCheck={false}
          list={`${idPrefix}-model-options`}
        />
        {modelOptions.length > 0 && (
          <datalist id={`${idPrefix}-model-options`}>
            {modelOptions.map((name) => (
              <option key={name} value={name} />
            ))}
          </datalist>
        )}
      </Field>
    </div>
  );
}
