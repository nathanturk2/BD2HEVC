"""Disc scanning, FFprobe inspection, and MakeMKV title parsing."""

from __future__ import annotations

import csv
import json
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from .bitrate import equivalent_hevc_bitrate, mbps, parse_rate, parse_timecode, safe_float, safe_int
from .config import (
    DEFAULT_MAKEMKV_TIMEOUT_SECONDS,
    MPEG2_SOURCE_CODECS,
    SECONDS_REENCODE_THRESHOLD,
    SPARSE_TIMING_ALWAYS_COUNT_MAX_DURATION,
    SPARSE_TIMING_FRAME_COUNT_MAX_DURATION,
    SPARSE_TIMING_MIN_GAP_SECONDS,
    SPARSE_TIMING_MIN_RATIO,
)
from .tools import ToolError, require_tool, run_cmd, run_streaming_cmd


def find_disc_roots(paths: list[Path]) -> list[Path]:
    roots: list[Path] = []
    for raw in paths:
        path = raw.resolve()
        if (path / "BDMV").is_dir():
            roots.append(path)
        elif path.name.upper() == "BDMV" and path.is_dir():
            roots.append(path.parent)
        elif path.is_dir():
            for child in sorted(path.iterdir()):
                if child.is_dir() and (child / "BDMV").is_dir():
                    roots.append(child.resolve())
    seen: set[str] = set()
    unique: list[Path] = []
    for root in roots:
        key = str(root).lower()
        if key not in seen:
            unique.append(root)
            seen.add(key)
    return unique


def split_robot_line(line: str) -> tuple[str, list[str]] | None:
    if ":" not in line:
        return None
    tag, rest = line.split(":", 1)
    try:
        fields = next(csv.reader([rest]))
    except csv.Error:
        return None
    return tag, fields


def run_makemkv_scan(
    source: Path,
    tools: dict[str, Any],
    *,
    timeout_seconds: float | None = DEFAULT_MAKEMKV_TIMEOUT_SECONDS,
    verbose: bool = False,
) -> dict[str, Any]:
    exe = tools.get("makemkvcon64") or tools.get("makemkvcon")
    if not exe:
        return {"available": False, "titles": [], "messages": ["MakeMKV CLI not found"]}
    cmd = [str(exe), "-r", "info", f"file:{source}"]
    result = run_cmd(cmd, check=False, capture=True, timeout_seconds=timeout_seconds, verbose=verbose)
    parsed = parse_makemkv_robot(result.stdout or "")
    parsed["available"] = True
    parsed["returncode"] = result.returncode
    parsed["timed_out"] = result.returncode == 124
    if parsed["timed_out"]:
        parsed.setdefault("messages", []).append(
            {"code": "TIMEOUT", "flags": "0", "severity": "2", "text": f"MakeMKV scan timed out after {timeout_seconds} seconds"}
        )
    parsed["stderr_tail"] = "\n".join((result.stderr or "").splitlines()[-20:])
    return parsed


