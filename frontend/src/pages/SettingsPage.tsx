/** 设置：行式入口 + 弹层面板；模型表单与保存契约保持不变。 */

import {
  useEffect,
  useId,
  useRef,
  useState,
  type Dispatch,
  type FormEvent,
  type ReactNode,
  type SetStateAction,
} from "react";
import { isTauri } from "@tauri-apps/api/core";
import { relaunch } from "@tauri-apps/plugin-process";
import { check, type Update } from "@tauri-apps/plugin-updater";
import {
  BookOpen,
  Check,
  ChevronDown,
  ChevronRight,
  Cpu,
  Pencil,
  Plus,
  RefreshCw,
  Save,
  Trash2,
  Wifi,
  X,
  type LucideIcon,
} from "lucide-react";
import {
  useModelSettings,
  useSaveModelSettings,
  useSetAssistModel,
  useUpdateModelOptions,
  type EndpointPayload,
  type EndpointSettings,
  type ModelSettings,
  type ModelSettingsPayload,
} from "../api/settings";
import {
  useCreateModelService,
  useDeleteModelService,
  useFetchModels,
  useModelServices,
  useSetDefaultModelService,
  useTestModelService,
  useUpdateModelService,
  type ModelService,
} from "../api/modelServices";
import { EndpointFields, type EndpointValue } from "../components/EndpointFields";
import { ModelPicker } from "../components/ModelPicker";
import { Field, SecretInput } from "../components/Field";
import { PageShell } from "../components/PageShell";
import { ErrorNotice, Spinner } from "../components/States";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Separator } from "@/components/ui/separator";
import { Switch } from "@/components/ui/switch";
import { errorMessage } from "../lib/format";
import { publishUpdateNotice } from "../lib/notifications";
import { APP_VERSION } from "../lib/version";
import { StorageSettings } from "../components/StorageSettings";

const SERVICE_PRESETS = [
  {
    id: "glm",
    label: "GLM（推荐）",
    baseUrl: "https://open.bigmodel.cn/api/paas/v4",
    model: "glm-5.3-flash",
  },
  {
    id: "deepseek",
    label: "DeepSeek",
    baseUrl: "https://api.deepseek.com",
    model: "deepseek-chat",
  },
  {
    id: "openai",
    label: "OpenAI",
    baseUrl: "https://api.openai.com/v1",
    model: "gpt-4o-mini",
  },
  {
    id: "ollama",
    label: "Ollama（本地）",
    baseUrl: "http://127.0.0.1:11434/v1",
    model: "qwen2.5:7b",
  },
  { id: "custom", label: "自定义", baseUrl: "", model: "" },
] as const;

const SELECT_CLASS =
  "h-8 rounded-lg border border-input bg-transparent px-2 text-sm outline-none focus-visible:border-ring focus-visible:ring-2 focus-visible:ring-ring/25";

type UpdateState =
  | { status: "idle" }
  | { status: "checking" }
  | { status: "latest" }
  | { status: "available"; version: string }
  | { status: "downloading"; version: string; percent?: number }
  | { status: "error"; message: string };

function updateStatusText(state: UpdateState): string | null {
  switch (state.status) {
    case "idle":
      return null;
    case "checking":
      return "正在检查更新…";
    case "latest":
      return "已是最新版本";
    case "available":
      return `发现新版本 v${state.version}`;
    case "downloading":
      return state.percent === undefined
        ? "正在下载…"
        : `正在下载 ${state.percent}%`;
    case "error":
      return state.message;
  }
}

const HELP_SECTIONS: { title: string; items: string[] }[] = [
  {
    title: "第一次使用",
    items: [
      "先在「视觉模型」填写 Base URL、API Key 与模型并保存；推荐 GLM-5.3-flash。",
      "在「工作台」新建项目，项目是视频、拆解任务与报告的归属单位。",
      "进入项目后点「导入」，通过链接、本地路径或上传文件添加视频。",
      "在项目页点「整剧拆解」，系统会自动完成预处理、L1–L4 分层拆解与报告渲染。",
      "拆解完成后到「报告审核」处理待复核项，通过后报告自动入库，可在爆款库检索。",
    ],
  },
  {
    title: "模型服务",
    items: [
      "支持 OpenAI 兼容接口，Base URL 填到版本路径，例如 https://api.openai.com/v1 或 https://open.bigmodel.cn/api/paas/v4。",
      "推荐 GLM-5.3-flash；模型从下拉框选择或输入自定义名称，可随时获取并删除。",
      "API Key 只保存在本机后端，读取接口仅返回是否已配置，不回显明文。",
      "Key 输入框留空保存表示沿用已配置 Key；更换服务商时重新填写即可。",
      "ASR 默认复用主服务商；GLM 的 audio 接口限 30 秒以内音频，长视频请单独配置 ASR 服务。",
    ],
  },
  {
    title: "项目与视频",
    items: [
      "单个项目最多 10 集，集号按导入顺序自动分配。",
      "导入支持粘贴链接、填写本地路径或上传文件三种方式。",
      "有项目才有视频：导入统一在项目页完成，工作台不再保留未归属视频。",
      "项目页可播放视频、查看集列表与项目锚点库。",
    ],
  },
  {
    title: "热播榜",
    items: [
      "数据来自 TikTok 官方 Short Dramas 美国榜，榜单和剧集缓存 7 天。",
      "在 Clash Verge 的“设置 → 端口设置”查看 HTTP 代理端口，通常是 7897。",
      "在热播榜右上角填写完整地址，例如 http://127.0.0.1:7897；点击“开始采集”时会保存代理并联网。",
      "代理留空并开始采集会清除已保存代理；系统不会自动读取 Windows 系统代理或环境变量。",
      "选集下载会按剧名自动创建项目，视频直接归入该项目并写入集号。",
      "封面会缓存到本地数据目录，封面签名过期也不影响列表与详情展示。",
    ],
  },
  {
    title: "拆解与审核",
    items: [
      "拆解按 L1 场景卡 → L2 集卡 → L3 弧卡 → L4 全剧卡逐层生成，结论可回溯到具体场景。",
      "L2–L4 与无风险的 L1 会自动预审通过；只有多角色、未知角色或文字冲突才需要人工复核。",
      "单角色且已知的审核项会自动通过，减少手工确认。",
      "打回时填写意见，提交审核后会按意见定点修复对应场景，不必整集重跑。",
      "锚点库支持改描述、换参照帧和新增角色；角色改名会在发布报告时同步替换。",
      "开启「锚点确认」后，每集锚点生成完会暂停，核对角色与参照帧后继续拆解。",
    ],
  },
  {
    title: "常见问题",
    items: [
      "模型超时：L2–L4 建议使用 glm-4.5-air；glm-5.3-flash 跑 L3 可能超时或结构漂移。",
      "ASR 未配置：无 CC 字幕时会走无台词降级路径，报告会标注来源缺失；需要逐句台词时请配置 ASR。",
      "报告不完整：到任务中心查看失败阶段，修复配置后点「重试」，会从失败节点继续而不会从头重跑。",
      "认证失败：确认 API Key 有效、Base URL 包含正确版本路径，并检查账号是否具备模型权限。",
    ],
  },
];

