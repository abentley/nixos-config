"""Unit tests for scripts/zoom-norm.py."""

from __future__ import annotations

from datetime import datetime
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import types

import pytest

SCRIPT_PATH = (
    Path(__file__).resolve().parent.parent / "scripts" / "zoom-norm.py"
)


def _load_zoom_norm() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("zoom_norm", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["zoom_norm"] = module
    spec.loader.exec_module(module)
    return module


zn = _load_zoom_norm()


def make_recording(
    name: str,
    start: datetime,
    duration: float = 10.0,
    track: str = "TrMic",
    codec_name: str = "pcm_f32le",
    sample_rate: int = 48000,
    channels: int = 2,
    tags: dict[str, str] | None = None,
    parent: Path = Path("/tmp"),
):
    return zn.Recording(
        path=parent / name,
        start_time=start,
        track=track,
        duration=duration,
        codec_name=codec_name,
        sample_rate=sample_rate,
        channels=channels,
        tags={} if tags is None else tags,
    )


class FakePopen:
    def __init__(self, stdout_lines: list[str], returncode: int = 0):
        self.stdout = io.StringIO("".join(stdout_lines))
        self._returncode = returncode
        self.terminated = False
        self.killed = False

    def wait(self, timeout: float | None = None) -> int:
        return self._returncode

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (-5.0, "00:00"),
        (0.0, "00:00"),
        (59.4, "00:59"),
        (59.6, "01:00"),
        (125.0, "02:05"),
        (3661.0, "1:01:01"),
    ],
)
def test_format_duration(seconds: float, expected: str) -> None:
    assert zn.format_duration(seconds) == expected


def test_escape_concat_path(tmp_path: Path) -> None:
    tricky = tmp_path / "bob's dir" / "260101_120000_TrMic.WAV"
    escaped = zn.escape_concat_path(tricky)
    expected_inner = str(tricky.resolve()).replace("'", r"'\''")
    assert escaped == f"'{expected_inner}'"


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("260101_120000_TrMic.WAV", ("260101", "120000", "TrMic")),
        ("260101_120000_Tr1.wav", ("260101", "120000", "Tr1")),
        ("260101_120000_TrLR.WAV", ("260101", "120000", "TrLR")),
        ("260101_120000_My_Track.WAV", ("260101", "120000", "My_Track")),
        ("260101_120000.WAV", None),
        ("26010_120000_TrMic.WAV", None),
        ("260101_120000_TrMic.mp3", None),
    ],
)
def test_zoom_filename_regex(
    filename: str,
    expected: tuple[str, str, str] | None,
) -> None:
    match = zn.ZOOM_FILENAME_RE.match(filename)
    if expected is None:
        assert match is None
    else:
        assert match is not None
        assert match.groups() == expected


def test_probe_recording_prefers_duration_ts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "streams": [
            {"codec_type": "data"},
            {
                "codec_type": "audio",
                "codec_name": "pcm_f32le",
                "sample_rate": "48000",
                "channels": 2,
                "duration_ts": 96000,
                "duration": "9.99",
            },
        ],
        "format": {
            "duration": "12.34",
            "tags": {"encoded_by": "ZOOM H4essential", "num": 42},
        },
    }

    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(
            args[0], 0, stdout=json.dumps(payload), stderr=""
        )

    monkeypatch.setattr(zn.subprocess, "run", fake_run)
    start = datetime(2026, 5, 10, 14, 30, 0)
    rec = zn.probe_recording(
        Path("/x/260510_143000_TrMic.WAV"), start, "TrMic"
    )
    assert rec.duration == pytest.approx(2.0)
    assert rec.codec_name == "pcm_f32le"
    assert rec.sample_rate == 48000
    assert rec.channels == 2
    assert rec.tags == {"encoded_by": "ZOOM H4essential", "num": "42"}