def parse_makemkv_robot(text: str) -> dict[str, Any]:
    title_keys = {
        "2": "name",
        "8": "chapters",
        "9": "duration_text",
        "10": "size_text",
        "11": "size_bytes",
        "16": "source",
        "25": "segment_count",
        "26": "segments",
        "27": "mkv_name",
        "30": "display",
    }
    stream_keys = {
        "1": "type",
        "2": "channels_text",
        "3": "language_code",
        "4": "language",
        "5": "codec_id",
        "6": "codec_short",
        "7": "codec",
        "13": "bitrate_text",
        "14": "channels",
        "17": "sample_rate",
        "19": "resolution",
        "21": "fps_text",
        "30": "display",
        "38": "flags",
        "39": "flag_text",
    }
    titles: dict[int, dict[str, Any]] = {}
    messages: list[dict[str, str]] = []
    disc_info: dict[str, Any] = {}
    tcount: int | None = None

    for line in text.splitlines():
        parsed = split_robot_line(line)
        if not parsed:
            continue
        tag, fields = parsed
        if tag == "MSG" and len(fields) >= 4:
            messages.append(
                {
                    "code": fields[0],
                    "flags": fields[1],
                    "severity": fields[2],
                    "text": fields[3],
                }
            )
        elif tag == "TCOUNT" and fields:
            try:
                tcount = int(fields[0])
            except ValueError:
                pass
        elif tag == "CINFO" and len(fields) >= 3:
            disc_info[fields[0]] = fields[2]
        elif tag == "TINFO" and len(fields) >= 4:
            try:
                title_id = int(fields[0])
            except ValueError:
                continue
            title = titles.setdefault(title_id, {"id": title_id, "streams": {}})
            key = title_keys.get(fields[1])
            if key:
                title[key] = fields[3]
                if key == "duration_text":
                    title["duration"] = parse_timecode(fields[3])
                elif key == "size_bytes":
                    try:
                        title["size_bytes"] = int(fields[3])
                    except ValueError:
                        pass
                elif key == "segment_count":
                    try:
                        title["segment_count"] = int(fields[3])
                    except ValueError:
                        pass
                elif key == "segments":
                    title["segment_ids"] = [s.strip() for s in fields[3].split(",") if s.strip()]
        elif tag == "SINFO" and len(fields) >= 5:
            try:
                title_id = int(fields[0])
                stream_id = int(fields[1])
            except ValueError:
                continue
            title = titles.setdefault(title_id, {"id": title_id, "streams": {}})
            streams = title.setdefault("streams", {})
            stream = streams.setdefault(stream_id, {"id": stream_id})
            key = stream_keys.get(fields[2])
            if key:
                stream[key] = fields[4]

    compact_titles: list[dict[str, Any]] = []
    for title_id in sorted(titles):
        title = titles[title_id]
        streams_dict = title.pop("streams", {})
        title["streams"] = [streams_dict[idx] for idx in sorted(streams_dict)]
        compact_titles.append(title)

    return {
        "title_count": tcount if tcount is not None else len(compact_titles),
        "disc_info": disc_info,
        "titles": compact_titles,
        "messages": messages,
        "warnings": [m for m in messages if m.get("severity") and m["severity"] != "0"],
    }


def ffprobe_streams(path: Path, tools: dict[str, Any]) -> dict[str, Any]:
    ffprobe = require_tool(tools, "ffprobe")
    cmd = [
        ffprobe,
        "-hide_banner",
        "-v",
        "error",
        "-probesize",
        "500M",
        "-analyzeduration",
        "500M",
        "-show_entries",
        "stream=id,color_range,color_space,color_transfer,color_primaries,index,codec_type,codec_name,profile,width,height,pix_fmt,field_order,level,refs,has_b_frames,bit_rate,avg_frame_rate,r_frame_rate,start_time,duration,channels,channel_layout,sample_rate:stream_tags=language:format=start_time,duration,bit_rate,size",
        "-of",
        "json",
        str(path),
    ]
    result = run_cmd(cmd, check=True, capture=True)
    return json.loads(result.stdout)


