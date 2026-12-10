from __future__ import annotations

import hashlib
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from cope.variants import VariantId, get_variant


WORKER_PROTOCOL_VERSION = 21
WORKER_SEARCH_SUBPROTOCOL = "cope-search-v1"
BENCHMARK_PROTOCOL_VERSION = 16
PROTOCOL_VERSION = WORKER_PROTOCOL_VERSION
ENGINE_PROCESS_MEMORY_OVERHEAD_MB = 64
WORKER_MEMORY_RESERVE_MIN_MB = 2048
UciOptionValue = str | int | bool
WorkerLocalEngineKey = Annotated[
    str,
    Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$"),
]


def worker_memory_capacity_mb(total_ram_mb: int) -> int:
    reserve = max(WORKER_MEMORY_RESERVE_MIN_MB, total_ram_mb // 10)
    return max(1, total_ram_mb - reserve)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class WorkerResources(StrictModel):
    threads: int = Field(gt=0)
    hash_mb: int = Field(gt=0)

    def can_run(self, required: WorkerResources) -> bool:
        return self.threads >= required.threads and self.hash_mb >= required.hash_mb


class WorkerResourceTelemetry(StrictModel):
    cpu_percent: float = Field(ge=0, le=100, allow_inf_nan=False)
    memory_used_mb: float = Field(ge=0, allow_inf_nan=False)
    memory_total_mb: float = Field(gt=0, allow_inf_nan=False)
    memory_available_mb: float = Field(ge=0, allow_inf_nan=False)
    coordinator_cpu_cores: float = Field(ge=0, allow_inf_nan=False)
    coordinator_memory_mb: float = Field(ge=0, allow_inf_nan=False)
    engine_cpu_cores: float = Field(ge=0, allow_inf_nan=False)
    engine_memory_mb: float = Field(ge=0, allow_inf_nan=False)
    disk_used_mb: float = Field(ge=0, allow_inf_nan=False)
    disk_free_mb: float = Field(ge=0, allow_inf_nan=False)
    disk_total_mb: float = Field(gt=0, allow_inf_nan=False)
    worker_local_engine_keys: tuple[WorkerLocalEngineKey, ...] | None = Field(
        default=None,
        max_length=500,
    )

    @field_validator("worker_local_engine_keys")
    @classmethod
    def validate_worker_local_engine_keys(
        cls,
        value: tuple[str, ...] | None,
    ) -> tuple[str, ...] | None:
        if value is not None and len(set(value)) != len(value):
            raise ValueError("worker-local engine keys must be unique")
        return value


class TimeControlCategory(StrEnum):
    INCREMENT = "increment"
    MOVETIME = "movetime"
    MOVESTOGO = "movestogo"
    MOVENODES = "movenodes"


class IncrementTimeControl(StrictModel):
    category: Literal["increment"] = "increment"
    initial_ms: int = Field(gt=0)
    increment_ms: int = Field(ge=0)


class MoveTimeControl(StrictModel):
    category: Literal["movetime"] = "movetime"
    move_time_ms: int = Field(gt=0)


class MovesToGoTimeControl(StrictModel):
    category: Literal["movestogo"] = "movestogo"
    initial_ms: int = Field(gt=0)
    moves_to_go: int = Field(gt=0)


class MoveNodesTimeControl(StrictModel):
    category: Literal["movenodes"] = "movenodes"
    nodes: int = Field(gt=0)


TimeControl = Annotated[
    IncrementTimeControl | MoveTimeControl | MovesToGoTimeControl | MoveNodesTimeControl,
    Field(discriminator="category"),
]


class DrawAdjudicationRule(StrictModel):
    min_fullmove: int = Field(gt=0)
    max_abs_cp: int = Field(ge=0)
    consecutive_plies: int = Field(gt=0)

    @field_validator("consecutive_plies")
    @classmethod
    def require_engine_agreement(cls, value: int) -> int:
        return max(value, 2)


class ResignAdjudicationRule(StrictModel):
    min_abs_cp: int = Field(gt=0)
    consecutive_plies: int = Field(gt=0)

    @field_validator("consecutive_plies")
    @classmethod
    def require_engine_agreement(cls, value: int) -> int:
        return max(value, 2)


class AdjudicationConfig(StrictModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    draw: DrawAdjudicationRule | None = None
    resign: ResignAdjudicationRule | None = None
    max_moves: int | None = Field(default=None, gt=0)


class EngineArtifactSpec(StrictModel):
    url: str = Field(min_length=1, max_length=1000)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size: int = Field(gt=0)
    format: Literal["cope-tar-gzip-v1"] = "cope-tar-gzip-v1"
    entrypoint: str = Field(default="engine", pattern=r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,255}$")
    platform: Literal["linux-x86_64"] = "linux-x86_64"

    @field_validator("entrypoint")
    @classmethod
    def validate_entrypoint(cls, value: str) -> str:
        if value.startswith("/") or ".." in value.split("/"):
            raise ValueError("artifact entrypoint must stay inside the artifact")
        return value


class EngineSpec(StrictModel):
    engine_id: int = Field(gt=0)
    name: str = Field(min_length=1, max_length=80)
    author: str = Field(default="", max_length=120)
    version: str = Field(min_length=1, max_length=80)
    repository_url: str = Field(default="", max_length=1000)
    source_ref: str = Field(default="", max_length=200)
    dockerfile: str = Field(default="", max_length=100_000)
    build_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    distribution: Literal["managed", "worker_local"] = "managed"
    worker_local_key: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$",
    )
    artifact: EngineArtifactSpec | None = None
    uci_options: dict[str, UciOptionValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_distribution(self) -> EngineSpec:
        if self.distribution == "worker_local":
            if self.worker_local_key is None:
                raise ValueError("worker-local engines require a local key")
            if self.artifact is not None:
                raise ValueError("worker-local engines cannot have a published artifact")
        elif self.worker_local_key is not None:
            raise ValueError("managed engines cannot have a worker-local key")
        return self

    @field_validator("uci_options")
    @classmethod
    def validate_uci_options(cls, value: dict[str, UciOptionValue]) -> dict[str, UciOptionValue]:
        for name in value:
            if not name.strip():
                raise ValueError("uci option names must be non-empty")
        return value



class TournamentFormat(StrEnum):
    ROUND_ROBIN = "round_robin"
    SWISS = "swiss"
    KNOCKOUT = "knockout"
    GAUNTLET = "gauntlet"


class KnockoutTiebreak(StrEnum):
    ARMAGEDDON = "armageddon"
    EXTRA_PAIR = "extra_pair"


class RoundRobinFormatOptions(StrictModel):
    cycles: int = Field(default=1, gt=0)
    games_per_engine: int | None = Field(default=None, gt=0)
    initial_participants: list[int] | None = None


class SwissFormatOptions(StrictModel):
    rounds: int = Field(gt=0)


class KnockoutFormatOptions(StrictModel):
    tiebreak: Literal["extra_pair"] = "extra_pair"


class GauntletFormatOptions(StrictModel):
    hero_engine_id: int = Field(gt=0)
    cycles: int = Field(default=1, gt=0)


FormatOptions = (
    RoundRobinFormatOptions | SwissFormatOptions | KnockoutFormatOptions | GauntletFormatOptions
)


class TournamentConfig(StrictModel):
    variant: VariantId = "standard"
    rules_revision: str = ""
    format: TournamentFormat
    format_options: FormatOptions
    participants: list[int] = Field(min_length=2)
    time_control: TimeControl
    concurrency: int = Field(default=0, ge=0)
    exclude_from_all_workers: bool = False
    opening_suite_id: int | None = Field(default=None, gt=0)
    adjudication: AdjudicationConfig
    rated: bool = True
    lag_compensation_ms: int = Field(default=250, ge=0)
    engine_threads: int = Field(default=1, gt=0)
    engine_hash_mb: int = Field(default=16, gt=0)
    uci_options: dict[str, UciOptionValue] = Field(default_factory=dict)
    clock_reference_hardware_key: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @field_validator("participants")
    @classmethod
    def validate_participants(cls, value: list[int]) -> list[int]:
        if any(engine_id <= 0 for engine_id in value):
            raise ValueError("participant engine ids must be positive")
        if len(set(value)) != len(value):
            raise ValueError("participants must be unique")
        return value

    @field_validator("uci_options")
    @classmethod
    def validate_tournament_uci_options(
        cls,
        value: dict[str, UciOptionValue],
    ) -> dict[str, UciOptionValue]:
        for name in value:
            if not name.strip():
                raise ValueError("UCI option names must be non-empty")
            if name.strip().lower() in {"threads", "hash"}:
                raise ValueError(
                    "Threads and Hash are controlled by tournament resource settings"
                )
        return value

    @model_validator(mode="after")
    def validate_format_options(self) -> TournamentConfig:
        if self.clock_reference_hardware_key is not None and (
            isinstance(self.time_control, MoveNodesTimeControl)
        ):
            raise ValueError("Hardware-scaled clocks require a time-based control.")
        if self.clock_reference_hardware_key is not None and (
            getattr(self.time_control, "initial_ms", getattr(self.time_control, "move_time_ms", 0)) > 86_400_000
            or getattr(self.time_control, "increment_ms", 0) > 600_000
        ):
            raise ValueError("Hardware-scaled clocks support up to 24 hours initial time and 10 minutes increment.")
        variant = get_variant(self.variant)
        if self.rules_revision and self.rules_revision != variant.rules_revision:
            raise ValueError("Unsupported variant rules revision")
        object.__setattr__(self, "rules_revision", variant.rules_revision)
        if variant.requires_openings and self.opening_suite_id is None:
            raise ValueError(f"{variant.name} tournaments require a starting-position suite")
        if (variant.duck or variant.id == "tak") and (self.adjudication.draw is not None or self.adjudication.resign is not None):
            raise ValueError(f"{variant.name} tournaments do not support evaluation adjudication")
        if variant.id == "tak":
            if self.opening_suite_id is not None:
                raise ValueError("Tak tournaments currently use the empty starting board")
            if isinstance(self.time_control, MovesToGoTimeControl):
                raise ValueError("Tak tournaments require increment, move time, or move nodes")
            if {name.lower() for name in self.uci_options} & {"halfkomi", "flats", "caps"}:
                raise ValueError("The Tak ruleset controls komi and reserves")
        if any(name.strip().lower() in {"uci_variant", "uci_chess960", "duck960"} for name in self.uci_options):
            raise ValueError("Variant options are controlled by the tournament variant")
        expected: dict[TournamentFormat, type[StrictModel]] = {
            TournamentFormat.ROUND_ROBIN: RoundRobinFormatOptions,
            TournamentFormat.SWISS: SwissFormatOptions,
            TournamentFormat.KNOCKOUT: KnockoutFormatOptions,
            TournamentFormat.GAUNTLET: GauntletFormatOptions,
        }
        expected_type = expected[self.format]
        if not isinstance(self.format_options, expected_type):
            raise ValueError(f"{self.format.value} requires {expected_type.__name__}")

        if isinstance(self.format_options, GauntletFormatOptions):
            if self.format_options.hero_engine_id not in self.participants:
                raise ValueError("gauntlet hero_engine_id must be in participants")
        if isinstance(self.format_options, RoundRobinFormatOptions) and self.format_options.games_per_engine is not None:
            games = self.format_options.games_per_engine
            initial = self.format_options.initial_participants
            if initial is not None and (len(initial) < 2 or self.participants[:len(initial)] != initial):
                raise ValueError("The original round-robin participants must remain in seed order.")
            players = len(initial) if initial is not None else len(self.participants)
            if self.format_options.cycles != 1:
                raise ValueError("Choose cycles or an exact game count per engine.")
            if games % 2 or players * games % 4 or games < 2 * (len(self.participants) - 1):
                raise ValueError("The exact game count must allow at least one colour-swapped pair against every opponent and an equal number of games for every engine.")
        elif isinstance(self.format_options, RoundRobinFormatOptions) and self.format_options.initial_participants is not None:
            raise ValueError("Original participants are only recorded for an exact-count round robin.")

        return self


class ColorSlot(StrEnum):
    WHITE = "W"
    BLACK = "B"


class EngineRelayMember(StrictModel):
    engine_id: int = Field(gt=0)
    threads: int = Field(gt=0)
    hash_mb: int = Field(gt=0)
    position: int = Field(ge=0)


class EngineRelayKibitzer(StrictModel):
    engine_id: int = Field(gt=0)
    threads: int = Field(gt=0)
    hash_mb: int = Field(gt=0)


class EngineRelayTeam(StrictModel):
    team_id: int = Field(gt=0)
    name: str = Field(min_length=1, max_length=120)
    short_name: str = Field(default="", max_length=20)
    primary_color: str = Field(default="", max_length=32)
    secondary_color: str = Field(default="", max_length=32)
    members: tuple[EngineRelayMember, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_members(self) -> EngineRelayTeam:
        engine_ids = [member.engine_id for member in self.members]
        if len(set(engine_ids)) != len(engine_ids):
            raise ValueError("relay team engine ids must be unique")
        return self


class EngineRelayAssignment(StrictModel):
    event_id: int = Field(gt=0)
    fixture_id: int = Field(gt=0)
    teams: dict[ColorSlot, EngineRelayTeam]
    kibitzer: EngineRelayKibitzer | None = None
    mode: Literal["relay", "hand_brain"] = Field(default="relay", exclude=True)
    role_swap: bool = Field(default=False, exclude=True)

    @field_validator("teams")
    @classmethod
    def validate_teams(
        cls,
        value: dict[ColorSlot, EngineRelayTeam],
    ) -> dict[ColorSlot, EngineRelayTeam]:
        if set(value) != {ColorSlot.WHITE, ColorSlot.BLACK}:
            raise ValueError("relay assignment requires white and black teams")
        engine_ids = [
            member.engine_id
            for team in value.values()
            for member in team.members
        ]
        if len(set(engine_ids)) != len(engine_ids):
            raise ValueError("an engine cannot play for both relay teams")
        return value

    @model_validator(mode="after")
    def validate_kibitzer(self) -> EngineRelayAssignment:
        if self.mode == "hand_brain" and (
            self.kibitzer is not None or any(len(team.members) != 2 for team in self.teams.values())
        ):
            raise ValueError("hand and brain requires two engines per team and no kibitzer")
        if self.mode == "hand_brain" and any(member.threads != 1 for team in self.teams.values() for member in team.members):
            raise ValueError("hand and brain engines must use one thread")
        engine_ids = {
            member.engine_id
            for team in self.teams.values()
            for member in team.members
        }
        if self.kibitzer is not None and self.kibitzer.engine_id in engine_ids:
            raise ValueError("the relay kibitzer must be independent from both teams")
        return self


class GameAssignment(StrictModel):
    assignment_id: int = Field(gt=0)
    assignment_key: str = Field(min_length=16, max_length=128)
    game_id: int = Field(gt=0)
    slots: dict[ColorSlot, int]
    time_control: TimeControl
    uci_options_overrides: dict[int, dict[str, UciOptionValue]] = Field(default_factory=dict)
    engine_relay: EngineRelayAssignment | None = None

    @field_validator("slots")
    @classmethod
    def validate_slots(cls, value: dict[ColorSlot, int]) -> dict[ColorSlot, int]:
        if not 1 <= len(value) <= 2:
            raise ValueError("slots must contain one or two colour assignments")
        for engine_id in value.values():
            if engine_id <= 0:
                raise ValueError("slot engine ids must be positive")
        return value

    @field_validator("uci_options_overrides")
    @classmethod
    def validate_overrides(
        cls,
        value: dict[int, dict[str, UciOptionValue]],
    ) -> dict[int, dict[str, UciOptionValue]]:
        for engine_id, options in value.items():
            if engine_id <= 0:
                raise ValueError("override engine ids must be positive")
            for name in options:
                if not name.strip():
                    raise ValueError("uci option override names must be non-empty")
        return value

    def message_fields(self) -> dict[str, int | str]:
        return {
            "assignment_id": self.assignment_id,
            "assignment_key": self.assignment_key,
            "game_id": self.game_id,
        }


class WorkflowStep(StrictModel):
    key: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    label: str = Field(min_length=1, max_length=120)
    order: int = Field(ge=0)
    owner: Literal["server", "worker", "shared"]


class OpeningLine(StrictModel):
    name: str = ""
    start_fen: str = Field(min_length=1)
    moves: tuple[str, ...] = ()
    fen: str = Field(min_length=1)


def game_setup_workflow() -> tuple[WorkflowStep, ...]:
    return (
        WorkflowStep(key="assignment", label="Assignment accepted", order=0, owner="shared"),
        WorkflowStep(key="engines", label="Engine artifacts", order=1, owner="shared"),
        WorkflowStep(key="benchmark", label="Hardware benchmark", order=2, owner="shared"),
        WorkflowStep(key="startup", label="Engine startup", order=3, owner="shared"),
        WorkflowStep(key="opening", label="Opening setup", order=4, owner="shared"),
        WorkflowStep(key="play", label="Engine play", order=5, owner="shared"),
        WorkflowStep(key="conclude", label="Game conclusion", order=6, owner="server"),
        WorkflowStep(key="cleanup", label="Worker cleanup", order=7, owner="worker"),
    )


class GameBenchmarkReference(StrictModel):
    hardware_key: str = Field(pattern=r"^[0-9a-f]{64}$")
    engine_nps: dict[int, int]
    timeout_s: int = Field(default=600, gt=0)

    @field_validator("engine_nps")
    @classmethod
    def validate_engine_nps(cls, value: dict[int, int]) -> dict[int, int]:
        if not value or any(engine_id <= 0 or nps <= 0 for engine_id, nps in value.items()):
            raise ValueError("benchmark reference requires positive engine ids and NPS values")
        return value


class WorkerGameAssignment(StrictModel):
    variant: VariantId = "standard"
    rules_revision: str = "chess1"
    assignment: GameAssignment
    tournament_name: str = Field(min_length=1)
    round: int = Field(gt=0)
    initial_fen: str = Field(min_length=1)
    opening_name: str | None = None
    opening_moves: tuple[str, ...] = ()
    max_plies: int = Field(gt=0)
    engines: dict[int, EngineSpec]
    required_resources: WorkerResources
    benchmark_reference: GameBenchmarkReference | None = None
    workflow: tuple[WorkflowStep, ...] = Field(default_factory=game_setup_workflow)

    @model_validator(mode="after")
    def validate_variant(self) -> WorkerGameAssignment:
        if get_variant(self.variant).rules_revision != self.rules_revision:
            raise ValueError("Assignment variant rules revision is unsupported")
        return self

    @field_validator("engines")
    @classmethod
    def validate_engines(cls, value: dict[int, EngineSpec]) -> dict[int, EngineSpec]:
        if not value:
            raise ValueError("assignment must include engine specs")
        for engine_id, spec in value.items():
            if engine_id <= 0:
                raise ValueError("engine ids must be positive")
            if spec.engine_id != engine_id:
                raise ValueError("engine spec id must match its assignment key")
        return value

    @field_validator("workflow")
    @classmethod
    def validate_workflow(cls, value: tuple[WorkflowStep, ...]) -> tuple[WorkflowStep, ...]:
        if not value:
            raise ValueError("assignment workflow must contain at least one step")
        if len({step.key for step in value}) != len(value):
            raise ValueError("assignment workflow step keys must be unique")
        if len({step.order for step in value}) != len(value):
            raise ValueError("assignment workflow step orders must be unique")
        return tuple(sorted(value, key=lambda step: step.order))

    @model_validator(mode="after")
    def validate_benchmark_reference(self) -> WorkerGameAssignment:
        benchmark_engine_ids = {
            engine_id
            for engine_id, engine in self.engines.items()
            if engine.distribution == "managed"
        }
        reference_engine_ids = (
            set()
            if self.benchmark_reference is None
            else set(self.benchmark_reference.engine_nps)
        )
        if reference_engine_ids != benchmark_engine_ids:
            raise ValueError("benchmark reference must include every managed engine")
        return self


class AssignmentMessage(StrictModel):
    assignment_id: int = Field(gt=0)
    assignment_key: str = Field(min_length=16, max_length=128)
    game_id: int = Field(gt=0)

    def matches_assignment(self, assignment: GameAssignment) -> bool:
        return (
            self.assignment_id == assignment.assignment_id
            and self.assignment_key == assignment.assignment_key
            and self.game_id == assignment.game_id
        )


class AssignmentProgress(AssignmentMessage):
    stage: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    stage_label: str = Field(min_length=1, max_length=120)
    stage_order: int = Field(ge=0)
    substage: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    status: Literal["pending", "running", "completed", "failed"]
    detail: str = Field(min_length=1, max_length=4000)
    engine_id: int | None = Field(default=None, gt=0)
    engine_name: str | None = Field(default=None, min_length=1, max_length=80)
    current: int | None = Field(default=None, ge=0)
    total: int | None = Field(default=None, gt=0)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_progress(self) -> AssignmentProgress:
        if self.current is not None and self.total is not None and self.current > self.total:
            raise ValueError("progress current cannot exceed total")
        if (self.engine_id is None) != (self.engine_name is None):
            raise ValueError("engine progress requires both engine id and name")
        return self


class EngineCommand(AssignmentMessage):
    engine_id: int = Field(gt=0)
    command: str = Field(min_length=1)
    position: str | None = None

    @model_validator(mode="after")
    def validate_search_position(self) -> EngineCommand:
        if self.position is not None and not (
            self.position.startswith("position ")
            and (self.command == "go" or self.command.startswith("go "))
            and self.command.strip().lower() != "go infinite"
        ):
            raise ValueError("a position can only accompany a finite search")
        return self

    def reply_fields(self) -> dict[str, int | str]:
        return {
            "assignment_id": self.assignment_id,
            "assignment_key": self.assignment_key,
            "game_id": self.game_id,
            "engine_id": self.engine_id,
        }


class EngineCommandStarted(AssignmentMessage):
    engine_id: int = Field(gt=0)


class EngineClock(EngineCommandStarted):
    elapsed_ms: int = Field(ge=0)


class EngineStop(EngineCommandStarted):
    pass


class EngineCommandResult(AssignmentMessage):
    engine_id: int = Field(gt=0)
    lines: list[str]
    elapsed_ms: int = Field(ge=0)


class EngineInfo(EngineClock):
    lines: list[str]


class AssignmentComplete(AssignmentMessage):
    pass


class AssignmentCleanupComplete(AssignmentMessage):
    pass


class EngineHardwareScore(StrictModel):
    benchmark_nps: int = Field(gt=0)
    worker_nps: int = Field(gt=0)
    hardware_score: float = Field(gt=0, allow_inf_nan=False)
    elapsed_ms: int = Field(ge=0)


class AssignmentReady(AssignmentMessage):
    prepared_engine_ids: list[int] = Field(min_length=1)
    hardware_scores: dict[int, EngineHardwareScore]

    @field_validator("prepared_engine_ids")
    @classmethod
    def validate_prepared_engine_ids(cls, value: list[int]) -> list[int]:
        if any(engine_id <= 0 for engine_id in value):
            raise ValueError("prepared engine ids must be positive")
        if len(set(value)) != len(value):
            raise ValueError("prepared engine ids must be unique")
        return value

    @field_validator("hardware_scores")
    @classmethod
    def validate_hardware_scores(
        cls,
        value: dict[int, EngineHardwareScore],
    ) -> dict[int, EngineHardwareScore]:
        if any(engine_id <= 0 for engine_id in value):
            raise ValueError("hardware scores require positive engine ids")
        return value

    @model_validator(mode="after")
    def validate_ready_engines(self) -> AssignmentReady:
        if not set(self.hardware_scores).issubset(self.prepared_engine_ids):
            raise ValueError("hardware scores must reference prepared engines")
        return self


class AssignmentFailed(AssignmentMessage):
    engine_id: int = Field(gt=0)
    engine_name: str = Field(min_length=1, max_length=80)
    stage: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    error: str = Field(min_length=1, max_length=8000)


class BenchInfo(StrictModel):
    nps_probe: int | None = Field(default=None, gt=0)


class TransparentHugepageInfo(StrictModel):
    enabled: Literal["always", "madvise", "never"] | None = None
    defrag: Literal["always", "defer", "defer+madvise", "madvise", "never"] | None = None
    sizes: dict[str, Literal["always", "madvise", "never", "inherit"]] = Field(default_factory=dict)


class HardwareInfo(StrictModel):
    cpu_model: str = Field(min_length=1)
    physical_cores: int = Field(gt=0)
    logical_cores: int = Field(gt=0)
    ram_gb: int = Field(gt=0)
    ram_mb: int | None = Field(default=None, gt=0)
    gpu: str | None = None
    os: str = Field(min_length=1)
    python: str = Field(min_length=1)
    transparent_hugepages: TransparentHugepageInfo | None = None
    bench: BenchInfo = Field(default_factory=BenchInfo)

    @model_validator(mode="after")
    def validate_core_counts(self) -> HardwareInfo:
        if self.logical_cores < self.physical_cores:
            raise ValueError("logical_cores must be >= physical_cores")
        return self

    @property
    def total_ram_mb(self) -> int:
        return self.ram_mb or self.ram_gb * 1024


class WorkerControlSettings(StrictModel):
    threads: int | None = Field(default=None, gt=0, le=1_000_000)
    memory_mb: int | None = Field(default=None, gt=0, le=2**31 - 1)
    draining: bool = False
    auto_update: bool = True


class WorkerControlState(StrictModel):
    settings: WorkerControlSettings
    capacity: WorkerResources
    held_by_server: bool = False


class WorkerActiveAssignmentsMixin(StrictModel):
    active_assignment_ids: list[int] = Field(default_factory=list)
    machine_id: str = Field(min_length=8, max_length=128)
    control: WorkerControlSettings | None = None

    @field_validator("active_assignment_ids")
    @classmethod
    def validate_active_assignment_ids(cls, value: list[int]) -> list[int]:
        if any(assignment_id <= 0 for assignment_id in value):
            raise ValueError("active assignment ids must be positive")
        if len(set(value)) != len(value):
            raise ValueError("active assignment ids must be unique")
        return value


class WorkerTokenHello(WorkerActiveAssignmentsMixin):
    token: str = Field(min_length=1)
    label_hint: str = Field(default="", max_length=80)
    hw: HardwareInfo
    app_version: str = Field(min_length=1)
    worker_local_engine_keys: tuple[WorkerLocalEngineKey, ...] = Field(
        default_factory=tuple,
        max_length=500,
    )

    @field_validator("worker_local_engine_keys")
    @classmethod
    def validate_worker_local_engine_keys(
        cls,
        value: tuple[str, ...],
    ) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("worker-local engine keys must be unique")
        return value


class WorkerIdentityHello(StrictModel):
    identity_token: str = Field(pattern=r"^cope_identity_[A-Za-z0-9_-]{43}$")
    instance_key: str = Field(pattern=r"^[0-9a-f]{64}$")
    label_hint: str = Field(default="", max_length=80)
    hw: HardwareInfo
    app_version: str = Field(min_length=1)
    worker_local_engine_keys: tuple[WorkerLocalEngineKey, ...] = Field(default_factory=tuple, max_length=500)
    control: WorkerControlSettings | None = None

    @property
    def machine_id(self) -> str:
        return "identity:" + hashlib.sha256(bytes.fromhex(self.instance_key)).hexdigest()


class WorkerSessionHello(WorkerActiveAssignmentsMixin):
    session_id: str = Field(min_length=1)
    hw: HardwareInfo
    app_version: str = Field(min_length=1)
    worker_local_engine_keys: tuple[WorkerLocalEngineKey, ...] = Field(
        default_factory=tuple,
        max_length=500,
    )

    @field_validator("worker_local_engine_keys")
    @classmethod
    def validate_worker_local_engine_keys(
        cls,
        value: tuple[str, ...],
    ) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("worker-local engine keys must be unique")
        return value


class WorkerUpdateCommand(StrictModel):
    job_id: int = Field(gt=0)
    target_commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    repository_url: str = Field(min_length=1, max_length=1000)


class WorkerUpdateStatus(StrictModel):
    job_id: int = Field(gt=0)
    target_commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    status: Literal["accepted", "installing", "restarting", "deferred", "failed"]
    detail: str = Field(default="", max_length=4000)


class ToolJobAssignment(StrictModel):
    job_id: int = Field(gt=0)
    job_key: str = Field(min_length=16, max_length=128)
    tool_name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    input: dict[str, Any] = Field(default_factory=dict)
    engines: tuple[EngineSpec, ...] = Field(min_length=1, max_length=500)

    @field_validator("engines")
    @classmethod
    def validate_engines(cls, value: tuple[EngineSpec, ...]) -> tuple[EngineSpec, ...]:
        if len({engine.engine_id for engine in value}) != len(value):
            raise ValueError("tool job engines must be unique")
        return value


class ToolJobMessage(StrictModel):
    job_id: int = Field(gt=0)
    job_key: str = Field(min_length=16, max_length=128)

    def matches_job(self, job: ToolJobAssignment) -> bool:
        return self.job_id == job.job_id and self.job_key == job.job_key


class ToolJobProgress(ToolJobMessage):
    engine_id: int = Field(gt=0)
    status: Literal["running", "completed"]
    detail: str = Field(min_length=1, max_length=4000)
    current: int = Field(ge=0)
    total: int = Field(gt=0)


class ToolJobEngineResult(ToolJobMessage):
    engine_id: int = Field(gt=0)
    status: Literal["supported", "unsupported", "failed"]
    matched_name: str = Field(default="", max_length=200)
    option_line: str = Field(default="", max_length=4000)
    error: str = Field(default="", max_length=8000)
    elapsed_ms: int = Field(ge=0)


class ToolJobPuzzleResult(ToolJobMessage):
    engine_id: int = Field(gt=0)
    puzzle_id: int = Field(gt=0)
    stage: Literal["uniqueness", "difficulty"]
    status: Literal["unique", "ambiguous", "solved", "unsolved", "failed"]
    best_move: str = Field(default="", max_length=10)
    second_move: str = Field(default="", max_length=10)
    best_sigmoid: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    second_sigmoid: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    sigmoid_gap: float | None = Field(default=None, ge=-1, le=1, allow_inf_nan=False)
    solution_nodes: int | None = Field(default=None, gt=0)
    final_nodes: int | None = Field(default=None, ge=0)
    depth: int | None = Field(default=None, ge=0)
    time_ms: int = Field(ge=0)
    error: str = Field(default="", max_length=8000)

    @model_validator(mode="after")
    def validate_stage_status(self) -> ToolJobPuzzleResult:
        allowed = (
            {"unique", "ambiguous", "failed"}
            if self.stage == "uniqueness"
            else {"solved", "unsolved", "failed"}
        )
        if self.status not in allowed:
            raise ValueError("puzzle result status does not match its stage")
        return self


class ToolJobComplete(ToolJobMessage):
    pass


class ToolJobFailed(ToolJobMessage):
    error: str = Field(min_length=1, max_length=8000)


class WorkerWelcome(StrictModel):
    worker_id: int = Field(gt=0)
    session_id: str = Field(min_length=1)
    heartbeat_interval_ms: int = Field(gt=0)
    capacity: WorkerResources
    update: WorkerUpdateCommand | None = None
    control: WorkerControlState | None = None


class BenchmarkerTokenHello(StrictModel):
    token: str = Field(min_length=1)
    label_hint: str = Field(default="", max_length=80)
    machine_id: str = Field(min_length=8, max_length=128)
    hardware_key: str = Field(pattern=r"^[0-9a-f]{64}$")
    hw: HardwareInfo
    app_version: str = Field(min_length=1)
    supports_updates: bool = False
    supports_progress: bool = False


class BenchmarkerSessionHello(StrictModel):
    session_id: str = Field(min_length=1)
    machine_id: str = Field(min_length=8, max_length=128)
    hardware_key: str = Field(pattern=r"^[0-9a-f]{64}$")
    hw: HardwareInfo
    app_version: str = Field(min_length=1)
    supports_updates: bool = False
    supports_progress: bool = False


class BenchmarkerUpdateCommand(WorkerUpdateCommand):
    pass


class BenchmarkerUpdateStatus(WorkerUpdateStatus):
    pass


class BenchmarkerWelcome(StrictModel):
    benchmarker_id: int = Field(gt=0)
    session_id: str = Field(min_length=1)
    poll_interval_ms: int = Field(gt=0)
    update: BenchmarkerUpdateCommand | None = None


class BenchmarkAssignment(StrictModel):
    job_id: int = Field(gt=0)
    job_key: str = Field(min_length=16, max_length=128)
    hardware_key: str = Field(pattern=r"^[0-9a-f]{64}$")
    engine: EngineSpec
    preparation_timeout_s: int = Field(default=1800, gt=0)
    timeout_s: int = Field(gt=0)


class BenchmarkProgress(StrictModel):
    job_id: int = Field(gt=0)
    job_key: str = Field(min_length=16, max_length=128)
    hardware_key: str = Field(pattern=r"^[0-9a-f]{64}$")
    build_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    stage: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    substage: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    status: Literal["running", "completed"]
    detail: str = Field(min_length=1, max_length=4000)


class BenchmarkResult(StrictModel):
    job_id: int = Field(gt=0)
    job_key: str = Field(min_length=16, max_length=128)
    hardware_key: str = Field(pattern=r"^[0-9a-f]{64}$")
    build_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    artifact: EngineArtifactSpec
    nps: int = Field(gt=0)
    elapsed_ms: int = Field(ge=0)
    output: str = Field(default="", max_length=64_000)


class BenchmarkFailed(StrictModel):
    job_id: int = Field(gt=0)
    job_key: str = Field(min_length=16, max_length=128)
    hardware_key: str = Field(pattern=r"^[0-9a-f]{64}$")
    build_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    stage: Literal["build", "upload", "bench", "parse", "unsupported", "internal"]
    error: str = Field(min_length=1, max_length=8000)
    output: str = Field(default="", max_length=64_000)


class _EnvelopeBase(StrictModel):
    v: int
    type: str = Field(min_length=1)
    seq: int = Field(ge=0)
    t_mono_ms: int = Field(ge=0)
    data: dict[str, Any] = Field(default_factory=dict)


class BootstrapEnvelope(_EnvelopeBase):
    v: int = Field(gt=0, strict=True)


class Envelope(_EnvelopeBase):
    v: Literal[21] = WORKER_PROTOCOL_VERSION


class BenchmarkEnvelope(_EnvelopeBase):
    v: Literal[16] = BENCHMARK_PROTOCOL_VERSION
