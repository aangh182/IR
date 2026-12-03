export type Health = {
  status: string
  version: string
  db: string
  db_ready: boolean
  index_ready: boolean
  index_count: number | null
  index_model: string | null
  loaded_models?: string[]
}

export type Stats = {
  videos: number
  shots: number
  keyframes: number
  follow_frames: number
  asr_segments: number
}

export type FrameOption = {
  ts_ms: number
  start_ms: number
  end_ms: number
  url: string
  is_keyframe: boolean
}

export type Hit = {
  video_id: string
  shot_idx: number
  start_ms: number
  end_ms: number
  score: number
  confidence: number
  kf_uid: number | null
  keyframe_url: string
  is_boilerplate: boolean
  frames: FrameOption[]
  evidence: {
    ocr: string
    asr: string
    objects: string[]
    object_counts: Record<string, number>
  }
}

export type ModelInfo = {
  name: string
  model: string
  dim: number
  encoder: string
  available: boolean
  keyframes: number | null
  boilerplate: number | null
  default: boolean
}

export type ObjectFacet = {
  label: string
  category: string
  keyframes: number
  videos: number
}

export type ObjectFilter = {
  label: string
  minCount: number
}

export type SearchResponse = {
  query_id: string
  query: string
  translated_query: string
  model: string
  elapsed_ms: number
  results: Hit[]
  dres_payload: unknown
}

export type ChainEvent = {
  position: number
  hit: Hit
  score: number
  ts_ms: number
}

export type ChainHit = {
  video_id: string
  score: number
  start_ms: number
  end_ms: number
  span_ms: number
  collapsed: boolean
  events: ChainEvent[]
}

export type SequentialResponse = {
  query_id: string
  queries: string[]
  translated_queries: string[]
  model: string
  elapsed_ms: number
  chains: ChainHit[]
}

export type DresTask = {
  name: string
  task_group: string
  task_type: string
  duration: number | null
  is_visual: boolean
}

export type DresEvaluation = {
  id: string
  name: string
  status: string
  type: string
}

export type DresStatus = {
  configured: boolean
  base_url?: string
  user: { id: string; username: string; role: string } | null
  evaluation: DresEvaluation | null
  evaluations?: DresEvaluation[]
  needs_choice?: boolean
  task: DresTask | null
  session_hint?: string | null
  session_source?: 'env' | 'config' | 'state' | null
  error?: string
}

export type DresQuery = {
  configured: boolean
  evaluation_name?: string | null
  evaluation_id?: string
  task_id?: string | null
  task_template_id?: string | null
  task_name?: string
  task_group?: string
  task_type?: string
  task_status?: string
  time_left?: number | null
  query: string
  segments: string[]
  has_image: boolean
  error?: string | null
}

export type DresSubmitKind = 'kis' | 'vkis' | 'qa' | 'trake' | 'raw'

export type DresSubmitRequest = {
  kind: DresSubmitKind
  video_id?: string | null
  ts_ms?: number | null
  answer?: string | null
  frame_ids?: number[] | null
  payload?: unknown
  task_id?: string | null
  evaluation_id?: string | null
}

export type DresSubmitResult = {
  status?: boolean
  submission?: string
  description?: string
  http_status?: number
  category?: 'correct' | 'wrong' | 'review' | 'unknown'
  answers?: unknown[]
  detail?: string
}
