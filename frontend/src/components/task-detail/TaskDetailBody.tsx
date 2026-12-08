/** 任务详情主体：概览、锚点确认与产物入口，任务详情页与项目页内联共用。 */

import { useMemo, useState } from "react";
import { useVideoAnchors, type TaskDetail } from "../../api/artifacts";
import { AwaitingReviewCard } from "./AwaitingReviewCard";
import { EpisodePanels } from "./EpisodePanels";
import { TaskSummaryCard } from "./TaskSummaryCard";

export function TaskDetailBody({ detail }: { detail: TaskDetail }) {
  const videos = useMemo(
    () =>
      [...detail.videos].sort(
        (a, b) =>
          (a.ep_no ?? Number.MAX_SAFE_INTEGER) -
            (b.ep_no ?? Number.MAX_SAFE_INTEGER) || a.id - b.id,
      ),
    [detail.videos],
  );
  const [selectedVideoId, setSelectedVideoId] = useState<number | null>(null);
  const currentVideo =
    videos.find((video) => video.id === selectedVideoId) ?? videos[0] ?? null;
  // L1 角色徽标要对照锚点帧，页面层取一次后随 props 下发，避免场景卡各自请求
  const anchorsQuery = useVideoAnchors(
    currentVideo?.id ?? 0,
    currentVideo?.has_l1 === true,
  );

  return (
    <div className="space-y-4">
      <TaskSummaryCard detail={detail} />
      {detail.stage === "awaiting_review" && (
        <AwaitingReviewCard detail={detail} />
      )}
      <EpisodePanels
        videos={videos}
        currentVideo={currentVideo}
        onSelectVideo={setSelectedVideoId}
        anchors={anchorsQuery.data?.anchors ?? []}
        project={detail.project}
        projectCards={detail.project_cards}
      />
    </div>
  );
}
