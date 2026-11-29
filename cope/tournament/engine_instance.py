from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from dataclasses import dataclass
import shlex
import subprocess
import threading
import time
import select
import os
import re
from collections.abc import Callable, Sequence
from typing import Protocol, runtime_checkable

import chess
from cope.variants import Position, Turn
from cope.variants.tak import TAK_HALF_KOMI, TAK_SIZE

from cope.core.stream import (
    clamp_uci_info_line,
    is_search_info_line,
    parse_worker_command_elapsed,
)

from .uci import position_command, setoption_command


@dataclass(frozen=True, slots=True)
class EngineSearchResult:
    bestmove: Turn
    command_elapsed_ms: int | None = None
    eval_cp: int | None = None
    eval_mate: int | None = None
    score_bound: str | None = None
    depth: int | None = None
    seldepth: int | None = None
    nodes: int | None = None
    nps: int | None = None
    hashfull: int | None = None
    time_ms: int = 0
    pv: str | None = None
    info_line: str | None = None


@dataclass(frozen=True, slots=True)
class EngineSearchInfo:
    eval_cp: int | None = None
    eval_mate: int | None = None
    score_bound: str | None = None
    depth: int | None = None
    seldepth: int | None = None
    nodes: int | None = None
    nps: int | None = None
    hashfull: int | None = None
    time_ms: int = 0
    pv: str | None = None


@dataclass(frozen=True, slots=True)
class EngineCommandOutput:
    lines: list[str]
    elapsed_ms: int | None = None


class IllegalEngineTurn(RuntimeError):
    pass


@runtime_checkable
class EngineCommandTransport(Protocol):
    def execute_engine_command(
        self,
        engine_id: int,
        command: str,
        info_handler: Callable[[str], None] | None = None,
    ) -> EngineCommandOutput | list[str]:
        ...


