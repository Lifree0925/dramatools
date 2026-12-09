/** 情绪波形数据解析：与 EmotionChart 组件拆分，保证 Fast Refresh 边界干净。 */

export interface EmotionEpisode {
  ep: number;
  valence: number;
  intensity: number | null;
  reason: string;
  reversals: number;
  hookStrength: number | null;
  hookCategory: string;
  function: string;
}

export interface EmotionChartData {
  version: number;
  derived: boolean;
  eps: EmotionEpisode[];
}

export function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value));
}

export function finiteNumber(value: unknown): number | null {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (typeof value === "string" && value.trim() !== "") {
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
}

function textValue(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

/** 契约字段全部按可选处理；解析失败或没有任何可绘制情绪值时返回 null。 */
export function parseEmotionChartJson(json: string): EmotionChartData | null {
  let raw: unknown;
  try {
    raw = JSON.parse(json);
  } catch {
    return null;
  }
  if (typeof raw !== "object" || raw === null || Array.isArray(raw)) return null;

  const chart = raw as { version?: unknown; derived?: unknown; eps?: unknown };
  if (!Array.isArray(chart.eps)) return null;

  const byEpisode = new Map<number, EmotionEpisode>();
  chart.eps.forEach((value, index) => {
    if (typeof value !== "object" || value === null || Array.isArray(value)) {
      return;
    }
    const episode = value as Record<string, unknown>;
    const valence = finiteNumber(episode.valence);
    // 没有情绪值的集落不到波形上，跳过而不是伪造 0
    if (valence === null) return;

    const ep = finiteNumber(episode.ep) ?? index + 1;
    const intensity = finiteNumber(episode.intensity);
    const reversals = finiteNumber(episode.reversals);
    const hookStrength = finiteNumber(episode.hook_strength);
    byEpisode.set(ep, {
      ep,
      valence: clamp(valence, -3, 3),
      intensity: intensity === null ? null : clamp(intensity, 0, 5),
      reason: textValue(episode.reason),
      reversals: reversals === null ? 0 : Math.max(0, reversals),
      // 后端用 0 表示没有有效钩子强度，不把 0/5 当成真实评分
      hookStrength:
        hookStrength !== null && hookStrength > 0
          ? clamp(hookStrength, 1, 5)
          : null,
      hookCategory: textValue(episode.hook_category),
      function: textValue(episode.function),
    });
  });

  const eps = [...byEpisode.values()].sort((a, b) => a.ep - b.ep);
  if (eps.length === 0) return null;

  return {
    version: finiteNumber(chart.version) ?? 1,
    derived: chart.derived === true,
    eps,
  };
}
