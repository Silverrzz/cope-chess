import type { Variant } from '@/components/chess/chess'
import type { EngineVersionTag } from '@/components/engines/types'
export type Id = number

export interface EngineArtifact {
  url: string
  sha256: string
  size: number
  format: 'cope-tar-gzip-v1'
  entrypoint: string
  platform: 'linux-x86_64'
}

export interface Engine {
  id: Id
  engine_id: Id
  name: string
  author?: string
  version: string
  git_host_id: Id | null
  repository_url: string
  repository_full_name: string
  source_ref: string
  source_kind: 'release' | 'commit'
  dockerfile_path: string
  dockerfile: string
  build_hash: string
  distribution: 'managed' | 'worker_local'
  worker_local_key: string | null
  artifact: EngineArtifact | null
  uci_options: Record<string, string | number | boolean>
  active: boolean
  benchmark_current?: boolean
  worker_local_count?: number
  engine_active?: boolean
  public_hidden?: boolean
  tags?: EngineVersionTag[]
  created_at?: string
}

export interface EngineBenchmarkJob {
  id: Id
  build_hash: string
  hardware_key: string
  status: 'queued' | 'running' | 'succeeded' | 'failed'
  attempt: number
  scheduled_at: string
  started_at: string | null
  finished_at: string | null
  error: string
  output: string
  benchmarker: { id: Id | null; label: string; status: string | null } | null
  hardware: { cpu_model: string; physical_cores: number; logical_cores: number; ram_gb: number; transparent_hugepages?: TransparentHugepageInfo | null } | null
  result: { nps: number; elapsed_ms: number; recorded_at: string; artifact_sha256: string | null } | null
}

export interface EngineFamily {
  id: Id
  name: string
  author?: string
  active: boolean
  versions: Engine[]
}

export interface Badge {
  id: Id
  name: string
  emoji: string
  description: string
  created_at: string
}

export interface OpeningSuite {
  variant?: string
  rules_revision?: string
  id: Id
  name: string
  description?: string
  created_at?: string
}

export type TournamentFormat = 'round_robin' | 'swiss' | 'knockout' | 'gauntlet'
export type TimeControlCategory = 'increment' | 'movetime' | 'movestogo' | 'movenodes'

export type FormatOptions =
  | { cycles: number; games_per_engine?: number | null; initial_participants?: number[] | null }
  | { rounds: number }
  | { tiebreak: 'extra_pair' }
  | { hero_engine_id: number; cycles: number }

export type TimeControl =
  | { category: 'increment'; initial_ms: number; increment_ms: number }
  | { category: 'movetime'; move_time_ms: number }
  | { category: 'movestogo'; initial_ms: number; moves_to_go: number }
  | { category: 'movenodes'; nodes: number }

export interface TournamentSettings {
  exclude_from_all_workers?: boolean
  variant?: Variant
  rules_revision?: string
  format: TournamentFormat
  format_options: FormatOptions
  time_control: TimeControl
  concurrency: number
  opening_suite_id: number | null
  adjudication: {
    draw: {
      min_fullmove: number
      max_abs_cp: number
      consecutive_plies: number
    } | null
    resign: {
      min_abs_cp: number
      consecutive_plies: number
    } | null
    max_moves: number | null
  }
  rated: boolean
  lag_compensation_ms: number
}

export interface TournamentConfig extends TournamentSettings {
  participants: number[]
  engine_threads: number
  engine_hash_mb: number
  uci_options: Record<string, string | number | boolean>
  clock_reference_hardware_key?: string | null
}

export interface Tournament {
  id: Id
  name: string
  config: TournamentConfig
  status: string
  historical?: boolean
  current_round?: number
  created_at?: string
  scheduled_start_at?: string | null
  started_at?: string | null
  finished_at?: string | null
}

export interface TournamentEstimate {
  estimated_finish_at: string | null
  estimated_remaining_seconds: number | null
  median_game_seconds: number | null
  sample_size: number
  remaining_games: number
  projected_total_games: number
  concurrency: number
  confidence: 'high' | 'medium' | 'low' | 'unavailable'
  basis: 'tournament' | 'historical' | 'unavailable'
  state: 'estimated' | 'paused' | 'complete' | 'unavailable'
}

export interface Game {
  id: Id
  tournament_id: Id
  source_tournament_id?: Id | null
  round: number
  white_engine_id: Id
  black_engine_id: Id
  status: string
  result?: string | null
  termination?: string | null
  started_at?: string | null
  finished_at?: string | null
}

export interface DonorWorker {
  id: number
  label: string
  donor_name: string | null
  retired: boolean
}

export interface TransparentHugepageInfo {
  enabled: 'always' | 'madvise' | 'never' | null
  defrag: 'always' | 'defer' | 'defer+madvise' | 'madvise' | 'never' | null
  sizes: Record<string, 'always' | 'madvise' | 'never' | 'inherit'>
}

export interface Worker {
  id: Id
  label: string
  status: string
  token_expires_at?: string | null
  session_id?: string | null
  worker_identity_id?: number | null
  app_version?: string | null
  protocol_version?: number | null
  machine_id?: string | null
  core_limit?: number | null
  tournament_scope?: 'all' | 'selected'
  last_seen?: string | null
  hw?: {
    cpu_model: string
    physical_cores: number
    logical_cores: number
    ram_gb: number
    ram_mb?: number | null
    gpu?: string | null
    os?: string
    python?: string
    transparent_hugepages?: TransparentHugepageInfo | null
    bench?: { nps_probe?: number | null }
  } | null
}

export interface WorkerRow {
  worker: Worker
  status: string
  machine?: { status: string; label: string; detail: string }
  session?: { status: string; label: string; detail: string }
  token?: { status: string; label: string; detail: string }
  work?: { summary: string; detail?: string; meta?: string; href?: string | null }
}

export interface FormSeed {
  is_new?: boolean
  name: string
  config: TournamentConfig
  engine_options: Engine[]
  tak_engine_ids?: Id[]
  opening_suites: OpeningSuite[]
  clock_reference_profiles?: Array<{
    hardware_key: string
    machine_id: string
    hw: { cpu_model: string; physical_cores: number }
  }>
}
