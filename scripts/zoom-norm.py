#!/usr/bin/env python3
"""Concatenate sequential Zoom H4essential WAV files, normalize, and encode to
WavPack while preserving the oldest file's start time in APEv2 tags."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

AUDIO_FILTER = "dynaudnorm=f=500:g=9:p=0.9:m=50:s=5"
DEFAULT_TOLERANCE = 5.0
DEFAULT_MUSIC_TARGET = -20.0
DEFAULT_SPEECH_TARGET = -24.0
DEFAULT_PEAK_CEILING = -1.0
DEFAULT_MAX_GAIN = 32.0
DEFAULT_MIN_GAIN = -12.0
DEFAULT_MIN_SEGMENT = 5.0
DEFAULT_MIN_MUSIC = 15.0
DEFAULT_MIN_SEPARATION = 12.0
DEFAULT_MUSIC_TAIL = 5.0
DEFAULT_NOISE_FLOOR = -58.0
DEFAULT_RAMP_SECONDS = 0.5
ZOOM_FILENAME_RE = re.compile(
    r"^(?P<date>\d{6})_(?P<time>\d{6})_(?P<track>.+)\.wav$",
    re.IGNORECASE,
)
REPLACED_TAG_KEYS = frozenset({"encoder", "date", "time", "creation_time"})


@dataclass(frozen=True)
class Recording:
    path: Path
    start_time: datetime
    track: str
    duration: float
    codec_name: str
    sample_rate: int
    channels: int
    tags: dict[str, str]


@dataclass(frozen=True)
class Segment:
    start: float
    end: float
    label: str
    rms_db: float
    gain_db: float
    peak_db: float = -1.0


def warn(message: str) -> None:
    print(f"warning: {message}", file=sys.stderr)


def error(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)


def format_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def escape_concat_path(path: Path) -> str:
    escaped = str(path.resolve()).replace("'", r"'\''")
    return f"'{escaped}'"


def probe_recording(path: Path, start_time: datetime, track: str) -> Recording:
    cmd = [
        "ffprobe",
        "-v", "error",
        "-show_format",
        "-show_streams",
        "-of", "json",
        str(path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        detail = result.stderr.strip() or f"exit code {result.returncode}"
        raise RuntimeError(f"ffprobe failed for {path.name}: {detail}")

    data = json.loads(result.stdout)
    streams = data.get("streams", [])
    audio_stream = next(
        (s for s in streams if s.get("codec_type") == "audio"),
        None,
    )
    if audio_stream is None:
        raise RuntimeError(f"no audio stream found in {path.name}")

    sample_rate = int(audio_stream["sample_rate"])
    channels = int(audio_stream["channels"])
    codec_name = str(audio_stream.get("codec_name", ""))

    duration_ts = audio_stream.get("duration_ts")
    if duration_ts is not None and sample_rate > 0:
        duration = int(duration_ts) / sample_rate
    else:
        raw_duration = (
            audio_stream.get("duration")
            or data.get("format", {}).get("duration")
        )
        if raw_duration is None:
            raise RuntimeError(f"could not determine duration of {path.name}")
        duration = float(raw_duration)

    raw_tags = data.get("format", {}).get("tags", {}) or {}
    tags = {str(k): str(v) for k, v in raw_tags.items()}

    return Recording(
        path=path,
        start_time=start_time,
        track=track,
        duration=duration,
        codec_name=codec_name,
        sample_rate=sample_rate,
        channels=channels,
        tags=tags,
    )


def discover_tracks(directory: Path) -> dict[str, list[Recording]]:
    tracks: dict[str, list[Recording]] = {}
    for entry in sorted(directory.rglob("*")):
        if not entry.is_file():
            continue
        rel_path = entry.relative_to(directory)
        match = ZOOM_FILENAME_RE.match(entry.name)
        if match is None:
            if entry.suffix.lower() == ".wav":
                warn(f"ignoring unrecognized WAV filename: {rel_path}")
            continue

        stamp = f"{match.group('date')}_{match.group('time')}"
        try:
            start_time = datetime.strptime(stamp, "%y%m%d_%H%M%S")
        except ValueError:
            warn(f"ignoring file with invalid timestamp: {rel_path}")
            continue

        track = match.group("track")
        try:
            recording = probe_recording(entry, start_time, track)
        except (
            RuntimeError,
            ValueError,
            KeyError,
            json.JSONDecodeError,
        ) as exc:
            warn(f"ignoring unreadable file {rel_path}: {exc}")
            continue

        tracks.setdefault(track.lower(), []).append(recording)

    return tracks


def select_sequential(
    recordings: list[Recording],
    tolerance: float,
) -> list[Recording]:
    ordered = sorted(recordings, key=lambda r: (r.start_time, r.path.name))
    first = ordered[0]
    sequential = [first]
    prev = first

    for curr in ordered[1:]:
        if (
            curr.codec_name != first.codec_name
            or curr.sample_rate != first.sample_rate
            or curr.channels != first.channels
        ):
            warn(
                f"ignoring non-matching format file {curr.path.name} "
                f"({curr.codec_name} {curr.sample_rate}Hz {curr.channels}ch; "
                f"expected {first.codec_name} {first.sample_rate}Hz "
                f"{first.channels}ch)"
            )
            continue

        expected_start = prev.start_time + timedelta(seconds=prev.duration)
        gap = (curr.start_time - expected_start).total_seconds()
        if abs(gap) > tolerance:
            expected_str = expected_start.strftime("%Y-%m-%d %H:%M:%S")
            actual_str = curr.start_time.strftime("%Y-%m-%d %H:%M:%S")
            warn(
                f"ignoring non-sequential file {curr.path.name} "
                f"(starts {actual_str}, expected ~{expected_str}, "
                f"gap {gap:+.2f}s > {tolerance:.2f}s)"
            )
            continue

        sequential.append(curr)
        prev = curr

    return sequential


def build_tags(oldest: Recording) -> list[tuple[str, str]]:
    tags: list[tuple[str, str]] = []
    for key, value in oldest.tags.items():
        if key.lower() in REPLACED_TAG_KEYS:
            continue
        if value.startswith("@"):
            warn(
                f"skipping tag {key!r} from {oldest.path.name}: "
                "value starts with '@'"
            )
            continue
        tags.append((key, value))

    start = oldest.start_time
    tags.extend([
        ("date", start.strftime("%Y-%m-%d")),
        ("TIME", start.strftime("%H:%M:%S")),
        ("creation_time", start.strftime("%Y-%m-%dT%H:%M:%S")),
    ])
    return tags


def write_progress(
    label: str,
    processed: float,
    total: float,
    speed: str,
    started_at: float,
) -> None:
    if not sys.stderr.isatty():
        return
    pct = min(100.0, (processed / total) * 100.0) if total > 0 else 0.0
    elapsed = time.monotonic() - started_at
    line = (
        f"\r{label}: {pct:5.1f}% "
        f"({format_duration(processed)} / {format_duration(total)}) "
        f"elapsed {format_duration(elapsed)}"
    )
    if speed:
        line += f" speed {speed}"
    sys.stderr.write(line + "\x1b[K")
    sys.stderr.flush()


def parse_astats_output(stdout: str) -> list[tuple[float, float, float]]:
    """Parse ffmpeg ametadata for (pts_time, rms_db, peak_db) windows."""
    windows: list[tuple[float, float, float]] = []
    current_time: float | None = None
    current_peak: float | None = None
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if line.startswith("frame:"):
            current_peak = None
            for token in line.split():
                if token.startswith("pts_time:"):
                    try:
                        current_time = float(token.split(":", 1)[1])
                    except ValueError:
                        current_time = None
                    break
        elif line.startswith("lavfi.astats.Overall.Peak_level="):
            raw_val = line.split("=", 1)[1].strip()
            try:
                current_peak = float(raw_val)
            except ValueError:
                current_peak = None
        elif line.startswith("lavfi.astats.Overall.RMS_level="):
            raw_val = line.split("=", 1)[1].strip()
            try:
                rms_db = float(raw_val)
            except ValueError:
                continue
            pts = (
                current_time
                if current_time is not None
                else float(len(windows))
            )
            peak_db = current_peak if current_peak is not None else rms_db
            windows.append((pts, rms_db, peak_db))
            current_time = None
            current_peak = None
    return windows


def scan_rms_levels(concat_path: Path) -> list[tuple[float, float, float]]:
    """Run Pass 1 ffmpeg astats scan to collect 1s RMS/peak dBFS windows."""
    cmd = [
        "ffmpeg",
        "-v", "error",
        "-f", "concat",
        "-safe", "0",
        "-i", str(concat_path),
        "-af", (
            "aresample=8000,asetnsamples=n=8000,"
            "astats=metadata=1:reset=1,"
            "ametadata=print:file=-"
        ),
        "-f", "null",
        "-",
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        detail = result.stderr.strip() or f"exit {result.returncode}"
        raise RuntimeError(f"ffmpeg level scan failed: {detail}")
    return parse_astats_output(result.stdout)


def estimate_noise_floor(rms_values: list[float]) -> float:
    """Estimate noise floor in dBFS from lower-percentile finite windows."""
    finite = sorted(v for v in rms_values if math.isfinite(v))
    if not finite:
        return -60.0
    idx = max(0, int(0.05 * (len(finite) - 1)))
    estimated = finite[idx] + 6.0
    return max(-65.0, min(-45.0, estimated))


def power_mean_db(values: list[float]) -> float:
    """Compute energy-averaged RMS in dBFS from a list of dB values."""
    finite = [v for v in values if math.isfinite(v)]
    if not finite:
        return -60.0
    mean_power = sum(10.0 ** (v / 10.0) for v in finite) / len(finite)
    if mean_power <= 0.0:
        return -60.0
    return 10.0 * math.log10(mean_power)


def otsu_threshold(
    values: list[float],
    min_separation: float = DEFAULT_MIN_SEPARATION,
) -> float | None:
    """Find bimodal split threshold in dB, or None if unimodal."""
    ordered = sorted(v for v in values if math.isfinite(v))
    n = len(ordered)
    if n < 2 or ordered[-1] - ordered[0] < min_separation:
        return None

    prefix_sum = [0.0] * (n + 1)
    for i, val in enumerate(ordered):
        prefix_sum[i + 1] = prefix_sum[i] + val
    total_sum = prefix_sum[n]

    best_var = -1.0
    best_split = -1
    for i in range(1, n):
        if ordered[i] == ordered[i - 1]:
            continue
        w0 = i / n
        w1 = (n - i) / n
        mean0 = prefix_sum[i] / i
        mean1 = (total_sum - prefix_sum[i]) / (n - i)
        between_var = w0 * w1 * (mean0 - mean1) ** 2
        if between_var > best_var:
            best_var = between_var
            best_split = i

    if best_split <= 0:
        return None

    mean_quiet = prefix_sum[best_split] / best_split
    mean_loud = (total_sum - prefix_sum[best_split]) / (n - best_split)
    if mean_loud - mean_quiet < min_separation:
        return None
    return (ordered[best_split - 1] + ordered[best_split]) / 2.0


def _merge_adjacent_runs(
    runs: list[tuple[float, float, str, list[tuple[float, float]]]],
) -> list[tuple[float, float, str, list[tuple[float, float]]]]:
    merged: list[tuple[float, float, str, list[tuple[float, float]]]] = []
    for start, end, label, vals in runs:
        if merged and merged[-1][2] == label:
            p_start, _, _, p_vals = merged[-1]
            merged[-1] = (p_start, end, label, p_vals + vals)
        else:
            merged.append((start, end, label, vals))
    return merged


def _absorb_short_runs(
    runs: list[tuple[float, float, str, list[tuple[float, float]]]],
    target_label: str | None,
    min_duration: float,
) -> list[tuple[float, float, str, list[tuple[float, float]]]]:
    """Absorb runs shorter than min_duration into neighboring runs."""
    changed = True
    current = list(runs)
    while changed and len(current) > 1:
        changed = False
        for i, (start, end, label, vals) in enumerate(current):
            if target_label is not None and label != target_label:
                continue
            if end - start >= min_duration:
                continue
            if i > 0:
                neighbor_label = current[i - 1][2]
            else:
                neighbor_label = current[i + 1][2]
            current[i] = (start, end, neighbor_label, vals)
            current = _merge_adjacent_runs(current)
            changed = True
            break
    return current


def segment_levels(
    windows: list[tuple[float, float, float]],
    total_duration: float,
    music_target: float = DEFAULT_MUSIC_TARGET,
    speech_target: float = DEFAULT_SPEECH_TARGET,
    max_gain: float = DEFAULT_MAX_GAIN,
    noise_floor: float | None = None,
    min_segment: float = DEFAULT_MIN_SEGMENT,
    min_music: float = DEFAULT_MIN_MUSIC,
    min_separation: float = DEFAULT_MIN_SEPARATION,
    peak_ceiling: float = DEFAULT_PEAK_CEILING,
    music_tail: float = DEFAULT_MUSIC_TAIL,
) -> list[Segment]:
    """Cluster 1s RMS windows into loud/quiet segments with target gains."""
    if total_duration <= 0.0:
        return []
    if not windows:
        return [Segment(0.0, total_duration, "audio", -60.0, 0.0, -60.0)]

    floor = DEFAULT_NOISE_FLOOR if noise_floor is None else noise_floor
    active = [
        (rms, peak)
        for _, rms, peak in windows
        if math.isfinite(rms) and rms > floor
    ]
    if not active:
        return [Segment(0.0, total_duration, "audio", floor, 0.0, floor)]

    active_rms = [rms for rms, _ in active]
    threshold = otsu_threshold(active_rms, min_separation=min_separation)
    if threshold is None:
        overall = power_mean_db(active_rms)
        overall_peak = max(
            (p for _, p in active if math.isfinite(p)), default=overall
        )
        gain = max(
            DEFAULT_MIN_GAIN,
            min(max_gain, music_target - overall, peak_ceiling - overall_peak),
        )
        return [
            Segment(0.0, total_duration, "audio", overall, gain, overall_peak)
        ]

    raw_runs: list[tuple[float, float, str, list[tuple[float, float]]]] = []
    for idx, (pts, rms, peak) in enumerate(windows):
        start = 0.0 if idx == 0 else pts
        end = (
            windows[idx + 1][0]
            if idx + 1 < len(windows)
            else max(total_duration, start + 1.0)
        )
        if not math.isfinite(rms) or rms <= floor:
            label = "silence"
            vals: list[tuple[float, float]] = []
        elif rms > threshold:
            label = "music"
            vals = [(rms, peak)]
        else:
            label = "talking"
            vals = [(rms, peak)]
        raw_runs.append((start, end, label, vals))

    runs = _merge_adjacent_runs(raw_runs)
    # Absorb short pauses (< 2x min_segment) so talking doesn't drop.
    runs = _absorb_short_runs(runs, "silence", max(min_segment, 10.0))
    runs = _absorb_short_runs(runs, "music", min_music)
    runs = _absorb_short_runs(runs, None, min_segment)

    segments: list[Segment] = []
    for idx, (start, end, label, vals) in enumerate(runs):
        seg_start = 0.0 if idx == 0 else start
        seg_end = (
            total_duration
            if idx == len(runs) - 1
            else min(end, total_duration)
        )
        if seg_end <= seg_start:
            continue
        if label == "silence" or not vals:
            segments.append(
                Segment(seg_start, seg_end, "silence", floor, 0.0, floor)
            )
            continue
        seg_rms = power_mean_db([r for r, _ in vals])
        seg_peak = max(
            (p for _, p in vals if math.isfinite(p)), default=seg_rms
        )
        target = music_target if label == "music" else speech_target
        desired_gain = target - seg_rms
        if label == "music":
            desired_gain = min(desired_gain, peak_ceiling - seg_peak)
        gain = max(DEFAULT_MIN_GAIN, min(max_gain, desired_gain))
        segments.append(
            Segment(seg_start, seg_end, label, seg_rms, gain, seg_peak)
        )

    for idx in range(1, len(segments) - 1):
        curr = segments[idx]
        prev_seg = segments[idx - 1]
        next_seg = segments[idx + 1]
        if (
            curr.label == "silence"
            and prev_seg.label == "talking"
            and next_seg.label == "talking"
        ):
            mid_gain = (prev_seg.gain_db + next_seg.gain_db) / 2.0
            segments[idx] = Segment(
                curr.start, curr.end, "silence", curr.rms_db,
                mid_gain, curr.peak_db,
            )

    if music_tail > 0.0:
        for idx in range(len(segments) - 1):
            curr = segments[idx]
            nxt = segments[idx + 1]
            if curr.label == "music" and nxt.label in ("talking", "silence"):
                nxt_len = nxt.end - nxt.start
                ext = min(music_tail, max(0.0, nxt_len - min_segment))
                if ext > 0.0:
                    segments[idx] = Segment(
                        curr.start, curr.end + ext, curr.label,
                        curr.rms_db, curr.gain_db, curr.peak_db,
                    )
                    segments[idx + 1] = Segment(
                        nxt.start + ext, nxt.end, nxt.label,
                        nxt.rms_db, nxt.gain_db, nxt.peak_db,
                    )

    return segments or [
        Segment(0.0, total_duration, "audio", floor, 0.0, floor)
    ]


def analyze_group(
    sequential: list[Recording],
    music_target: float = DEFAULT_MUSIC_TARGET,
    speech_target: float = DEFAULT_SPEECH_TARGET,
    max_gain: float = DEFAULT_MAX_GAIN,
    noise_floor: float | None = None,
    min_segment: float = DEFAULT_MIN_SEGMENT,
) -> list[Segment]:
    """Run Pass 1 level scan and segmentation for a sequential group."""
    total_duration = sum(r.duration for r in sequential)
    with tempfile.TemporaryDirectory() as tmp_dir:
        concat_path = Path(tmp_dir) / "concat.txt"
        lines = [f"file {escape_concat_path(r.path)}" for r in sequential]
        concat_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        windows = scan_rms_levels(concat_path)
    return segment_levels(
        windows,
        total_duration,
        music_target=music_target,
        speech_target=speech_target,
        max_gain=max_gain,
        noise_floor=noise_floor,
        min_segment=min_segment,
    )


def escape_filter_path(path: Path) -> str:
    """Escape a filesystem path for ffmpeg filter option values."""
    text = str(path.resolve())
    for ch in ("\\", ":", "'", ",", "[", "]"):
        text = text.replace(ch, f"\\{ch}")
    return text


def write_asendcmd_script(
    segments: list[Segment],
    cmd_path: Path,
    ramp_seconds: float = DEFAULT_RAMP_SECONDS,
) -> None:
    """Write an ffmpeg asendcmd script for smooth per-segment volume ramps."""
    if not segments:
        cmd_path.write_text(
            "0.000 volume volume 1.000000;\n", encoding="utf-8"
        )
        return

    lines: list[str] = []
    g0 = 10.0 ** (segments[0].gain_db / 20.0)
    lines.append(f"0.000 volume volume {g0:.6f};")

    i = 1
    while i < len(segments):
        prev = segments[i - 1]
        curr = segments[i]
        if (
            i + 1 < len(segments)
            and curr.label == "silence"
            and prev.label == "talking"
            and segments[i + 1].label == "talking"
        ):
            nxt = segments[i + 1]
            span = curr.end - curr.start
            if abs(nxt.gain_db - prev.gain_db) >= 0.05 and span > 0.01:
                g_prev = 10.0 ** (prev.gain_db / 20.0)
                g_next = 10.0 ** (nxt.gain_db / 20.0)
                lines.append(
                    f"{curr.start:.3f} volume volume "
                    f"'{g_prev:.6f} + ({g_next:.6f} - {g_prev:.6f}) * "
                    f"(t - {curr.start:.3f}) / {span:.3f}';"
                )
                lines.append(f"{curr.end:.3f} volume volume {g_next:.6f};")
            elif abs(nxt.gain_db - prev.gain_db) >= 0.05:
                g_next = 10.0 ** (nxt.gain_db / 20.0)
                lines.append(f"{curr.start:.3f} volume volume {g_next:.6f};")
            i += 2
            continue

        if abs(curr.gain_db - prev.gain_db) < 0.05:
            i += 1
            continue
        g_prev = 10.0 ** (prev.gain_db / 20.0)
        g_curr = 10.0 ** (curr.gain_db / 20.0)
        prev_len = prev.end - prev.start
        curr_len = curr.end - curr.start
        ramp = min(ramp_seconds, prev_len / 2.0, curr_len / 2.0)
        if ramp <= 0.01:
            lines.append(f"{curr.start:.3f} volume volume {g_curr:.6f};")
            i += 1
            continue
        # Ramp on the quieter side of the boundary so loud music isn't boosted.
        if g_curr < g_prev:
            t0 = max(prev.start, curr.start - ramp)
        else:
            t0 = curr.start
        t1 = t0 + ramp
        lines.append(
            f"{t0:.3f} volume volume "
            f"'{g_prev:.6f} + ({g_curr:.6f} - {g_prev:.6f}) * "
            f"(t - {t0:.3f}) / {ramp:.3f}';"
        )
        lines.append(f"{t1:.3f} volume volume {g_curr:.6f};")
        i += 1

    cmd_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def encode_group(
    sequential: list[Recording],
    output_path: Path,
    tags: list[tuple[str, str]],
    segments: list[Segment] | None = None,
) -> None:
    total_duration = sum(r.duration for r in sequential)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    fd, tmp_name = tempfile.mkstemp(
        dir=output_path.parent,
        prefix=f".{output_path.stem}.",
        suffix=".wv.part",
    )
    os.close(fd)
    tmp_path = Path(tmp_name)

    try:
        with tempfile.TemporaryDirectory() as tmp_dir:
            concat_path = Path(tmp_dir) / "concat.txt"
            lines = [f"file {escape_concat_path(r.path)}" for r in sequential]
            concat_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

            if segments is None:
                audio_filter = AUDIO_FILTER
            else:
                cmd_path = Path(tmp_dir) / "volume.cmd"
                write_asendcmd_script(segments, cmd_path)
                escaped_cmd = escape_filter_path(cmd_path)
                audio_filter = (
                    f"asendcmd=f={escaped_cmd},"
                    "volume=eval=frame:volume=1.0,"
                    "alimiter=limit=0.95:level=false:asc=true"
                )

            cmd = [
                "ffmpeg",
                "-v", "error",
                "-nostats",
                "-progress", "pipe:1",
                "-f", "concat",
                "-safe", "0",
                "-i", str(concat_path),
                "-af", audio_filter,
                "-c:a", "wavpack",
                "-f", "wv",
                "-y",
                str(tmp_path),
            ]

            started_at = time.monotonic()
            processed = 0.0
            speed = ""
            show_progress = sys.stderr.isatty()

            with tempfile.TemporaryFile(mode="w+") as err_file:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=err_file,
                    text=True,
                )
                try:
                    assert proc.stdout is not None
                    for raw_line in proc.stdout:
                        key, sep, value = raw_line.strip().partition("=")
                        if not sep:
                            continue
                        if (
                            key == "out_time_us"
                            and value.lstrip("-").isdigit()
                        ):
                            processed = max(0.0, int(value) / 1_000_000.0)
                        elif key == "speed":
                            speed = value.strip()
                        elif key == "progress":
                            if value == "end":
                                processed = total_duration
                            write_progress(
                                output_path.name,
                                processed,
                                total_duration,
                                speed,
                                started_at,
                            )
                    returncode = proc.wait()
                except KeyboardInterrupt:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                    raise

                if show_progress:
                    sys.stderr.write("\n")
                    sys.stderr.flush()

                if returncode != 0:
                    err_file.seek(0)
                    detail = err_file.read().strip() or f"exit {returncode}"
                    raise RuntimeError(f"ffmpeg failed: {detail}")

        tag_cmd = ["wvtag", "-q", "--no-utf8-convert"]
        for key, value in tags:
            tag_cmd.extend(["-w", f"{key}={value}"])
        tag_cmd.append(str(tmp_path))

        tag_result = subprocess.run(
            tag_cmd,
            capture_output=True,
            text=True,
            check=False,
        )
        if tag_result.returncode != 0:
            code = tag_result.returncode
            detail = tag_result.stderr.strip() or f"exit {code}"
            raise RuntimeError(f"wvtag failed: {detail}")

        os.replace(tmp_path, output_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="zoom-norm",
        description=(
            "Concatenate sequential Zoom H4essential WAV recordings, "
            "normalize loud (music) and quiet (talking) sections separately, "
            "and write WavPack files with the oldest start time preserved "
            "in APEv2 tags."
        ),
    )
    parser.add_argument(
        "directory",
        type=Path,
        help="Directory containing Zoom H4essential-style WAV files.",
    )
    parser.add_argument(
        "-o", "--output-dir",
        type=Path,
        default=None,
        help="Output directory (defaults to the input directory).",
    )
    parser.add_argument(
        "-t", "--tolerance",
        type=float,
        default=DEFAULT_TOLERANCE,
        help=(
            "Maximum allowed gap/overlap in seconds between sequential files "
            f"(default: {DEFAULT_TOLERANCE})."
        ),
    )
    parser.add_argument(
        "--music-target",
        type=float,
        default=DEFAULT_MUSIC_TARGET,
        help=(
            "Target RMS level in dBFS for loud/music sections "
            f"(default: {DEFAULT_MUSIC_TARGET})."
        ),
    )
    parser.add_argument(
        "--speech-target",
        type=float,
        default=DEFAULT_SPEECH_TARGET,
        help=(
            "Target RMS level in dBFS for quiet/talking sections "
            f"(default: {DEFAULT_SPEECH_TARGET})."
        ),
    )
    parser.add_argument(
        "--max-gain",
        type=float,
        default=DEFAULT_MAX_GAIN,
        help=(
            "Maximum gain in dB applied to quiet sections "
            f"(default: {DEFAULT_MAX_GAIN})."
        ),
    )
    parser.add_argument(
        "--noise-floor",
        type=float,
        default=DEFAULT_NOISE_FLOOR,
        help=(
            "Noise floor in dBFS below which audio is treated as silence "
            f"(default: {DEFAULT_NOISE_FLOOR})."
        ),
    )
    parser.add_argument(
        "--min-segment",
        type=float,
        default=DEFAULT_MIN_SEGMENT,
        help=(
            "Minimum segment duration in seconds "
            f"(default: {DEFAULT_MIN_SEGMENT})."
        ),
    )
    parser.add_argument(
        "--single-pass",
        action="store_true",
        help=(
            "Use single-pass dynaudnorm instead of two-pass level "
            "normalization."
        ),
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite existing output .wv files.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned actions and warnings without encoding.",
    )
    args = parser.parse_args(argv)
    if args.tolerance < 0:
        parser.error("--tolerance must be non-negative")
    if args.min_segment <= 0:
        parser.error("--min-segment must be positive")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    input_dir: Path = args.directory
    if not input_dir.exists():
        error(f"directory does not exist: {input_dir}")
        return 1
    if not input_dir.is_dir():
        error(f"not a directory: {input_dir}")
        return 1

    output_dir: Path = (
        args.output_dir if args.output_dir is not None else input_dir
    )
    tracks = discover_tracks(input_dir)
    if not tracks:
        error(f"no Zoom H4essential WAV files found in {input_dir}")
        return 1

    had_error = False
    for track_key in sorted(tracks):
        sequential = select_sequential(tracks[track_key], args.tolerance)
        oldest = sequential[0]
        output_path = output_dir / f"{oldest.path.stem}.wv"
        tags = build_tags(oldest)
        inputs = ", ".join(r.path.name for r in sequential)

        if output_path.exists() and not args.overwrite:
            warn(
                f"skipping existing output file {output_path} "
                "(use --overwrite to replace)"
            )
            continue

        total_dur = sum(r.duration for r in sequential)
        print(
            f"{oldest.track}: {inputs} -> {output_path.name} "
            f"({format_duration(total_dur)})"
        )

        segments: list[Segment] | None = None
        if not args.single_pass:
            try:
                segments = analyze_group(
                    sequential,
                    music_target=args.music_target,
                    speech_target=args.speech_target,
                    max_gain=args.max_gain,
                    noise_floor=args.noise_floor,
                    min_segment=args.min_segment,
                )
            except KeyboardInterrupt:
                error("interrupted")
                return 130
            except RuntimeError as exc:
                error(f"failed to analyze track {oldest.track}: {exc}")
                had_error = True
                continue

        if args.dry_run:
            tag_summary = ", ".join(f"{k}={v!r}" for k, v in tags)
            print(f"  tags: {tag_summary}")
            if segments is not None:
                for seg in segments:
                    print(
                        f"  {format_duration(seg.start)} - "
                        f"{format_duration(seg.end)}: {seg.label:<7} "
                        f"({seg.rms_db:.1f} dBFS RMS, "
                        f"peak {seg.peak_db:.1f} -> {seg.gain_db:+.1f} dB)"
                    )
            continue

        try:
            encode_group(sequential, output_path, tags, segments=segments)
        except KeyboardInterrupt:
            error("interrupted")
            return 130
        except RuntimeError as exc:
            error(f"failed to process track {oldest.track}: {exc}")
            had_error = True

    return 1 if had_error else 0


if __name__ == "__main__":
    raise SystemExit(main())
