/** 设置：行式入口 + 弹层面板；模型表单与保存契约保持不变。 */

import {
  useEffect,
  useId,
  useRef,
  useState,
  type FormEvent,
  type ReactNode,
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

const TEXT_LAYER_KEYS = ["L2", "L3", "L4"] as const;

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
      "先在「模型服务」填写 Base URL、API Key 与模型名并保存；推荐 GLM-5.3-flash。",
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
      "推荐 GLM-5.3-flash；模型名可以直接填写，也可以从预设下拉中选择。",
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

interface LayerDrafts {
  visual: string;
  text: string;
}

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

/** 层下拉值：服务引用用 id 字符串，旧三件套保留原模型名。 */
function layerSelection(endpoint: EndpointSettings | undefined): string {
  if (endpoint?.service_id != null) return String(endpoint.service_id);
  return endpoint?.model_name ?? "";
}

function layerDrafts(settings: ModelSettings): LayerDrafts {
  const { L1, L2, L3, L4 } = settings.layer_overrides;
  return {
    visual: layerSelection(L1),
    // 历史配置可能只写过 L3/L4，按 L2→L3→L4 取首个非空值，避免文本槽位显示为空
    text:
      layerSelection(L2) ||
      layerSelection(L3) ||
      layerSelection(L4) ||
      "",
  };
}

function findService(
  services: ModelService[],
  value: string,
): ModelService | undefined {
  return services.find((service) => String(service.id) === value);
}

/** 旧三件套路径：Base URL 沿用该层已保存值，Key 留空由后端沿用。 */
function legacyLayerOverride(
  settings: ModelSettings,
  modelName: string,
  saved: EndpointSettings | undefined,
): EndpointPayload {
  return {
    base_url: saved?.base_url ?? settings.default_model.base_url,
    api_key: "",
    model_name: modelName,
  };
}

function serviceLayerOverride(serviceId: number): EndpointPayload {
  // service_id 形态下后端会丢弃其余三件套字段，这里留空避免双源漂移
  return {
    base_url: "",
    api_key: "",
    model_name: "",
    service_id: serviceId,
  };
}

/** 服务列表未加载时仍能凭已保存的 service_id 认出服务引用。 */
function referencedServiceId(
  value: string,
  saved: (EndpointSettings | undefined)[],
): number | null {
  const matched = saved.find(
    (endpoint) =>
      endpoint?.service_id != null && String(endpoint.service_id) === value,
  );
  return matched?.service_id ?? null;
}

function buildLayerOverrides(
  settings: ModelSettings,
  services: ModelService[],
  drafts: LayerDrafts,
): Record<string, EndpointPayload> {
  const overrides: Record<string, EndpointPayload> = {};

  const visual = drafts.visual.trim();
  if (visual) {
    const service = findService(services, visual);
    const referenced =
      service?.id ??
      referencedServiceId(visual, [settings.layer_overrides.L1]);
    overrides.L1 =
      referenced !== null
        ? serviceLayerOverride(referenced)
        : legacyLayerOverride(settings, visual, settings.layer_overrides.L1);
  }

  const text = drafts.text.trim();
  if (text) {
    const service = findService(services, text);
    const referenced =
      service?.id ??
      referencedServiceId(text, [
        settings.layer_overrides.L2,
        settings.layer_overrides.L3,
        settings.layer_overrides.L4,
      ]);
    // 两个槽位管理四层：L2–L4 同步同一个模型名或同一个服务引用
    for (const key of TEXT_LAYER_KEYS) {
      overrides[key] =
        referenced !== null
          ? serviceLayerOverride(referenced)
          : legacyLayerOverride(settings, text, settings.layer_overrides[key]);
    }
  }

  // 清空槽位即不传对应层；后端 _merge_layers 只保留传入的层，从而删除覆盖
  return overrides;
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
  settings: ModelSettings,
  defaultModel: EndpointValue,
  asr: EndpointValue,
  layers: LayerDrafts,
  anchorReview: boolean,
  services: ModelService[],
  modelOptions?: Record<string, string[]>,
): ModelSettingsPayload {
  return {
    default_model: toPayload(defaultModel),
    asr: toPayload(asr),
    layer_overrides: buildLayerOverrides(settings, services, layers),
    anchor_review: anchorReview,
    ...(modelOptions ? { model_options: modelOptions } : {}),
  };
}

/** 按已保存的 Base URL 反推服务类型；匹配不上时视为自定义。 */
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
  preset: string;
  baseUrl: string;
  modelName: string;
  apiKey: string;
}

