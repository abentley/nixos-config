#!/usr/bin/env python3
"""Concatenate sequential Zoom H4essential WAV files, normalize, and encode to
WavPack while preserving the oldest file's start time in APEv2 tags."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

AUDIO_FILTER = "dynaudnorm=f=500:g=9:p=0.9:m=50:s=5"
DEFAULT_TOLERANCE = 5.0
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
    for entry in sorted(directory.iterdir()):
        if not entry.is_file():
            continue
        match = ZOOM_FILENAME_RE.match(entry.name)
        if match is None:
            if entry.suffix.lower() == ".wav":
                warn(f"ignoring unrecognized WAV filename: {entry.name}")
            continue

        stamp = f"{match.group('date')}_{match.group('time')}"
        try:
            start_time = datetime.strptime(stamp, "%y%m%d_%H%M%S")
        except ValueError:
            warn(f"ignoring file with invalid timestamp: {entry.name}")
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
            warn(f"ignoring unreadable file {entry.name}: {exc}")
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


def encode_group(
    sequential: list[Recording],
    output_path: Path,
    tags: list[tuple[str, str]],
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

            cmd = [
                "ffmpeg",
                "-v", "error",
                "-nostats",
                "-progress", "pipe:1",
                "-f", "concat",
                "-safe", "0",
                "-i", str(concat_path),
                "-af", AUDIO_FILTER,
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
            "Concatenate sequential Zoom H4essential WAV recordings, apply "
            "dynaudnorm, and write WavPack files with the oldest start time "
            "preserved in APEv2 tags."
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
        if args.dry_run:
            tag_summary = ", ".join(f"{k}={v!r}" for k, v in tags)
            print(f"  tags: {tag_summary}")
            continue

        try:
            encode_group(sequential, output_path, tags)
        except KeyboardInterrupt:
            error("interrupted")
            return 130
        except RuntimeError as exc:
            error(f"failed to process track {oldest.track}: {exc}")
            had_error = True

    return 1 if had_error else 0


if __name__ == "__main__":
    raise SystemExit(main())
