/** 翻译工作区类型：与翻译接口 DTO 对齐。 */

export interface Project {
  id: string;
  name: string;
  source_language: string;
  target_language: string;
  active_source_document_id: string | null;
  storage_path: string | null;
  created_at: string;
  updated_at: string;
}

export interface Chapter {
  id: string;
  chapter_no: number;
  title: string | null;
  source_start: number;
  source_end: number;
}

export interface Scene {
  id: string;
  chapter_id: string;
  scene_no: number;
  heading: string | null;
  location?: string | null;
  time_label?: string | null;
  source_start: number;
  source_end: number;
}

export interface Segment {
  id: string;
  project_id?: string;
  source_document_id?: string;
  chapter_id: string | null;
  scene_id: string | null;
  segment_no: number;
  segment_type: "heading" | "dialogue" | "narrative" | "other" | "outline";
  speaker_name: string | null;
  source_text: string;
  source_start: number;
  source_end: number;
}

export interface LatestTranslation {
  segment_id: string;
  target_text: string;
  review_status: string;
  freshness_status: string;
  version: number;
  model_name: string;
}

export interface TaskUsage {
  requests?: number;
  failed_requests?: number;
  cache_hits?: number;
  cached_tokens?: number;
  cache_token_rate?: number;
  prompt_tokens?: number;
  completion_tokens?: number;
  reasoning_tokens?: number;
  api_total_tokens?: number;
  latency_ms?: number;
  by_stage?: Record<
    string,
    {
      requests?: number;
      prompt_tokens?: number;
      completion_tokens?: number;
      cached_tokens?: number;
      total_tokens?: number;
      latency_ms?: number;
    }
  >;
}

export interface TaskLiveInfo {
  active_calls: number;
  oldest_seconds?: number | null;
  stages?: string[];
  models?: string[];
}

export interface TaskInfo {
  id: string;
  task_type: string;
  status: string;
  progress: Record<string, unknown>;
  error_message: string | null;
  error_code?: string | null;
  created_at: string | null;
  started_at?: string | null;
  active_seconds?: number;
  elapsed_seconds?: number;
  last_activity_at?: string | null;
  live?: TaskLiveInfo;
  project_id?: string;
  project_name?: string;
  model?: string;
  archived?: boolean;
  usage?: TaskUsage;
  stage?: string;
  stage_label?: string;
  progress_detail_json?: Record<string, unknown>;
  progress_percent?: number;
  updated_at?: string | null;
}

export interface ParseReport {
  total_chars: number;
  covered_chars: number;
  uncovered_chars: number;
  chapter_count: number;
  scene_count: number;
  dialogue_count: number;
  narrative_count: number;
  heading_count: number;
  other_count: number;
  anomalies: string[];
  parser_version: string;
  coverage_ok: boolean;
}

export interface ProviderInfo {
  id: string;
  display_name: string;
  base_url: string;
  model_name: string;
  credential_ref: string;
  has_credential: boolean;
  masked_key: string | null;
  is_default: boolean;
  is_verified: boolean;
  last_tested_at: string | null;
  last_test_error: string | null;
  config_version: number;
}

export interface ExportResult {
  filename: string;
  format: "md" | "txt" | "docx";
  content: string | null;
  content_base64: string | null;
  report: {
    segments: number;
    untranslated: number;
    issues_total: number;
    high_critical_issues: number;
  };
}

export interface KnowledgeEntry {
  id: string;
  item_type: string;
  canonical_key: string;
  /** 后端同时返回对象与序列化字符串，页面读取 data_json，新代码可直接用 data */
  data: Record<string, unknown>;
  data_json: string;
  status: string;
  source: string;
  version: number;
  aliases?: string[];
  occurrence_count?: number | null;
  effective_policy?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
}

export interface VoiceRewriteExample {
  neutral_line: string;
  in_voice_line: string;
}

export interface VoiceCard {
  id: string;
  speaker: string;
  item_type: "voice";
  data: {
    english_name?: string;
    speaking_style?: string;
    emotional_range?: Record<string, string>;
    address_habits?: string;
    language_taboos?: string[];
    rewrite_examples?: VoiceRewriteExample[];
    sample_count?: number;
    prompt_version?: string;
    generated_model?: string;
  };
  status: string;
  source: string;
  version: number;
  aliases: string[];
  created_at?: string | null;
  updated_at?: string | null;
}

export interface VoiceCardGenerationResult {
  status: "completed";
  character_count: number;
  voice_card_count: number;
  batch_count: number;
  model: string;
  config_source: "project_default" | "task_snapshot";
}

export interface ChapterStoryline {
  id: string;
  chapter_id: string;
  chapter_no: number;
  chapter_title: string;
  card_json: string;
  status: string;
  version: number;
}
