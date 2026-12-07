/** 模型配置 API：GET 只回 has_api_key，PUT 中 api_key 留空表示沿用旧值。 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { getJson, putJson } from "./client";

export interface EndpointSettings {
  base_url: string;
  model_name: string;
  has_api_key: boolean;
  /** 层覆盖引用模型服务库时非空；旧三件套形态为 null */
  service_id: number | null;
}

export interface ModelSettings {
  default_model: EndpointSettings;
  asr: EndpointSettings;
  layer_overrides: Record<string, EndpointSettings>;
  anchor_review: boolean;
  /** {base_url: [model_name, ...]}，模型名下拉的可选值，后端在保存时自动归集 */
  model_options: Record<string, string[]>;
  updated_at: string | null;
}

export interface EndpointPayload {
  base_url: string;
  api_key: string;
  model_name: string;
  /** 非空表示该层引用模型服务库，后端会忽略其余三件套字段 */
  service_id?: number;
}

export interface ModelSettingsPayload {
  default_model: EndpointPayload;
  asr: EndpointPayload;
  layer_overrides: Record<string, EndpointPayload>;
  anchor_review: boolean;
  /** 传出的分组按 base_url 覆盖后端列表，用于删除模型；未传的分组保持不变 */
  model_options?: Record<string, string[]>;
}

export const modelSettingsKeys = {
  detail: ["settings", "model"] as const,
};

export interface LibraryLabels {
  [groupKey: string]: string;
}

export const libraryLabelKeys = {
  all: ["settings", "library-labels"] as const,
};

export function useLibraryLabels() {
  return useQuery({
    queryKey: libraryLabelKeys.all,
    queryFn: () => getJson<LibraryLabels>("/settings/library-labels"),
  });
}

export function useSaveLibraryLabel() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: { key: string; title: string }) =>
      putJson<LibraryLabels>("/settings/library-labels", input),
    onSuccess: (labels) => {
      queryClient.setQueryData(libraryLabelKeys.all, labels);
    },
  });
}

export function useModelSettings() {
  return useQuery({
    queryKey: modelSettingsKeys.detail,
    queryFn: () => getJson<ModelSettings>("/settings/model"),
    // 窗口重新聚焦时若自动重取，会用服务端数据覆盖用户尚未保存的编辑
    refetchOnWindowFocus: false,
  });
}

export function useSaveModelSettings() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (payload: ModelSettingsPayload) =>
      putJson<ModelSettings>("/settings/model", payload),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: modelSettingsKeys.detail });
    },
  });
}

/** 覆盖某一 base_url 的模型名分组（空列表删整组）：模型下拉框的删除入口。 */
export function useUpdateModelOptions() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: { base_url: string; names: string[] }) =>
      putJson<{ model_options: Record<string, string[]> }>(
        "/settings/model-options",
        input,
      ),
    onSuccess: (data) => {
      queryClient.setQueryData<ModelSettings>(
        modelSettingsKeys.detail,
        (current) =>
          current === undefined
            ? current
            : { ...current, model_options: data.model_options },
      );
    },
  });
}