def sum_video_packet_bytes(path: Path, tools: dict[str, Any], *, video_selector: str = "v:0") -> int:
    ffprobe = require_tool(tools, "ffprobe")
    cmd = [
        ffprobe,
        "-v",
        "error",
        "-select_streams",
        video_selector,
        "-show_packets",
        "-show_entries",
        "packet=size",
        "-of",
        "csv=p=0",
        str(path),
    ]
    result = run_cmd(cmd)
    total = 0
    for line in (result.stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            total += int(line.split(",", 1)[0])
        except ValueError:
            continue
    return total


def annexb_start_code(data: bytes, start: int = 0) -> tuple[int, int] | None:
    three = data.find(b"\x00\x00\x01", start)
    four = data.find(b"\x00\x00\x00\x01", start)
    if three < 0 and four < 0:
        return None
    if four >= 0 and (three < 0 or four <= three):
        return four, 4
    return three, 3


def count_h264_filler_bytes_in_annexb(data: bytes) -> tuple[int, int]:
    filler_bytes = 0
    filler_nals = 0
    first = annexb_start_code(data)
    while first is not None:
        start, start_len = first
        next_start = annexb_start_code(data, start + start_len)
        end = next_start[0] if next_start else len(data)
        nal = data[start:end]
        if len(nal) > start_len and (nal[start_len] & 0x1F) == 12:
            filler_bytes += len(nal)
            filler_nals += 1
        if next_start is None:
            break
        first = next_start
    return filler_bytes, filler_nals


def count_hevc_filler_bytes_in_annexb(data: bytes) -> tuple[int, int]:
    filler_bytes = 0
    filler_nals = 0
    first = annexb_start_code(data)
    while first is not None:
        start, start_len = first
        next_start = annexb_start_code(data, start + start_len)
        end = next_start[0] if next_start else len(data)
        nal = data[start:end]
        if len(nal) > start_len + 1 and ((nal[start_len] >> 1) & 0x3F) == 38:
            filler_bytes += len(nal)
            filler_nals += 1
        if next_start is None:
            break
        first = next_start
    return filler_bytes, filler_nals


def count_vc1_stuffing_bytes_in_annexb(data: bytes) -> tuple[int, int]:
    stuffing_bytes = 0
    stuffing_runs = 0
    start = 0
    while True:
        marker = data.find(b"\x00\x00\x01", start)
        if marker < 0:
            break
        zeros = 0
        cursor = marker - 1
        while cursor >= 0 and data[cursor] == 0:
            zeros += 1
            cursor -= 1
        if zeros:
            stuffing_bytes += zeros
            stuffing_runs += 1
        start = marker + 3
    return stuffing_bytes, stuffing_runs


def count_start_coded_filler_bytes(
    path: Path,
    tools: dict[str, Any],
    *,
    output_format: str,
    unit_is_filler: Any,
    video_selector: str = "v:0",
) -> dict[str, Any]:
    ffmpeg = require_tool(tools, "ffmpeg")
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-v",
        "error",
        "-i",
        str(path),
        "-map",
        f"0:{video_selector}",
        "-c:v",
        "copy",
        "-f",
        output_format,
        "-",
    ]
    buffer = b""
    filler_bytes = 0
    filler_units = 0

    def consume(final: bool = False) -> None:
        nonlocal buffer, filler_bytes, filler_units
        while True:
            first = annexb_start_code(buffer)
            if first is None:
                buffer = buffer[-4:]
                return
            start, start_len = first
            if start > 0:
                buffer = buffer[start:]
                start = 0
            next_start = annexb_start_code(buffer, start + start_len)
            if next_start is None:
                if final:
                    nal = buffer
                    if unit_is_filler(nal, start_len):
                        filler_bytes += len(nal)
                        filler_units += 1
                    buffer = b""
                return
            end = next_start[0]
            nal = buffer[:end]
            if unit_is_filler(nal, start_len):
                filler_bytes += len(nal)
                filler_units += 1
            buffer = buffer[end:]

    def consume_chunk(chunk: bytes) -> None:
        nonlocal buffer
        buffer += chunk
        consume()

    result = run_streaming_cmd(cmd, consume_chunk)
    consume(final=True)
    if result.returncode != 0:
        stderr = result.stderr.decode(errors="replace")
        raise ToolError(f"Could not scan {output_format} filler data in {path.name}:\n{stderr}")
    return {"padding_bytes": filler_bytes, "padding_units": filler_units}


def count_h264_filler_bytes(path: Path, tools: dict[str, Any], *, video_selector: str = "v:0") -> dict[str, Any]:
    result = count_start_coded_filler_bytes(
        path,
        tools,
        output_format="h264",
        video_selector=video_selector,
        unit_is_filler=lambda nal, start_len: len(nal) > start_len and (nal[start_len] & 0x1F) == 12,
    )
    return {
        "padding_bytes": result["padding_bytes"],
        "padding_units": result["padding_units"],
        "filler_bytes": result["padding_bytes"],
        "filler_nals": result["padding_units"],
        "padding_kind": "h264_filler_nal",
    }