function fromEndpoint(endpoint: EndpointSettings | undefined): EndpointValue {
  return {
    baseUrl: endpoint?.base_url ?? "",
    apiKey: "",
    modelName: endpoint?.model_name ?? "",
  };
}

function toPayload(value: EndpointValue): EndpointPayload {
  return {
    base_url: value.baseUrl.trim(),
    api_key: value.apiKey,
    model_name: value.modelName.trim(),
  };
}

function keyPlaceholder(hasApiKey: boolean | undefined, emptyHint = "输入 API Key") {
  return hasApiKey ? "已配置，留空保持不变" : emptyHint;
}

function defaultModelValue(
  settings: ModelSettings,
  services: ModelService[],
): EndpointValue {
  const service = services.find((item) => item.is_default);
  if (service) {
    // 默认服务是主槽位的真实来源；Key 留空由后端沿用已同步的值
    return { baseUrl: service.base_url, apiKey: "", modelName: service.model_name };
  }
  return fromEndpoint(settings.default_model);
}

function buildPayload(
  defaultModel: EndpointValue,
  asr: EndpointValue,
  anchorReview: boolean,
): ModelSettingsPayload {
  // 分层覆盖由主/辅助模型槽独立提交，主表单只负责默认槽、ASR 与开关
  return {
    default_model: toPayload(defaultModel),
    asr: toPayload(asr),
    layer_overrides: {},
    anchor_review: anchorReview,
  };
}

/** 按已保存的 Base URL 反推服务预设；匹配不上时视为自定义。 */
function matchServicePreset(
  endpoint: Pick<EndpointSettings, "base_url" | "model_name">,
): string {
  const baseUrl = endpoint.base_url.trim().replace(/\/+$/, "");
  if (!baseUrl) return endpoint.model_name.trim() ? "custom" : "";
  const matched = SERVICE_PRESETS.find(
    (preset) => preset.id !== "custom" && preset.baseUrl === baseUrl,
  );
  return matched?.id ?? "custom";
}

/** 同一 Base URL（同一 Key）下已添加过的模型名，供模型名输入下拉切换。 */
function modelOptionsFor(
  options: Record<string, string[]> | undefined,
  baseUrl: string,
): string[] {
  const key = (baseUrl ?? "").trim().replace(/\/+$/, "");
  return options?.[key] ?? [];
}

/** 服务表单模型名下拉：已添加的模型名 + 当前 Base URL 的预设模型名。 */
function serviceModelOptions(
  options: Record<string, string[]> | undefined,
  baseUrl: string,
): string[] {
  const names = [...modelOptionsFor(options, baseUrl)];
  const normalized = (baseUrl ?? "").trim().replace(/\/+$/, "");
  const preset = SERVICE_PRESETS.find(
    (item) => item.id !== "custom" && item.baseUrl === normalized,
  );
  if (preset && !names.includes(preset.model)) {
    names.push(preset.model);
  }
  return names;
}

interface SettingsRowProps {
  icon: LucideIcon;
  title: string;
  subtitle: string;
  onClick: () => void;
  meta?: ReactNode;
}

function SettingsRow({ icon: Icon, title, subtitle, onClick, meta }: SettingsRowProps) {
  return (
    <button
      type="button"
      onClick={onClick}
      className="group flex w-full items-center gap-3 px-4 py-3.5 text-left transition-colors hover:bg-(--color-panel)/70 focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:ring-inset focus-visible:outline-none sm:px-5"
    >
      <span className="flex size-8 shrink-0 items-center justify-center rounded-lg bg-(--color-panel) text-(--color-muted) transition-colors group-hover:text-(--color-text)">
        <Icon size={17} aria-hidden="true" />
      </span>
      <span className="min-w-0 flex-1">
        <span className="block text-sm font-medium">{title}</span>
        <span className="mt-0.5 block text-[11px] text-(--color-muted)">{subtitle}</span>
      </span>
      {meta}
      <ChevronRight
        size={16}
        aria-hidden="true"
        className="shrink-0 text-(--color-muted) transition-transform duration-200 group-hover:translate-x-0.5"
      />
    </button>
  );
}

interface SettingsDialogProps {
  open: boolean;
  title: string;
  description: string;
  onOpenChange: (open: boolean) => void;
  children: ReactNode;
  footer?: ReactNode;
}

function SettingsDialog({
  open,
  title,
  description,
  onOpenChange,
  children,
  footer,
}: SettingsDialogProps) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        showCloseButton={false}
        className="max-h-[calc(100vh-2rem)] gap-0 overflow-hidden p-0 sm:max-w-2xl"
      >
        <div className="flex h-[600px] max-h-[calc(100vh-2rem)] w-full flex-col">
          <div className="flex shrink-0 items-center justify-between gap-3 border-b border-(--color-border) px-6 py-4">
            <div className="min-w-0">
              <DialogTitle className="text-base font-semibold">{title}</DialogTitle>
              <DialogDescription className="sr-only">{description}</DialogDescription>
            </div>
            <DialogClose asChild>
              <Button
                type="button"
                variant="ghost"
                size="icon-sm"
                aria-label="关闭"
                className="text-(--color-muted)"
              >
                <X size={18} aria-hidden="true" />
              </Button>
            </DialogClose>
          </div>
          <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-6 py-4">
            {children}
          </div>
          {footer !== undefined && (
            <div className="flex shrink-0 items-center justify-end gap-2 border-t border-(--color-border) px-6 py-3">
              {footer}
            </div>
          )}
        </div>
      </DialogContent>
    </Dialog>
  );
}

