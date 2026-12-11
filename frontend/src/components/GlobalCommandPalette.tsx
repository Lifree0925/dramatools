import { useNavigate } from "react-router-dom";
import { useProjects } from "../api/projects";
import { useShows } from "../api/reports";
import { useTasks } from "../api/tasks";
import { CommandPalette } from "./workbench/CommandPalette";

/** 全局搜索浮层：挂载在应用外壳，任何页面都能唤起（Ctrl+K / 顶栏搜索按钮）。 */
export default function GlobalCommandPalette({ onClose }: { onClose: () => void }) {
  const navigate = useNavigate();
  const projectsQuery = useProjects();
  const tasksQuery = useTasks();
  const approvedQuery = useShows();

  return (
    <CommandPalette
      projects={projectsQuery.data ?? []}
      shows={approvedQuery.data ?? []}
      tasks={tasksQuery.data ?? []}
      onCreateProject={() => {
        onClose();
        // 拆解项目的创建弹窗归工作台所有，通过查询参数跨页面唤起
        navigate("/?create=1");
      }}
      onClose={onClose}
    />
  );
}
