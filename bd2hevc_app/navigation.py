"""Blu-ray navigation metadata repair helpers."""

from __future__ import annotations

from bisect import bisect_right
import re
import shutil
import tempfile
import json
from pathlib import Path
from .paths import REPORT_ROOT, STATE_ROOT
from typing import Any

from .config import (
    CLPI_PRIMARY_VIDEO_AVC,
    CLPI_PRIMARY_VIDEO_HEVC,
    CLPI_PRIMARY_VIDEO_MPEG2,
    MPLS_PRIMARY_VIDEO_AVC,
    MPLS_PRIMARY_VIDEO_HEVC,
    MPLS_PRIMARY_VIDEO_MPEG2,
    ROOT,
)
from .muxing import write_tsmuxer_meta
from .scan import inspect_clip
from .seek_packets import M2TS_READ_SIZE, probe_m2ts_seek_maps
from .tools import ToolError, require_tool, run_cmd
from .video_navigation import clpi_video_entries, mpls_video_entries, probe_video, reconcile_clpi, reconcile_mpls

def read_be16(data: bytes | bytearray, offset: int) -> int:
    return int.from_bytes(data[offset : offset + 2], "big")


def read_be32(data: bytes | bytearray, offset: int) -> int:
    return int.from_bytes(data[offset : offset + 4], "big")


def replace_in_range(data: bytearray, start: int, end: int, old: bytes, new: bytes) -> int:
    count = 0
    pos = data.find(old, start, end)
    while pos != -1:
        data[pos : pos + len(old)] = new
        count += 1
        pos = data.find(old, pos + len(new), end)
    return count


def mpls_angle_groups(data: bytes) -> list[tuple[str, ...]]:
    """Return alternate clip IDs together, including the default angle."""
    if not data.startswith(b"MPLS") or len(data) < 20:
        return []
    start = read_be32(data, 8)
    if start < 20 or start + 10 > len(data):
        return []
    end = start + 4 + read_be32(data, start)
    pos = start + 10
    groups = []
    for _ in range(read_be16(data, start + 6)):
        item_end = pos + 2 + read_be16(data, pos)
        if pos + 14 > item_end or item_end > min(end, len(data)):
            break
        if data[pos + 12] & 0x10:
            if pos + 36 > item_end:
                raise ToolError("Truncated MPLS angle table")
            count = data[pos + 34]
            if count < 1 or pos + 36 + 10 * (count - 1) > item_end:
                raise ToolError("Invalid MPLS angle count")
            ids = [data[pos + 2:pos + 7]]
            ids.extend(data[p:p + 5] for p in range(pos + 36, pos + 36 + 10 * (count - 1), 10))
            if any(len(clip_id) != 5 or not clip_id.isdigit() for clip_id in ids):
                raise ToolError("Invalid clip identifier in MPLS angle table")
            if count > 1:
                groups.append(tuple(clip_id.decode("ascii") for clip_id in ids))
        pos = item_end
    return groups


def multi_angle_clip_ids(disc_root: Path) -> set[str]:
    playlist_folder = disc_root / "BDMV" / "PLAYLIST"
    return {
        clip_id
        for playlist in playlist_folder.glob("*.mpls")
        for group in mpls_angle_groups(playlist.read_bytes())
        for clip_id in group
    }


def preserve_multi_angle_clips(disc_root: Path, clips: list[dict[str, Any]]) -> list[str]:
    protected = multi_angle_clip_ids(disc_root)
    preserved = []
    for clip in clips:
        filename = str(clip.get("file") or "")
        if Path(filename).stem in protected:
            clip["action"] = "copy"
            clip["preserve_multi_angle"] = True
            preserved.append(filename)
    return sorted(preserved)


