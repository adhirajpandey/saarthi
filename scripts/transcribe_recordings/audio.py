"""Keep the edges of long pauses and record each splice in sample units."""

import os
import subprocess
import wave
from bisect import bisect_right
from importlib.metadata import distribution
from itertools import accumulate
from pathlib import Path

import numpy as np

RATE = 16000


class InvalidAudio(ValueError):
    """No usable samples were decoded."""


def probabilities(samples):
    """Yield the chance of speech in each 32 ms frame."""
    # Official builds send usage events to Microsoft unless this is set before the import.
    os.environ["ORT_DISABLE_TELEMETRY"] = "1"
    import onnxruntime as ort

    model = os.getenv("TRANSCRIPTION_VAD_MODEL") or str(
        distribution("silero-vad").locate_file("silero_vad/data/silero_vad.onnx")
    )
    options = ort.SessionOptions()
    options.intra_op_num_threads = 1
    session = ort.InferenceSession(model, options, providers=["CPUExecutionProvider"])
    state = np.zeros((2, 1, 128), np.float32)
    frame = np.zeros((1, 576), np.float32)
    for start in range(0, len(samples), 512):
        part = samples[start : start + 512]
        frame[:, :64] = frame[:, -64:]
        frame[:, 64:] = 0
        frame[:, 64 : 64 + len(part)] = part / 32768
        p, state = session.run(
            None, {"input": frame, "state": state, "sr": np.array(RATE, dtype=np.int64)}
        )
        yield start, p.item()


def prepare(source: Path, target: Path):
    raw = target.with_suffix(".pcm")
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-protocol_whitelist",
            "file",
            "-f",
            "mov",
            "-i",
            str(source),
            "-vn",
            "-ac",
            "1",
            "-ar",
            str(RATE),
            "-f",
            "s16le",
            str(raw),
        ],
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=1800,
    )
    if not raw.stat().st_size:
        raise InvalidAudio("empty audio")
    samples = np.memmap(raw, dtype="<i2", mode="r")
    threshold = float(os.getenv("TRANSCRIPTION_PAUSE_THRESHOLD", "0.35"))
    cap = int(float(os.getenv("TRANSCRIPTION_PAUSE_CAP", "1")) * RATE)
    if not 0 < threshold < 1 or cap < RATE // 2:
        raise ValueError("invalid trim settings")
    cuts = []
    last = cursor = removed = 0
    with wave.open(str(target), "wb") as out:
        out.setparams((1, 2, RATE, 0, "NONE", ""))
        for start, p in probabilities(samples):
            if p < threshold:
                continue
            if start - last > cap:
                stop = last + cap // 2
                out.writeframes(samples[cursor:stop])
                cursor = start - cap // 2
                cuts.append((stop - removed, cursor - stop))
                removed += cursor - stop
            last = start + 512
        if not last:
            raise InvalidAudio("no speech")
        stop = min(len(samples), last + cap)
        out.writeframes(samples[cursor:stop])
    return {
        "cuts": cuts,
        "seconds": (stop - removed) / RATE,
        "original_seconds": len(samples) / RATE,
    }


def segments(raw, provider):
    if provider == "soniox":
        for token in raw["tokens"]:
            start, end = token.get("start_ms"), token.get("end_ms")
            if token.get("text") and not token.get("is_audio_event") and start is not None:
                yield start / 1000, (start if end is None else end) / 1000, token["text"]
    elif raw.get("segments"):
        for item in raw["segments"]:
            yield item["start"], item["end"], item["text"]
    else:
        stamps = raw.get("timestamps") or {}
        yield from zip(
            stamps.get("start_time_seconds") or [],
            stamps.get("end_time_seconds") or [],
            stamps.get("chunks") or stamps.get("words") or [],
        )


def clock(seconds):
    minutes, seconds = divmod(int(seconds), 60)
    return f"{minutes // 60:02}:{minutes % 60:02}:{seconds:02}"


def render(raw, state):
    """Return Markdown with times from the original recording, and whether it needs a review."""
    points = [point for point, _ in state["cuts"]]
    removed = [0, *accumulate(length for _, length in state["cuts"])]

    def original(t):
        return t + removed[bisect_right(points, t * RATE)] / RATE

    rows = []
    last = 0
    warning = False
    for start, end, text in segments(raw, state["provider"]):
        # The transcript is already paid for, so flag odd times instead of rejecting it.
        warning |= not 0 <= start <= end <= state["seconds"] + 1
        warning |= start - last > 15 or start < last - 2
        start = min(max(start, 0), state["seconds"])
        if state["provider"] == "soniox" and rows:
            # Soniox returns pieces of words. One without a leading space continues a word, and
            # a closing mark can come after a pause, so it stays with the line it ends.
            joined = not text[:1].isspace()
            if joined and not text[0].isalnum():
                rows[-1][1] += text
                continue
            if original(start) - original(last) < 1.5 and (joined or start - rows[-1][0] < 25):
                rows[-1][1] += text
                last = min(max(end, start), state["seconds"])
                continue
        rows.append([start, text])
        last = min(max(end, start), state["seconds"])
    rows = [(start, text.strip()) for start, text in rows if text.strip()]
    warning |= not rows or state["seconds"] - last > 15
    about = (
        f"{state['provider']}/{state['model']}. Length {clock(state['original_seconds'])}, "
        f"{clock(state['seconds'])} after shortening pauses. "
        "Times are positions in the original recording."
    )
    lines = [f"# {state['path']}", about]
    if warning:
        lines.append("**Review for possible omissions.**")
    lines += [f"[{clock(original(start))}] {text}" for start, text in rows]
    return "\n\n".join(lines) + "\n", warning
