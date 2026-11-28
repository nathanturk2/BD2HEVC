"""Read video random-access packets and verify indexed stream PIDs in M2TS."""
from __future__ import annotations

from collections.abc import Iterable
import re
import subprocess
import tempfile
from typing import Any

from .tools import ToolError, hidden_process_kwargs, refreshed_env, require_tool

M2TS_PACKET_SIZE = 192
M2TS_READ_SIZE = M2TS_PACKET_SIZE * 16384


def _pid_pattern(pid: int) -> re.Pattern[bytes]:
    if not 0 <= pid < 0x1FFF:
        raise ToolError(f"Invalid indexed PID {pid:#x}")
    high = bytes((pid >> 8) | flags for flags in range(0, 256, 32))
    return re.compile(b"\x47[" + re.escape(high) + b"]" + re.escape(bytes([pid & 255])))


def _pid_present(pattern: re.Pattern[bytes], data: bytes, end: int) -> bool:
    # An unaligned pattern in payload can overlap a real packet header.
    cursor = 0
    while match := pattern.search(data, cursor, end):
        if match.start() % M2TS_PACKET_SIZE == 4:
            return True
        cursor = match.start() + 1
    return False


def _video_keyframes(lines: Iterable[bytes], present: set[int]) -> dict[int, list[tuple[int, int]]]:
    by_stream: dict[int, list[tuple[int, int]]] = {}
    streams: dict[int, int] = {}
    for line in lines:
        if line.startswith(b"packet|"):
            if b"|flags=K" not in line:
                continue
            fields = dict(field.split(b"=", 1) for field in line.strip().split(b"|")[1:] if b"=" in field)
            if b"D" in fields[b"flags"] or b"C" in fields[b"flags"]:
                continue
            pts, pos = fields[b"pts"], fields[b"pos"]
            if not pts.isdigit() or not pos.isdigit():
                continue
            position, remainder = divmod(int(pos), M2TS_PACKET_SIZE)
            if remainder:
                raise ToolError("FFprobe reported an unaligned M2TS keyframe")
            by_stream.setdefault(int(fields[b"stream_index"]), []).append((int(pts), position))
        elif line.startswith(b"stream|"):
            fields = dict(field.split(b"=", 1) for field in line.strip().split(b"|")[1:] if b"=" in field)
            track_id = fields.get(b"id", b"")
            if not track_id.startswith(b"0x"):
                continue
            pid = int(track_id, 16)
            if pid in present:
                if fields[b"time_base"] != b"1/90000":
                    raise ToolError(f"Unexpected M2TS timestamp units for PID {pid:#x}")
                streams[pid] = int(fields[b"index"])
    maps = {pid: by_stream.get(index, []) for pid, index in streams.items()}
    unverified = present.difference(pid for pid, points in maps.items() if points)
    if unverified:
        raise ToolError("Could not verify video keyframes for recorded PID(s) "
                        + ", ".join(f"{pid:#x}" for pid in sorted(unverified)))
    return maps


def probe_m2ts_seek_maps(
    chunks: Iterable[bytes], pids: set[int], tools: dict[str, Any],
) -> dict[int, list[tuple[int, int]]]:
    """Probe a stream once and omit a requested PID only after seeing no packets for it."""
    ffprobe = require_tool(tools, "ffprobe")
    cmd = [
        ffprobe, "-v", "error", "-f", "mpegts", "-select_streams", "v",
        "-show_packets", "-show_streams", "-show_entries",
        "packet=stream_index,pts,pos,flags:packet_side_data=:stream=index,id,time_base:stream_disposition=:stream_tags=",
        "-of", "compact", "pipe:0",
    ]
    patterns = {pid: _pid_pattern(pid) for pid in pids}
    with tempfile.TemporaryFile() as packet_log, tempfile.TemporaryFile() as errors:
        try:
            with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=packet_log, stderr=errors,
                                  env=refreshed_env(), **hidden_process_kwargs()) as process:
                partial = b""
                for data in chunks:
                    process.stdin.write(data)
                    window = partial + data
                    aligned = len(window) - len(window) % M2TS_PACKET_SIZE
                    if aligned and window[4] != 0x47:
                        raise ToolError("M2TS packet stream lost synchronization")
                    for pid, pattern in tuple(patterns.items()):
                        if _pid_present(pattern, window, aligned):
                            del patterns[pid]
                    partial = window[aligned:]
                process.stdin.close()
                if partial:
                    raise ToolError("Truncated M2TS packet stream")
                if process.wait():
                    errors.seek(0)
                    raise ToolError(f"FFprobe seek scan failed: {errors.read().decode(errors='replace').strip()}")
        except BrokenPipeError as exc:
            errors.seek(0)
            raise ToolError(f"FFprobe stopped during seek scan: {errors.read().decode(errors='replace').strip()}") from exc
        packet_log.seek(0)
        return _video_keyframes(packet_log, pids.difference(patterns))
