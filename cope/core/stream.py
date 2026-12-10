from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from functools import cached_property
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from .models import StrictModel


STREAM_PROTOCOL_VERSION = 1
MAX_STREAM_MESSAGE_BYTES = 64 * 1024
MAX_UCI_INFO_LINE = 4096
WORKER_COMMAND_ELAPSED_PREFIX = "info string cope-worker-command-elapsed-ms "
_SECRET_QUEEN_SCORE = r"(?:cp:-?[0-9]{1,6}|mate:-?[1-9][0-9]{0,4}|win|loss)"
_SECRET_QUEEN_EVALUATION = re.compile(rf"{_SECRET_QUEEN_SCORE},{_SECRET_QUEEN_SCORE},[0-8],[0-8]")
_MOVE_WDL = re.compile(r"(?<!\S)wdl\s+([0-9]{1,4})\s+([0-9]{1,4})\s+([0-9]{1,4})(?=\s|$)")
_MOVE_SQ_EVAL = re.compile(rf"(?<!\S)sq_eval\s+({_SECRET_QUEEN_EVALUATION.pattern})(?=\s|$)")
_MOVE_SQ_SCORE = re.compile(rf"(?<!\S)sq_score\s+({_SECRET_QUEEN_SCORE})(?=\s|$)")


class StreamProtocolError(ValueError):
    close_code = 4000


class StreamEnvelope(StrictModel):
    v: Literal[1] = STREAM_PROTOCOL_VERSION
    id: str = Field(default="", max_length=160)
    topic: str = Field(min_length=1, max_length=120, pattern=r"^[a-z0-9_.:-]+$")
    type: str = Field(min_length=1, max_length=80, pattern=r"^[a-z0-9_.:-]+$")
    seq: int = Field(ge=0)
    source: str = Field(min_length=1, max_length=80)
    sent_at: str = Field(min_length=1, max_length=40)
    data: dict[str, Any] = Field(default_factory=dict)

    @cached_property
    def sse_text(self) -> str:
        payload = json.dumps(self.model_dump(mode="json"), separators=(",", ":"))
        return f"id: {self.id}\nevent: {self.type}\ndata: {payload}\n\n"


def make_stream_event(
    topic: str,
    event_type: str,
    data: BaseModel | Mapping[str, Any] | None = None,
    *,
    source: str,
    seq: int = 0,
    event_id: str = "",
) -> StreamEnvelope:
    if isinstance(data, BaseModel):
        payload = data.model_dump(mode="json")
    else:
        payload = dict(data or {})
    return StreamEnvelope(
        id=event_id,
        topic=topic,
        type=event_type,
        seq=seq,
        source=source,
        sent_at=datetime.now(UTC).isoformat(),
        data=payload,
    )


def encode_stream_event(event: StreamEnvelope) -> str:
    payload = event.model_dump_json()
    if len(payload.encode("utf-8")) > MAX_STREAM_MESSAGE_BYTES:
        raise StreamProtocolError("stream message exceeds maximum size")
    return payload


def decode_stream_event(payload: str | bytes | bytearray) -> StreamEnvelope:
    if len(payload) > MAX_STREAM_MESSAGE_BYTES:
        raise StreamProtocolError("stream message exceeds maximum size")
    try:
        return StreamEnvelope.model_validate_json(payload)
    except ValidationError as error:
        raise StreamProtocolError(str(error)) from error
    except ValueError as error:
        raise StreamProtocolError(str(error)) from error


def sse_stream_event(event: StreamEnvelope) -> str:
    return event.sse_text


def clamp_uci_info_line(line: str) -> str:
    if len(line) <= MAX_UCI_INFO_LINE:
        return line
    return line[:MAX_UCI_INFO_LINE]


def is_full_uci_info_line(line: str) -> bool:
    parts = line.split()
    if not parts or parts[0] != "info":
        return False
    if "depth" not in parts or "score" not in parts:
        return False
    try:
        depth_index = parts.index("depth")
        score_index = parts.index("score")
        int(parts[depth_index + 1])
        int(parts[score_index + 2])
    except (IndexError, ValueError):
        return False
    if parts[score_index + 1] not in {"cp", "mate"}:
        return False
    bound = parts[score_index + 3] if score_index + 3 < len(parts) else None
    if "pv" in parts and parts.index("pv") + 1 >= len(parts):
        return False
    if "pv" not in parts and bound not in {"lowerbound", "upperbound"}:
        return False
    if "multipv" in parts:
        try:
            if int(parts[parts.index("multipv") + 1]) != 1:
                return False
        except (IndexError, ValueError):
            return False
    return True


def is_search_info_line(line: str, *, allow_partial: bool = False, allow_statistics: bool = False) -> bool:
    if is_full_uci_info_line(line):
        return True
    if allow_statistics:
        words = line.split()
        if words[:1] == ["info"] and len(words) >= 3 and len(words) % 2:
            fields = dict(zip(words[1::2], words[2::2], strict=True))
            if fields.keys() <= {"depth", "seldepth", "nodes", "hashfull", "nps", "time", "sq_eval", "sq_score"}:
                return all(
                    _SECRET_QUEEN_EVALUATION.fullmatch(value) if key == "sq_eval"
                    else re.fullmatch(_SECRET_QUEEN_SCORE, value) if key == "sq_score"
                    else value.isascii() and value.isdecimal()
                    for key, value in fields.items()
                )
    if not allow_partial:
        return False
    parts = line.split()
    if not parts or parts[0] != "info" or parts[1:2] == ["string"] or "pv" not in parts:
        return False
    pv_index = parts.index("pv")
    if pv_index + 1 >= len(parts):
        return False
    fields = parts[1:pv_index]
    if "multipv" in fields:
        index = fields.index("multipv") + 1
        if fields[index:index + 1] != ["1"]:
            return False
    return any(
        key in {"depth", "nodes", "nps"} and value.isdecimal()
        for key, value in zip(fields, fields[1:])
    )


def uci_move_extras(line: str | None) -> tuple[tuple[int, int, int] | None, str | None, str | None]:
    if not line:
        return None, None, None
    fields = re.split(r"\s+pv\s+", line, maxsplit=1)[0]
    wdl = None
    if match := _MOVE_WDL.search(fields):
        wins, draws, losses = map(int, match.groups())
        if max(wins, draws, losses) <= 1000:
            wdl = wins, draws, losses
    sq_eval = _MOVE_SQ_EVAL.search(fields)
    sq_score = _MOVE_SQ_SCORE.search(fields)
    return wdl, sq_eval.group(1) if sq_eval else None, sq_score.group(1) if sq_score else None


def worker_command_elapsed_line(elapsed_ms: int) -> str:
    return f"{WORKER_COMMAND_ELAPSED_PREFIX}{max(elapsed_ms, 0)}"


def parse_worker_command_elapsed(line: str) -> int | None:
    if not line.startswith(WORKER_COMMAND_ELAPSED_PREFIX):
        return None
    value = line[len(WORKER_COMMAND_ELAPSED_PREFIX) :]
    try:
        elapsed_ms = int(value)
    except ValueError:
        return None
    return elapsed_ms if elapsed_ms >= 0 else None