class EngineInstance:
    def __init__(self, id, host, options: dict[str, str | int | bool] | None = None, *, protocol: str = "uci"):
        self._name = id
        self._host = host
        self._options = dict(options or {})
        self._protocol = protocol
        self._process: subprocess.Popen[str] | None = None
        self._stdout_buffer = ""
        self._io_lock = threading.Lock()
        self._started = False
        self._advertised_options: dict[str, str] = {}
        self._search_executor = ThreadPoolExecutor(max_workers=1)
        self._search_future: Future | None = None
        self._last_search_result: EngineSearchResult | None = None
        self._captured_search_result: EngineSearchResult | None = None
        self._current_search_info: EngineSearchInfo | None = None
        self._current_info_line: str | None = None
        self._allow_statistics = False
        self._info_listener: Callable[[str, EngineSearchInfo], None] | None = None

    def get_name(self):
        return self._name

    def set_name(self, name):
        self._name = name

    def get_host(self):
        return self._host

    def set_host(self, host):
        self._host = host

    def get_options(self) -> dict[str, str | int | bool]:
        return dict(self._options)

    def set_options(self, options: dict[str, str | int | bool]):
        self._options = dict(options)

    def set_info_listener(
        self,
        listener: Callable[[str, EngineSearchInfo], None] | None,
    ) -> None:
        self._info_listener = listener

    def start_new_game(self):
        reset = f"teinewgame {TAK_SIZE}" if self._protocol == "tei" else "ucinewgame"
        if self._is_remote():
            self._ensure_engine_started()
            for name, value in self._configured_options().items():
                self._send_remote_command(setoption_command(name, value))
            self._send_remote_command(reset)
            self._read_remote_until_token("isready", "readyok")
            return

        self._ensure_engine_started()
        for name, value in self._configured_options().items():
            self._send_uci_command(setoption_command(name, value))

        self._send_uci_command(reset)
        self._send_uci_command("isready")
        self._read_until_token("readyok")

    def get_move(self, board: Position, go_command_arg: str) -> Turn:
        return self.get_search_result(board, go_command_arg).bestmove

    def prepare_position(self, board: Position) -> None:
        self._ensure_engine_started()
        command = position_command(board)
        if self._is_remote():
            self._send_remote_command(command)
            return
        self._send_uci_command(command)

    def get_search_result(self, board: Position, go_command_arg: str) -> EngineSearchResult:
        self._allow_statistics = getattr(board, "variant", None) == "secret-queen"
        self._ensure_engine_started()
        self._current_search_info = None
        self._current_info_line = None

        if self._is_remote():
            lines: list[str] = []
            lines.extend(self._send_remote_command(position_command(board)).lines)
            search_output = self._send_remote_command(go_command_arg, self._record_info_line)
            lines.extend(search_output.lines)
            result = _parse_search_result(
                lines,
                board,
                self._name,
                command_elapsed_ms=search_output.elapsed_ms,
                initial_info=self._current_search_info,
                initial_info_line=self._current_info_line,
            )
            self._last_search_result = result
            return result

        self._send_uci_command(position_command(board))
        self._send_uci_command(go_command_arg)

        lines: list[str] = []
        while True:
            line = self._read_line(timeout=None)
            lines.append(line)
            self._record_info_line(line)
            if line.startswith("bestmove"):
                result = _parse_search_result(lines, board, self._name)
                self._last_search_result = result
                return result

    def start_search(self, board: Position, go_command_arg: str = "go"):
        if self.is_searching():
            raise RuntimeError(f"{self._name} is already searching")

        self._last_search_result = None
        self._captured_search_result = None
        self._current_search_info = None
        self._current_info_line = None
        self._allow_statistics = getattr(board, "variant", None) == "secret-queen"
        if self._is_remote():
            begin_search = getattr(self._host, "begin_engine_search", None)
            if callable(begin_search):
                begin_search(int(self._name))
            submit_search = getattr(self._host, "submit_engine_search", None)
            if callable(submit_search):
                self._ensure_engine_started()
                self._search_future = submit_search(
                    int(self._name),
                    position_command(board),
                    go_command_arg,
                    self._record_info_line,
                    lambda output: self._complete_remote_search(board, output),
                )
                return
        self._search_future = self._search_executor.submit(
            self.get_search_result,
            board,
            go_command_arg,
        )

    def _complete_remote_search(self, board, output):
        result = _parse_search_result(
            output.lines,
            board,
            self._name,
            command_elapsed_ms=output.elapsed_ms,
            initial_info=self._current_search_info,
            initial_info_line=self._current_info_line,
        )
        self._last_search_result = result
        return result

    def get_last_search_result(self) -> EngineSearchResult | None:
        return self._captured_search_result or self._last_search_result

    def capture_latest_info_result(
        self,
        board: Position,
    ) -> EngineSearchResult | None:
        info = self._current_search_info
        if info is None or not info.pv:
            return None
        move_uci = info.pv.split(maxsplit=1)[0]
        if len(move_uci) == 5 and move_uci[4] in "QRBN":
            move_uci = f"{move_uci[:4]}{move_uci[4].lower()}"
        try:
            move = chess.Move.from_uci(move_uci)
        except ValueError:
            return None
        if move not in board.legal_moves:
            return None
        result = EngineSearchResult(
            bestmove=move,
            eval_cp=info.eval_cp,
            eval_mate=info.eval_mate,
            score_bound=info.score_bound,
            depth=info.depth,
            seldepth=info.seldepth,
            nodes=info.nodes,
            nps=info.nps,
            hashfull=info.hashfull,
            time_ms=info.time_ms,
            pv=info.pv,
            info_line=self._current_info_line,
        )
        self._captured_search_result = result
        self._last_search_result = result
        return result

    def get_current_search_info(self) -> EngineSearchInfo | None:
        return self._current_search_info

    def _is_remote(self) -> bool:
        return isinstance(self._host, EngineCommandTransport)

    def uses_worker_search_clock(self) -> bool:
        return self._is_remote()

    def get_worker_search_elapsed_ms(self) -> int | None:
        if not self._is_remote():
            return None
        read_clock = getattr(self._host, "current_command_elapsed_ms", None)
        if not callable(read_clock):
            return None
        return read_clock(int(self._name))

    def _send_remote_command(
        self,
        command: str,
        info_handler: Callable[[str], None] | None = None,
    ) -> EngineCommandOutput:
        output = self._host.execute_engine_command(int(self._name), command, info_handler)
        if isinstance(output, EngineCommandOutput):
            return output
        return EngineCommandOutput(lines=output)

    def _record_info_line(self, line: str) -> None:
        line = clamp_uci_info_line(line)
        info = _parse_info_line(line, self._current_search_info, allow_partial=self._protocol == "tei", allow_statistics=self._allow_statistics)
        if info is not None:
            self._current_search_info = info
            self._current_info_line = line
            if self._info_listener is not None:
                self._info_listener(line, info)

    def _read_remote_until_token(self, command: str, token: str):
        output = self._send_remote_command(command)
        if token not in output.lines:
            raise RuntimeError(f"{self._name} timed out waiting for {token}")

    def _send_uci_command(self, command: str):
        process = self._ensure_process()
        if process.stdin is None:
            raise RuntimeError(f"{self._name} engine stdin is not available")
        try:
            process.stdin.write(command + "\n")
            process.stdin.flush()
        except BrokenPipeError as exc:
            raise RuntimeError(f"{self._name} engine pipe broke while sending {command!r}") from exc

    def _ensure_engine_started(self):
        if self._is_remote():
            if self._started:
                return
            output = self._send_remote_command(self._protocol)
            if f"{self._protocol}ok" not in output.lines:
                raise RuntimeError(f"{self._name} did not complete {self._protocol.upper()} initialization")
            self._remember_options(output.lines)
            self._read_remote_until_token("isready", "readyok")
            self._started = True
            return

        with self._io_lock:
            process = self._ensure_process()
            if self._started:
                return
            self._send_raw(self._protocol)
            self._remember_options(self._read_until_token(f"{self._protocol}ok"))
            self._send_raw("isready")
            self._read_until_token("readyok")
            self._started = True

    def _remember_options(self, lines: list[str]) -> None:
        self._advertised_options = {}
        for line in lines:
            match = re.match(r"option name (.+?) type ", line, re.IGNORECASE)
            if match:
                self._advertised_options[match[1].lower()] = line

    def _configured_options(self) -> dict[str, str | int | bool]:
        options = dict(self._options)
        if self._protocol == "tei":
            komi = self._advertised_options.get("halfkomi", "")
            choices = re.findall(r"(?:default|var) (-?\d+)", komi)
            bounds = re.search(r"min (-?\d+) max (-?\d+)", komi)
            if str(TAK_HALF_KOMI) not in choices and not (
                bounds and int(bounds[1]) <= TAK_HALF_KOMI <= int(bounds[2])
            ):
                raise RuntimeError(f"{self._name} does not advertise +2 komi")
            if "threads" not in self._advertised_options and options.get("Threads", 1) != 1:
                raise RuntimeError(f"{self._name} does not advertise Threads")
            return {name: value for name, value in options.items() if name.lower() in self._advertised_options}
        if "ponder" not in self._advertised_options:
            options = {name: value for name, value in options.items() if name.lower() != "ponder" or value is not False}
        duck = options.get("UCI_Variant") == "duck"
        if duck:
            declaration = self._advertised_options.get("uci_variant", "")
            if not re.search(r"(?:var|default) duck(?:\s|$)", declaration, re.IGNORECASE):
                raise RuntimeError(f"{self._name} does not advertise UCI_Variant duck")
        elif options.get("UCI_Variant") == "chess":
            declaration = self._advertised_options.get("uci_variant", "")
            if not declaration:
                options.pop("UCI_Variant", None)
            elif not re.search(r"(?:var|default) chess(?:\s|$)", declaration, re.IGNORECASE):
                if re.search(r"(?:var|default) standard(?:\s|$)", declaration, re.IGNORECASE):
                    options["UCI_Variant"] = "standard"
                else:
                    raise RuntimeError(f"{self._name} does not advertise standard chess support")
        if options.get("UCI_Chess960") is True and "uci_chess960" not in self._advertised_options:
            declaration = self._advertised_options.get("uci_variant", "")
            if duck and re.search(r"var duck960(?:\s|$)", declaration, re.IGNORECASE):
                options["UCI_Variant"] = "duck960"
            else:
                raise RuntimeError(f"{self._name} does not advertise Chess960 support")
        if "uci_chess960" not in self._advertised_options:
            options.pop("UCI_Chess960", None)
        if duck:
            options = {name: value for name, value in options.items()
                       if name.lower() not in {"threads", "hash"} or name.lower() in self._advertised_options}
        return options

    def _ensure_process(self) -> subprocess.Popen[str]:
        if self._process is not None and self._process.poll() is None:
            return self._process
        if self._process is not None:
            raise RuntimeError(f"{self._name} engine exited with code {self._process.returncode}")

        cmd = self._host if isinstance(self._host, Sequence) and not isinstance(self._host, str) else shlex.split(str(self._host))
        if not cmd:
            raise RuntimeError(f"{self._name} has no engine command configured")
        try:
            self._process = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
            )
        except OSError as exc:
            raise RuntimeError(f"{self._name} failed to start engine command: {cmd}") from exc
        self._started = False
        return self._process

    def _send_raw(self, command: str):
        self._send_uci_command(command)

    def _read_line(self, timeout: float | None = 10.0) -> str:
        process = self._ensure_process()
        if process.stdout is None:
            raise RuntimeError(f"{self._name} engine stdout is not available")
        if "\n" in self._stdout_buffer:
            line, self._stdout_buffer = self._stdout_buffer.split("\n", 1)
            return line.strip()
        if process.poll() is not None:
            raise RuntimeError(f"{self._name} engine exited with code {process.returncode}")
        if timeout is not None:
            fd = process.stdout.fileno()
            ready, _, _ = select.select([fd], [], [], timeout)
            if not ready:
                raise RuntimeError(f"{self._name} timed out waiting for engine output")
        fd = process.stdout.fileno()
        chunk = os.read(fd, 4096)
        if not chunk:
            raise RuntimeError(f"{self._name} engine exited unexpectedly while waiting for output")
        self._stdout_buffer += chunk.decode(errors="replace")
        if "\n" not in self._stdout_buffer:
            return self._read_line(timeout)
        line, self._stdout_buffer = self._stdout_buffer.split("\n", 1)
        return line.strip()

    def _read_until_token(self, token: str):
        deadline = time.monotonic() + 10.0
        lines = []
        while True:
            if time.monotonic() > deadline:
                raise RuntimeError(f"{self._name} timed out waiting for {token}")
            line = self._read_line()
            lines.append(line)
            if line == token:
                return lines

    def is_searching(self) -> bool:
        return self._search_future is not None and not self._search_future.done()

    def wait_for_search(self, timeout: float) -> bool:
        search_future = self._search_future
        if search_future is None:
            return True
        try:
            search_future.result(timeout=timeout)
        except FutureTimeoutError:
            return False
        except Exception:
            return True
        return True

    def wait_for_search_update(self, elapsed_ms: int | None, timeout: float) -> None:
        future = self._search_future
        if future is None:
            return
        wait_for_update = getattr(self._host, "wait_for_search_update", None)
        if self._is_remote() and callable(wait_for_update):
            wait_for_update(int(self._name), elapsed_ms, future)
        else:
            self.wait_for_search(timeout)

    def get_search_move(self) -> Turn:
        if self._search_future is None:
            raise RuntimeError(f"{self._name} has no active search")

        search_future = self._search_future
        self._search_future = None
        result = search_future.result()
        self._last_search_result = result
        return result.bestmove

    def stop_search(self, *, wait: bool = False):
        if self._search_future is None:
            return

        search_future = self._search_future
        if self._is_remote():
            try:
                stop_search = getattr(self._host, "stop_engine_search", None)
                if callable(stop_search):
                    stop_search(int(self._name))
                else:
                    self._send_remote_command("stop")
            except Exception:
                pass
            if wait:
                try:
                    search_future.result(timeout=5.0)
                except Exception:
                    pass
            search_future.cancel()
            self._search_executor.shutdown(wait=False, cancel_futures=True)
            self._search_executor = ThreadPoolExecutor(max_workers=1)
            self._search_future = None
            return

        try:
            self._send_uci_command("stop")
        except Exception:
            pass
        if wait:
            try:
                search_future.result(timeout=2.5)
            except Exception:
                self._terminate_process()
        else:
            self._terminate_process()
        search_future.cancel()
        self._search_executor.shutdown(wait=False, cancel_futures=True)
        self._search_executor = ThreadPoolExecutor(max_workers=1)
        self._search_future = None

    def _terminate_process(self):
        process = self._process
        self._process = None
        self._started = False
        if process is None:
            return
        try:
            if process.poll() is None:
                try:
                    process.terminate()
                    process.wait(timeout=2)
                except Exception:
                    try:
                        process.kill()
                        process.wait(timeout=2)
                    except Exception:
                        pass
        finally:
            try:
                if process.stdin is not None:
                    process.stdin.close()
                if process.stdout is not None:
                    process.stdout.close()
                if process.stderr is not None:
                    process.stderr.close()
            except Exception:
                pass

    def close(self):
        if self._is_remote():
            try:
                if self._started:
                    self._send_remote_command("quit")
            finally:
                self._started = False
            return

        process = self._process
        self._search_future = None
        self._search_executor.shutdown(wait=False, cancel_futures=True)
        if process is None:
            return
        self._process = process
        try:
            if process.poll() is None and process.stdin is not None:
                try:
                    process.stdin.write("quit\n")
                    process.stdin.flush()
                    process.wait(timeout=2)
                except Exception:
                    pass
        finally:
            self._terminate_process()

    def quit(self):
        self.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def __del__(self):
        try:
            if not self._is_remote():
                self.close()
        except Exception:
            pass


