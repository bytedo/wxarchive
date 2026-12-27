"""Offline SILK-v3 voice conversion using the bundled, bounded SDK adapter."""
from __future__ import annotations

from array import array
import hashlib
import io
import json
import math
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import wave

from sns_snapshot import check_cancel


SAMPLE_RATE = 24000
MAX_SILK_BYTES = 32 * 1024 * 1024
MAX_PCM_BYTES = SAMPLE_RATE * 2 * 1800
CODEC_RESOURCE = "silk/silk_codec.exe"


class SilkDecodeError(Exception):
    def __init__(self, code="voice_decode_failed"):
        self.code = code
        super().__init__(code)


def _codec_path(bundle_dir=None):
    from _paths import runtime_root
    bundle = runtime_root(bundle_dir)
    executable = bundle / "resources" / CODEC_RESOURCE
    try:
        info = executable.lstat()
        if (executable.resolve() != executable or not executable.is_relative_to(bundle)
                or not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400):
            raise SilkDecodeError("voice_decoder_unavailable")
        manifest = json.loads((bundle / "resources" / "resource-manifest.json").read_text("utf-8"))
        expected = next(entry["sha256"] for entry in manifest["files"] if entry["path"] == CODEC_RESOURCE)
        if hashlib.sha256(executable.read_bytes()).hexdigest() != expected:
            raise SilkDecodeError("voice_decoder_unavailable")
        return executable
    except (OSError, ValueError, KeyError, StopIteration):
        raise SilkDecodeError("voice_decoder_unavailable") from None


def _run(payload, mode, cancel=None, bundle_dir=None):
    check_cancel(cancel)
    codec = _codec_path(bundle_dir)
    with tempfile.TemporaryFile(mode="w+b") as output:
        process = subprocess.Popen([str(codec), mode], stdin=subprocess.PIPE, stdout=output,
                                   stderr=subprocess.DEVNULL,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            deadline = time.monotonic() + max(10.0, min(120.0, len(payload) / (1024 * 1024) * 15.0))
            first = True
            while True:
                check_cancel(cancel)
                try:
                    process.communicate(input=payload if first else None, timeout=0.1)
                    break
                except subprocess.TimeoutExpired:
                    first = False
                    if time.monotonic() > deadline or os.fstat(output.fileno()).st_size > MAX_PCM_BYTES:
                        raise SilkDecodeError("voice_decode_limit")
            check_cancel(cancel)
            length = output.seek(0, 2)
            if process.returncode != 0 or not 0 < length <= MAX_PCM_BYTES:
                raise SilkDecodeError()
            output.seek(0)
            return output.read()
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
            if process.stdin is not None and not process.stdin.closed:
                process.stdin.close()


def decode_silk(payload, cancel=None, bundle_dir=None):
    """Return a mono PCM16 WAV; preserve the caller's original SILK separately."""
    if (not isinstance(payload, bytes) or not 10 <= len(payload) <= MAX_SILK_BYTES
            or not (payload.startswith(b"#!SILK_V3") or payload.startswith(b"\x02#!SILK_V3"))):
        raise SilkDecodeError("voice_format_unsupported")
    pcm = _run(payload, "decode", cancel, bundle_dir)
    if len(pcm) % 2:
        raise SilkDecodeError()
    result = io.BytesIO()
    with wave.open(result, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(pcm)
    check_cancel(cancel)
    return result.getvalue()


def synthetic_silk_fixture(bundle_dir=None):
    """Generate a fresh one-second QA tone through the same bundled SDK."""
    samples = array("h", (int(6000 * math.sin(2 * math.pi * 440 * index / SAMPLE_RATE))
                          for index in range(SAMPLE_RATE)))
    if sys.byteorder != "little":
        samples.byteswap()
    return _run(samples.tobytes(), "encode-qa", bundle_dir=bundle_dir)


def voice_selftest(bundle_dir=None):
    payload = synthetic_silk_fixture(bundle_dir)
    result = decode_silk(payload, bundle_dir=bundle_dir)
    with wave.open(io.BytesIO(result), "rb") as wav:
        samples = array("h", wav.readframes(wav.getnframes()))
        if sys.byteorder != "little":
            samples.byteswap()
        valid = (payload.startswith(b"\x02#!SILK_V3") and wav.getnchannels() == 1
                 and wav.getsampwidth() == 2 and wav.getframerate() == SAMPLE_RATE
                 and wav.getnframes() == SAMPLE_RATE and max(abs(sample) for sample in samples) > 1000)
    return {"ok": valid, "synthetic_only": True, "sample_rate": SAMPLE_RATE,
            "silk_byte_length": len(payload), "wav_byte_length": len(result)}