function HelpContent() {
  return (
    <div className="space-y-6">
      {HELP_SECTIONS.map((section) => (
        <section key={section.title}>
          <h3 className="text-sm font-semibold">{section.title}</h3>
          <ul className="mt-2 space-y-1.5">
            {section.items.map((item) => (
              <li
                key={item}
                className="flex gap-2 text-xs leading-5 text-(--color-muted)"
              >
                <span
                  aria-hidden="true"
                  className="mt-2 size-1 shrink-0 rounded-full bg-(--color-muted)"
                />
                <span>{item}</span>
              </li>
            ))}
          </ul>
        </section>
      ))}
    </div>
  );
}

function ModelSettingsLoading() {
  return (
    <div className="flex flex-col items-center justify-center gap-2 py-16 text-xs text-(--color-muted)">
      <Spinner size={18} />
      读取模型设置…
    </div>
  );
}

interface ModelSettingsFormProps {
  settings: ModelSettings;
  error?: string;
  onSubmit: (payload: ModelSettingsPayload) => void;
}

interface ServiceDraft {
  /** 视觉/文本列表归属，由新增入口决定；编辑时保持原值 */
  type: "vision" | "text";
  /** 快捷填充预设，仅作用于表单草稿，不落库 */
  preset: string;
  name: string;
  baseUrl: string;
  modelName: string;
  apiKey: string;
}

const EMPTY_SERVICE_DRAFT: ServiceDraft = {
  type: "text",
  preset: "",
  name: "",
  baseUrl: "",
  modelName: "",
  apiKey: "",
};

type Feedback = { kind: "success" | "error"; text: string } | null;

interface ServiceFormProps {
  draft: ServiceDraft;
  setDraft: Dispatch<SetStateAction<ServiceDraft>>;
  editingServiceId: number | null;
  error: string | null;
  pending: boolean;
  canSave: boolean;
  onSave: () => void;
  onClose: () => void;
  onFetchModels: () => void;
  onResetModels: () => void;
  fetchingModels: boolean;
  fetchedModels: string[];
  fetchModelsError: string | null;
  modelOptions: ModelSettings["model_options"];
  onDeleteModelOption: (name: string) => void;
}

function ServiceForm({
  draft,
  setDraft,
  editingServiceId,
  error,
  pending,
  canSave,
  onSave,
  onClose,
  onFetchModels,
  onResetModels,
  fetchingModels,
  fetchedModels,
  fetchModelsError,
  modelOptions,
  onDeleteModelOption,
}: ServiceFormProps) {
  const handlePreset = (id: string) => {
    setDraft((current) => ({ ...current, preset: id }));
    const preset = SERVICE_PRESETS.find((item) => item.id === id);
    // 自定义保留当前填写内容，其余预设直接覆盖 Base URL 与模型名
    if (!preset || preset.id === "custom") return;
    onResetModels();
    setDraft((current) => ({
      ...current,
      preset: id,
      baseUrl: preset.baseUrl,
      modelName: preset.model,
    }));
  };

  return (
    <div
      className="space-y-3 rounded-lg border border-(--color-border) p-3"
      onKeyDown={(event) => {
        // 服务表单嵌在设置总表单里，回车不能触发外层保存
        if (event.key === "Enter" && event.target instanceof HTMLInputElement) {
          event.preventDefault();
          onSave();
        }
      }}
    >
      <div className="grid gap-3 sm:grid-cols-2">
        <Field label="列表名" htmlFor="service-name">
          <Input
            id="service-name"
            value={draft.name}
            onChange={(event) =>
              setDraft({ ...draft, name: event.target.value })
            }
            placeholder="例如：智谱 GLM（视觉）"
            autoComplete="off"
          />
        </Field>
        <Field label="服务类型" htmlFor="service-type">
          <select
            id="service-type"
            value={draft.type}
            onChange={(event) =>
              setDraft({
                ...draft,
                type: event.target.value === "vision" ? "vision" : "text",
              })
            }
            className={`${SELECT_CLASS} w-full`}
          >
            <option value="vision">视觉模型</option>
            <option value="text">文本模型</option>
          </select>
        </Field>
      </div>

      <Field label="预设" htmlFor="service-preset">
        <select
          id="service-preset"
          value={draft.preset}
          onChange={(event) => handlePreset(event.target.value)}
          className={`${SELECT_CLASS} w-full`}
        >
          <option value="">选择预设</option>
          {SERVICE_PRESETS.map((preset) => (
            <option key={preset.id} value={preset.id}>
              {preset.label}
            </option>
          ))}
        </select>
      </Field>

      <div className="grid gap-3 sm:grid-cols-2">
        <div className="sm:col-span-2">
          <Field label="Base URL" htmlFor="service-base-url">
            <Input
              id="service-base-url"
              value={draft.baseUrl}
              onChange={(event) => {
                setDraft({ ...draft, baseUrl: event.target.value });
                // Base URL 变化后旧的模型列表不再对应当前服务
                onResetModels();
              }}
              placeholder="https://open.bigmodel.cn/api/paas/v4"
              autoComplete="url"
              spellCheck={false}
              className="font-mono"
            />
          </Field>
        </div>
        <ModelPicker
          key={draft.baseUrl}
          idPrefix="service-model"
          value={draft.modelName}
          onChange={(modelName) =>
            setDraft((current) => ({ ...current, modelName }))
          }
          options={[
            ...fetchedModels,
            ...serviceModelOptions(modelOptions, draft.baseUrl),
          ]}
          onFetch={onFetchModels}
          fetching={fetchingModels}
          fetchError={fetchModelsError}
          onDeleteOption={onDeleteModelOption}
        />
        <Field label="API Key" htmlFor="service-api-key">
          <SecretInput
            id="service-api-key"
            value={draft.apiKey}
            onChange={(event) =>
              setDraft({ ...draft, apiKey: event.target.value })
            }
            placeholder={
              editingServiceId === null ? "输入 API Key" : "留空不修改"
            }
            autoComplete="off"
            spellCheck={false}
          />
        </Field>
      </div>

      {error !== null && <ErrorNotice message={error} />}

      <div className="flex justify-end gap-2">
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={pending}
          onClick={onClose}
        >
          取消
        </Button>
        <Button
          type="button"
          size="sm"
          disabled={pending || !canSave}
          onClick={onSave}
        >
          {pending ? <Spinner /> : <Check />}
          {pending ? "测试中…" : "保存并测试"}
        </Button>
      </div>
    </div>
  );
}

