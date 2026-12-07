import { useEffect, useRef } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { isActiveTask, taskKeys, useTasks, type TaskStage } from "../api/tasks";
import { showKeys } from "../api/reports";
import { projectKeys } from "../api/projects";
import { videoKeys } from "../api/videos";

const TERMINAL_STAGES = new Set<TaskStage>(["done", "failed", "canceled"]);

/**
 * 全局监听任务终态：完成后主动失效报告/项目/剧集缓存。
 * 任务列表本身会轮询，但爆款库报告与项目详情不会，跨页停留时需要这一下。
 */
export function useTaskCompletionRefresh() {
  const queryClient = useQueryClient();
  const tasksQuery = useTasks(false);
  const previousStages = useRef<Map<number, TaskStage> | null>(null);

  useEffect(() => {
    const tasks = tasksQuery.data;
    if (tasks === undefined) return;
    const previous = previousStages.current;
    previousStages.current = new Map(
      tasks.map((task) => [task.id, task.stage]),
    );
    // 首次加载只建基线，不把页面打开前的历史任务当成“刚完成”。
    if (previous === null) return;
    const completed = tasks.some((task) => {
      const old = previous.get(task.id);
      return (
        old !== undefined &&
        isActiveTask({ ...task, stage: old }) &&
        TERMINAL_STAGES.has(task.stage)
      );
    });
    if (!completed) return;
    void queryClient.invalidateQueries({ queryKey: taskKeys.all });
    void queryClient.invalidateQueries({ queryKey: showKeys.all });
    void queryClient.invalidateQueries({ queryKey: projectKeys.list });
    void queryClient.invalidateQueries({ queryKey: videoKeys.list });
  }, [queryClient, tasksQuery.data]);
}
