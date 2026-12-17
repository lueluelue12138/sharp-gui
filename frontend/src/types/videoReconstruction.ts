import type { Task } from '@/types/task';
import type { PhotoItem } from '@/types/photoGallery';
import type { ModelAsset } from '@/types/modelAsset';

export type VideoReconstructionMode = 'auto' | 'object' | 'environment';
export type VideoReconstructionPresetQuality = 'preview' | 'high' | 'extreme';
export type VideoReconstructionQuality = VideoReconstructionPresetQuality | 'custom';
export type VideoReconstructionEngine = 'brush';
export type VideoReconstructionVramBudget = 'auto' | '8gb' | '12gb' | '16gb' | '24gb';
export type VideoReconstructionMatchingMethod = 'sequential' | 'exhaustive';
export type ReconstructionImageOrder = 'auto' | VideoReconstructionMatchingMethod;
export type ReconstructionCameraRelation = 'auto' | 'same' | 'different';

export interface ReconstructionSelection {
  items?: PhotoItem[];
  files?: File[];
  parent?: Pick<ModelAsset, 'id' | 'name' | 'reshoot_kind' | 'thumb_url' | 'source_count'>;
}

export interface VideoReconstructionCustomOptions {
  frame_count: number;
  max_num_iterations: number;
  matching_method: VideoReconstructionMatchingMethod;
  max_resolution: number;
}

export interface VideoReconstructionConfig {
  default_quality: VideoReconstructionPresetQuality;
  default_engine: VideoReconstructionEngine;
  vram_budget: VideoReconstructionVramBudget;
  keep_intermediate_files: boolean;
}

export interface VideoReconstructionToolStatus {
  name: string;
  category: 'required' | 'brush';
  required: boolean;
  available: boolean;
  native_camera?: boolean;
  version?: string | null;
  message?: string | null;
}

export interface VideoReconstructionDependencyGroup {
  available: boolean;
  tools: VideoReconstructionToolStatus[];
  message?: string | null;
}

export interface VideoReconstructionDependencies {
  required: VideoReconstructionDependencyGroup;
  brush: VideoReconstructionDependencyGroup;
  summary: {
    available: boolean;
    brush_available: boolean;
    checking?: boolean;
    checked_at?: number | null;
    cached?: boolean;
  };
}

export interface VideoReconstructionStatusResponse {
  config: VideoReconstructionConfig;
  dependencies: VideoReconstructionDependencies;
}

export interface VideoReconstructionRequest {
  video_id: string;
  mode: VideoReconstructionMode;
  quality: VideoReconstructionQuality;
  custom_options?: VideoReconstructionCustomOptions;
  engine: VideoReconstructionEngine;
  output_name?: string;
  keep_intermediate_files?: boolean;
  retain_project?: boolean;
}

export interface MaterialReconstructionRequest extends Omit<VideoReconstructionRequest, 'video_id'> {
  files: File[];
  media_ids: string[];
  parent_model_id?: string;
  image_order: ReconstructionImageOrder;
  camera_relation: ReconstructionCameraRelation;
}

export interface VideoReconstructionResponse {
  success: boolean;
  task?: Task;
  error?: string;
  code?: string;
  dependencies?: VideoReconstructionDependencies;
}