def test_probe_recording_falls_back_to_format_duration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "streams": [
            {
                "codec_type": "audio",
                "codec_name": "pcm_s24le",
                "sample_rate": "96000",
                "channels": 1,
            }
        ],
        "format": {"duration": "3.5"},
    }
    monkeypatch.setattr(
        zn.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            a[0], 0, stdout=json.dumps(payload), stderr=""
        ),
    )
    rec = zn.probe_recording(
        Path("/x/a.wav"), datetime(2026, 1, 1, 0, 0, 0), "Tr1"
    )
    assert rec.duration == pytest.approx(3.5)
    assert rec.tags == {}


def test_probe_recording_falls_back_to_stream_duration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "streams": [
            {
                "codec_type": "audio",
                "codec_name": "pcm_f32le",
                "sample_rate": "48000",
                "channels": 2,
                "duration": "4.25",
            }
        ],
        "format": {"duration": "9.0"},
    }
    monkeypatch.setattr(
        zn.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            a[0], 0, stdout=json.dumps(payload), stderr=""
        ),
    )
    rec = zn.probe_recording(
        Path("/x/a.wav"), datetime(2026, 1, 1, 0, 0, 0), "Tr1"
    )
    assert rec.duration == pytest.approx(4.25)


@pytest.mark.parametrize(
    ("returncode", "payload", "stderr", "expected_msg"),
    [
        (1, "", "boom", "ffprobe failed"),
        (0, {"streams": []}, "", "no audio stream"),
        (
            0,
            {
                "streams": [
                    {
                        "codec_type": "audio",
                        "sample_rate": "48000",
                        "channels": 2,
                    }
                ],
                "format": {},
            },
            "",
            "could not determine duration",
        ),
    ],
)
def test_probe_recording_errors(
    monkeypatch: pytest.MonkeyPatch,
    returncode: int,
    payload: object,
    stderr: str,
    expected_msg: str,
) -> None:
    stdout = payload if isinstance(payload, str) else json.dumps(payload)
    monkeypatch.setattr(
        zn.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            a[0], returncode, stdout=stdout, stderr=stderr
        ),
    )
    with pytest.raises(RuntimeError, match=expected_msg):
        zn.probe_recording(
            Path("/x/bad.wav"), datetime(2026, 1, 1, 0, 0, 0), "Tr1"
        )


def test_discover_tracks_grouping_and_warnings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "subdir").mkdir()
    (tmp_path / "notes.txt").write_text("ignore")
    (tmp_path / "out.wv").write_bytes(b"")
    (tmp_path / "random.wav").write_bytes(b"")
    (tmp_path / "269999_999999_Tr1.WAV").write_bytes(b"")
    (tmp_path / "260510_143000_TrMic.WAV").write_bytes(b"")
    (tmp_path / "260510_143010_trmic.wav").write_bytes(b"")
    (tmp_path / "260510_143000_TrBad.WAV").write_bytes(b"")

    def fake_probe(path: Path, start_time: datetime, track: str):
        if "TrBad" in path.name:
            raise RuntimeError("corrupt")
        return make_recording(
            path.name, start_time, track=track, parent=tmp_path
        )

    monkeypatch.setattr(zn, "probe_recording", fake_probe)
    tracks = zn.discover_tracks(tmp_path)
    assert list(tracks.keys()) == ["trmic"]
    assert [r.path.name for r in tracks["trmic"]] == [
        "260510_143000_TrMic.WAV",
        "260510_143010_trmic.wav",
    ]
    err = capsys.readouterr().err
    assert "random.wav" in err
    assert "269999_999999_Tr1.WAV" in err
    assert "260510_143000_TrBad.WAV" in err
    assert "notes.txt" not in err
    assert "out.wv" not in err