interface ServiceItemProps {
  service: ModelService;
  testing: boolean;
  onTest: () => void;
  onEdit: () => void;
  onDelete: () => void;
}

function ServiceItem({
  service,
  testing,
  onTest,
  onEdit,
  onDelete,
}: ServiceItemProps) {
  return (
    <li className="rounded-lg border border-(--color-border) px-3 py-2.5">
      <div className="flex min-w-0 flex-wrap items-center gap-2">
        <span className="truncate text-sm font-medium">
          {service.display_name || service.model_name}
        </span>
        {service.is_default && <Badge variant="secondary">主模型</Badge>}
        <Badge
          variant="secondary"
          className={
            service.is_verified
              ? "text-(--color-success)"
              : "text-(--color-warning)"
          }
        >
          {service.is_verified ? "已验证" : "未验证"}
        </Badge>
        <div className="ml-auto flex shrink-0 items-center gap-1">
          <Button
            type="button"
            variant="outline"
            size="xs"
            disabled={testing}
            onClick={onTest}
          >
            {testing ? <Spinner size={12} /> : <Wifi />}
            {testing ? "测试中" : "测试"}
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            aria-label={`编辑 ${service.display_name || service.model_name}`}
            onClick={onEdit}
          >
            <Pencil />
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="xs"
            aria-label={`删除 ${service.display_name || service.model_name}`}
            className="text-(--color-muted) hover:bg-(--color-danger-soft) hover:text-(--color-danger)"
            onClick={onDelete}
          >
            <Trash2 />
            删除
          </Button>
        </div>
      </div>
      <p
        className="mt-1 truncate font-mono text-[11px] text-(--color-muted)"
        title={service.base_url}
      >
        {service.base_url} · {service.model_name}
      </p>
      {!service.is_verified && service.last_test_error && (
        <p className="mt-1 text-[11px] break-words text-(--color-warning)">
          {service.last_test_error}
        </p>
      )}
    </li>
  );
}