def parse_mpls_play_items(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    data = path.read_bytes()
    if not data.startswith(b"MPLS") or len(data) < 20:
        return []
    playlist_start = read_be32(data, 8)
    if playlist_start <= 0 or playlist_start + 10 > len(data):
        return []
    playlist_length = read_be32(data, playlist_start)
    playlist_end = min(len(data), playlist_start + 4 + playlist_length)
    item_count = read_be16(data, playlist_start + 6)
    pos = playlist_start + 10
    items: list[dict[str, Any]] = []
    for index in range(item_count):
        if pos + 2 > playlist_end:
            break
        item_length = read_be16(data, pos)
        item_end = min(len(data), pos + 2 + item_length)
        clip_id = data[pos + 2 : pos + 7].decode("ascii", errors="ignore") if pos + 7 <= item_end else ""
        in_time = read_be32(data, pos + 14) if pos + 18 <= item_end else None
        out_time = read_be32(data, pos + 18) if pos + 22 <= item_end else None
        duration = None
        if in_time is not None and out_time is not None and out_time >= in_time:
            duration = (out_time - in_time) / 45_000.0
        items.append(
            {
                "index": index,
                "clip_id": clip_id,
                "in_time": in_time,
                "out_time": out_time,
                "duration": duration,
            }
        )
        pos = item_end
    return items


def playlist_catalog(disc_root: Path, *, known_clip_ids: set[str] | None = None) -> list[dict[str, Any]]:
    """Return useful MPLS topology without invoking MakeMKV or libbluray.

    Blu-ray feature playlists commonly reuse physical clips, and seamless
    branching represents alternate cuts by substituting only the differing
    clips.  Keeping this lightweight parser beside the existing MPLS parser
    lets planning and the GUI reason about that topology before conversion.
    """
    playlist_dir = disc_root / "BDMV" / "PLAYLIST"
    if not playlist_dir.is_dir():
        return []
    rows: list[dict[str, Any]] = []
    for playlist in sorted(playlist_dir.glob("*.mpls")):
        items = parse_mpls_play_items(playlist)
        usable = [
            item
            for item in items
            if item.get("clip_id")
            and item.get("duration") is not None
            and float(item.get("duration") or 0) > 0
            and (known_clip_ids is None or str(item.get("clip_id")) in known_clip_ids)
        ]
        if not usable:
            continue
        seconds_by_clip: dict[str, float] = {}
        for item in usable:
            clip_id = str(item["clip_id"])
            seconds_by_clip[clip_id] = seconds_by_clip.get(clip_id, 0.0) + float(item["duration"])
        total_seconds = sum(float(item["duration"]) for item in usable)
        rows.append(
            {
                "playlist": playlist.stem,
                "path": str(playlist),
                "duration": total_seconds,
                "item_count": len(usable),
                "unique_clip_count": len(seconds_by_clip),
                "clip_ids": [str(item["clip_id"]) for item in usable],
                "seconds_by_clip": seconds_by_clip,
            }
        )
    return rows


def main_feature_selection(
    disc_root: Path,
    *,
    known_clip_ids: set[str] | None = None,
    minimum_seconds: float = 20 * 60,
) -> dict[str, Any] | None:
    """Select the main playlist and closely related seamless-branched cuts.

    Menu/gallery playlists often repeat one tiny clip hundreds of times. They
    are excluded by the unique-item ratio before duration ranking. Alternate
    cuts are grouped only when they are feature-length peers and at least 45%
    of the shorter playlist is physically shared with the primary playlist.
    This intentionally favours a small, explainable union over guessing that
    every long playlist on a disc is another version of the movie.
    """
    catalog = playlist_catalog(disc_root, known_clip_ids=known_clip_ids)
    candidates = [
        row
        for row in catalog
        if float(row.get("duration") or 0) >= minimum_seconds
        and (
            int(row.get("item_count") or 0) <= 10
            or int(row.get("unique_clip_count") or 0) / max(1, int(row.get("item_count") or 0)) >= 0.35
        )
    ]
    if not candidates:
        return None
    candidates.sort(
        key=lambda row: (
            float(row.get("duration") or 0),
            int(row.get("unique_clip_count") or 0),
            str(row.get("playlist") or ""),
        ),
        reverse=True,
    )
    primary = candidates[0]
    primary_seconds = dict(primary.get("seconds_by_clip") or {})
    selected: list[dict[str, Any]] = []
    for candidate in candidates:
        candidate_duration = float(candidate.get("duration") or 0)
        if candidate is not primary and candidate_duration < float(primary["duration"]) * 0.75:
            continue
        candidate_seconds = dict(candidate.get("seconds_by_clip") or {})
        shared_seconds = sum(
            min(float(seconds), float(candidate_seconds.get(clip_id, 0.0)))
            for clip_id, seconds in primary_seconds.items()
        )
        shorter_duration = min(float(primary["duration"]), candidate_duration)
        shared_ratio = shared_seconds / shorter_duration if shorter_duration else 0.0
        if candidate is primary or shared_ratio >= 0.45:
            selected.append(
                {
                    "playlist": candidate["playlist"],
                    "duration": candidate_duration,
                    "item_count": candidate["item_count"],
                    "unique_clip_count": candidate["unique_clip_count"],
                    "shared_seconds": shared_seconds,
                    "shared_ratio": shared_ratio,
                    "clip_ids": list(candidate.get("clip_ids") or []),
                }
            )
    clip_ids = sorted({clip_id for row in selected for clip_id in row.get("clip_ids") or []})
    return {
        "method": "longest-playlist-with-shared-feature-branches",
        "primary_playlist": primary["playlist"],
        "primary_duration": float(primary["duration"]),
        "playlists": selected,
        "clip_ids": clip_ids,
        "seamless_branching": len({tuple(row.get("clip_ids") or []) for row in selected}) > 1,
    }


def short_repeated_playitem_clips(disc_root: Path, clip_ids: set[str]) -> dict[str, list[dict[str, Any]]]:
    bdmv = disc_root / "BDMV"
    candidates: dict[str, list[dict[str, Any]]] = {}
    playlist_dir = bdmv / "PLAYLIST"
    if not playlist_dir.is_dir():
        return candidates
    for playlist in sorted(playlist_dir.glob("*.mpls")):
        items = parse_mpls_play_items(playlist)
        by_clip: dict[str, list[dict[str, Any]]] = {}
        for item in items:
            clip_id = str(item.get("clip_id") or "")
            if clip_id in clip_ids:
                by_clip.setdefault(clip_id, []).append(item)
        for clip_id, clip_items in by_clip.items():
            durations = [float(item["duration"]) for item in clip_items if item.get("duration") is not None]
            if len(clip_items) >= 3 and durations and max(durations) <= 5.0:
                candidates.setdefault(clip_id, []).append(
                    {
                        "playlist": str(playlist),
                        "playitem_count": len(clip_items),
                        "max_playitem_seconds": max(durations),
                    }
                )
    return candidates


def patch_clpi_for_hevc(path: Path, *, patch_version_headers: bool = False) -> dict[str, Any]:
    return patch_clpi_for_output(path, patch_video_to_hevc=True, patch_version_headers=patch_version_headers)


BLURAY_AUDIO_CODING_TYPES = {0x80, 0x81, 0x82, 0x83, 0x84, 0x85, 0x86, 0xA1, 0xA2}


def patch_clpi_audio_descriptors(data: bytearray) -> int:
    try:
        offsets = clpi_offsets(data)
    except ToolError:
        return 0
    pos = offsets["program_info"]
    end = offsets["cpi"]
    if not (0 <= pos + 6 <= end <= len(data)):
        return 0
    section_length = read_be32(data, pos)
    end = min(end, pos + 4 + section_length)
    pos += 4
    if pos + 2 > end:
        return 0
    program_count = data[pos + 1]
    pos += 2
    patches = 0
    for _ in range(program_count):
        if pos + 8 > end:
            break
        stream_count = data[pos + 6]
        pos += 8
        for _ in range(stream_count):
            if pos + 3 > end:
                return patches
            coding_info_length = data[pos + 2]
            coding_type_pos = pos + 3
            item_end = coding_type_pos + coding_info_length
            if coding_info_length > 0 and item_end <= end and data[coding_type_pos] in BLURAY_AUDIO_CODING_TYPES:
                if data[coding_type_pos] != 0x81:
                    data[coding_type_pos] = 0x81
                    patches += 1
            pos = item_end
    return patches


def patch_clpi_for_output(
    path: Path,
    *,
    patch_video_to_hevc: bool,
    compact_audio: bool = False,
    patch_version_headers: bool = False,
    video_descriptors: dict[int, dict] | None = None,
) -> dict[str, Any]:
    if not path.exists():
        return {"file": str(path), "exists": False, "patched": False}
    data = bytearray(path.read_bytes())
    original = bytes(data)
    version_changed = False
    if patch_version_headers and data.startswith(b"HDMV0200"):
        data[4:8] = b"0300"
        version_changed = True
    stream_patches = (reconcile_clpi(data, video_descriptors) if video_descriptors is not None
                      else patch_clpi_primary_video_descriptors(data) if patch_video_to_hevc else 0)
    audio_patches = patch_clpi_audio_descriptors(data) if compact_audio else 0
    if data != original:
        path.write_bytes(data)
    return {
        "file": str(path),
        "exists": True,
        "patched": data != original,
        "version_changed": version_changed,
        "primary_video_patches": stream_patches,
        "compact_audio_patches": audio_patches,
    }


def patch_clpi_primary_video_descriptors(data: bytearray) -> int:
    # Match the actual program table, including VC-1. A byte-pattern search
    # misses legitimate descriptors and can change unrelated extension data.
    entries = list(clpi_video_entries(data))
    return reconcile_clpi(data, {pid: {"codec": 0x24} for pid, _, _ in entries if pid == 0x1011})


def clpi_offsets(data: bytes | bytearray) -> dict[str, int]:
    if not data.startswith(b"HDMV") or len(data) < 28:
        raise ToolError("Not a CLPI file")
    return {
        "sequence_info": read_be32(data, 8),
        "program_info": read_be32(data, 12),
        "cpi": read_be32(data, 16),
        "clip_mark": read_be32(data, 20),
        "extension_data": read_be32(data, 24),
    }


def write_be32(data: bytearray, offset: int, value: int) -> None:
    data[offset : offset + 4] = int(value).to_bytes(4, "big")


def read_bits(data: bytes | bytearray, bit_offset: int, bit_count: int) -> int:
    value = 0
    for index in range(bit_count):
        pos = bit_offset + index
        value = (value << 1) | ((data[pos // 8] >> (7 - (pos % 8))) & 1)
    return value


def write_bits(data: bytearray, bit_offset: int, bit_count: int, value: int) -> None:
    if value < 0 or value >= (1 << bit_count):
        raise ToolError(f"Bit-field value out of range at bit {bit_offset}: {value}")
    for index in range(bit_count):
        pos = bit_offset + index
        mask = 1 << (7 - (pos % 8))
        if (value >> (bit_count - 1 - index)) & 1:
            data[pos // 8] |= mask
        else:
            data[pos // 8] &= ~mask


CLPI_SOURCE_PACKET_OFFSET = 0x38
CLPI_FINE_SPN_MASK = 0x1FFFF


def parse_clpi_cpi_entries(data: bytes | bytearray) -> list[dict[str, Any]]:
    offsets = clpi_offsets(data)
    cpi = offsets["cpi"]
    clip_mark = offsets["clip_mark"]
    if not (28 <= cpi <= clip_mark - 4 and clip_mark <= len(data)):
        raise ToolError("Invalid CLPI CPI offsets")
    if read_be32(data, cpi) == 0:
        return []
    if cpi + 8 > clip_mark:
        raise ToolError("Truncated CLPI CPI header")
    ep_map = cpi + 6
    if ep_map + 2 > clip_mark:
        return []
    stream_count = data[ep_map + 1]
    bit = (ep_map + 2) * 8
    entries: list[dict[str, Any]] = []
    for _ in range(stream_count):
        if bit + 96 > clip_mark * 8:
            break
        pid = read_bits(data, bit, 16)
        bit += 16
        bit += 10
        ep_stream_type = read_bits(data, bit, 4)
        bit += 4
        num_coarse = read_bits(data, bit, 16)
        bit += 16
        num_fine = read_bits(data, bit, 18)
        bit += 18
        relative_ep_start = read_bits(data, bit, 32)
        bit += 32
        ep_start = ep_map + relative_ep_start
        if ep_start + 4 > clip_mark:
            continue
        fine_start = read_be32(data, ep_start)
        coarse_start = ep_start + 4
        fine_table = ep_start + fine_start
        if coarse_start + (num_coarse * 8) > clip_mark or fine_table + (num_fine * 4) > clip_mark:
            continue
        coarse: list[dict[str, int]] = []
        for index in range(num_coarse):
            item_bit = (coarse_start + index * 8) * 8
            coarse.append(
                {
                    "index": index,
                    "bit": item_bit,
                    "ref": read_bits(data, item_bit, 18),
                    "pts": read_bits(data, item_bit + 18, 14),
                    "spn": read_bits(data, item_bit + 32, 32),
                }
            )
        fine: list[dict[str, int]] = []
        for index in range(num_fine):
            item_bit = (fine_table + index * 4) * 8
            fine.append(
                {
                    "index": index,
                    "bit": item_bit,
                    "angle_change": read_bits(data, item_bit, 1),
                    "end_position_offset": read_bits(data, item_bit + 1, 3),
                    "pts": read_bits(data, item_bit + 4, 11),
                    "spn": read_bits(data, item_bit + 15, 17),
                }
            )
        entries.append(
            {
                "pid": pid,
                "type": ep_stream_type,
                "coarse": coarse,
                "fine": fine,
            }
        )
    return entries


def clpi_cpi_actual_entries(entry: dict[str, Any]) -> list[tuple[int, int, int]]:
    coarse = entry.get("coarse") or []
    fine = entry.get("fine") or []
    values: list[tuple[int, int, int]] = []
    for coarse_index, coarse_item in enumerate(coarse):
        start = int(coarse_item.get("ref") or 0)
        end = int(coarse[coarse_index + 1].get("ref") or 0) if coarse_index + 1 < len(coarse) else len(fine)
        base_spn = int(coarse_item.get("spn") or 0) & ~CLPI_FINE_SPN_MASK
        pts_high = int(coarse_item.get("pts") or 0) << 11
        for fine_index in range(start, min(end, len(fine))):
            fine_item = fine[fine_index]
            values.append((fine_index, pts_high + int(fine_item.get("pts") or 0), base_spn + int(fine_item.get("spn") or 0)))
    return sorted(values, key=lambda item: item[0])


def cpi_ref_spn_overflow(refs: list[int], scaled_entries: list[tuple[int, int, int]], fine_count: int) -> int:
    scaled_by_fine = {fine_index: (full_pts, spn) for fine_index, full_pts, spn in scaled_entries}
    overflow = 0
    boundaries = refs + [fine_count]
    for start, end in zip(boundaries, boundaries[1:]):
        if start not in scaled_by_fine:
            continue
        _, first_spn = scaled_by_fine[start]
        base_spn = first_spn & ~CLPI_FINE_SPN_MASK
        for fine_index in range(start, end):
            if fine_index not in scaled_by_fine:
                continue
            _, spn = scaled_by_fine[fine_index]
            if spn < base_spn:
                overflow += base_spn - spn
            elif spn - base_spn > CLPI_FINE_SPN_MASK:
                overflow += spn - base_spn - CLPI_FINE_SPN_MASK
    return overflow


def build_scaled_cpi_refs(scaled_entries: list[tuple[int, int, int]], coarse_count: int, fine_count: int) -> list[int]:
    if not scaled_entries:
        return []
    full_pts_by_fine = {fine_index: full_pts for fine_index, full_pts, _ in scaled_entries}
    refs = [scaled_entries[0][0]]
    last_pts_high = scaled_entries[0][1] >> 11
    last_spn_base = scaled_entries[0][2] & ~CLPI_FINE_SPN_MASK
    for fine_index, full_pts, spn in scaled_entries[1:]:
        pts_high = full_pts >> 11
        spn_base = spn & ~CLPI_FINE_SPN_MASK
        if pts_high != last_pts_high or spn_base != last_spn_base:
            refs.append(fine_index)
            last_pts_high = pts_high
            last_spn_base = spn_base
    while len(refs) > coarse_count:
        candidates: list[tuple[int, int, int, list[int]]] = []
        for index in range(1, len(refs)):
            ref = refs[index]
            previous_ref = refs[index - 1]
            ref_pts_high = (full_pts_by_fine.get(ref, 0) >> 11)
            previous_pts_high = (full_pts_by_fine.get(previous_ref, 0) >> 11)
            pts_penalty = 0 if ref_pts_high == previous_pts_high else 1_000_000_000
            candidate = refs[:index] + refs[index + 1 :]
            candidates.append((pts_penalty, cpi_ref_spn_overflow(candidate, scaled_entries, fine_count), ref, candidate))
        if not candidates:
            raise ToolError(f"Scaled CLPI CPI needs more coarse entries than the source CLPI has: {coarse_count}")
        _, _, _, refs = min(candidates, key=lambda item: (item[0], item[1], item[2]))
    while len(refs) < coarse_count:
        boundaries = refs + [fine_count]
        candidates = [(end - start, start, end) for start, end in zip(boundaries, boundaries[1:]) if end - start > 2]
        if not candidates:
            raise ToolError(f"Could not safely fill {coarse_count} CLPI CPI coarse entries")
        _, start, end = max(candidates)
        refs.append((start + end) // 2)
        refs = sorted(set(refs))
    return refs


def output_video_keyframe_spns(output_clip: Path, tools: dict[str, Any]) -> dict[str, Any]:
    ffprobe = require_tool(tools, "ffprobe")
    result = run_cmd(
        [
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-skip_frame",
            "nokey",
            "-show_entries",
            "frame=pkt_pos,best_effort_timestamp_time,pts_time,pict_type",
            "-of",
            "json",
            str(output_clip),
        ],
        check=True,
        capture=True,
    )
    try:
        payload = json.loads(result.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise ToolError(f"Could not parse ffprobe keyframe output for {output_clip}") from exc
    keyframes: list[dict[str, Any]] = []
    for frame in payload.get("frames") or []:
        pos = frame.get("pkt_pos")
        if pos is None:
            continue
        timestamp = frame.get("best_effort_timestamp_time") or frame.get("pts_time")
        keyframes.append(
            {
                "spn": int(pos) // 192,
                "timestamp": float(timestamp) if timestamp is not None else None,
                "pict_type": frame.get("pict_type"),
            }
        )
    return {"clip": str(output_clip), "keyframes": keyframes, "keyframe_count": len(keyframes)}


def actual_keyframe_spn_entries(
    actual_entries: list[tuple[int, int, int]],
    keyframes: list[dict[str, Any]],
) -> list[tuple[int, int, int]] | None:
    if not actual_entries:
        return []
    surplus = len(keyframes) - len(actual_entries)
    allowed_surplus = max(1, int(len(actual_entries) * 0.05))
    if surplus < 0 or surplus > allowed_surplus:
        return None
    mapped = []
    previous_spn = -1
    for index, (fine_index, full_pts, _source_spn) in enumerate(actual_entries):
        spn = int(keyframes[index]["spn"])
        if spn < previous_spn:
            return None
        mapped.append((fine_index, full_pts, spn))
        previous_spn = spn
    return mapped


def write_cpi_spn_entries(data: bytearray, entry: dict[str, Any], mapped_entries: list[tuple[int, int, int]]) -> dict[str, Any]:
    coarse = entry.get("coarse") or []
    fine = entry.get("fine") or []
    refs = build_scaled_cpi_refs(mapped_entries, len(coarse), len(fine))
    mapped_by_fine = {fine_index: (full_pts, spn) for fine_index, full_pts, spn in mapped_entries}
    approximated_fine_entries = 0
    for coarse_index, coarse_item in enumerate(coarse):
        ref = refs[coarse_index]
        next_ref = refs[coarse_index + 1] if coarse_index + 1 < len(refs) else len(fine)
        full_pts, first_spn = mapped_by_fine[ref]
        base_spn = first_spn & ~CLPI_FINE_SPN_MASK
        write_bits(data, int(coarse_item["bit"]), 18, ref)
        write_bits(data, int(coarse_item["bit"]) + 18, 14, full_pts >> 11)
        write_bits(data, int(coarse_item["bit"]) + 32, 32, first_spn)
        for fine_index in range(ref, next_ref):
            if fine_index not in mapped_by_fine:
                continue
            _, spn = mapped_by_fine[fine_index]
            low_spn = spn - base_spn
            if low_spn < 0 or low_spn > CLPI_FINE_SPN_MASK:
                approximated_fine_entries += 1
                low_spn = max(0, min(CLPI_FINE_SPN_MASK, low_spn))
            write_bits(data, int(fine[fine_index]["bit"]) + 15, 17, low_spn)
    return {"refs": refs, "approximated_fine_entries": approximated_fine_entries}


def scale_clpi_cpi_map_to_stream(
    source_clip: Path,
    output_clip: Path,
    output_clpi: Path,
    *,
    tools: dict[str, Any] | None = None,
    prefer_actual_keyframe_spns: bool = False,
    seek_cache: dict[tuple[Path, int], list[tuple[int, int]]] | None = None,
) -> dict[str, Any]:
    if not output_clpi.exists():
        return {"clpi": str(output_clpi), "scaled": False, "missing_clpi": True}
    if not source_clip.exists() or not output_clip.exists():
        return {
            "clpi": str(output_clpi),
            "scaled": False,
            "missing_source_clip": not source_clip.exists(),
            "missing_output_clip": not output_clip.exists(),
        }
    source_packets = source_clip.stat().st_size // 192
    output_packets = output_clip.stat().st_size // 192
    if source_packets <= 0 or output_packets <= 0:
        return {"clpi": str(output_clpi), "scaled": False, "source_packets": source_packets, "output_packets": output_packets}
    data = bytearray(output_clpi.read_bytes())
    if len(data) <= CLPI_SOURCE_PACKET_OFFSET + 4:
        return {"clpi": str(output_clpi), "scaled": False, "reason": "clpi too small"}
    old_num_source_packets = read_be32(data, CLPI_SOURCE_PACKET_OFFSET)
    ratio = output_packets / source_packets
    entries = parse_clpi_cpi_entries(data)
    if tools and entries and entries[0]["fine"]:
        refresh = refresh_clpi_cpi_from_m2ts(output_clip, output_clpi, tools, seek_cache=seek_cache)
        return {
            **refresh,
            "scaled": False,
            "source_packets": source_packets,
            "output_packets": output_packets,
        }
    keyframe_report = None
    keyframes: list[dict[str, Any]] = []
    if prefer_actual_keyframe_spns and tools:
        try:
            keyframe_report = output_video_keyframe_spns(output_clip, tools)
            keyframes = keyframe_report.get("keyframes") or []
        except Exception as exc:
            keyframe_report = {"clip": str(output_clip), "error": str(exc), "keyframes": [], "keyframe_count": 0}
    stream_reports: list[dict[str, Any]] = []
    write_be32(data, CLPI_SOURCE_PACKET_OFFSET, output_packets)
    for entry in entries:
        actual = clpi_cpi_actual_entries(entry)
        if not actual:
            continue
        mapping = "scaled-ratio"
        mapped = None
        if keyframes:
            mapped = actual_keyframe_spn_entries(actual, keyframes)
            if mapped is not None:
                mapping = "actual-keyframe-spn"
        if mapped is None:
            mapped = [
                (
                    fine_index,
                    full_pts,
                    max(0, min(output_packets - 1, int(round(spn * ratio)))),
                )
                for fine_index, full_pts, spn in actual
            ]
        write_report = write_cpi_spn_entries(data, entry, mapped)
        stream_reports.append(
            {
                "pid": entry.get("pid"),
                "type": entry.get("type"),
                "mapping": mapping,
                "refs": write_report.get("refs"),
                "fine_entries": len(mapped),
                "approximated_fine_entries": write_report.get("approximated_fine_entries"),
                "min_spn": min(item[2] for item in mapped),
                "max_spn": max(item[2] for item in mapped),
            }
        )
    output_clpi.write_bytes(data)
    return {
        "clpi": str(output_clpi),
        "scaled": True,
        "source_packets": source_packets,
        "output_packets": output_packets,
        "old_num_source_packets": old_num_source_packets,
        "new_num_source_packets": output_packets,
        "streams": stream_reports,
        "keyframes": {
            "used": any(item.get("mapping") == "actual-keyframe-spn" for item in stream_reports),
            "count": (keyframe_report or {}).get("keyframe_count"),
            "error": (keyframe_report or {}).get("error"),
        } if keyframe_report is not None else None,
    }


def splice_clpi_cpi_block(target_clpi: Path, generated_clpi: Path) -> dict[str, Any]:
    if not target_clpi.exists():
        return {"target": str(target_clpi), "exists": False, "spliced": False}
    if not generated_clpi.exists():
        return {"target": str(target_clpi), "generated": str(generated_clpi), "spliced": False, "missing_generated": True}
    target = bytearray(target_clpi.read_bytes())
    generated = generated_clpi.read_bytes()
    target_offsets = clpi_offsets(target)
    generated_offsets = clpi_offsets(generated)
    target_cpi = target_offsets["cpi"]
    target_mark = target_offsets["clip_mark"]
    target_ext = target_offsets["extension_data"]
    generated_cpi = generated_offsets["cpi"]
    generated_mark = generated_offsets["clip_mark"]
    if not (0 <= target_cpi <= target_mark <= len(target)):
        raise ToolError(f"Invalid CLPI CPI offsets in {target_clpi}")
    if not (0 <= generated_cpi <= generated_mark <= len(generated)):
        raise ToolError(f"Invalid generated CLPI CPI offsets in {generated_clpi}")
    new_cpi_block = generated[generated_cpi:generated_mark]
    old_cpi_block = bytes(target[target_cpi:target_mark])
    if old_cpi_block == new_cpi_block and target.startswith(b"HDMV0300"):
        return {
            "target": str(target_clpi),
            "generated": str(generated_clpi),
            "exists": True,
            "spliced": False,
            "reason": "cpi already current",
            "cpi_length": len(old_cpi_block),
        }
    delta = len(new_cpi_block) - len(old_cpi_block)
    target[target_cpi:target_mark] = new_cpi_block
    write_be32(target, 20, target_mark + delta)
    if target_ext:
        write_be32(target, 24, target_ext + delta)
    if target.startswith(b"HDMV0200"):
        target[4:8] = b"0300"
    target_clpi.write_bytes(target)
    return {
        "target": str(target_clpi),
        "generated": str(generated_clpi),
        "exists": True,
        "spliced": True,
        "old_cpi_length": len(old_cpi_block),
        "new_cpi_length": len(new_cpi_block),
        "delta": delta,
        "new_size": len(target),
        "new_clip_mark_offset": read_be32(target, 20),
        "new_extension_data_offset": read_be32(target, 24),
    }


def generate_clpi_for_m2ts(output_clip: Path, tools: dict[str, Any], *, verbose: bool = False) -> dict[str, Any]:
    tsmuxer = require_tool(tools, "tsmuxer")
    work_parent = STATE_ROOT / "work"
    work_parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f"{output_clip.stem}_clpi_", dir=work_parent) as tmp:
        tmp_root = Path(tmp)
        meta_path = tmp_root / f"{output_clip.stem}.clpi.meta"
        clip_info = inspect_clip(output_clip, tools, accurate_video_bitrate=False)
        write_tsmuxer_meta(output_clip, meta_path, clip_info, tools)
        run_cmd([tsmuxer, str(meta_path), str(tmp_root)], check=True, capture=not verbose, verbose=verbose)
        generated_clpi = tmp_root / "BDMV" / "CLIPINF" / "00000.clpi"
        if not generated_clpi.exists():
            raise ToolError(f"tsMuxeR did not generate CLPI for {output_clip}")
        return {
            "clip": str(output_clip),
            "generated_clpi_bytes": generated_clpi.read_bytes(),
            "generated_size": generated_clpi.stat().st_size,
        }


def packet_seek_points(lines: list[str]) -> list[tuple[int, int]]:
    packet = re.compile(r"(?:^|\|)pts=(\d+)\|pos=(\d+)\|flags=K")
    return [(int(found[1]), int(found[2]) // 192) for line in lines if (found := packet.search(line))]


def _encode_seek_map(
    entry: dict[str, Any], points: list[tuple[int, int]], offset: int, angle_times: set[int],
) -> tuple[bytes, bytes]:
    if not points or len(points) >= 1 << 18:
        raise ToolError("Seek-index rebuild requires a valid keyframe list")
    if points[0][0] < 0 or points[-1][0] >= 1 << 33 or points[0][1] < 0 or points[-1][1] >= 1 << 32:
        raise ToolError("Seek-index keyframe timing or packet position is out of range")
    if any(t1 // 512 >= t2 // 512 or s1 >= s2 for (t1, s1), (t2, s2) in zip(points, points[1:])):
        raise ToolError("Seek-index rebuild requires increasing presentation times and packet positions")

    coarse = bytearray()
    fine = bytearray()
    previous = None
    if angle_times.difference(pts & ~511 for pts, _ in points):
        raise ToolError("Output video no longer has keyframes at the original angle switch times")
    for index, (pts, spn) in enumerate(points):
        group = ((pts >> 19) & ~1, spn >> 17)
        if group != previous:
            coarse.extend(((index << 14) | group[0]).to_bytes(4, "big"))
            coarse.extend(spn.to_bytes(4, "big"))
            previous = group
        flags = (1 << 31) if (pts & ~511) in angle_times else 0
        fine.extend((flags | ((pts >> 9) & 0x7FF) << 17 | (spn & CLPI_FINE_SPN_MASK)).to_bytes(4, "big"))

    coarse_count = len(coarse) // 8
    if coarse_count >= 1 << 16:
        raise ToolError("Seek-index rebuild has too many coarse entries")
    fields = entry["type"] << 34 | coarse_count << 18 | len(points)
    header = entry["pid"].to_bytes(2, "big") + fields.to_bytes(6, "big") + offset.to_bytes(4, "big")
    return header, (4 + len(coarse)).to_bytes(4, "big") + coarse + fine


def _space_seek_points(
    entry: dict[str, Any], points: list[tuple[int, int]], angle_times: set[int], *, use_original_spacing: bool,
) -> list[tuple[int, int]]:
    """Limit spacing to three seconds or the measured source spacing."""
    times = [pts for pts, _ in points]
    old_points = list(iter_clpi_seek_points(entry))
    max_gap = max(270_000, max((b - a for a, b in zip(times, times[1:])), default=0))
    if use_original_spacing:
        # Original CPI timestamps were rounded down in units of 512 ticks.
        max_gap = max(max_gap, max((b[0] - a[0] + 511 for a, b in zip(old_points, old_points[1:])), default=0))
    boundaries = [i for i, pts in enumerate(times) if i and (pts & ~511) in angle_times]
    if not boundaries and len(entry["fine"]) == 1 and times[-1] - times[0] <= 270_000:
        return points[:1]
    if not boundaries or boundaries[-1] != len(points) - 1:
        boundaries.append(len(points) - 1)
    selected = [points[0]]
    index = 0
    for boundary in boundaries:
        while index < boundary:
            index = bisect_right(times, times[index] + max_gap, index + 1, boundary + 1) - 1
            selected.append(points[index])
    return selected


def rebuild_clpi_seek_maps(
    data: bytes,
    maps: dict[int, list[tuple[int, int]]],
    *,
    preserve_size: bool = False,
    allow_spacing: bool = False,
    angle_points: dict[int, set[int]] | None = None,
) -> bytes:
    """Rebuild each recorded video PID's CPI table in its existing stream order."""
    offsets = clpi_offsets(data)
    start, end = offsets["cpi"], offsets["clip_mark"]
    entries = parse_clpi_cpi_entries(data)
    pids = {entry["pid"] for entry in entries}
    if not entries or len(entries) != data[start + 7] or len(pids) != len(entries):
        raise ToolError("No complete CLPI seek-map directory")
    if entries[0]["pid"] not in maps or not maps.keys() <= pids:
        raise ToolError("The primary CLPI seek-map PID must be present in the M2TS")
    removed = [entry for entry in entries if entry["pid"] not in maps]
    if removed:
        video_pids = {pid for pid, _, _ in clpi_video_entries(data)}
        if any(entry["pid"] not in video_pids or any(fine["angle_change"] for fine in entry["fine"])
               for entry in removed):
            raise ToolError("Cannot remove an absent CPI map with an unknown stream type or angle switch points")
    retained = [entry for entry in entries if entry["pid"] in maps]
    angle_points = angle_points or {}
    if not angle_points.keys() <= maps.keys() or any(not points for points in angle_points.values()):
        raise ToolError("Replacement angle flags require recorded video and shared keyframes")
    angle_times = {
        entry["pid"]: angle_points.get(
            entry["pid"], {pts for pts, _, fine in iter_clpi_seek_points(entry) if fine["angle_change"]}
        ) for entry in retained
    }

    def index_block_for(points_by_pid):
        index_block = bytearray(data[start : start + 7])
        index_block.append(len(retained))
        tables = bytearray()
        for entry in retained:
            offset = 2 + 12 * len(retained) + len(tables)
            pid = entry["pid"]
            header, table = _encode_seek_map(entry, points_by_pid[pid], offset, angle_times[pid])
            index_block.extend(header)
            tables.extend(table)
        index_block.extend(tables)
        return index_block

    index_block = index_block_for(maps)
    if preserve_size and allow_spacing:
        for use_original_spacing in (False, True):
            if len(index_block) <= end - start:
                break
            spaced = {
                entry["pid"]: _space_seek_points(
                    entry, maps[entry["pid"]], angle_times[entry["pid"]], use_original_spacing=use_original_spacing,
                )
                for entry in retained
            }
            index_block = index_block_for(spaced)
    if preserve_size:
        padding = end - start - len(index_block)
        if padding < 0:
            raise ToolError("Corrected seek index does not fit the existing CLPI file")
        index_block.extend(b"\x00" * padding)
    write_be32(index_block, 0, len(index_block) - 4)
    result = bytearray(data[:start]) + index_block + data[end:]
    delta = len(index_block) - (end - start)
    write_be32(result, 20, end + delta)
    if offsets["extension_data"]:
        write_be32(result, 24, offsets["extension_data"] + delta)
    return bytes(result)


def rebuild_clpi_seek_index(
    data: bytes, points: list[tuple[int, int]], *, preserve_size: bool = False,
) -> bytes:
    """Rebuild a CLPI containing a single indexed video PID."""
    entries = parse_clpi_cpi_entries(data)
    if len(entries) != 1:
        raise ToolError("Seek-index rebuild requires one indexed video stream")
    return rebuild_clpi_seek_maps(data, {entries[0]["pid"]: points}, preserve_size=preserve_size)


def iter_clpi_seek_points(entry: dict[str, Any]):
    coarse = entry["coarse"]
    fine = entry["fine"]
    for index, base in enumerate(coarse):
        stop = coarse[index + 1]["ref"] if index + 1 < len(coarse) else len(fine)
        pts_base = (base["pts"] & ~1) << 19
        spn_base = base["spn"] & ~CLPI_FINE_SPN_MASK
        for point in fine[base["ref"]:stop]:
            yield pts_base | (point["pts"] << 9), spn_base | point["spn"], point


def refresh_clpi_cpi_from_m2ts(
    output_clip: Path,
    output_clpi: Path,
    tools: dict[str, Any],
    *,
    verbose: bool = False,
    seek_cache: dict[tuple[Path, int], list[tuple[int, int]]] | None = None,
) -> dict[str, Any]:
    report = {"clip": str(output_clip), "clpi": str(output_clpi)}
    if not output_clip.exists():
        return {**report, "refreshed": False, "missing_clip": True}
    if not output_clpi.exists():
        return {**report, "refreshed": False, "missing_clpi": True}
    original = output_clpi.read_bytes()
    entries = parse_clpi_cpi_entries(original)
    if not entries or not entries[0]["fine"]:
        raise ToolError(f"Expected a populated primary seek map in {output_clpi}")
    pids = {entry["pid"] for entry in entries}
    if seek_cache is not None and all((output_clip, pid) in seek_cache for pid in pids):
        maps = {pid: seek_cache[output_clip, pid] for pid in pids if seek_cache[output_clip, pid]}
    elif len(entries) == 1:
        pid = entries[0]["pid"]
        ffprobe = require_tool(tools, "ffprobe")
        result = run_cmd([
            ffprobe, "-v", "error", "-select_streams", f"i:{pid}", "-show_packets",
            "-show_entries", "packet=pts,pos,flags", "-of", "compact", str(output_clip),
        ], check=True, capture=True, verbose=verbose)
        maps = {pid: packet_seek_points((result.stdout or "").splitlines())}
    else:
        with output_clip.open("rb") as handle:
            maps = probe_m2ts_seek_maps(iter(lambda: handle.read(M2TS_READ_SIZE), b""), pids, tools)

    packets, remainder = divmod(output_clip.stat().st_size, 192)
    if remainder or any(not points or points[-1][1] >= packets for points in maps.values()):
        raise ToolError(f"No valid M2TS keyframe index for {output_clip}")
    replacement = bytearray(rebuild_clpi_seek_maps(original, maps))
    write_be32(replacement, CLPI_SOURCE_PACKET_OFFSET, packets)
    output_clpi.write_bytes(replacement)
    if seek_cache is not None:
        seek_cache.update({(output_clip, pid): maps.get(pid, []) for pid in pids})
    return {**report, "refreshed": True, "keyframes": sum(map(len, maps.values())),
            "indexed_pids": sorted(maps), "absent_pids": sorted(pids.difference(maps)),
            "previous_size": len(original), "new_size": len(replacement)}


def patch_mpls_audio_descriptors(data: bytearray, start: int, end: int) -> int:
    patches = 0
    pos = start
    while pos + 3 <= end:
        stream_entry_length = data[pos]
        coding_length_pos = pos + 1 + stream_entry_length
        if (
            stream_entry_length >= 3
            and coding_length_pos + 2 <= end
            and data[pos + 1] in {1, 2, 3, 4}
            and data[coding_length_pos] > 0
            and data[coding_length_pos + 1] in BLURAY_AUDIO_CODING_TYPES
        ):
            if data[coding_length_pos + 1] != 0x81:
                data[coding_length_pos + 1] = 0x81
                patches += 1
            pos = coding_length_pos + 1 + data[coding_length_pos]
            continue
        pos += 1
    return patches


def patch_mpls_for_hevc(
    path: Path,
    clip_ids: set[str],
    *,
    compact_audio_clip_ids: set[str] | None = None,
    patch_version_headers: bool = False,
    clip_video_descriptors: dict[str, dict[int, dict]] | None = None,
) -> dict[str, Any]:
    if not path.exists():
        return {"file": str(path), "exists": False, "patched": False}
    data = bytearray(path.read_bytes())
    original = bytes(data)
    matched_clips: list[str] = []
    compact_audio_matched_clips: list[str] = []
    stream_patches = 0
    audio_patches = 0
    compact_audio_clip_ids = compact_audio_clip_ids or set()
    if clip_ids:
        entries = list(mpls_video_entries(data))
        measured = clip_video_descriptors if clip_video_descriptors is not None else {
            clip: {0x1011: {"codec": 0x24}} for clip in clip_ids
        }
        stream_patches = reconcile_mpls(data, measured)
    if data.startswith(b"MPLS") and len(data) >= 20:
        playlist_start = read_be32(data, 8)
        if 0 <= playlist_start + 10 <= len(data):
            playlist_length = read_be32(data, playlist_start)
            playlist_end = min(len(data), playlist_start + 4 + playlist_length)
            item_count = read_be16(data, playlist_start + 6)
            pos = playlist_start + 10
            for _ in range(item_count):
                if pos + 2 > playlist_end:
                    break
                item_length = read_be16(data, pos)
                item_end = min(len(data), pos + 2 + item_length)
                clip_id = data[pos + 2 : pos + 7].decode("ascii", errors="ignore") if pos + 7 <= item_end else ""
                if clip_id in clip_ids:
                    matched_clips.append(clip_id)
                if clip_id in compact_audio_clip_ids:
                    compact_audio_matched_clips.append(clip_id)
                    audio_patches += patch_mpls_audio_descriptors(data, pos, item_end)
                pos = item_end
    if patch_version_headers and stream_patches and data.startswith(b"MPLS0200"):
        data[4:8] = b"0300"
    if data != original:
        path.write_bytes(data)
    return {
        "file": str(path),
        "exists": True,
        "patched": data != original,
        "matched_clips": sorted(set(matched_clips)),
        "compact_audio_matched_clips": sorted(set(compact_audio_matched_clips)),
        "primary_video_patches": stream_patches,
        "compact_audio_patches": audio_patches,
        "version_changed": original[:8] == b"MPLS0200" and data[:8] == b"MPLS0300",
    }


def patch_navigation_for_hevc(
    disc_root: Path,
    clip_files: list[str],
    *,
    tools: dict[str, Any] | None = None,
    source_root: Path | None = None,
    compact_audio_clip_files: list[str] | None = None,
    refresh_cpi: bool = False,
    patch_version_headers: bool = False,
    verbose: bool = False,
) -> dict[str, Any]:
    clip_ids = {Path(name).stem for name in clip_files}
    compact_audio_ids = {Path(name).stem for name in (compact_audio_clip_files or [])}
    patched_clip_ids = clip_ids | compact_audio_ids
    bdmv = disc_root / "BDMV"
    measured = ({clip_id: probe_video(bdmv / "STREAM" / f"{clip_id}.m2ts", tools)
                 for clip_id in sorted(clip_ids)} if tools else None)
    actual_spn_candidates = short_repeated_playitem_clips(disc_root, clip_ids)
    report: dict[str, Any] = {
        "clips": sorted(clip_ids),
        "compact_audio_clips": sorted(compact_audio_ids),
        "clpi": [],
        "mpls": [],
        "actual_keyframe_spn_candidates": actual_spn_candidates,
    }
    seek_cache: dict[tuple[Path, int], list[tuple[int, int]]] = {}
    for rel in (Path("CLIPINF"), Path("BACKUP") / "CLIPINF"):
        folder = bdmv / rel
        for clip_id in sorted(patched_clip_ids):
            clpi_path = folder / f"{clip_id}.clpi"
            if source_root:
                source_clip = source_root / "BDMV" / "STREAM" / f"{clip_id}.m2ts"
                output_clip = bdmv / "STREAM" / f"{clip_id}.m2ts"
                item = restore_source_clpi(
                    source_clip,
                    clpi_path,
                    output_clip=output_clip,
                    patch_version_headers=patch_version_headers,
                    tools=tools,
                    prefer_actual_keyframe_spns=clip_id in actual_spn_candidates,
                    seek_cache=seek_cache,
                    patch_video_to_hevc=clip_id in clip_ids,
                    compact_audio=clip_id in compact_audio_ids,
                    video_descriptors=measured.get(clip_id) if measured is not None else None,
                )
            else:
                item = patch_clpi_for_output(
                    clpi_path,
                    patch_video_to_hevc=clip_id in clip_ids,
                    compact_audio=clip_id in compact_audio_ids,
                    patch_version_headers=patch_version_headers,
                    video_descriptors=measured.get(clip_id) if measured is not None else None,
                )
            if refresh_cpi and tools and not (item.get("cpi_scale") or {}).get("refreshed") and clpi_path.exists():
                stream_path = bdmv / "STREAM" / f"{clip_id}.m2ts"
                try:
                    item["cpi_refresh"] = refresh_clpi_cpi_from_m2ts(
                        stream_path, clpi_path, tools, verbose=verbose, seek_cache=seek_cache,
                    )
                except Exception as exc:
                    item["cpi_refresh"] = {"refreshed": False, "error": str(exc)}
            report["clpi"].append(item)
    for rel in (Path("PLAYLIST"), Path("BACKUP") / "PLAYLIST"):
        folder = bdmv / rel
        if not folder.is_dir():
            continue
        for playlist in sorted(folder.glob("*.mpls")):
            result = patch_mpls_for_hevc(
                playlist,
                clip_ids,
                compact_audio_clip_ids=compact_audio_ids,
                patch_version_headers=patch_version_headers,
                clip_video_descriptors=measured,
            )
            if result.get("matched_clips") or result.get("compact_audio_matched_clips") or result.get("patched"):
                report["mpls"].append(result)
    report["patched_clpi_count"] = sum(1 for item in report["clpi"] if item.get("patched") or (item.get("patch") or {}).get("patched"))
    report["scaled_clpi_cpi_count"] = sum(1 for item in report["clpi"] if ((item.get("cpi_scale") or {}).get("scaled")))
    report["rebuilt_seek_index_count"] = sum(
        1 for item in report["clpi"]
        if (item.get("cpi_scale") or {}).get("refreshed") or (item.get("cpi_refresh") or {}).get("refreshed")
    )
    report["patched_mpls_count"] = sum(1 for item in report["mpls"] if item.get("patched"))
    report["primary_video_descriptor_patches"] = (
        sum(int(item.get("primary_video_patches") or (item.get("patch") or {}).get("primary_video_patches") or 0) for item in report["clpi"])
        + sum(int(item.get("primary_video_patches") or 0) for item in report["mpls"])
    )
    report["compact_audio_descriptor_patches"] = (
        sum(int(item.get("compact_audio_patches") or (item.get("patch") or {}).get("compact_audio_patches") or 0) for item in report["clpi"])
        + sum(int(item.get("compact_audio_patches") or 0) for item in report["mpls"])
    )
    return report

def source_clpi_for_stream(source_clip: Path) -> Path:
    return source_clip.parent.parent / "CLIPINF" / f"{source_clip.stem}.clpi"


def restore_source_clpi(
    source_clip: Path,
    output_clpi: Path,
    *,
    output_clip: Path | None = None,
    patch_version_headers: bool = False,
    tools: dict[str, Any] | None = None,
    prefer_actual_keyframe_spns: bool = False,
    patch_video_to_hevc: bool = True,
    compact_audio: bool = False,
    video_descriptors: dict[int, dict] | None = None,
    seek_cache: dict[tuple[Path, int], list[tuple[int, int]]] | None = None,
    update_seek_index: bool = True,
) -> dict[str, Any]:
    source_clpi = source_clpi_for_stream(source_clip)
    if not source_clpi.exists():
        return {"source_clpi": str(source_clpi), "output_clpi": str(output_clpi), "restored": False, "missing": True}
    if video_descriptors is None and tools and output_clip and output_clip.is_file() and patch_video_to_hevc:
        video_descriptors = probe_video(output_clip, tools)
    output_clpi.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source_clpi, output_clpi)
    patch_result = patch_clpi_for_output(
        output_clpi,
        patch_video_to_hevc=patch_video_to_hevc,
        compact_audio=compact_audio,
        patch_version_headers=patch_version_headers,
        video_descriptors=video_descriptors,
    )
    cpi_scale = None
    if output_clip and update_seek_index:
        try:
            cpi_scale = scale_clpi_cpi_map_to_stream(
                source_clip,
                output_clip,
                output_clpi,
                tools=tools,
                prefer_actual_keyframe_spns=prefer_actual_keyframe_spns,
                seek_cache=seek_cache,
            )
        except Exception as exc:
            if tools:
                raise
            cpi_scale = {"scaled": False, "error": str(exc)}
    return {
        "source_clpi": str(source_clpi),
        "output_clpi": str(output_clpi),
        "restored": True,
        "patch": patch_result,
        "cpi_scale": cpi_scale,
        "prefer_actual_keyframe_spns": prefer_actual_keyframe_spns,
    }