def test_discover_tracks_subdirectories(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sub1 = tmp_path / "261214_173225"
    sub2 = tmp_path / "261214_190538"
    sub1.mkdir()
    sub2.mkdir()
    (sub1 / "261214_173225_TrMic.WAV").write_bytes(b"")
    (sub2 / "261214_190538_TrMic.WAV").write_bytes(b"")
    (sub2 / "extra.wav").write_bytes(b"")

    def fake_probe(path: Path, start_time: datetime, track: str):
        return make_recording(
            path.name, start_time, track=track, parent=path.parent
        )

    monkeypatch.setattr(zn, "probe_recording", fake_probe)
    tracks = zn.discover_tracks(tmp_path)
    assert list(tracks.keys()) == ["trmic"]
    assert [r.path for r in tracks["trmic"]] == [
        sub1 / "261214_173225_TrMic.WAV",
        sub2 / "261214_190538_TrMic.WAV",
    ]
    err = capsys.readouterr().err
    assert "261214_190538/extra.wav" in err


def test_select_sequential_accepts_and_rejects(
    capsys: pytest.CaptureFixture[str],
) -> None:
    r1 = make_recording(
        "a.WAV", datetime(2026, 5, 10, 14, 0, 0), duration=10.0
    )
    # 1s overlap (within 5s tolerance) -> accepted, advances prev to 14:00:19
    r2 = make_recording(
        "b.WAV", datetime(2026, 5, 10, 14, 0, 9), duration=10.0
    )
    # Wrong sample rate -> ignored, prev remains r2
    r_fmt = make_recording(
        "fmt.WAV",
        datetime(2026, 5, 10, 14, 0, 19),
        duration=5.0,
        sample_rate=44100,
    )
    # Huge gap -> ignored, prev remains r2
    r_gap = make_recording(
        "gap.WAV", datetime(2026, 5, 10, 14, 5, 0), duration=5.0
    )
    # Matches r2's end (+2s, within tolerance) -> accepted
    r3 = make_recording(
        "c.WAV", datetime(2026, 5, 10, 14, 0, 21), duration=4.0
    )

    # Pass intentionally unsorted
    selected = zn.select_sequential([r_gap, r3, r2, r_fmt, r1], tolerance=5.0)
    assert [r.path.name for r in selected] == ["a.WAV", "b.WAV", "c.WAV"]
    err = capsys.readouterr().err
    assert "non-matching format file fmt.WAV" in err
    assert "non-sequential file gap.WAV" in err


def test_select_sequential_single_file(
    capsys: pytest.CaptureFixture[str],
) -> None:
    r1 = make_recording("only.WAV", datetime(2026, 5, 10, 14, 0, 0))
    assert zn.select_sequential([r1], tolerance=5.0) == [r1]
    assert capsys.readouterr().err == ""


def test_build_tags_preserves_and_replaces(
    capsys: pytest.CaptureFixture[str],
) -> None:
    oldest = make_recording(
        "260510_143005_TrMic.WAV",
        datetime(2026, 5, 10, 14, 30, 5),
        tags={
            "encoder": "OldEncoder",
            "date": "1999-01-01",
            "TIME": "00:00:00",
            "Creation_Time": "12:00:00",
            "time_reference": "12345",
            "encoded_by": "ZOOM H4essential",
            "bad_at": "@/etc/passwd",
        },
    )
    tags = zn.build_tags(oldest)
    assert tags == [
        ("time_reference", "12345"),
        ("encoded_by", "ZOOM H4essential"),
        ("date", "2026-05-10"),
        ("TIME", "14:30:05"),
        ("creation_time", "2026-05-10T14:30:05"),
    ]
    assert "bad_at" in capsys.readouterr().err


def test_write_progress_tty_and_non_tty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeStderr(io.StringIO):
        def __init__(self, tty: bool):
            super().__init__()
            self._tty = tty

        def isatty(self) -> bool:
            return self._tty

    non_tty = FakeStderr(tty=False)
    monkeypatch.setattr(sys, "stderr", non_tty)
    zn.write_progress("out.wv", 5.0, 10.0, "2.0x", 0.0)
    assert non_tty.getvalue() == ""

    tty = FakeStderr(tty=True)
    monkeypatch.setattr(sys, "stderr", tty)
    monkeypatch.setattr(zn.time, "monotonic", lambda: 10.0)
    zn.write_progress("out.wv", 20.0, 10.0, "4.0x", 5.0)
    out = tty.getvalue()
    assert "out.wv: 100.0%" in out
    assert "speed 4.0x" in out

    tty_zero = FakeStderr(tty=True)
    monkeypatch.setattr(sys, "stderr", tty_zero)
    zn.write_progress("out.wv", 0.0, 0.0, "", 10.0)
    assert "out.wv:   0.0%" in tty_zero.getvalue()


def test_encode_group_success(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r1 = make_recording(
        "260510_143000_TrMic.WAV",
        datetime(2026, 5, 10, 14, 30, 0),
        duration=2.0,
        parent=tmp_path,
    )
    out_path = tmp_path / "out" / "260510_143000_TrMic.wv"
    captured_popen: list[list[str]] = []
    captured_concat: list[str] = []
    captured_wvtag: list[list[str]] = []

    def fake_popen(cmd, **kwargs):
        captured_popen.append(cmd)
        idx = cmd.index("-i") + 1
        captured_concat.append(Path(cmd[idx]).read_text(encoding="utf-8"))
        return FakePopen(
            ["out_time_us=1000000\n", "speed=5x\n", "progress=end\n"],
            returncode=0,
        )

    def fake_run(cmd, **kwargs):
        captured_wvtag.append(cmd)
        # Ensure output temp file exists when wvtag runs
        assert Path(cmd[-1]).exists()
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(zn.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(zn.subprocess, "run", fake_run)

    tags = [("date", "2026-05-10"), ("TIME", "14:30:00")]
    zn.encode_group([r1], out_path, tags)

    assert out_path.exists()
    assert len(captured_popen) == 1
    cmd = captured_popen[0]
    assert zn.AUDIO_FILTER in cmd
    assert "wavpack" in cmd
    assert captured_concat[0].startswith("file '")
    assert captured_wvtag[0][:4] == ["wvtag", "-q", "--no-utf8-convert", "-w"]
    assert "date=2026-05-10" in captured_wvtag[0]
    assert "TIME=14:30:00" in captured_wvtag[0]
    assert list(out_path.parent.glob("*.wv.part")) == []


def test_encode_group_two_pass_filtergraph(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r1 = make_recording(
        "260510_143000_TrMic.WAV",
        datetime(2026, 5, 10, 14, 30, 0),
        duration=20.0,
        parent=tmp_path,
    )
    out_path = tmp_path / "260510_143000_TrMic.wv"
    captured_popen: list[list[str]] = []
    captured_cmd_script: list[str] = []

    def fake_popen(cmd, **kwargs):
        captured_popen.append(cmd)
        af = cmd[cmd.index("-af") + 1]
        assert "asendcmd=f=" in af
        cmd_file = Path(af.split("asendcmd=f=", 1)[1].split(",", 1)[0])
        captured_cmd_script.append(cmd_file.read_text(encoding="utf-8"))
        return FakePopen(["progress=end\n"], returncode=0)

    monkeypatch.setattr(zn.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        zn.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""),
    )

    segments = [
        zn.Segment(0.0, 10.0, "talking", -42.0, 22.0),
        zn.Segment(10.0, 20.0, "music", -12.0, -4.0),
    ]
    zn.encode_group([r1], out_path, [], segments=segments)

    assert out_path.exists()
    af = captured_popen[0][captured_popen[0].index("-af") + 1]
    assert "volume=eval=frame:volume=1.0" in af
    assert "alimiter=limit=0.95:level=false:asc=true" in af
    script = captured_cmd_script[0]
    assert "0.000 volume volume 12.589254;" in script
    assert "9.500 volume volume '" in script
    assert "10.000 volume volume 0.630957;" in script


def test_parse_astats_output() -> None:
    raw = (
        "frame:0    pts:0       pts_time:0\n"
        "lavfi.astats.Overall.Peak_level=-inf\n"
        "lavfi.astats.Overall.RMS_level=-inf\n"
        "frame:1    pts:8000    pts_time:1\n"
        "lavfi.astats.Overall.Peak_level=-28.0\n"
        "lavfi.astats.Overall.RMS_level=-42.5\n"
        "frame:2    pts:16000   pts_time:2\n"
        "lavfi.astats.Overall.Peak_level=-2.5\n"
        "lavfi.astats.Overall.RMS_level=-12.25\n"
    )
    parsed = zn.parse_astats_output(raw)
    assert parsed[0][0] == 0.0 and parsed[0][1] == float("-inf")
    assert parsed[1] == (1.0, -42.5, -28.0)
    assert parsed[2] == (2.0, -12.25, -2.5)


def test_otsu_threshold_bimodal_and_unimodal() -> None:
    bimodal = [-44.0, -42.0, -41.0, -43.0, -13.0, -12.0, -11.0, -14.0]
    thresh = zn.otsu_threshold(bimodal)
    assert thresh is not None
    assert -41.0 < thresh < -14.0

    unimodal = [-16.0, -15.0, -14.0, -17.0, -13.0]
    assert zn.otsu_threshold(unimodal) is None


def test_segment_levels_bimodal_smoothing_and_clamp() -> None:
    # 10s talking (~-52 dBFS -> clamped to +32 dB), 2s pause (-75 dB absorbed),
    # 6s talking (~-42 dBFS), 2s loud clap (absorbed < min_segment=5s), 10s music (~-12 dBFS)
    windows: list[tuple[float, float, float]] = []
    t = 0.0
    for rms in (
        [-54.0] * 10
        + [-75.0] * 2
        + [-42.0] * 6
        + [-12.0] * 2
        + [-12.0] * 10
    ):
        # Music has 18 dB crest factor (-12 RMS -> +6 peak, wait: use -24 RMS / -6 peak)
        windows.append((t, rms, rms + 10.0))
        t += 1.0

    segs = zn.segment_levels(
        windows,
        total_duration=30.0,
        music_target=-16.0,
        speech_target=-20.0,
        max_gain=32.0,
        noise_floor=-60.0,
        min_segment=5.0,
        min_music=5.0,
        peak_ceiling=-1.0,
        music_tail=0.0,
    )
    assert [(s.label, s.start, s.end) for s in segs] == [
        ("talking", 0.0, 18.0),
        ("music", 18.0, 30.0),
    ]
    assert segs[0].gain_db <= 32.0
    # Music has RMS -12 and peak -2 -> peak ceiling -1 caps gain at +1 dB (actually -16 - (-12) = -4 dB)
    assert segs[1].gain_db == pytest.approx(-4.0, abs=0.1)


def test_segment_levels_music_respects_peak_ceiling() -> None:
    # Live music: -25 dBFS RMS but -3 dBFS peaks (22 dB crest factor).
    # Target -20 dBFS would ask for +5 dB, but peak ceiling -1 dBFS caps at +2 dB.
    windows = (
        [(float(i), -50.0, -35.0) for i in range(6)]
        + [(float(i + 6), -25.0, -3.0) for i in range(6)]
    )
    segs = zn.segment_levels(
        windows,
        total_duration=12.0,
        music_target=-20.0,
        speech_target=-24.0,
        min_music=5.0,
        peak_ceiling=-1.0,
        music_tail=0.0,
    )
    assert segs[1].label == "music"
    assert segs[1].gain_db == pytest.approx(2.0)


def test_segment_levels_unimodal() -> None:
    windows = [(float(i), -14.0, -4.0) for i in range(10)]
    segs = zn.segment_levels(windows, total_duration=10.0, music_target=-16.0)
    assert len(segs) == 1
    assert segs[0].label == "audio"
    assert segs[0].gain_db == pytest.approx(-2.0)


def test_silence_between_talking_fades_smoothly(tmp_path: Path) -> None:
    # 6s talking (-44 dB -> +20 dB), 12s silence (-70 dB), 6s talking (-50 dB -> +26 dB),
    # 6s music (-20 dB -> 0 dB)
    windows = (
        [(float(i), -44.0, -30.0) for i in range(6)]
        + [(float(i + 6), -70.0, -70.0) for i in range(12)]
        + [(float(i + 18), -50.0, -35.0) for i in range(6)]
        + [(float(i + 24), -20.0, -5.0) for i in range(6)]
    )
    segs = zn.segment_levels(
        windows,
        total_duration=30.0,
        music_target=-20.0,
        speech_target=-24.0,
        noise_floor=-58.0,
        min_segment=5.0,
        min_music=5.0,
    )
    assert [(s.label, s.start, s.end) for s in segs] == [
        ("talking", 0.0, 6.0),
        ("silence", 6.0, 18.0),
        ("talking", 18.0, 24.0),
        ("music", 24.0, 30.0),
    ]
    # Silence between talking has interpolated midpoint gain (+23 dB), not 0 dB.
    assert segs[1].gain_db == pytest.approx(23.0)

    cmd_path = tmp_path / "cmds.txt"
    zn.write_asendcmd_script(segs, cmd_path)
    script = cmd_path.read_text(encoding="utf-8")
    # Ramp spans the entire silence (6.000 -> 18.000) from +20 dB (10.0) to +26 dB (19.952623).
    assert "6.000 volume volume '10.000000 + (19.952623 - 10.000000) * (t - 6.000) / 12.000';" in script
    assert "18.000 volume volume 19.952623;" in script


def test_music_tail_extends_into_talking() -> None:
    windows = (
        [(float(i), -22.0, -3.0) for i in range(10)]
        + [(float(i + 10), -46.0, -25.0) for i in range(15)]
    )
    segs = zn.segment_levels(
        windows,
        total_duration=25.0,
        music_tail=5.0,
        min_segment=5.0,
        min_music=5.0,
    )
    assert [(s.label, s.start, s.end) for s in segs] == [
        ("music", 0.0, 15.0),
        ("talking", 15.0, 25.0),
    ]


def test_short_music_burst_absorbed_into_talking() -> None:
    # 10s talking, 7s drum taps (loud), 10s talking -> all talking
    windows = (
        [(float(i), -48.0, -25.0) for i in range(10)]
        + [(float(i + 10), -34.0, -13.0) for i in range(7)]
        + [(float(i + 17), -48.0, -25.0) for i in range(10)]
        + [(float(i + 27), -25.0, -3.0) for i in range(20)]
    )
    segs = zn.segment_levels(
        windows,
        total_duration=47.0,
        min_segment=5.0,
        min_music=15.0,
        music_tail=0.0,
    )
    assert [(s.label, s.start, s.end) for s in segs] == [
        ("talking", 0.0, 27.0),
        ("music", 27.0, 47.0),
    ]


def test_encode_group_cleans_temp_on_ffmpeg_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r1 = make_recording("a.WAV", datetime(2026, 1, 1), parent=tmp_path)
    out_path = tmp_path / "a.wv"

    def fake_popen(cmd, **kwargs):
        kwargs["stderr"].write("ffmpeg exploded")
        return FakePopen(["progress=end\n"], returncode=1)

    monkeypatch.setattr(zn.subprocess, "Popen", fake_popen)
    with pytest.raises(RuntimeError, match="ffmpeg exploded"):
        zn.encode_group([r1], out_path, [])

    assert not out_path.exists()
    assert list(tmp_path.glob("*.wv.part")) == []


def test_encode_group_cleans_temp_on_wvtag_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r1 = make_recording("a.WAV", datetime(2026, 1, 1), parent=tmp_path)
    out_path = tmp_path / "a.wv"

    monkeypatch.setattr(
        zn.subprocess,
        "Popen",
        lambda cmd, **kw: FakePopen(["progress=end\n"], returncode=0),
    )
    monkeypatch.setattr(
        zn.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(
            cmd, 2, stdout="", stderr="tag error"
        ),
    )
    with pytest.raises(RuntimeError, match="tag error"):
        zn.encode_group([r1], out_path, [("date", "2026-01-01")])

    assert not out_path.exists()
    assert list(tmp_path.glob("*.wv.part")) == []


def test_encode_group_terminates_on_interrupt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r1 = make_recording("a.WAV", datetime(2026, 1, 1), parent=tmp_path)
    out_path = tmp_path / "a.wv"
    proc = FakePopen([])

    class InterruptingStream:
        def __iter__(self):
            return self

        def __next__(self):
            raise KeyboardInterrupt

    proc.stdout = InterruptingStream()  # type: ignore[assignment]
    monkeypatch.setattr(zn.subprocess, "Popen", lambda cmd, **kw: proc)

    with pytest.raises(KeyboardInterrupt):
        zn.encode_group([r1], out_path, [])

    assert proc.terminated is True
    assert not out_path.exists()
    assert list(tmp_path.glob("*.wv.part")) == []


def test_parse_args_rejects_negative_tolerance() -> None:
    with pytest.raises(SystemExit):
        zn.parse_args(["--tolerance", "-1", "."])


def test_main_input_validation(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert zn.main([str(tmp_path / "missing")]) == 1
    assert "does not exist" in capsys.readouterr().err

    f = tmp_path / "file.txt"
    f.write_text("hi")
    assert zn.main([str(f)]) == 1
    assert "not a directory" in capsys.readouterr().err

    empty = tmp_path / "empty"
    empty.mkdir()
    assert zn.main([str(empty)]) == 1
    assert "no Zoom H4essential WAV files" in capsys.readouterr().err


def test_main_dry_run_skip_and_overwrite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    r_mic = make_recording(
        "260510_143000_TrMic.WAV",
        datetime(2026, 5, 10, 14, 30, 0),
        duration=5.0,
        track="TrMic",
        parent=tmp_path,
    )
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    monkeypatch.setattr(zn, "discover_tracks", lambda d: {"trmic": [r_mic]})
    monkeypatch.setattr(
        zn,
        "analyze_group",
        lambda seq, **kw: [zn.Segment(0.0, 5.0, "music", -12.0, -4.0)],
    )
    calls: list[tuple[Path, object]] = []
    monkeypatch.setattr(
        zn,
        "encode_group",
        lambda seq, out, tags, segments=None: calls.append((out, segments)),
    )

    assert zn.main(["--dry-run", "-o", str(out_dir), str(tmp_path)]) == 0
    assert calls == []
    stdout = capsys.readouterr().out
    assert "260510_143000_TrMic.wv" in stdout
    assert "tags:" in stdout
    assert "music" in stdout

    existing = out_dir / "260510_143000_TrMic.wv"
    existing.write_bytes(b"old")
    assert zn.main(["-o", str(out_dir), str(tmp_path)]) == 0
    assert calls == []
    assert "skipping existing output file" in capsys.readouterr().err

    assert zn.main(["--overwrite", "-o", str(out_dir), str(tmp_path)]) == 0
    assert len(calls) == 1
    assert calls[0][0] == existing
    assert calls[0][1] is not None

    assert zn.main(["--single-pass", "--overwrite", "-o", str(out_dir), str(tmp_path)]) == 0
    assert calls[1] == (existing, None)


def test_main_handles_encode_error_and_interrupt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    r_a = make_recording(
        "260510_143000_Tr1.WAV",
        datetime(2026, 5, 10, 14, 30, 0),
        track="Tr1",
        parent=tmp_path,
    )
    r_b = make_recording(
        "260510_143000_Tr2.WAV",
        datetime(2026, 5, 10, 14, 30, 0),
        track="Tr2",
        parent=tmp_path,
    )
    monkeypatch.setattr(
        zn, "discover_tracks", lambda d: {"tr1": [r_a], "tr2": [r_b]}
    )
    monkeypatch.setattr(
        zn,
        "analyze_group",
        lambda seq, **kw: [zn.Segment(0.0, 10.0, "audio", -16.0, 0.0)],
    )
    seen: list[str] = []

    def fail_first(seq, out, tags, segments=None):
        seen.append(seq[0].track)
        if seq[0].track == "Tr1":
            raise RuntimeError("boom")

    monkeypatch.setattr(zn, "encode_group", fail_first)
    assert zn.main([str(tmp_path)]) == 1
    assert seen == ["Tr1", "Tr2"]
    assert "failed to process track Tr1: boom" in capsys.readouterr().err

    def raise_interrupt(seq, out, tags, segments=None):
        raise KeyboardInterrupt

    monkeypatch.setattr(zn, "encode_group", raise_interrupt)
    assert zn.main([str(tmp_path)]) == 130
    assert "interrupted" in capsys.readouterr().err
