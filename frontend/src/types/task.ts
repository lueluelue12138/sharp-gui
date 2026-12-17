// Task status enum
export type TaskStatus = 'pending' | 'running' | 'processing' | 'completed' | 'failed' | 'cancelled';

export type ReconstructionPhase = 'prepare' | 'restore' | 'views' | 'features' | 'retrieve'
  | 'match' | 'map' | 'dataset' | 'train' | 'export' | 'project' | 'spz' | 'done';

export interface ReconstructionProgress {
  phase: ReconstructionPhase;
  elapsed_seconds: number;
  quiet_seconds: number;
  phase_seconds: Partial<Record<ReconstructionPhase, number>>;
  adjusting?: boolean;
  attempt?: number;
  training_attempt?: number;
  source_width?: number;
  source_height?: number;
  duration_seconds?: number;
  sampling_fps?: number;
  planned_views?: number;
  prepared_views?: number;
  feature_views?: number;
  new_views?: number;
  matching_pairs?: number;
  matching_block?: number;
  matching_blocks?: number;
  registered_views?: number;
  registered_new?: number;
  camera_count?: number;
  sfm_points?: number;
  training_width?: number;
  iterations?: number;
  iteration?: number;
  splats?: number;
  max_splats?: number;
  steps_per_second?: number;
  training_remaining_seconds?: number;
  solver?: 'caspar' | 'ceres' | 'ceres-fallback';
  initialization?: 'parent' | 'sfm' | 'joint_rebuild';
}

// Task from API
export interface Task {
  id: string;
  filename: string;
  status: TaskStatus;
  kind?: 'image_sharp' | 'video_3dgs' | string;
  progress?: number;
  stage?: string; // e.g., "preprocessing", "training", etc.
  error?: string;
  error_code?: string | null;
  created_at?: string | number;
  source_media_id?: string;
  source_id?: string;
  source_media_version?: { size: number; mtime: number };
  source_name?: string;
  source_count?: number;
  source_media_type?: 'video' | 'multiview';
  parent_model_id?: string;
  jobs_ahead?: number;
  mode?: string;
  quality?: string;
  custom_options?: {
    frame_count?: number;
    max_num_iterations?: number;
    max_resolution?: number;
    matching_method?: string;
  };
  engine?: string;
  resolved_engine?: string;
  vram_budget?: string;
  output_name?: string;
  started_at?: number;
  completed_at?: number;
  details?: {
    reconstruction?: ReconstructionProgress;
    warnings?: Array<{
      code: string;
      message: string;
    }>;
  };
}

// API response for tasks
export interface TasksResponse {
  tasks: Task[];
  has_active: boolean;
}

// Generate API response
export interface GenerateResponse {
  success: boolean;
  tasks?: Task[];
  error?: string;
}
