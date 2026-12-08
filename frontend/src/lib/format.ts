/** 界面通用格式化与错误文案。 */

export type LayerModelMap = Partial<Record<"L1" | "L2" | "L3" | "L4", string>>;

const MODEL_LAYERS = ["L1", "L2", "L3", "L4"] as const;

/** L2–L4 常共用同一个文本模型，相邻同名层折叠成区间，避免重复占宽。 */
export function formatLayerModels(
  models: LayerModelMap | null | undefined,
): string {
  if (!models) return "";
  const entries = MODEL_LAYERS.flatMap((layer) => {
    const name = models[layer]?.trim();
    return name ? [[layer, name] as const] : [];
  });
  if (entries.length === 0) return "";
  // 四层完全同名时只展示模型名，区间写法没有额外信息
  if (
    entries.length === MODEL_LAYERS.length &&
    entries.every(([, name]) => name === entries[0][1])
  ) {
    return entries[0][1];
  }

  const groups: { layers: string[]; name: string }[] = [];
  for (const [layer, name] of entries) {
    const last = groups[groups.length - 1];
    if (last && last.name === name) {
      last.layers.push(layer);
    } else {
      groups.push({ layers: [layer], name });
    }
  }
  return groups
    .map(({ layers, name }) =>
      layers.length > 1
        ? `${layers[0]}-${layers[layers.length - 1]} ${name}`
        : `${layers[0]} ${name}`,
    )
    .join(" · ");
}

export function errorMessage(error: unknown): string {
  if (error instanceof Error && error.message) return error.message;
  return "操作失败，请重试";
}

export function formatDateTime(value: string): string {
  // 后端 SQLite 返回的 UTC 时间不带时区后缀，直接解析会被当成本地时间
  const hasZone = /(?:Z|[+-]\d{2}:?\d{2})$/i.test(value);
  const date = new Date(hasZone ? value : `${value}Z`);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}