function ModelSettingsForm({ settings, error, onSubmit }: ModelSettingsFormProps) {
  const [asr, setAsr] = useState<EndpointValue>(() => fromEndpoint(settings.asr));
  const [anchorReview, setAnchorReview] = useState(settings.anchor_review);
  const [asrOpen, setAsrOpen] = useState(false);
  const [serviceFormOpen, setServiceFormOpen] = useState(false);
  const [editingServiceId, setEditingServiceId] = useState<number | null>(null);
  const [serviceDraft, setServiceDraft] =
    useState<ServiceDraft>(EMPTY_SERVICE_DRAFT);
  const [serviceFormError, setServiceFormError] = useState<string | null>(null);
  const [serviceModels, setServiceModels] = useState<string[]>([]);
  const [serviceModelsError, setServiceModelsError] = useState<string | null>(null);
  const [feedback, setFeedback] = useState<Feedback>(null);
  const [deleteTarget, setDeleteTarget] = useState<ModelService | null>(null);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const asrContentId = useId();
  const feedbackTimer = useRef<number | null>(null);

  const servicesQuery = useModelServices();
  const services = servicesQuery.data ?? [];
  const visionServices = services.filter((item) => item.service_type === "vision");
  const textServices = services.filter((item) => item.service_type === "text");

  // 主模型槽：选中项为默认服务；无默认服务但有旧三件套时显示手动配置
  const primaryService = services.find((item) => item.is_default) ?? null;
  const hasManualPrimary =
    primaryService === null &&
    (settings.default_model.base_url !== "" ||
      settings.default_model.model_name !== "");
  const primaryValue = primaryService
    ? String(primaryService.id)
    : hasManualPrimary
      ? "manual"
      : "";

  // 辅助模型槽：引用 L2 层服务；旧三件套形态显示为旧配置
  const assistLayer = settings.layer_overrides["L2"];
  const assistServiceId = assistLayer?.service_id ?? null;
  const hasManualAssist =
    assistServiceId === null &&
    assistLayer !== undefined &&
    (assistLayer.base_url !== "" || assistLayer.model_name !== "");
  const assistValue = assistServiceId
    ? String(assistServiceId)
    : hasManualAssist
      ? "manual"
      : "inherit";

  const createService = useCreateModelService();
  const updateService = useUpdateModelService();
  const testService = useTestModelService();
  const setDefaultService = useSetDefaultModelService();
  const removeService = useDeleteModelService();
  const fetchServiceModels = useFetchModels();
  const updateModelOptions = useUpdateModelOptions();
  const setAssistModel = useSetAssistModel();

  const resetServiceModels = () => {
    setServiceModels([]);
    setServiceModelsError(null);
  };

  const normalizeModels = (models: string[]) =>
    Array.from(new Set(models.map((name) => name.trim()).filter(Boolean)));

  const showFeedback = (kind: "success" | "error", text: string) => {
    setFeedback({ kind, text });
    if (feedbackTimer.current !== null) {
      window.clearTimeout(feedbackTimer.current);
    }
    feedbackTimer.current = window.setTimeout(() => {
      setFeedback(null);
      feedbackTimer.current = null;
    }, 4000);
  };

  useEffect(() => {
    return () => {
      if (feedbackTimer.current !== null) {
        window.clearTimeout(feedbackTimer.current);
      }
    };
  }, []);

  const handleSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    onSubmit(
      buildPayload(defaultModelValue(settings, services), asr, anchorReview),
    );
  };

  const openCreateService = (type: "vision" | "text") => {
    setEditingServiceId(null);
    setServiceDraft({ ...EMPTY_SERVICE_DRAFT, type });
    setServiceFormError(null);
    resetServiceModels();
    setServiceFormOpen(true);
  };

  const openEditService = (service: ModelService) => {
    setEditingServiceId(service.id);
    setServiceDraft({
      type: service.service_type === "vision" ? "vision" : "text",
      preset: matchServicePreset(service),
      name: service.display_name ?? "",
      baseUrl: service.base_url,
      modelName: service.model_name,
      apiKey: "",
    });
    setServiceFormError(null);
    resetServiceModels();
    setServiceFormOpen(true);
  };

  const closeServiceForm = () => {
    setEditingServiceId(null);
    setServiceDraft({ ...EMPTY_SERVICE_DRAFT });
    setServiceFormError(null);
    resetServiceModels();
    setServiceFormOpen(false);
  };

  const handleFetchServiceModels = () => {
    const baseUrl = serviceDraft.baseUrl.trim();
    if (!baseUrl) {
      setServiceModelsError("请先填写 Base URL");
      return;
    }
    setServiceModelsError(null);
    fetchServiceModels.mutate(
      {
        base_url: baseUrl,
        api_key: serviceDraft.apiKey.trim() || undefined,
        service_id: editingServiceId ?? undefined,
      },
      {
        onSuccess: (result) => {
          if (!result.ok) {
            setServiceModelsError(result.error ?? "获取模型失败");
            return;
          }
          const models = normalizeModels(result.models);
          setServiceModels(models);
          if (models.length === 0) setServiceModelsError("未返回可用模型");
          // 尚未选择模型时直接选中第一个获取结果
          if (models.length > 0) {
            setServiceDraft((current) =>
              current.modelName.trim() === ""
                ? { ...current, modelName: models[0] }
                : current,
            );
          }
        },
        onError: (error) => setServiceModelsError(errorMessage(error)),
      },
    );
  };

  const handleSelectPrimary = (value: string) => {
    // manual 表示旧三件套配置，保持不变；空值为未选择占位
    if (value === "manual" || value === "") return;
    setDefaultService.mutate(Number(value), {
      onSuccess: () =>
        showFeedback("success", "已切换主模型"),
      onError: (selectError) =>
        showFeedback("error", errorMessage(selectError)),
    });
  };

  const handleSelectAssist = (value: string) => {
    if (value === "manual") return;
    setAssistModel.mutate(
      { service_id: value === "inherit" ? null : Number(value) },
      {
        onSuccess: () =>
          showFeedback(
            "success",
            value === "inherit" ? "辅助模型沿用主模型" : "已切换辅助模型",
          ),
        onError: (selectError) =>
          showFeedback("error", errorMessage(selectError)),
      },
    );
  };

  /** 模型下拉框删除选项：本地列表立即移除，已保存分组同步到后端。 */
  const persistModelOptions = (baseUrl: string, names: string[]) => {
    if (!baseUrl) return;
    updateModelOptions.mutate(
      { base_url: baseUrl, names },
      {
        onError: (optionError) => showFeedback("error", errorMessage(optionError)),
      },
    );
  };

  const handleDeleteServiceModel = (name: string) => {
    setServiceModels((current) => current.filter((item) => item !== name));
    const baseUrl = serviceDraft.baseUrl.trim().replace(/\/+$/, "");
    persistModelOptions(
      baseUrl,
      modelOptionsFor(settings.model_options, baseUrl).filter(
        (item) => item !== name,
      ),
    );
  };

  const handleDeleteAsrModel = (name: string) => {
    const baseUrl = asr.baseUrl.trim().replace(/\/+$/, "");
    persistModelOptions(
      baseUrl,
      modelOptionsFor(settings.model_options, baseUrl).filter(
        (item) => item !== name,
      ),
    );
  };

  const handleSaveService = () => {
    const baseUrl = serviceDraft.baseUrl.trim();
    const modelName = serviceDraft.modelName.trim();
    const apiKey = serviceDraft.apiKey.trim();
    if (!baseUrl) {
      setServiceFormError("请填写 Base URL");
      return;
    }
    if (!modelName) {
      setServiceFormError("请填写模型名");
      return;
    }
    if (editingServiceId === null && !apiKey) {
      setServiceFormError("请填写 API Key");
      return;
    }
    setServiceFormError(null);

    if (editingServiceId === null) {
      createService.mutate(
        {
          display_name: serviceDraft.name.trim(),
          service_type: serviceDraft.type,
          base_url: baseUrl,
          api_key: apiKey,
          model_name: modelName,
        },
        {
          onSuccess: (result) => {
            if (!result.ok) {
              setServiceFormError(result.error ?? "连接失败");
              return;
            }
            closeServiceForm();
            showFeedback("success", "连接成功，已保存");
          },
          onError: (saveError) =>
            setServiceFormError(errorMessage(saveError)),
        },
      );
      return;
    }

    updateService.mutate(
      {
        id: editingServiceId,
        payload: {
          display_name: serviceDraft.name.trim(),
          service_type: serviceDraft.type,
          base_url: baseUrl,
          model_name: modelName,
          api_key: apiKey || undefined,
        },
      },
      {
        onSuccess: (result) => {
          if (!result.ok) {
            setServiceFormError(result.error ?? "保存失败");
            return;
          }
          closeServiceForm();
          if (result.verified) {
            showFeedback("success", "已保存，连接验证通过");
          } else {
            showFeedback(
              "error",
              `已保存，但连接失败：${result.error ?? "请检查配置"}`,
            );
          }
        },
        onError: (saveError) =>
          setServiceFormError(errorMessage(saveError)),
      },
    );
  };

  const handleTestService = (service: ModelService) => {
    testService.mutate(service.id, {
      onSuccess: (result) => {
        if (result.ok) {
          showFeedback("success", `连接成功 · ${result.latency_ms ?? 0} ms`);
          return;
        }
        showFeedback("error", result.error ?? "连接失败");
      },
      onError: (testError) =>
        showFeedback("error", errorMessage(testError)),
    });
  };

  const requestDelete = (service: ModelService) => {
    setDeleteError(null);
    setDeleteTarget(service);
  };

  const confirmDelete = () => {
    const target = deleteTarget;
    if (target === null) return;
    removeService.mutate(target.id, {
      onSuccess: () => {
        setDeleteTarget(null);
        showFeedback("success", "已删除模型服务");
      },
      onError: (removeError) => setDeleteError(errorMessage(removeError)),
    });
  };

  const serviceFormPending = createService.isPending || updateService.isPending;
  const canSaveService =
    serviceDraft.baseUrl.trim() !== "" &&
    serviceDraft.modelName.trim() !== "" &&
    (editingServiceId !== null || serviceDraft.apiKey.trim() !== "");

  return (
    <form id="model-settings-form" onSubmit={handleSubmit} className="space-y-4">
      {error !== undefined && <ErrorNotice message={error} />}

      <section className="space-y-3">
        <h3 className="text-sm font-medium">模型选择槽</h3>

        {feedback !== null && (
          <p
            role={feedback.kind === "error" ? "alert" : "status"}
            className={`text-[11px] break-words ${
              feedback.kind === "error"
                ? "text-(--color-danger)"
                : "text-(--color-success)"
            }`}
          >
            {feedback.text}
          </p>
        )}

        <div className="space-y-2 rounded-lg border border-(--color-border) p-3">
          <div className="flex min-w-0 flex-wrap items-center gap-2">
            <span className="shrink-0 text-sm font-medium">主模型</span>
            <Badge variant="secondary">拆解 L1 · 翻译</Badge>
            <div className="ml-auto flex min-w-0 shrink-0 items-center gap-2">
              <select
                aria-label="选择主模型"
                value={primaryValue}
                onChange={(event) => handleSelectPrimary(event.target.value)}
                disabled={services.length === 0 && !hasManualPrimary}
                className={SELECT_CLASS}
              >
                {services.length === 0 && !hasManualPrimary && (
                  <option value="">模型库为空</option>
                )}
                {hasManualPrimary && (
                  <option value="manual">
                    手动配置 ·{" "}
                    {settings.default_model.model_name ||
                      settings.default_model.base_url}
                  </option>
                )}
                {services.map((service) => (
                  <option key={service.id} value={service.id}>
                    {service.display_name || service.model_name}
                    {service.service_type === "vision"
                      ? "（视觉）"
                      : "（文本）"}
                  </option>
                ))}
              </select>
            </div>
          </div>
        </div>

        <div className="space-y-2 rounded-lg border border-(--color-border) p-3">
          <div className="flex min-w-0 flex-wrap items-center gap-2">
            <span className="shrink-0 text-sm font-medium">辅助模型</span>
            <Badge variant="secondary">拆解 L2–L4 · 翻译审核</Badge>
            <div className="ml-auto flex min-w-0 shrink-0 items-center gap-2">
              <select
                aria-label="选择辅助模型"
                value={assistValue}
                onChange={(event) => handleSelectAssist(event.target.value)}
                disabled={setAssistModel.isPending}
                className={SELECT_CLASS}
              >
                <option value="inherit">沿用主模型</option>
                {hasManualAssist && assistLayer !== undefined && (
                  <option value="manual">
                    手动配置 ·{" "}
                    {assistLayer.model_name || assistLayer.base_url}
                  </option>
                )}
                {services.map((service) => (
                  <option key={service.id} value={service.id}>
                    {service.display_name || service.model_name}
                    {service.service_type === "vision"
                      ? "（视觉）"
                      : "（文本）"}
                  </option>
                ))}
              </select>
            </div>
          </div>
        </div>
      </section>

      <Separator />

      <section className="space-y-3">
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <h3 className="text-sm font-medium">视觉模型</h3>
            <Badge variant="secondary">模型库</Badge>
          </div>
          <Button
            type="button"
            variant="outline"
            size="xs"
            onClick={() => openCreateService("vision")}
          >
            <Plus />
            新增
          </Button>
        </div>

        {serviceFormOpen && serviceDraft.type === "vision" && (
          <ServiceForm
            draft={serviceDraft}
            setDraft={setServiceDraft}
            editingServiceId={editingServiceId}
            error={serviceFormError}
            pending={serviceFormPending}
            canSave={canSaveService}
            onSave={handleSaveService}
            onClose={closeServiceForm}
            onFetchModels={handleFetchServiceModels}
            onResetModels={resetServiceModels}
            fetchingModels={fetchServiceModels.isPending}
            fetchedModels={serviceModels}
            fetchModelsError={serviceModelsError}
            modelOptions={settings.model_options}
            onDeleteModelOption={handleDeleteServiceModel}
          />
        )}

        {servicesQuery.isError ? (
          <ErrorNotice
            message={errorMessage(servicesQuery.error)}
            onRetry={() => void servicesQuery.refetch()}
          />
        ) : servicesQuery.isLoading ? (
          <div className="flex items-center gap-2 text-xs text-(--color-muted)">
            <Spinner size={14} />
            读取模型服务…
          </div>
        ) : visionServices.length === 0 ? (
          <p className="text-xs text-(--color-muted)">暂无视觉模型服务</p>
        ) : (
          <ul className="space-y-2">
            {visionServices.map((service) => (
              <ServiceItem
                key={service.id}
                service={service}
                testing={
                  testService.isPending && testService.variables === service.id
                }
                onTest={() => handleTestService(service)}
                onEdit={() => openEditService(service)}
                onDelete={() => requestDelete(service)}
              />
            ))}
          </ul>
        )}
      </section>

      <Separator />

      <section className="space-y-3">
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <h3 className="text-sm font-medium">文本模型</h3>
            <Badge variant="secondary">模型库</Badge>
          </div>
          <Button
            type="button"
            variant="outline"
            size="xs"
            onClick={() => openCreateService("text")}
          >
            <Plus />
            新增
          </Button>
        </div>

        {serviceFormOpen && serviceDraft.type === "text" && (
          <ServiceForm
            draft={serviceDraft}
            setDraft={setServiceDraft}
            editingServiceId={editingServiceId}
            error={serviceFormError}
            pending={serviceFormPending}
            canSave={canSaveService}
            onSave={handleSaveService}
            onClose={closeServiceForm}
            onFetchModels={handleFetchServiceModels}
            onResetModels={resetServiceModels}
            fetchingModels={fetchServiceModels.isPending}
            fetchedModels={serviceModels}
            fetchModelsError={serviceModelsError}
            modelOptions={settings.model_options}
            onDeleteModelOption={handleDeleteServiceModel}
          />
        )}

        {servicesQuery.isError ? (
          <ErrorNotice
            message={errorMessage(servicesQuery.error)}
            onRetry={() => void servicesQuery.refetch()}
          />
        ) : servicesQuery.isLoading ? (
          <div className="flex items-center gap-2 text-xs text-(--color-muted)">
            <Spinner size={14} />
            读取模型服务…
          </div>
        ) : textServices.length === 0 ? (
          <p className="text-xs text-(--color-muted)">暂无文本模型服务</p>
        ) : (
          <ul className="space-y-2">
            {textServices.map((service) => (
              <ServiceItem
                key={service.id}
                service={service}
                testing={
                  testService.isPending && testService.variables === service.id
                }
                onTest={() => handleTestService(service)}
                onEdit={() => openEditService(service)}
                onDelete={() => requestDelete(service)}
              />
            ))}
          </ul>
        )}
      </section>

      <Separator />

      <Separator />

      <section className="space-y-3">
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <h3 className="text-sm font-medium">ASR 服务</h3>
            <Badge
              variant="secondary"
              className={
                settings.asr.has_api_key
                  ? "text-(--color-success)"
                  : "text-(--color-muted)"
              }
            >
              {settings.asr.has_api_key ? "已配置 Key" : "默认复用主服务商"}
            </Badge>
          </div>
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            onClick={() => setAsrOpen((value) => !value)}
            aria-expanded={asrOpen}
            aria-controls={asrContentId}
            aria-label={asrOpen ? "收起 ASR 服务设置" : "展开 ASR 服务设置"}
            className="text-(--color-muted)"
          >
            <ChevronDown
              className={`transition-transform ${asrOpen ? "rotate-180" : ""}`}
            />
          </Button>
        </div>
        {asrOpen && (
          <div id={asrContentId}>
            <EndpointFields
              idPrefix="asr"
              value={asr}
              onChange={setAsr}
              placeholders={{
                baseUrl: "留空复用主服务商",
                modelName: "留空复用主服务商",
              }}
              apiKeyPlaceholder={keyPlaceholder(
                settings.asr.has_api_key,
                "留空复用主服务商",
              )}
              modelOptions={modelOptionsFor(
                settings.model_options,
                asr.baseUrl,
              )}
              onDeleteModelOption={handleDeleteAsrModel}
            />
          </div>
        )}
      </section>

      <Separator />

      <section className="flex items-center justify-between gap-3">
        <div className="flex items-baseline gap-2">
          <span className="text-sm font-medium">锚点确认</span>
          <span className="text-xs text-(--color-muted)">生成锚点后暂停</span>
        </div>
        <Switch
          checked={anchorReview}
          onCheckedChange={setAnchorReview}
          aria-label="锚点确认"
        />
      </section>

      <Dialog
        open={deleteTarget !== null}
        onOpenChange={(open) => {
          if (!open) {
            setDeleteTarget(null);
            setDeleteError(null);
          }
        }}
      >
        <DialogContent showCloseButton={false} className="sm:max-w-sm">
          <DialogTitle>删除模型服务</DialogTitle>
          <DialogDescription>
            确定删除「{deleteTarget?.model_name}」？引用该服务的分层覆盖会回落主模型。
            {deleteTarget?.is_default &&
              " 它是当前主模型，删除后主模型将自动转移给其他服务；没有其他服务时回到未配置。"}
          </DialogDescription>
          {deleteError !== null && <ErrorNotice message={deleteError} />}
          <div className="flex justify-end gap-2">
            <Button
              type="button"
              variant="outline"
              onClick={() => setDeleteTarget(null)}
            >
              取消
            </Button>
            <Button
              type="button"
              variant="destructive"
              disabled={removeService.isPending}
              onClick={confirmDelete}
            >
              {removeService.isPending ? <Spinner /> : <Trash2 />}
              删除
            </Button>
          </div>
        </DialogContent>
      </Dialog>

    </form>
  );
}

