"""Exercise the actual bundled SILK codec using generated audio only."""
from __future__ import annotations

from array import array
import io
from pathlib import Path
import struct
import sys
import threading
import unittest
from unittest import mock
import wave


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from chat_voice import SAMPLE_RATE, SilkDecodeError, decode_silk, synthetic_silk_fixture, voice_selftest
from sns_snapshot import SnapshotCancelled


class VoiceCodecTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.silk = synthetic_silk_fixture()

    def test_tencent_silk_decodes_to_playable_pcm_wav(self):
        result = decode_silk(self.silk)
        with wave.open(io.BytesIO(result), "rb") as wav:
            self.assertEqual((wav.getnchannels(), wav.getsampwidth(), wav.getframerate()), (1, 2, SAMPLE_RATE))
            self.assertEqual(wav.getnframes(), SAMPLE_RATE)
            pcm = array("h", wav.readframes(wav.getnframes()))
            self.assertGreater(max(abs(sample) for sample in pcm), 1000)
        self.assertTrue(result.startswith(b"RIFF"))

    def test_standard_silk_header_is_also_decoded(self):
        self.assertEqual(decode_silk(self.silk[1:]), decode_silk(self.silk))

    def test_invalid_truncated_or_oversized_packets_are_rejected(self):
        for payload in (b"not a voice", b"\x02#!SILK_V3", self.silk[:-1],
                        b"#!SILK_V3" + struct.pack("<h", 32767) + b"x" * 100,
                        b"#!SILK_V3" + struct.pack("<h", -2), b"#!SILK_V3\x00\x00"):
            with self.subTest(size=len(payload)), self.assertRaises(SilkDecodeError):
                decode_silk(payload)

    def test_cancel_is_propagated_without_starting_a_decoder(self):
        event = threading.Event()
        event.set()
        with mock.patch("chat_voice.subprocess.Popen", side_effect=AssertionError("must not launch")):
            with self.assertRaises(SnapshotCancelled):
                decode_silk(self.silk, cancel=event)

    def test_unavailable_decoder_has_a_stable_failure_code(self):
        with mock.patch("chat_voice._codec_path", side_effect=SilkDecodeError("voice_decoder_unavailable")):
            with self.assertRaises(SilkDecodeError) as error:
                decode_silk(self.silk)
        self.assertEqual(error.exception.code, "voice_decoder_unavailable")

    def test_decoder_is_content_deterministic_and_keeps_original_bytes(self):
        before = self.silk
        self.assertEqual(decode_silk(self.silk), decode_silk(self.silk))
        self.assertEqual(before, self.silk)
        self.assertTrue(voice_selftest()["ok"])


if __name__ == "__main__":
    unittest.main()