def _parse_search_result(
    lines: list[str],
    board: Position,
    engine_name: str,
    *,
    command_elapsed_ms: int | None = None,
    initial_info: EngineSearchInfo | None = None,
    initial_info_line: str | None = None,
) -> EngineSearchResult:
    bestmove: Turn | None = None
    search_info = initial_info or EngineSearchInfo()
    info_line = initial_info_line
    variant = getattr(board, "variant", None)
    for line in lines:
        worker_elapsed_ms = parse_worker_command_elapsed(line)
        if worker_elapsed_ms is not None:
            if command_elapsed_ms is None:
                command_elapsed_ms = worker_elapsed_ms
            continue
        info = _parse_info_line(line, search_info, allow_partial=variant == "tak", allow_statistics=variant == "secret-queen")
        if info is not None:
            search_info = info
            info_line = clamp_uci_info_line(line)
            continue

        parts = line.split()
        if parts and parts[0] == "bestmove" and len(parts) >= 2:
            if parts[1] == "(none)":
                raise RuntimeError(f"{engine_name} returned invalid bestmove: {line}")
            try:
                bestmove_uci = parts[1]
                if len(bestmove_uci) == 5 and bestmove_uci[4] in "QRBN":
                    bestmove_uci = f"{bestmove_uci[:4]}{bestmove_uci[4].lower()}"
                bestmove = board.parse_uci(bestmove_uci)
            except ValueError as exc:
                raise IllegalEngineTurn(f"{engine_name} returned illegal or malformed bestmove: {line}") from exc

    if bestmove is None:
        raise RuntimeError(f"{engine_name} did not return bestmove")
    if bestmove not in board.legal_moves:
        raise IllegalEngineTurn(f"{engine_name} returned illegal bestmove: {bestmove.uci()}")

    return EngineSearchResult(
        bestmove=bestmove,
        command_elapsed_ms=command_elapsed_ms,
        eval_cp=search_info.eval_cp,
        eval_mate=search_info.eval_mate,
        score_bound=search_info.score_bound,
        depth=search_info.depth,
        seldepth=search_info.seldepth,
        nodes=search_info.nodes,
        nps=search_info.nps,
        hashfull=search_info.hashfull,
        time_ms=search_info.time_ms,
        pv=search_info.pv,
        info_line=info_line,
    )