def count_hevc_filler_bytes(path: Path, tools: dict[str, Any], *, video_selector: str = "v:0") -> dict[str, Any]:
    result = count_start_coded_filler_bytes(
        path,
        tools,
        output_format="hevc",
        video_selector=video_selector,
        unit_is_filler=lambda nal, start_len: len(nal) > start_len + 1 and ((nal[start_len] >> 1) & 0x3F) == 38,
    )
    result["padding_kind"] = "hevc_filler_nal"
    return result


def count_vc1_stuffing_bytes(path: Path, tools: dict[str, Any], *, video_selector: str = "v:0") -> dict[str, Any]:
    ffmpeg = require_tool(tools, "ffmpeg")
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-v",
        "error",
        "-i",
        str(path),
        "-map",
        f"0:{video_selector}",
        "-c:v",
        "copy",
        "-f",
        "vc1",
        "-",
    ]
    pending_zeros = 0
    stuffing_bytes = 0
    stuffing_runs = 0

    def consume(data: bytes, *, final: bool = False) -> None:
        nonlocal pending_zeros, stuffing_bytes, stuffing_runs
        if not data:
            return
        offset = 0
        if pending_zeros:
            leading = 0
            while leading < len(data) and data[leading] == 0:
                leading += 1
            if leading == len(data):
                pending_zeros += leading
                return
            if data[leading] == 1 and pending_zeros + leading >= 2:
                extra = pending_zeros + leading - 2
                if extra > 0:
                    stuffing_bytes += extra
                    stuffing_runs += 1
                offset = leading + 1
            else:
                offset = leading
            pending_zeros = 0
        search_data = data[offset:]
        start = 0
        while True:
            marker = search_data.find(b"\x00\x00\x01", start)
            if marker < 0:
                break
            zero_count = 2
            cursor = marker - 1
            while cursor >= 0 and search_data[cursor] == 0:
                zero_count += 1
                cursor -= 1
            extra = zero_count - 2
            if extra > 0:
                stuffing_bytes += extra
                stuffing_runs += 1
            start = marker + 3
        trailing = 0
        cursor = len(search_data) - 1
        while cursor >= 0 and search_data[cursor] == 0:
            trailing += 1
            cursor -= 1
        pending_zeros = trailing
        if final:
            pending_zeros = 0

    result = run_streaming_cmd(cmd, consume)
    consume(b"", final=True)
    if result.returncode != 0:
        stderr = result.stderr.decode(errors="replace")
        raise ToolError(f"Could not scan VC-1 stuffing data in {path.name}:\n{stderr}")
    return {"padding_bytes": stuffing_bytes, "padding_units": stuffing_runs, "padding_kind": "vc1_stuffing_bytes"}


def count_coded_padding_bytes(path: Path, tools: dict[str, Any], codec_name: str, *, video_selector: str = "v:0") -> dict[str, Any] | None:
    codec = str(codec_name or "").lower()
    if codec in {"h264", "avc1"}:
        return count_h264_filler_bytes(path, tools, video_selector=video_selector)
    if codec in {"hevc", "h265"}:
        return count_hevc_filler_bytes(path, tools, video_selector=video_selector)
    if codec in {"vc1", "wmv3"}:
        return count_vc1_stuffing_bytes(path, tools, video_selector=video_selector)
    return None


def count_video_frames(path: Path, tools: dict[str, Any], *, video_selector: str = "v:0") -> int | None:
    ffprobe = require_tool(tools, "ffprobe")
    cmd = [
        ffprobe,
        "-hide_banner",
        "-v",
        "error",
        "-select_streams",
        video_selector,
        "-count_frames",
        "-show_entries",
        "stream=nb_read_frames",
        "-of",
        "default=nw=1:nk=1",
        str(path),
    ]
    result = run_cmd(cmd, check=False, capture=True)
    if result.returncode != 0:
        return None
    for line in (result.stdout or "").splitlines():
        line = line.strip()
        if not line or line.upper() == "N/A":
            continue
        try:
            return int(line)
        except ValueError:
            return None
    return None