export default function SettingsPage() {
  const settingsQuery = useModelSettings();
  const saveMutation = useSaveModelSettings();
  const settings = settingsQuery.data;

  const [activePanel, setActivePanel] = useState<"help" | "models" | null>(null);
  const [saved, setSaved] = useState(false);
  const [updateState, setUpdateState] = useState<UpdateState>({ status: "idle" });
  const updateRef = useRef<Update | null>(null);
  const savedTimer = useRef<number | null>(null);

  useEffect(() => {
    return () => {
      if (savedTimer.current !== null) window.clearTimeout(savedTimer.current);
    };
  }, []);

  const openPanel = (panel: "help" | "models") => {
    if (panel === "models") saveMutation.reset();
    setActivePanel(panel);
  };

  const closePanel = () => {
    setActivePanel(null);
  };

  const handleSave = (payload: ModelSettingsPayload) => {
    setSaved(false);
    saveMutation.mutate(payload, {
      onSuccess: () => {
        setActivePanel(null);
        setSaved(true);
        if (savedTimer.current !== null) window.clearTimeout(savedTimer.current);
        savedTimer.current = window.setTimeout(() => setSaved(false), 2000);
      },
    });
  };

  const checkForUpdate = async () => {
    if (!isTauri()) {
      setUpdateState({ status: "error", message: "仅桌面版支持在线更新" });
      return;
    }
    setUpdateState({ status: "checking" });
    try {
      const update = await check();
      if (update === null) {
        setUpdateState({ status: "latest" });
        return;
      }
      updateRef.current = update;
      setUpdateState({ status: "available", version: update.version });
      publishUpdateNotice({ version: update.version, notes: update.body });
    } catch (error) {
      setUpdateState({ status: "error", message: errorMessage(error) });
    }
  };

  const installUpdate = async (version: string) => {
    const update = updateRef.current;
    if (update === null) {
      setUpdateState({ status: "error", message: "更新信息已失效，请重新检查" });
      return;
    }
    setUpdateState({ status: "downloading", version });
    let contentLength = 0;
    let downloaded = 0;
    try {
      await update.downloadAndInstall((event) => {
        if (event.event === "Started") {
          contentLength = event.data.contentLength ?? 0;
        } else if (event.event === "Progress") {
          downloaded += event.data.chunkLength;
          if (contentLength > 0) {
            setUpdateState({
              status: "downloading",
              version,
              percent: Math.min(
                100,
                Math.round((downloaded / contentLength) * 100),
              ),
            });
          }
        }
      });
      await relaunch();
    } catch (error) {
      setUpdateState({ status: "error", message: errorMessage(error) });
    }
  };

  const handleUpdateClick = () => {
    if (updateState.status === "available") {
      void installUpdate(updateState.version);
      return;
    }
    void checkForUpdate();
  };

  const updateStatus = updateStatusText(updateState);

  const modelConfigured = settings?.default_model.has_api_key ?? false;
  const modelStatus = settingsQuery.isError
    ? "读取失败"
    : settings === undefined
      ? "读取中…"
      : modelConfigured
        ? "已配置"
        : "未配置";

  return (
    <PageShell
      title="设置"
      description="模型服务、数据位置与更新"
      actions={
        saved ? (
          <span
            role="status"
            className="flex items-center gap-1 text-xs text-(--color-success)"
          >
            <Check size={14} aria-hidden="true" />
            已保存
          </span>
        ) : undefined
      }
    >
      <div className="mx-auto w-full max-w-3xl">
        <Card className="gap-0 p-0">
          <SettingsRow
            icon={BookOpen}
            title="使用说明"
            subtitle="从导入视频到报告入库"
            onClick={() => openPanel("help")}
          />
          <Separator />
          <SettingsRow
            icon={Cpu}
            title="模型服务"
            subtitle="模型、Base URL 与 API Key"
            onClick={() => openPanel("models")}
            meta={
              <span
                className={`flex shrink-0 items-center gap-1.5 text-xs ${
                  modelConfigured ? "text-(--color-success)" : "text-(--color-muted)"
                }`}
              >
                {settings !== undefined && !settingsQuery.isError && (
                  <span
                    aria-hidden="true"
                    className="size-1.5 rounded-full bg-current"
                  />
                )}
                {modelStatus}
              </span>
            }
          />
          <Separator />

          <StorageSettings />

          <Separator />

          <div className="flex w-full items-center gap-3 px-4 py-3.5 sm:px-5">
            <span className="flex size-8 shrink-0 items-center justify-center rounded-lg bg-(--color-panel) text-(--color-muted)">
              <RefreshCw size={17} aria-hidden="true" />
            </span>
            <span className="min-w-0 flex-1">
              <span className="block text-sm font-medium">软件更新</span>
              <span className="mt-0.5 block text-[11px] text-(--color-muted)">
                版本与更新检查
              </span>
            </span>
            <div className="flex shrink-0 flex-col items-end gap-1">
              <div className="flex items-center gap-2">
                <span className="font-mono text-xs text-(--color-muted)">
                  v{APP_VERSION}
                </span>
                <Button
                  type="button"
                  variant="outline"
                  size="xs"
                  onClick={handleUpdateClick}
                  disabled={
                    updateState.status === "checking" ||
                    updateState.status === "downloading"
                  }
                >
                  {updateState.status === "checking"
                    ? "检查中…"
                    : updateState.status === "downloading"
                      ? "更新中…"
                      : updateState.status === "available"
                        ? `更新到 v${updateState.version}`
                        : "检查更新"}
                </Button>
              </div>
              {updateStatus !== null && (
                <span
                  role="status"
                  className={`text-[11px] ${
                    updateState.status === "error"
                      ? "text-(--color-danger)"
                      : updateState.status === "latest"
                        ? "text-(--color-success)"
                        : "text-(--color-muted)"
                  }`}
                >
                  {updateStatus}
                </span>
              )}
            </div>
          </div>
        </Card>
      </div>

      <SettingsDialog
        open={activePanel === "help"}
        title="使用说明"
        description="DramaTools 使用流程与常见问题"
        onOpenChange={(open) => {
          if (!open) closePanel();
        }}
      >
        <HelpContent />
      </SettingsDialog>

      <SettingsDialog
        open={activePanel === "models"}
        title="模型服务"
        description="配置视觉模型、文本模型与 ASR 服务"
        onOpenChange={(open) => {
          if (!open) closePanel();
        }}
        footer={
          <>
            <Button
              type="button"
              variant="outline"
              disabled={saveMutation.isPending}
              onClick={closePanel}
            >
              取消
            </Button>
            <Button
              type="submit"
              form="model-settings-form"
              disabled={settings === undefined || saveMutation.isPending}
            >
              {saveMutation.isPending ? <Spinner /> : <Save />}
              {saveMutation.isPending ? "保存中…" : "保存"}
            </Button>
          </>
        }
      >
        {settings !== undefined ? (
          <ModelSettingsForm
            settings={settings}
            error={
              saveMutation.isError ? errorMessage(saveMutation.error) : undefined
            }
            onSubmit={handleSave}
          />
        ) : settingsQuery.isError ? (
          <ErrorNotice
            message={errorMessage(settingsQuery.error)}
            onRetry={() => void settingsQuery.refetch()}
          />
        ) : (
          <ModelSettingsLoading />
        )}
      </SettingsDialog>
    </PageShell>
  );
}
