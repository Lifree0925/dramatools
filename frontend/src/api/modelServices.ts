/** 模型服务库 API：Key 只写不读，列表仅返回 has_api_key。 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { deleteJson, getJson, postJson, putJson } from "./client";
import { modelSettingsKeys } from "./settings";

export interface ModelService {
  id: number;
  display_name: string;
  service_type: string;
  base_url: string;
  model_name: string;
  has_api_key: boolean;
  is_default: boolean;
  is_verified: boolean;
  last_test_error: string | null;
  created_at: string;
}

export interface ModelServiceCreateInput {
  display_name: string;
  service_type: string;
  base_url: string;
  api_key: string;
  model_name: string;
  set_default?: boolean;
}

export interface ModelServiceUpdateInput {
  display_name?: string;
  service_type?: string;
  base_url: string;
  model_name: string;
  api_key?: string;
}

export interface ModelServiceCreateResult {
  ok: boolean;
  service: ModelService | null;
  error: string | null;
}

export interface ModelServiceUpdateResult {
  ok: boolean;
  verified: boolean;
  error: string | null;
}

export interface ModelServiceTestResult {
  ok: boolean;
  latency_ms: number | null;
  model: string | null;
  error: string | null;
}

export interface ModelServiceDefaultResult {
  ok: boolean;
  service: ModelService;
}

export interface FetchModelsInput {
  base_url: string;
  /** 留空时后端复用已保存的默认槽/服务 Key */
  api_key?: string;
  service_id?: number;
}

export interface FetchModelsResult {
  ok: boolean;
  models: string[];
  error: string | null;
}

const modelServiceKeys = {
  list: ["model-services"] as const,
};

function useInvalidateModelServices() {
  const queryClient = useQueryClient();
  return () => {
    void queryClient.invalidateQueries({ queryKey: modelServiceKeys.list });
    // 默认服务与分层覆盖存在 settings 侧，变更后一并刷新
    void queryClient.invalidateQueries({ queryKey: modelSettingsKeys.detail });
  };
}

export function useModelServices() {
  return useQuery({
    queryKey: modelServiceKeys.list,
    queryFn: () => getJson<ModelService[]>("/model-services"),
    refetchOnWindowFocus: false,
  });
}

export function useCreateModelService() {
  const invalidate = useInvalidateModelServices();
  return useMutation({
    mutationFn: (input: ModelServiceCreateInput) =>
      postJson<ModelServiceCreateResult>("/model-services", input),
    onSuccess: invalidate,
  });
}

export function useUpdateModelService() {
  const invalidate = useInvalidateModelServices();
  return useMutation({
    mutationFn: (input: { id: number; payload: ModelServiceUpdateInput }) =>
      putJson<ModelServiceUpdateResult>(
        `/model-services/${input.id}`,
        input.payload,
      ),
    onSuccess: invalidate,
  });
}

export function useTestModelService() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (id: number) =>
      postJson<ModelServiceTestResult>(`/model-services/${id}/test`),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: modelServiceKeys.list });
    },
  });
}

export function useSetDefaultModelService() {
  const invalidate = useInvalidateModelServices();
  return useMutation({
    mutationFn: (id: number) =>
      postJson<ModelServiceDefaultResult>(`/model-services/${id}/default`),
    onSuccess: invalidate,
  });
}

export function useFetchModels() {
  return useMutation({
    mutationFn: (input: FetchModelsInput) =>
      postJson<FetchModelsResult>("/model-services/fetch-models", input),
  });
}

export function useDeleteModelService() {
  const invalidate = useInvalidateModelServices();
  return useMutation({
    mutationFn: (id: number) => deleteJson(`/model-services/${id}`),
    onSuccess: invalidate,
  });
}
