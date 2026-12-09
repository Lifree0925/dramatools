/** 报告正文渲染：dt-chart 数据块渲染为情绪趋势图；宽表格在窄窗口横向滚动。 */

import type { ReactNode } from "react";
import { isValidElement } from "react";
import type { Components } from "react-markdown";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { EmotionChart } from "@/components/EmotionChart";
import { parseEmotionChartJson } from "@/lib/emotionChartData";

const CHART_LANGUAGE = "language-dt-chart";

function isChartClassName(className: unknown): boolean {
  return typeof className === "string" && className.includes(CHART_LANGUAGE);
}

const markdownComponents: Components = {
  // 宽表格在窄窗口内横向滚动，避免撑破报告卡片
  table: ({ children }) => (
    <div className="my-3 overflow-x-auto">
      <table>{children}</table>
    </div>
  ),
  code: ({ className, children }) => {
    if (isChartClassName(className)) {
      const raw = String(children ?? "");
      if (parseEmotionChartJson(raw)) {
        return <EmotionChart json={raw} />;
      }
      // 图表解析失败时由这里补回完整的代码块，外层 pre 不再重复包裹
      return (
        <pre>
          <code className={className}>{children}</code>
        </pre>
      );
    }
    return <code className={className}>{children}</code>;
  },
  pre: ({ children }: { children?: ReactNode }) => {
    const first = Array.isArray(children) ? children[0] : children;
    const isChartBlock =
      isValidElement(first) &&
      isChartClassName((first.props as { className?: unknown }).className);
    // 图表或失败代码块由 code 组件整体渲染，不能再嵌一层 pre
    return isChartBlock ? <>{children}</> : <pre>{children}</pre>;
  },
};

/** 旧版报告尾部的质量声明属于内部口径，展示时直接隐藏。 */
function stripLegacySections(markdown: string) {
  return markdown.replace(/\n##\s*质量声明[\s\S]*?(?=\n##\s|$)/g, "");
}

export function ReportMarkdown({ markdown }: { markdown: string }) {
  return (
    <ReactMarkdown remarkPlugins={[remarkGfm]} components={markdownComponents}>
      {stripLegacySections(markdown)}
    </ReactMarkdown>
  );
}
