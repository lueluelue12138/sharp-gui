import type { ViewerTransformState } from '@/types/viewerQuickControls';
import type { ViewerCameraHint, ViewerOrientationHint } from '@/types/modelPreview';

export type ModelAssetFormat = 'ply' | 'spz' | 'splat' | 'rad';

export type ModelAssetSourceType = 'generated' | 'imported' | 'video';

export type ModelAssetSourceFilter = 'all' | ModelAssetSourceType;

export type ModelAssetFormatFilter = 'all' | ModelAssetFormat;

export type ModelAssetSort =
  | 'modified_desc'
  | 'modified_asc'
  | 'created_desc'
  | 'created_asc'
  | 'name_asc'
  | 'name_desc'
  | 'size_desc'
  | 'size_asc';

export type ModelAssetDensity = 'comfortable' | 'compact' | 'expanded';

export type ModelAssetThumbnailState = 'ready' | 'missing' | 'pending' | 'error';

export interface ModelGenerationSummary {
  schema_version: number;
  kind: string;
  engine: string;
  engine_version?: string;
  engine_commit?: string;
  recipe_version?: string;
  duration_seconds?: number;
  stage_durations?: Record<string, number>;
  phase_durations?: Record<string, number>;
  started_at?: string;
  completed_at?: string;
  quality?: string;
  device?: string;
  source_width?: number;
  source_height?: number;
  source_duration_seconds?: number;
  sampling_fps?: number;
  extracted_frames?: number;
  registered_frames?: number;
  registration_ratio?: number;
  source_count?: number;
  previous_registered?: number;
  added_views?: number;
  added_registered?: number;
  camera_count?: number;
  initialization?: 'parent' | 'joint_rebuild' | 'sfm';
  training_iterations?: number;
  training_resolution?: number;
  max_splats?: number;
  splat_count?: number;
}

export interface ModelAssetFile {
  format: ModelAssetFormat;
  filename: string;
  size: number;
  url: string;
  download_url?: string | null;
  modified_at?: string | null;
  primary?: boolean;
  source_media_type?: string | null;
  viewer_orientation?: ViewerOrientationHint | null;
  viewer_camera?: ViewerCameraHint | null;
  viewer_transform?: ViewerTransformState | null;
}

export interface ModelAsset {
  generation?: ModelGenerationSummary | null;
  source_generation_kind?: 'edited' | 'reconstruction';
  source_parent_asset_id?: string | null;
  reconstruction_parent_id?: string | null;
  reshoot_kind?: 'incremental' | 'rebuild' | null;
  source_count?: number | null;
  quality?: string | null;
  id: string;
  name: string;
  source_type: ModelAssetSourceType;
  source_label?: string | null;
  primary_format: ModelAssetFormat | null;
  formats: ModelAssetFormat[];
  files?: ModelAssetFile[];
  size: number;
  primary_size?: number | null;
  created_at?: string | null;
  updated_at?: string | null;
  default_open_url?: string | null;
  default_open_format?: ModelAssetFormat | null;
  download_url?: string | null;
  thumb_url?: string | null;
  thumb_version?: number | null;
  thumbnail_state?: ModelAssetThumbnailState | string | null;
  thumbnail_kind?: string | null;
  available: boolean;
  editor_supported?: boolean;
  editor_error?: string | null;
  tags: string[];
  note?: string | null;
  is_generated?: boolean;
  is_imported?: boolean;
  source_media_type?: string | null;
  viewer_orientation?: ViewerOrientationHint | null;
  viewer_camera?: ViewerCameraHint | null;
  viewer_transform?: ViewerTransformState | null;
  source_media_id?: string | null;
  source_name?: string | null;
  source_video_url?: string | null;
  image_url?: string | null;
  point_count?: number | string | null;
  bounding_box?: string | number[] | null;
  coordinate_system?: string | null;
  attributes?: string | string[] | null;
  compression?: string | null;
  version?: string | null;
  metadata?: Record<string, unknown>;
}

export interface ModelAssetListCounts {
  all: number;
  generated: number;
  imported: number;
  video: number;
}

export type ModelAssetFormatCounts = Record<ModelAssetFormat, number>;

export interface ModelAssetListResponse {
  items: ModelAsset[];
  total: number;
  total_size: number;
  next_cursor: string | null;
  cursor: string;
  limit: number;
  counts: ModelAssetListCounts;
  format_counts: ModelAssetFormatCounts;
  available_tags: string[];
  sort: ModelAssetSort;
  source: ModelAssetSourceFilter;
  format: ModelAssetFormatFilter;
  tag?: string | null;
}

export interface ModelAssetListParams {
  source?: ModelAssetSourceFilter;
  format?: ModelAssetFormatFilter;
  tag?: string | null;
  sort?: ModelAssetSort;
  cursor?: string | null;
  limit?: number;
  refresh?: boolean;
}

export interface ModelAssetImportFailure {
  filename: string;
  code: string;
  error: string;
}

export interface ModelAssetImportResult {
  success: boolean;
  error?: string;
  code?: string;
  assets: ModelAsset[];
  failed: ModelAssetImportFailure[];
}

export interface ModelAssetBatchFailure {
  id: string;
  code: string;
}

export interface ModelAssetDownloadResult {
  download_id: string;
  download_url: string;
  download_name: string;
  downloaded: number;
  failed: ModelAssetBatchFailure[];
}

export interface ModelAssetDeleteResult {
  success: boolean;
  deleted_ids: string[];
  failed: ModelAssetBatchFailure[];
}

export interface ModelAssetProfileInput {
  display_name?: string;
  name?: string;
  tags?: string[];
  note?: string;
}
