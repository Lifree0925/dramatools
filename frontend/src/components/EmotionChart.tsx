/** 全剧情绪趋势：dt-chart 数据的原生 SVG 渲染，跟随报告纸面切换浅色/深色。 */

import {
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import type {
  KeyboardEvent as ReactKeyboardEvent,
  PointerEvent as ReactPointerEvent,
} from "react";

const CHART_HEIGHT = 286;
const PLOT_TOP = 18;
const PLOT_RIGHT = 16;
const PLOT_BOTTOM = 36;
const PLOT_LEFT = 42;
const Y_TICKS = [3, 2, 1, 0, -1, -2, -3] as const;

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

interface PlotPoint extends EmotionEpisode {
  x: number;
  y: number;
  radius: number;
  color: string;
}

interface PlotGeometry {
  points: PlotPoint[];
  lineD: string;
  areaD: string;
  innerLeft: number;
  step: number;
  plotLeft: number;
  plotRight: number;
  plotTop: number;
  plotBottom: number;
  zeroY: number;
}

function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value));
}

function round(value: number): number {
  return Math.round(value * 10) / 10;
}

function finiteNumber(value: unknown): number | null {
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

function buildGeometry(
  eps: EmotionEpisode[],
  width: number,
): PlotGeometry | null {
  const plotRight = width - PLOT_RIGHT;
  const plotBottom = CHART_HEIGHT - PLOT_BOTTOM;
  const plotHeight = plotBottom - PLOT_TOP;
  if (plotRight - PLOT_LEFT < 24 || plotHeight <= 0) return null;

  const innerLeft = PLOT_LEFT + 6;
  const innerRight = plotRight - 6;
  const innerWidth = Math.max(1, innerRight - innerLeft);
  const zeroY = PLOT_TOP + plotHeight / 2;
  const step = eps.length > 1 ? innerWidth / (eps.length - 1) : innerWidth;
  // 集数多时缩小点，避免相邻集数的点互相盖住
  const densityScale = Math.min(1, Math.max(0.55, step / 18));

  const points = eps.map((episode, index) => {
    const x =
      eps.length > 1 ? innerLeft + index * step : innerLeft + innerWidth / 2;
    const y = PLOT_TOP + ((3 - episode.valence) / 6) * plotHeight;
    const intensity =
      episode.intensity === null ? null : clamp(episode.intensity, 0, 5);
    const radius =
      (3.4 + (intensity === null ? 0.5 : intensity / 5) * 2.6) * densityScale;
    return {
      ...episode,
      x,
      y,
      radius,
      color:
        episode.valence > 0
          ? "var(--chart-positive)"
          : episode.valence < 0
            ? "var(--chart-negative)"
            : "var(--color-muted)",
    };
  });

  const lineCommands = points
    .map((point) => `${round(point.x)},${round(point.y)}`)
    .join(" L");
  const lineD = `M${lineCommands}`;
  const areaD = points.length
    ? `M${round(points[0].x)},${round(zeroY)} L${lineCommands} L${round(points[points.length - 1].x)},${round(zeroY)} Z`
    : "";

  return {
    points,
    lineD,
    areaD,
    innerLeft,
    step,
    plotLeft: PLOT_LEFT,
    plotRight,
    plotTop: PLOT_TOP,
    plotBottom,
    zeroY,
  };
}

function selectXTicks(points: PlotPoint[]): PlotPoint[] {
  if (points.length <= 7) return points;
  const step = Math.ceil((points.length - 1) / 6);
  const ticks: PlotPoint[] = [];
  for (let index = points.length - 1; index >= 0; index -= step) {
    ticks.unshift(points[index]);
  }
  return ticks;
}

function formatNumber(value: number): string {
  const rounded = Math.round(value * 10) / 10;
  return Number.isInteger(rounded) ? String(rounded) : rounded.toFixed(1);
}

function formatValence(value: number): string {
  const formatted = formatNumber(value);
  return value > 0 ? `+${formatted}` : formatted;
}

function polarityLabel(value: number): string {
  if (value > 0) return "爽";
  if (value < 0) return "虐";
  return "平";
}

function episodeSummary(episode: EmotionEpisode): string {
  const parts = [
    `第 ${episode.ep} 集`,
    `情绪 ${formatValence(episode.valence)}`,
  ];
  if (episode.intensity !== null) {
    parts.push(`强度 ${formatNumber(episode.intensity)}`);
  }
  if (episode.reversals > 0) {
    parts.push(`反转 ${formatNumber(episode.reversals)} 次`);
  }
  if (episode.hookCategory || episode.hookStrength !== null) {
    const hook = episode.hookCategory || "结尾钩子";
    parts.push(
      episode.hookStrength === null
        ? hook
        : `${hook}，钩子强度 ${formatNumber(episode.hookStrength)}/5`,
    );
  }
  if (episode.reason) parts.push(episode.reason);
  return parts.join("，");
}

export function EmotionChart({ json }: { json: string }) {
  const data = useMemo(() => parseEmotionChartJson(json), [json]);
  const containerRef = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(0);
  const [activeIndex, setActiveIndex] = useState<number | null>(null);
  const rawId = useId();
  const clipId = `dt-chart-${rawId.replace(/[^a-zA-Z0-9_-]/g, "")}`;

  useLayoutEffect(() => {
    const element = containerRef.current;
    if (!element) return;
    const syncWidth = () => setWidth(element.getBoundingClientRect().width);
    syncWidth();
    const observer = new ResizeObserver(syncWidth);
    observer.observe(element);
    return () => observer.disconnect();
  }, []);

  if (!data) return null;

  const geometry = width > 0 ? buildGeometry(data.eps, width) : null;
  const points = geometry?.points ?? [];
  const activePoint =
    activeIndex !== null && activeIndex >= 0 && activeIndex < points.length
      ? points[activeIndex]
      : null;
  const xTicks = geometry ? selectXTicks(geometry.points) : [];

  const setActiveFromPointer = (event: ReactPointerEvent<SVGRectElement>) => {
    if (!geometry) return;
    const svg = event.currentTarget.ownerSVGElement;
    if (!svg) return;
    const rect = svg.getBoundingClientRect();
    if (rect.width <= 0) return;
    const chartX = ((event.clientX - rect.left) / rect.width) * width;
    const index =
      geometry.step > 0
        ? Math.round((chartX - geometry.innerLeft) / geometry.step)
        : 0;
    setActiveIndex(clamp(index, 0, points.length - 1));
  };

  const handleKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    if (points.length === 0) return;
    const lastIndex = points.length - 1;
    let nextIndex: number | null = null;
    if (event.key === "ArrowRight") {
      nextIndex = Math.min(lastIndex, (activeIndex ?? -1) + 1);
    } else if (event.key === "ArrowLeft") {
      nextIndex = Math.max(0, (activeIndex ?? lastIndex + 1) - 1);
    } else if (event.key === "Home") {
      nextIndex = 0;
    } else if (event.key === "End") {
      nextIndex = lastIndex;
    }
    if (nextIndex === null) return;
    event.preventDefault();
    setActiveIndex(nextIndex);
  };

  const tooltipWidth = Math.max(150, Math.min(236, width - 16));
  const tooltipLeft = activePoint
    ? Math.max(
        tooltipWidth / 2 + 4,
        Math.min(width - tooltipWidth / 2 - 4, activePoint.x),
      )
    : 0;
  const tooltipOnTop = activePoint ? activePoint.y > CHART_HEIGHT / 2 : false;

  return (
    <figure className="my-4 rounded-xl border border-(--color-border) bg-(--color-surface-raised) p-4 [--chart-positive:#257de0] [--chart-negative:#ec4647] dark:[--chart-positive:#338ced] dark:[--chart-negative:#eb6263]">
      <figcaption className="mb-2 flex flex-wrap items-center justify-between gap-x-4 gap-y-2">
        <span className="flex items-center gap-2">
          <span className="text-sm font-medium text-(--color-text)">
            全剧情绪趋势
          </span>
          {data.derived && (
            <span
              className="rounded-full border border-(--color-warning-border) bg-(--color-warning-soft) px-1.5 py-0.5 text-[10px] leading-none font-medium text-(--color-warning)"
              title="曲线由结尾钩子强度与债糖净值反推"
              aria-label="推导曲线：由结尾钩子强度与债糖净值反推"
            >
              推导
            </span>
          )}
        </span>
        <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5 text-[11px] text-(--color-muted)">
          <span className="inline-flex items-center gap-1.5">
            <span
              className="h-[2px] w-4 rounded-full"
              style={{ background: "var(--chart-positive)" }}
            />
            爽
          </span>
          <span className="inline-flex items-center gap-1.5">
            <span
              className="h-[2px] w-4 rounded-full"
              style={{ background: "var(--chart-negative)" }}
            />
            虐
          </span>
          <span className="inline-flex items-center gap-1.5">
            <svg
              width="14"
              height="14"
              viewBox="0 0 14 14"
              aria-hidden="true"
              className="shrink-0"
            >
              <circle cx="7" cy="7" r="2.2" fill="currentColor" />
              <circle
                cx="7"
                cy="7"
                r="5.4"
                fill="none"
                stroke="currentColor"
                strokeWidth="1.4"
              />
            </svg>
            反转
          </span>
          <span className="inline-flex items-center gap-1.5">
            <svg
              width="18"
              height="12"
              viewBox="0 0 18 12"
              aria-hidden="true"
              className="shrink-0"
            >
              <circle cx="3" cy="6" r="1.5" fill="currentColor" />
              <circle cx="9" cy="6" r="2.5" fill="currentColor" />
              <circle cx="15" cy="6" r="3.5" fill="currentColor" />
            </svg>
            强度
          </span>
        </div>
      </figcaption>

      <div
        ref={containerRef}
        role="group"
        tabIndex={0}
        aria-label={`全剧情绪趋势，共 ${data.eps.length} 集；使用左右方向键逐集查看`}
        className="relative rounded-md focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-(--color-accent)"
        onKeyDown={handleKeyDown}
        onFocus={() => setActiveIndex((current) => current ?? 0)}
        onBlur={() => setActiveIndex(null)}
      >
        {geometry ? (
          <svg
            width="100%"
            height={CHART_HEIGHT}
            viewBox={`0 0 ${width} ${CHART_HEIGHT}`}
            aria-hidden="true"
            focusable="false"
            style={{ display: "block" }}
          >
            <defs>
              <clipPath id={`${clipId}-upper`}>
                <rect
                  x={0}
                  y={0}
                  width={width}
                  height={Math.max(0, geometry.zeroY - 1)}
                />
              </clipPath>
              <clipPath id={`${clipId}-lower`}>
                <rect
                  x={0}
                  y={geometry.zeroY + 1}
                  width={width}
                  height={Math.max(0, CHART_HEIGHT - geometry.zeroY - 1)}
                />
              </clipPath>
            </defs>

            <g pointerEvents="none">
              {/* 网格与轴用细实线并压低对比，让波形成为唯一主角 */}
              {Y_TICKS.map((tick) => {
                if (tick === 0) return null;
                const y =
                  geometry.plotTop +
                  ((3 - tick) / 6) *
                    (geometry.plotBottom - geometry.plotTop);
                return (
                  <line
                    key={tick}
                    x1={geometry.plotLeft}
                    x2={geometry.plotRight}
                    y1={y}
                    y2={y}
                    stroke="var(--color-border)"
                    strokeWidth={1}
                  />
                );
              })}

              {/* 爽/虐两侧的淡色面积，颜色随零线上下切换 */}
              <path
                d={geometry.areaD}
                fill="var(--chart-positive)"
                fillOpacity={0.1}
                clipPath={`url(#${clipId}-upper)`}
              />
              <path
                d={geometry.areaD}
                fill="var(--chart-negative)"
                fillOpacity={0.1}
                clipPath={`url(#${clipId}-lower)`}
              />

              {/* 零线是情绪极性的分界，比普通网格略强 */}
              <line
                x1={geometry.plotLeft}
                x2={geometry.plotRight}
                y1={geometry.zeroY}
                y2={geometry.zeroY}
                stroke="var(--color-border-strong)"
                strokeWidth={1}
              />

              <line
                x1={geometry.plotLeft}
                x2={geometry.plotLeft}
                y1={geometry.plotTop}
                y2={geometry.plotBottom}
                stroke="var(--color-border-strong)"
                strokeWidth={1}
              />
              <line
                x1={geometry.plotLeft}
                x2={geometry.plotRight}
                y1={geometry.plotBottom}
                y2={geometry.plotBottom}
                stroke="var(--color-border-strong)"
                strokeWidth={1}
              />

              {/* 零线附近的 2px 中性带，避免 valence=0 被任一侧颜色误染 */}
              <path
                d={geometry.lineD}
                fill="none"
                stroke="var(--color-muted)"
                strokeWidth={2}
                strokeLinecap="round"
                strokeLinejoin="round"
              />
              {/* 同一条折线按零线裁成两段，上爽下虐 */}
              <path
                d={geometry.lineD}
                fill="none"
                stroke="var(--chart-positive)"
                strokeWidth={2}
                strokeLinecap="round"
                strokeLinejoin="round"
                clipPath={`url(#${clipId}-upper)`}
              />
              <path
                d={geometry.lineD}
                fill="none"
                stroke="var(--chart-negative)"
                strokeWidth={2}
                strokeLinecap="round"
                strokeLinejoin="round"
                clipPath={`url(#${clipId}-lower)`}
              />

              {/* 点大小表示强度；反转点外加一圈，避免只靠颜色传达 */}
              {geometry.points.map((point) => (
                <g key={point.ep}>
                  <circle
                    cx={point.x}
                    cy={point.y}
                    r={point.radius}
                    fill={point.color}
                    stroke="var(--color-surface-raised)"
                    strokeWidth={2}
                  />
                  {point.reversals > 0 && (
                    <circle
                      cx={point.x}
                      cy={point.y}
                      r={point.radius + 4}
                      fill="none"
                      stroke={point.color}
                      strokeWidth={1.5}
                    />
                  )}
                </g>
              ))}

              {activePoint && (
                <line
                  x1={activePoint.x}
                  x2={activePoint.x}
                  y1={geometry.plotTop}
                  y2={geometry.plotBottom}
                  stroke="var(--color-border-strong)"
                  strokeWidth={1}
                />
              )}

              {activePoint && (
                <g>
                  <circle
                    cx={activePoint.x}
                    cy={activePoint.y}
                    r={activePoint.radius + 5}
                    fill={activePoint.color}
                    fillOpacity={0.18}
                  />
                  <circle
                    cx={activePoint.x}
                    cy={activePoint.y}
                    r={activePoint.radius + 1.5}
                    fill="none"
                    stroke="var(--color-text)"
                    strokeOpacity={0.35}
                    strokeWidth={1}
                  />
                </g>
              )}

              {Y_TICKS.map((tick) => {
                const y =
                  geometry.plotTop +
                  ((3 - tick) / 6) *
                    (geometry.plotBottom - geometry.plotTop);
                return (
                  <text
                    key={tick}
                    x={geometry.plotLeft - 8}
                    y={y}
                    textAnchor="end"
                    dominantBaseline="middle"
                    fontSize={10}
                    fill="var(--color-muted)"
                    style={{ fontVariantNumeric: "tabular-nums" }}
                  >
                    {tick > 0 ? `+${tick}` : tick}
                  </text>
                );
              })}

              {xTicks.map((point) => (
                <text
                  key={point.ep}
                  x={point.x}
                  y={geometry.plotBottom + 15}
                  textAnchor="middle"
                  fontSize={10}
                  fill="var(--color-muted)"
                  style={{ fontVariantNumeric: "tabular-nums" }}
                >
                  {point.ep}
                </text>
              ))}
              <text
                x={
                  geometry.plotLeft +
                  (geometry.plotRight - geometry.plotLeft) / 2
                }
                y={CHART_HEIGHT - 4}
                textAnchor="middle"
                fontSize={10}
                fill="var(--color-muted)"
              >
                集
              </text>
            </g>

            {/* 透明覆盖层按最近集命中，命中区域远大于点本身 */}
            <rect
              x={geometry.plotLeft}
              y={geometry.plotTop}
              width={Math.max(1, geometry.plotRight - geometry.plotLeft)}
              height={Math.max(1, geometry.plotBottom - geometry.plotTop)}
              fill="transparent"
              pointerEvents="all"
              onPointerMove={setActiveFromPointer}
              onPointerDown={setActiveFromPointer}
              onPointerLeave={() => setActiveIndex(null)}
            />
          </svg>
        ) : (
          <div style={{ height: CHART_HEIGHT }} />
        )}

        {geometry && activePoint && (
          <div
            role="tooltip"
            className="pointer-events-none absolute z-10 rounded-lg border border-(--color-border-strong) bg-(--color-surface) px-3 py-2 text-xs text-(--color-text) shadow-lg"
            style={{
              left: tooltipLeft,
              width: tooltipWidth,
              transform: "translateX(-50%)",
              ...(tooltipOnTop ? { top: 8 } : { bottom: 8 }),
            }}
          >
            <div className="flex items-start justify-between gap-3">
              <span className="text-[13px] font-semibold">
                第 {activePoint.ep} 集
              </span>
              {activePoint.function && (
                <span className="max-w-[55%] shrink-0 truncate text-[11px] font-normal text-(--color-muted)">
                  {activePoint.function}
                </span>
              )}
            </div>
            <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1">
              <span className="inline-flex items-center gap-1.5">
                <span
                  className="h-2 w-2 rounded-full"
                  style={{ background: activePoint.color }}
                />
                <span className="text-[15px] font-semibold leading-none tabular-nums">
                  {formatValence(activePoint.valence)}
                </span>
                <span className="text-[11px] text-(--color-muted)">
                  {polarityLabel(activePoint.valence)}
                </span>
              </span>
              {activePoint.intensity !== null && (
                <span className="text-[11px] text-(--color-muted)">
                  强度 {formatNumber(activePoint.intensity)}/5
                </span>
              )}
              {activePoint.reversals > 0 && (
                <span className="text-[11px] text-(--color-muted)">
                  反转 ×{formatNumber(activePoint.reversals)}
                </span>
              )}
            </div>
            {activePoint.reason && (
              <p className="mt-1 line-clamp-3 text-[11px] leading-snug text-(--color-muted)">
                {activePoint.reason}
              </p>
            )}
            {(activePoint.hookCategory ||
              activePoint.hookStrength !== null) && (
              <p className="mt-1 text-[11px] text-(--color-muted)">
                结尾钩子
                {activePoint.hookCategory
                  ? ` · ${activePoint.hookCategory}`
                  : ""}
                {activePoint.hookStrength !== null
                  ? ` · ${formatNumber(activePoint.hookStrength)}/5`
                  : ""}
              </p>
            )}
          </div>
        )}
      </div>

      {/* 屏幕阅读器可直接读完整数据，不依赖 hover */}
      <table className="sr-only">
        <caption>全剧情绪趋势数据</caption>
        <thead>
          <tr>
            <th scope="col">集</th>
            <th scope="col">功能</th>
            <th scope="col">情绪值</th>
            <th scope="col">强度</th>
            <th scope="col">反转</th>
            <th scope="col">结尾钩子</th>
            <th scope="col">说明</th>
          </tr>
        </thead>
        <tbody>
          {data.eps.map((episode) => (
            <tr key={episode.ep}>
              <td>{episode.ep}</td>
              <td>{episode.function || "—"}</td>
              <td>{formatValence(episode.valence)}</td>
              <td>
                {episode.intensity === null
                  ? "—"
                  : formatNumber(episode.intensity)}
              </td>
              <td>
                {episode.reversals > 0
                  ? formatNumber(episode.reversals)
                  : "—"}
              </td>
              <td>
                {episode.hookCategory ||
                  (episode.hookStrength !== null
                    ? `强度 ${formatNumber(episode.hookStrength)}`
                    : "—")}
              </td>
              <td>{episode.reason || "—"}</td>
            </tr>
          ))}
        </tbody>
      </table>
      <div className="sr-only" aria-live="polite">
        {activePoint ? episodeSummary(activePoint) : ""}
      </div>
    </figure>
  );
}