def _parse_info_line(
    line: str, previous: EngineSearchInfo | None, *, allow_partial: bool = False, allow_statistics: bool = False
) -> EngineSearchInfo | None:
    if not is_search_info_line(line, allow_partial=allow_partial, allow_statistics=allow_statistics):
        return None
    parts = line.split()

    previous = previous or EngineSearchInfo()
    eval_cp = previous.eval_cp
    eval_mate = previous.eval_mate
    score_bound = previous.score_bound
    depth = _int_after(parts, "depth", previous.depth)
    seldepth = _int_after(parts, "seldepth", previous.seldepth)
    nodes = _int_after(parts, "nodes", previous.nodes)
    nps = _int_after(parts, "nps", previous.nps)
    hashfull = _int_after(parts, "hashfull", previous.hashfull)
    time_ms = _int_after(parts, "time", previous.time_ms) or 0
    pv = previous.pv

    if "score" in parts:
        score_index = parts.index("score")
        bound = parts[score_index + 3] if score_index + 3 < len(parts) else None
        score_bound = bound if bound in {"lowerbound", "upperbound"} else None
        if score_index + 2 < len(parts) and parts[score_index + 1] == "cp":
            score_cp = _int_at(parts, score_index + 2)
            if score_cp is not None:
                eval_cp = score_cp
                eval_mate = None
        elif score_index + 2 < len(parts) and parts[score_index + 1] == "mate":
            score_mate = _int_at(parts, score_index + 2)
            if score_mate is not None:
                eval_mate = score_mate
                eval_cp = None

    if "pv" in parts:
        pv_index = parts.index("pv")
        if pv_index + 1 < len(parts):
            pv = " ".join(parts[pv_index + 1 :])

    return EngineSearchInfo(
        eval_cp=eval_cp,
        eval_mate=eval_mate,
        score_bound=score_bound,
        depth=depth,
        seldepth=seldepth,
        nodes=nodes,
        nps=nps,
        hashfull=hashfull,
        time_ms=time_ms,
        pv=pv,
    )


def _int_after(parts: list[str], key: str, default: int | None) -> int | None:
    if key not in parts:
        return default
    index = parts.index(key)
    value = _int_at(parts, index + 1)
    if value is None:
        return default
    return value


def _int_at(parts: list[str], index: int) -> int | None:
    if index >= len(parts):
        return None
    try:
        return int(parts[index])
    except ValueError:
        return None