def inspect_clip(
    path: Path,
    tools: dict[str, Any],
    *,
    accurate_video_bitrate: bool = False,
    depad_video_padding: bool = True,
    bitrate_options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    info: dict[str, Any] = {
        "file": path.name,
        "path": str(path),
        "ok": False,
        "warnings": [],
    }
    try:
        probe = ffprobe_streams(path, tools)
    except Exception as exc:
        info["error"] = str(exc)
        return info

    streams = probe.get("streams", [])
    fmt = probe.get("format", {})
    duration = safe_float(fmt.get("duration"))
    total_bitrate = safe_int(fmt.get("bit_rate"))
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    subtitles = [s for s in streams if s.get("codec_type") == "subtitle"]
    known_audio_bps = sum(safe_int(s.get("bit_rate")) or 0 for s in audio)

    info.update(
        {
            "ok": True,
            "duration": duration,
            "format_start_time": safe_float(fmt.get("start_time")),
            "total_bitrate": total_bitrate,
        "video": compact_stream(video) if video else None,
            "audio": [compact_stream(s) for s in audio],
            "subtitles": [compact_stream(s) for s in subtitles],
        }
    )
    if video:
        fps = parse_rate(video.get("avg_frame_rate")) or parse_rate(video.get("r_frame_rate")) or 23.976
        codec_name = str(video.get("codec_name") or "").lower()
        video_bps = safe_int(video.get("bit_rate"))
        bitrate_source = "stream"
        if accurate_video_bitrate and duration and duration > 0:
            packet_bytes = sum_video_packet_bytes(path, tools)
            if packet_bytes > 0:
                content_bytes = packet_bytes
                padding_report = None
                if depad_video_padding:
                    try:
                        padding_report = count_coded_padding_bytes(path, tools, codec_name)
                    except ToolError as exc:
                        info["warnings"].append(str(exc))
                    else:
                        padding_bytes = safe_int((padding_report or {}).get("padding_bytes")) or 0
                        if 0 < padding_bytes < packet_bytes:
                            content_bytes = packet_bytes - padding_bytes
                            bitrate_source = "video_packet_sum_minus_coded_padding"
                video_bps = int(content_bytes * 8 / duration)
                if bitrate_source != "video_packet_sum_minus_coded_padding":
                    bitrate_source = "video_packet_sum"
                info["video"].update(
                    {
                        "source_video_packet_bytes": packet_bytes,
                        "source_video_content_bytes": content_bytes,
                    }
                )
                if padding_report:
                    padding_bytes = safe_int(padding_report.get("padding_bytes")) or 0
                    padding_units = safe_int(padding_report.get("padding_units")) or 0
                    info["video"].update(
                        {
                            "source_video_padding_bytes": padding_bytes,
                            "source_video_padding_units": padding_units,
                            "source_video_padding_kind": padding_report.get("padding_kind"),
                            "source_video_padding_bitrate_mbps": mbps(int(padding_bytes * 8 / duration)) if duration and padding_bytes else 0,
                        }
                    )
                    if padding_report.get("padding_kind") == "h264_filler_nal":
                        info["video"].update(
                            {
                                "h264_filler_bytes": padding_bytes,
                                "h264_filler_nals": padding_units,
                                "h264_filler_bitrate_mbps": mbps(int(padding_bytes * 8 / duration)) if duration and padding_bytes else 0,
                            }
                        )
        elif total_bitrate and (
            not video_bps
            or codec_name in MPEG2_SOURCE_CODECS
            or (video_bps and video_bps > total_bitrate * 1.25)
        ):
            previous_video_bps = video_bps
            video_bps = max(0, total_bitrate - known_audio_bps)
            if previous_video_bps and previous_video_bps > total_bitrate * 1.25:
                bitrate_source = "container_minus_known_audio_stream_bitrate_implausible"
            elif codec_name in MPEG2_SOURCE_CODECS and previous_video_bps:
                bitrate_source = "container_minus_known_audio_mpeg2"
            else:
                bitrate_source = "container_minus_known_audio"
            if any(safe_int(s.get("bit_rate")) is None for s in audio):
                info["warnings"].append("video bitrate estimated; one or more audio streams did not expose bit_rate")
        target = equivalent_hevc_bitrate(
            video_bps=video_bps,
            width=safe_int(video.get("width")),
            height=safe_int(video.get("height")),
            fps=fps,
            duration_seconds=duration,
            source_codec=video.get("codec_name"),
            **(bitrate_options or {}),
        )
        info["video"].update(
            {
                "fps": fps,
                "source_video_bitrate": video_bps,
                "source_video_bitrate_mbps": mbps(video_bps),
                "source_video_bitrate_method": bitrate_source,
                "target_hevc": target,
            }
        )
        if duration and duration <= SPARSE_TIMING_FRAME_COUNT_MAX_DURATION:
            should_check_sparse = duration <= SPARSE_TIMING_ALWAYS_COUNT_MAX_DURATION
            sparse_source_fps_hint = parse_rate(video.get("r_frame_rate")) or fps
            should_check_sparse = should_check_sparse or sparse_source_fps_hint * SPARSE_TIMING_MIN_RATIO < fps
            should_check_sparse = should_check_sparse or not audio
            frame_count = count_video_frames(path, tools) if should_check_sparse else None
            if frame_count and fps:
                nominal_frame_duration = frame_count / fps
                gap = duration - nominal_frame_duration
                sparse = gap > SPARSE_TIMING_MIN_GAP_SECONDS and duration / max(nominal_frame_duration, 0.001) >= SPARSE_TIMING_MIN_RATIO
                sparse_source_fps = sparse_source_fps_hint
                sparse_frame_interval = 1.0 / sparse_source_fps if sparse and sparse_source_fps and sparse_source_fps > 0 else None
                info["video"].update(
                    {
                        "decoded_frame_count": frame_count,
                        "nominal_frame_duration_seconds": round(nominal_frame_duration, 6),
                        "sparse_timestamp_video": sparse,
                        "sparse_timing_gap_seconds": round(gap, 6),
                        "sparse_source_fps": sparse_source_fps if sparse else None,
                        "sparse_final_hold_seconds": round(sparse_frame_interval, 6) if sparse_frame_interval else None,
                    }
                )
        video_info = info["video"]
        if not audio and video_info.get("sparse_timestamp_video"):
            # Menu stills can signal their hold with widely separated packet timestamps.
            # A raw elementary stream mux collapses that hold into a few frame periods.
            video_info["preserved_sparse_still"] = True
            action = "copy"
            info["warnings"].append("Preserving sparse silent still with its original packet timing")
        elif (duration or 0) > SECONDS_REENCODE_THRESHOLD and codec_name != "hevc":
            action = "reencode"
        elif (duration or 0) > SECONDS_REENCODE_THRESHOLD:
            action = "already_hevc"
        else:
            action = "copy"
        info["action"] = action
    else:
        info["action"] = "no_video"
    return info


def refine_clip_accurate_video_bitrate(
    clip: dict[str, Any],
    tools: dict[str, Any],
    *,
    depad_video_padding: bool = True,
    bitrate_options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Add packet-accurate bitrate data to an existing metadata-only probe."""
    path = Path(str(clip.get("path") or ""))
    video = clip.get("video") or {}
    duration = safe_float(clip.get("duration"))
    codec_name = str(video.get("codec_name") or "").lower()
    if not path.is_file() or not video or not duration or duration <= 0:
        return clip

    packet_bytes = sum_video_packet_bytes(path, tools)
    if packet_bytes <= 0:
        return clip
    content_bytes = packet_bytes
    bitrate_source = "video_packet_sum"
    padding_report = None
    if depad_video_padding:
        try:
            padding_report = count_coded_padding_bytes(path, tools, codec_name)
        except ToolError as exc:
            clip.setdefault("warnings", []).append(str(exc))
        else:
            padding_bytes = safe_int((padding_report or {}).get("padding_bytes")) or 0
            if 0 < padding_bytes < packet_bytes:
                content_bytes = packet_bytes - padding_bytes
                bitrate_source = "video_packet_sum_minus_coded_padding"

    video_bps = int(content_bytes * 8 / duration)
    video.update(
        {
            "source_video_packet_bytes": packet_bytes,
            "source_video_content_bytes": content_bytes,
            "source_video_bitrate": video_bps,
            "source_video_bitrate_mbps": mbps(video_bps),
            "source_video_bitrate_method": bitrate_source,
        }
    )
    if padding_report:
        padding_bytes = safe_int(padding_report.get("padding_bytes")) or 0
        padding_units = safe_int(padding_report.get("padding_units")) or 0
        video.update(
            {
                "source_video_padding_bytes": padding_bytes,
                "source_video_padding_units": padding_units,
                "source_video_padding_kind": padding_report.get("padding_kind"),
                "source_video_padding_bitrate_mbps": mbps(int(padding_bytes * 8 / duration)) if padding_bytes else 0,
            }
        )
        if padding_report.get("padding_kind") == "h264_filler_nal":
            video.update(
                {
                    "h264_filler_bytes": padding_bytes,
                    "h264_filler_nals": padding_units,
                    "h264_filler_bitrate_mbps": mbps(int(padding_bytes * 8 / duration)) if padding_bytes else 0,
                }
            )
    fps = safe_float(video.get("fps")) or parse_rate(video.get("avg_frame_rate")) or parse_rate(video.get("r_frame_rate")) or 23.976
    video["target_hevc"] = equivalent_hevc_bitrate(
        video_bps=video_bps,
        width=safe_int(video.get("width")),
        height=safe_int(video.get("height")),
        fps=fps,
        duration_seconds=duration,
        source_codec=video.get("codec_name"),
        **(bitrate_options or {}),
    )
    return clip


def refine_disc_video_bitrates(
    report: dict[str, Any],
    tools: dict[str, Any],
    clip_files: set[str],
    *,
    depad_video_padding: bool = True,
    bitrate_options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    selected = [
        clip
        for clip in report.get("clips", [])
        if str(clip.get("file") or "") in clip_files
        and Path(str(clip.get("path") or "")).is_file()
        and Path(str(clip.get("path") or "")).stat().st_size > 100_000_000
    ]
    workers = min(4, max(1, os.cpu_count() or 1), max(1, len(selected)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [
            pool.submit(
                refine_clip_accurate_video_bitrate,
                clip,
                tools,
                depad_video_padding=depad_video_padding,
                bitrate_options=bitrate_options,
            )
            for clip in selected
        ]
        for future in as_completed(futures):
            future.result()
    report["summary"] = summarize_disc(report)
    report["accurate_bitrate_clips"] = sorted(str(clip.get("file") or "") for clip in selected)
    return report


def compact_stream(stream: dict[str, Any] | None) -> dict[str, Any]:
    if not stream:
        return {}
    keys = [
        "id",
        "color_range",
        "color_space",
        "color_transfer",
        "color_primaries",
        "index",
        "codec_type",
        "codec_name",
        "profile",
        "width",
        "height",
        "pix_fmt",
        "level",
        "refs",
        "has_b_frames",
        "bit_rate",
        "field_order",
        "avg_frame_rate",
        "r_frame_rate",
        "start_time",
        "duration",
        "channels",
        "channel_layout",
        "sample_rate",
        "disposition",
    ]
    compact = {k: stream[k] for k in keys if k in stream}
    tags = stream.get("tags") or {}
    if tags.get("language"):
        compact["language"] = tags.get("language")
    if "bit_rate" in compact:
        compact["bit_rate_mbps"] = mbps(safe_int(compact.get("bit_rate")))
    if "start_time" in compact:
        compact["start_time_seconds"] = safe_float(compact.get("start_time"))
    if "duration" in compact:
        compact["duration_seconds"] = safe_float(compact.get("duration"))
    return compact


def scan_disc(
    source: Path,
    tools: dict[str, Any],
    *,
    accurate_video_bitrate: bool,
    depad_video_padding: bool = True,
    bitrate_options: dict[str, Any] | None = None,
    use_makemkv: bool = True,
    verbose: bool = False,
) -> dict[str, Any]:
    bdmv = source / "BDMV"
    stream_dir = bdmv / "STREAM"
    report: dict[str, Any] = {
        "disc": source.name,
        "source": str(source),
        "has_bdmv": bdmv.is_dir(),
        "clips": [],
        "makemkv": {},
    }
    if not stream_dir.is_dir():
        report["error"] = "BDMV/STREAM not found"
        return report
    report["makemkv"] = run_makemkv_scan(source, tools, verbose=verbose) if use_makemkv else {
        "available": bool(tools.get("makemkvcon64") or tools.get("makemkvcon")),
        "skipped": True,
        "titles": [],
        "messages": [{"code": "SKIPPED", "flags": "0", "severity": "1", "text": "MakeMKV scan skipped"}],
    }
    clips = sorted(stream_dir.glob("*.m2ts"))
    workers = min(4, max(1, os.cpu_count() or 1))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(
                inspect_clip,
                clip,
                tools,
                accurate_video_bitrate=accurate_video_bitrate and clip.stat().st_size > 100_000_000,
                depad_video_padding=depad_video_padding,
                bitrate_options=bitrate_options,
            ): clip
            for clip in clips
        }
        for future in as_completed(futures):
            report["clips"].append(future.result())
    report["clips"].sort(key=lambda c: c.get("file", ""))
    report["summary"] = summarize_disc(report)
    return report


def summarize_disc(report: dict[str, Any]) -> dict[str, Any]:
    clips = report.get("clips", [])
    titles = report.get("makemkv", {}).get("titles", [])
    reencode = [c for c in clips if c.get("action") == "reencode"]
    longest_clip = max((c for c in clips if c.get("duration")), key=lambda c: c.get("duration") or 0, default=None)
    longest_title = max((t for t in titles if t.get("duration")), key=lambda t: t.get("duration") or 0, default=None)
    return {
        "clip_count": len(clips),
        "reencode_clip_count": len(reencode),
        "longest_clip": clip_summary(longest_clip),
        "makemkv_title_count": len(titles),
        "main_title": title_summary(longest_title),
        "makemkv_returncode": report.get("makemkv", {}).get("returncode"),
    }


def clip_summary(clip: dict[str, Any] | None) -> dict[str, Any] | None:
    if not clip:
        return None
    video = clip.get("video") or {}
    target = video.get("target_hevc") or {}
    return {
        "file": clip.get("file"),
        "duration": clip.get("duration"),
        "codec": video.get("codec_name"),
        "source_video_bitrate_mbps": video.get("source_video_bitrate_mbps"),
        "target_hevc_mbps": target.get("target_mbps"),
        "target_hevc_cq": target.get("cq"),
        "rate_control": target.get("rate_control"),
    }


def title_summary(title: dict[str, Any] | None) -> dict[str, Any] | None:
    if not title:
        return None
    return {
        "id": title.get("id"),
        "source": title.get("source"),
        "duration": title.get("duration"),
        "duration_text": title.get("duration_text"),
        "segments": title.get("segment_ids"),
    }


def choose_title(makemkv: dict[str, Any], title_id: int | None) -> dict[str, Any]:
    titles = makemkv.get("titles") or []
    if title_id is not None:
        for title in titles:
            if title.get("id") == title_id:
                return title
        raise ToolError(f"MakeMKV title id not found: {title_id}")
    title = max((t for t in titles if t.get("duration")), key=lambda t: t.get("duration") or 0, default=None)
    if not title:
        raise ToolError("No MakeMKV title with duration was found")
    return title


def clip_path_for_title(source: Path, title: dict[str, Any]) -> Path | None:
    segment_ids = title.get("segment_ids") or []
    if len(segment_ids) != 1:
        return None
    return source / "BDMV" / "STREAM" / f"{int(segment_ids[0]):05d}.m2ts"