const EMPTY_SERVICE_DRAFT: ServiceDraft = {
  preset: "",
  baseUrl: "",
  modelName: "",
  apiKey: "",
};

type Feedback = { kind: "success" | "error"; text: string } | null;

function ModelSettingsForm({ settings, error, onSubmit }: ModelSettingsFormProps) {
  const [asr, setAsr] = useState<EndpointValue>(() => fromEndpoint(settings.asr));
  // 旧三字段形态的主槽位没有模型服务行，需要独立草稿供主模型行内联编辑
  const [defaultModel, setDefaultModel] = useState<EndpointValue>(() =>
    fromEndpoint(settings.default_model),
  );
  const [defaultOpen, setDefaultOpen] = useState(false);
  // 按 Base URL 分组暂存新添加/删除的模型名；保存时与后端 model_options 同步
  const [addedModels, setAddedModels] = useState<Record<string, string[]>>({});
  const [removedModels, setRemovedModels] = useState<Record<string, string[]>>({});
  const [addModelOpen, setAddModelOpen] = useState(false);
  const [addModelInput, setAddModelInput] = useState("");
  const [layers, setLayers] = useState<LayerDrafts>(() => layerDrafts(settings));
  const [anchorReview, setAnchorReview] = useState(settings.anchor_review);
  const [asrOpen, setAsrOpen] = useState(false);
  const [advancedOpen, setAdvancedOpen] = useState(true);
  const [serviceFormOpen, setServiceFormOpen] = useState(false);
  const [editingServiceId, setEditingServiceId] = useState<number | null>(null);
  const [serviceDraft, setServiceDraft] =
    useState<ServiceDraft>(EMPTY_SERVICE_DRAFT);
  const [serviceFormError, setServiceFormError] = useState<string | null>(null);
  const [serviceModels, setServiceModels] = useState<string[]>([]);
  const [serviceModelsError, setServiceModelsError] = useState<string | null>(null);
  const [mainModelsError, setMainModelsError] = useState<string | null>(null);
  const [feedback, setFeedback] = useState<Feedback>(null);
  const [deleteTarget, setDeleteTarget] = useState<ModelService | null>(null);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const asrContentId = useId();
  const advancedContentId = useId();
  const feedbackTimer = useRef<number | null>(null);

  const servicesQuery = useModelServices();
  const services = servicesQuery.data ?? [];
  const defaultService = services.find((service) => service.is_default);
  const createService = useCreateModelService();
  const updateService = useUpdateModelService();
  const testService = useTestModelService();
  const setDefaultService = useSetDefaultModelService();
  const removeService = useDeleteModelService();
  // 服务表单与主模型行内编辑器各自保留请求状态，避免两个按钮同时转圈
  const fetchServiceModels = useFetchModels();
  const fetchMainModels = useFetchModels();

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
      buildPayload(
        settings,
        // 有默认服务时主槽位由服务库驱动，后端会忽略这里；否则提交行内草稿
        defaultService ? defaultModelValue(settings, services) : defaultModel,
        asr,
        layers,
        anchorReview,
        services,
        // 只提交当前 Base URL 分组的完整列表（含删除结果），其余分组不动
        !defaultService && defaultBaseKey
          ? { [defaultBaseKey]: mainModelChoices }
          : undefined,
      ),
    );
  };

  const openCreateService = () => {
    setEditingServiceId(null);
    setServiceDraft({ ...EMPTY_SERVICE_DRAFT });
    setServiceFormError(null);
    resetServiceModels();
    setServiceFormOpen(true);
  };

  const openEditService = (service: ModelService) => {
    setEditingServiceId(service.id);
    setServiceDraft({
      preset: matchServicePreset(service),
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

  const handleServicePreset = (id: string) => {
    setServiceDraft((current) => ({ ...current, preset: id }));
    const preset = SERVICE_PRESETS.find((item) => item.id === id);
    // 自定义保留当前填写内容，其余预设直接覆盖 Base URL 与模型名
    if (!preset || preset.id === "custom") return;
    resetServiceModels();
    setServiceDraft((current) => ({
      ...current,
      preset: id,
      baseUrl: preset.baseUrl,
      modelName: preset.model,
    }));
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
        },
        onError: (error) => setServiceModelsError(errorMessage(error)),
      },
    );
  };

  const handleFetchMainModels = () => {
    const baseUrl = defaultModel.baseUrl.trim();
    const key = baseUrl.replace(/\/+$/, "");
    if (!key) {
      setMainModelsError("请先填写 Base URL");
      return;
    }
    setMainModelsError(null);
    fetchMainModels.mutate(
      {
        base_url: baseUrl,
        api_key: defaultModel.apiKey.trim() || undefined,
      },
      {
        onSuccess: (result) => {
          if (!result.ok) {
            setMainModelsError(result.error ?? "获取模型失败");
            return;
          }
          const models = normalizeModels(result.models);
          if (models.length === 0) {
            setMainModelsError("未返回可用模型");
            return;
          }
          setAddedModels((current) => ({
            ...current,
            [key]: Array.from(new Set([...(current[key] ?? []), ...models])),
          }));
          // 重新获取到的模型视为恢复可选，不再保留“已删除”标记
          setRemovedModels((current) => ({
            ...current,
            [key]: (current[key] ?? []).filter((name) => !models.includes(name)),
          }));
        },
        onError: (error) => setMainModelsError(errorMessage(error)),
      },
    );
  };

  const handleAddModel = () => {
    const name = addModelInput.trim();
    if (!name) return;
    const key = defaultModel.baseUrl.trim().replace(/\/+$/, "");
    setAddedModels((current) => ({
      ...current,
      [key]: Array.from(new Set([...(current[key] ?? []), name])),
    }));
    setRemovedModels((current) => ({
      ...current,
      [key]: (current[key] ?? []).filter((item) => item !== name),
    }));
    // 添加只进入可选列表，不改变当前使用的模型；切换由点击芯片完成
    setAddModelInput("");
    setAddModelOpen(false);
  };

  const handleRemoveModel = (name: string) => {
    const key = defaultModel.baseUrl.trim().replace(/\/+$/, "");
    // 当前选中的模型不能删，先切换到其他模型再删
    if (!key || name === defaultModel.modelName.trim()) return;
    setAddedModels((current) => ({
      ...current,
      [key]: (current[key] ?? []).filter((item) => item !== name),
    }));
    setRemovedModels((current) => ({
      ...current,
      [key]: Array.from(new Set([...(current[key] ?? []), name])),
    }));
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
        { base_url: baseUrl, api_key: apiKey, model_name: modelName },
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

  const handleSetDefault = (service: ModelService) => {
    setDefaultService.mutate(service.id, {
      onSuccess: () =>
        showFeedback("success", `已将 ${service.model_name} 设为默认`),
      onError: (defaultError) =>
        showFeedback("error", errorMessage(defaultError)),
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
        const removed = String(target.id);
        setLayers((current) => ({
          visual: current.visual === removed ? "" : current.visual,
          text: current.text === removed ? "" : current.text,
        }));
        setDeleteTarget(null);
        showFeedback("success", "已删除模型服务");
      },
      onError: (removeError) => setDeleteError(errorMessage(removeError)),
    });
  };

  const mainModelName =
    defaultService?.model_name || settings.default_model.model_name || "未配置";
  const mainHasKey =
    defaultService?.has_api_key ?? settings.default_model.has_api_key;
  // 主槽位可选模型：已保存的 + 本次新添加的 + 原始保存的模型名 + 当前填写的；
  // 原始名必须固定保留——否则切换芯片后它只作为「当前模型」存在，会从列表消失。
  const defaultBaseKey = defaultModel.baseUrl.trim().replace(/\/+$/, "");
  const originalBaseKey = settings.default_model.base_url.trim().replace(/\/+$/, "");
  const originalDefaultName =
    originalBaseKey === defaultBaseKey
      ? settings.default_model.model_name.trim()
      : "";
  const removedForDefault = new Set(removedModels[defaultBaseKey] ?? []);
  const activeModelName = defaultModel.modelName.trim();
  const mainModelChoices = Array.from(
    new Set(
      [
        ...modelOptionsFor(settings.model_options, defaultModel.baseUrl),
        ...(addedModels[defaultBaseKey] ?? []),
        originalDefaultName,
        activeModelName,
      ]
        .map((name) => name.trim())
        .filter(Boolean)
        // 已删除的不再出现；当前使用的模型除外，避免列表缺失选中项
        .filter((name) => !removedForDefault.has(name) || name === activeModelName),
    ),
  );
  const serviceFormPending = createService.isPending || updateService.isPending;
  const canSaveService =
    serviceDraft.baseUrl.trim() !== "" &&
    serviceDraft.modelName.trim() !== "" &&
    (editingServiceId !== null || serviceDraft.apiKey.trim() !== "");
  const visualLegacy =
    layers.visual !== "" && findService(services, layers.visual) === undefined
      ? layers.visual
      : "";
  const textLegacy =
    layers.text !== "" && findService(services, layers.text) === undefined
      ? layers.text
      : "";

  return (
    <form id="model-settings-form" onSubmit={handleSubmit} className="space-y-4">
      {error !== undefined && <ErrorNotice message={error} />}

      <section className="space-y-3">
        <div className="flex items-center justify-between gap-2">
          <h3 className="text-sm font-medium">模型服务</h3>
          <Button
            type="button"
            variant="outline"
            size="xs"
            onClick={openCreateService}
          >
            <Plus />
            新增
          </Button>
        </div>

        <div className="flex flex-wrap items-center gap-2 text-[11px] text-(--color-muted)">
          <span>主模型</span>
          <span className="truncate font-mono text-(--color-text)">
            {mainModelName}
          </span>
          <Badge
            variant="secondary"
            className={
              mainHasKey ? "text-(--color-success)" : "text-(--color-muted)"
            }
          >
            {mainHasKey ? "已配置 Key" : "未配置 Key"}
          </Badge>
          <Button
            type="button"
            variant="ghost"
            size="xs"
            className="ml-auto"
            aria-expanded={defaultService ? undefined : defaultOpen}
            onClick={() => {
              // 服务库形态改服务行；旧三字段形态在主模型行下展开行内编辑
              if (defaultService) openEditService(defaultService);
              else setDefaultOpen((value) => !value);
            }}
          >
            <Pencil size={12} />
            编辑
            {!defaultService && (
              <ChevronDown
                size={12}
                className={`transition-transform ${defaultOpen ? "rotate-180" : ""}`}
              />
            )}
          </Button>
        </div>

        {!defaultService && defaultOpen && (
          <div className="mt-3 space-y-3">
            <EndpointFields
              idPrefix="default-model"
              value={defaultModel}
              onChange={(value) => {
                setDefaultModel(value);
                // 换服务端后旧的获取结果/报错不再适用
                if (value.baseUrl !== defaultModel.baseUrl) setMainModelsError(null);
              }}
              apiKeyPlaceholder={keyPlaceholder(
                settings.default_model.has_api_key,
              )}
              modelOptions={mainModelChoices}
            />
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="text-[11px] text-(--color-muted)">可用模型</span>
              {mainModelChoices.map((name) => {
                const selected = name === defaultModel.modelName.trim();
                return (
                  <span
                    key={name}
                    className={`inline-flex items-center rounded-full border font-mono text-[11px] transition-colors ${
                      selected
                        ? "border-(--color-text) bg-(--color-text) text-(--color-surface-raised)"
                        : "border-(--color-border) text-(--color-muted) hover:border-(--color-text) hover:text-(--color-text)"
                    }`}
                  >
                    <button
                      type="button"
                      onClick={() =>
                        setDefaultModel((current) => ({
                          ...current,
                          modelName: name,
                        }))
                      }
                      aria-pressed={selected}
                      className="rounded-l-full py-0.5 pl-2 pr-1"
                    >
                      {name}
                    </button>
                    {!selected && (
                      <button
                        type="button"
                        aria-label={`删除模型 ${name}`}
                        title="从列表删除该模型"
                        onClick={() => handleRemoveModel(name)}
                        className="rounded-r-full py-0.5 pr-1.5 pl-0.5 transition-colors hover:text-(--color-danger)"
                      >
                        ×
                      </button>
                    )}
                  </span>
                );
              })}
              {addModelOpen ? (
                <span className="inline-flex items-center gap-1">
                  <Input
                    value={addModelInput}
                    onChange={(event) => setAddModelInput(event.target.value)}
                    onKeyDown={(event) => {
                      if (event.key === "Enter") {
                        event.preventDefault();
                        handleAddModel();
                      }
                      if (event.key === "Escape") setAddModelOpen(false);
                    }}
                    placeholder="输入模型名"
                    autoFocus
                    spellCheck={false}
                    className="h-6 w-36 font-mono text-[11px]"
                  />
                  <Button
                    type="button"
                    variant="outline"
                    size="xs"
                    onClick={handleAddModel}
                  >
                    确定
                  </Button>
                </span>
              ) : (
                <Button
                  type="button"
                  variant="ghost"
                  size="xs"
                  onClick={() => setAddModelOpen(true)}
                >
                  <Plus size={12} />
                  添加模型
                </Button>
              )}
              <Button
                type="button"
                variant="ghost"
                size="xs"
                disabled={fetchMainModels.isPending}
                onClick={handleFetchMainModels}
              >
                {fetchMainModels.isPending ? <Spinner /> : <RefreshCw size={12} />}
                获取模型
              </Button>
            </div>
            {mainModelsError !== null && (
              <p role="alert" className="text-[11px] break-words text-(--color-danger)">
                {mainModelsError}
              </p>
            )}
          </div>
        )}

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

        {serviceFormOpen && (
          <div
            className="space-y-3 rounded-lg border border-(--color-border) p-3"
            onKeyDown={(event) => {
              // 服务表单嵌在设置总表单里，回车不能触发外层保存
              if (event.key === "Enter" && event.target instanceof HTMLInputElement) {
                event.preventDefault();
                handleSaveService();
              }
            }}
          >
            <Field label="服务类型" htmlFor="service-preset">
              <select
                id="service-preset"
                value={serviceDraft.preset}
                onChange={(event) => handleServicePreset(event.target.value)}
                className={`${SELECT_CLASS} w-full`}
              >
                <option value="">选择服务类型</option>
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
                    value={serviceDraft.baseUrl}
                    onChange={(event) => {
                      setServiceDraft({
                        ...serviceDraft,
                        baseUrl: event.target.value,
                      });
                      // Base URL 变化后旧的模型列表不再对应当前服务
                      resetServiceModels();
                    }}
                    placeholder="https://open.bigmodel.cn/api/paas/v4"
                    autoComplete="url"
                    spellCheck={false}
                    className="font-mono"
                  />
                </Field>
              </div>
              <Field label="模型名" htmlFor="service-model-name">
                <div className="flex items-center gap-2">
                  <Input
                    id="service-model-name"
                    value={serviceDraft.modelName}
                    onChange={(event) =>
                      setServiceDraft({
                        ...serviceDraft,
                        modelName: event.target.value,
                      })
                    }
                    placeholder="glm-5.3-flash"
                    autoComplete="off"
                    spellCheck={false}
                    list="service-model-options"
                    className="flex-1"
                  />
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    className="shrink-0"
                    disabled={
                      fetchServiceModels.isPending ||
                      serviceDraft.baseUrl.trim() === ""
                    }
                    onClick={handleFetchServiceModels}
                  >
                    {fetchServiceModels.isPending ? (
                      <Spinner />
                    ) : (
                      <RefreshCw />
                    )}
                    获取模型
                  </Button>
                </div>
                {serviceModelOptions(
                  settings.model_options,
                  serviceDraft.baseUrl,
                ).length > 0 && (
                  <datalist id="service-model-options">
                    {serviceModelOptions(
                      settings.model_options,
                      serviceDraft.baseUrl,
                    ).map((name) => (
                      <option key={name} value={name} />
                    ))}
                  </datalist>
                )}
                {serviceModelsError !== null && (
                  <p
                    role="alert"
                    className="text-[11px] break-words text-(--color-danger)"
                  >
                    {serviceModelsError}
                  </p>
                )}
                {serviceModels.length > 0 && (
                  <div className="flex max-h-32 flex-wrap content-start gap-1.5 overflow-y-auto">
                    {serviceModels.map((name) => {
                      const selected = name === serviceDraft.modelName.trim();
                      return (
                        <button
                          key={name}
                          type="button"
                          aria-pressed={selected}
                          onClick={() =>
                            setServiceDraft((current) => ({
                              ...current,
                              modelName: name,
                            }))
                          }
                          className={`max-w-full truncate rounded-full border px-2 py-0.5 font-mono text-[11px] transition-colors ${
                            selected
                              ? "border-(--color-text) bg-(--color-text) text-(--color-surface-raised)"
                              : "border-(--color-border) text-(--color-muted) hover:border-(--color-text) hover:text-(--color-text)"
                          }`}
                        >
                          {name}
                        </button>
                      );
                    })}
                  </div>
                )}
              </Field>
              <Field label="API Key" htmlFor="service-api-key">
                <SecretInput
                  id="service-api-key"
                  value={serviceDraft.apiKey}
                  onChange={(event) =>
                    setServiceDraft({
                      ...serviceDraft,
                      apiKey: event.target.value,
                    })
                  }
                  placeholder={
                    editingServiceId === null ? "输入 API Key" : "留空不修改"
                  }
                  autoComplete="off"
                  spellCheck={false}
                />
              </Field>
            </div>

            {serviceFormError !== null && (
              <ErrorNotice message={serviceFormError} />
            )}

            <div className="flex justify-end gap-2">
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={serviceFormPending}
                onClick={closeServiceForm}
              >
                取消
              </Button>
              <Button
                type="button"
                size="sm"
                disabled={serviceFormPending || !canSaveService}
                onClick={handleSaveService}
              >
                {serviceFormPending ? <Spinner /> : <Check />}
                {serviceFormPending ? "测试中…" : "保存并测试"}
              </Button>
            </div>
          </div>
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
        ) : services.length === 0 ? null : (
          <ul className="space-y-2">
            {services.map((service) => {
              const testing =
                testService.isPending && testService.variables === service.id;
              return (
                <li
                  key={service.id}
                  className="rounded-lg border border-(--color-border) px-3 py-2.5"
                >
                  <div className="flex min-w-0 flex-wrap items-center gap-2">
                    <span className="truncate text-sm font-medium">
                      {service.model_name}
                    </span>
                    {service.is_default && (
                      <Badge variant="secondary">默认</Badge>
                    )}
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
                      {!service.is_default && (
                        <Button
                          type="button"
                          variant="ghost"
                          size="xs"
                          disabled={setDefaultService.isPending}
                          onClick={() => handleSetDefault(service)}
                        >
                          设为默认
                        </Button>
                      )}
                      <Button
                        type="button"
                        variant="outline"
                        size="xs"
                        disabled={testing}
                        onClick={() => handleTestService(service)}
                      >
                        {testing ? <Spinner size={12} /> : <Wifi />}
                        {testing ? "测试中" : "测试"}
                      </Button>
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon-xs"
                        aria-label={`编辑 ${service.model_name}`}
                        onClick={() => openEditService(service)}
                      >
                        <Pencil />
                      </Button>
                      <Button
                        type="button"
                        variant="ghost"
                        size="xs"
                        aria-label={`删除 ${service.model_name}`}
                        className="text-(--color-muted) hover:bg-(--color-danger-soft) hover:text-(--color-danger)"
                        onClick={() => requestDelete(service)}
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
                    {service.base_url}
                  </p>
                  {!service.is_verified && service.last_test_error && (
                    <p className="mt-1 text-[11px] break-words text-(--color-warning)">
                      {service.last_test_error}
                    </p>
                  )}
                </li>
              );
            })}
          </ul>
        )}


      </section>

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
            />
          </div>
        )}
      </section>

      <Separator />

      <section>
        <div className="flex items-center justify-between gap-2">
          <span className="flex items-center gap-2 text-sm font-medium">
            高级：按层覆盖
            <Badge variant="secondary" className="font-normal text-(--color-muted)">
              可选
            </Badge>
          </span>
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            onClick={() => setAdvancedOpen((value) => !value)}
            aria-expanded={advancedOpen}
            aria-controls={advancedContentId}
            aria-label={advancedOpen ? "收起高级模型设置" : "展开高级模型设置"}
            className="text-(--color-muted)"
          >
            <ChevronDown
              className={`transition-transform ${advancedOpen ? "rotate-180" : ""}`}
            />
          </Button>
        </div>

        {advancedOpen && (
          <div id={advancedContentId} className="mt-3 space-y-3">
            <div className="grid gap-4 sm:grid-cols-2">
              <Field label="L1 视觉模型" htmlFor="layer-l1">
                <select
                  id="layer-l1"
                  value={layers.visual}
                  onChange={(event) =>
                    setLayers({ ...layers, visual: event.target.value })
                  }
                  className={`${SELECT_CLASS} w-full`}
                >
                  <option value="">沿用主模型</option>
                  {services.map((service) => (
                    <option key={service.id} value={String(service.id)}>
                      {service.model_name}
                    </option>
                  ))}
                  {visualLegacy !== "" && (
                    <option value={visualLegacy}>{visualLegacy}</option>
                  )}
                </select>
              </Field>
              <Field label="L2-L4 文本模型" htmlFor="layer-text">
                <select
                  id="layer-text"
                  value={layers.text}
                  onChange={(event) =>
                    setLayers({ ...layers, text: event.target.value })
                  }
                  className={`${SELECT_CLASS} w-full`}
                >
                  <option value="">沿用主模型</option>
                  {services.map((service) => (
                    <option key={service.id} value={String(service.id)}>
                      {service.model_name}
                    </option>
                  ))}
                  {textLegacy !== "" && (
                    <option value={textLegacy}>{textLegacy}</option>
                  )}
                </select>
              </Field>
            </div>
            <div className="flex items-center justify-between gap-3">
              <div className="flex items-baseline gap-2">
                <span className="text-sm font-medium">锚点确认</span>
                <span className="text-xs text-(--color-muted)">生成锚点后暂停</span>
              </div>
              <Switch
                checked={anchorReview}
                onCheckedChange={setAnchorReview}
                aria-label="锚点确认"
              />
            </div>
          </div>
        )}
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
        description="DramaTear 使用流程与常见问题"
        onOpenChange={(open) => {
          if (!open) closePanel();
        }}
      >
        <HelpContent />
      </SettingsDialog>

      <SettingsDialog
        open={activePanel === "models"}
        title="模型服务"
        description="管理模型服务、ASR 与按层模型覆盖"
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
