"""Offline WXGF conversion with newly synthetic HEVC and bounded fixtures.

Uses the fixed bundled LGPL decoder with synthetic HEVC bytes; no system
FFmpeg, network, user media or live process. WXGF is length-framed Annex B
partitions, as documented by the public chatlog wxgf decoder.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
from pathlib import Path
import random
import sys
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

from PIL import Image

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
sys.path.insert(0, str(APP / "backend"))

import chat_image_conversion as conversion  # noqa: E402
import chat_media  # noqa: E402
from sns_snapshot import SnapshotCancelled  # noqa: E402


def encode_hevc(color=(10, 125, 35), *, size=(32, 24)):
    # Fixed 2026-11-09 synthetic single-frame encodes. Nonessential encoder
    # SEI removed; VPS/SPS/PPS/IDR remain. Tests need no codec Python wheel.
    samples = {
        ((10, 125, 35), (32, 24)): "AAAAAUABDAH//wFgAAADAJAAAAMAAAMAHpWYCQAAAAFCAQEBYAAAAwCQAAADAAADAB6gQhlllZqvK5oCAAADAAIAAAMAPBAAAAABRAHBc9CJAAABKAGvCGDy413/rRXyyfTLz2Na7A==",
        ((190, 30, 20), (32, 24)): "AAAAAUABDAH//wFgAAADAJAAAAMAAAMAHpWYCQAAAAFCAQEBYAAAAwCQAAADAAADAB6gQhlllZqvK5oCAAADAAIAAAMAPBAAAAABRAHBc9CJAAABKAGvCGDy413/sRH25SmW89jWuw==",
        ((255, 255, 255), (32, 24)): "AAAAAUABDAH//wFgAAADAJAAAAMAAAMAHpWYCQAAAAFCAQEBYAAAAwCQAAADAAADAB6gQhlllZqvK5oCAAADAAIAAAMAPBAAAAABRAHBc9CJAAABKAGvCGDxI9ZfW1jjBC4w",
        ((0, 0, 0), (32, 24)): "AAAAAUABDAH//wFgAAADAJAAAAMAAAMAHpWYCQAAAAFCAQEBYAAAAwCQAAADAAADAB6gQhlllZqvK5oCAAADAAIAAAMAPBAAAAABRAHBc9CJAAABKAGvCGDxI9f/YdbipvX1gA==",
        ((200, 20, 20), (16, 16)): "AAAAAUABDAH//wFgAAADAJAAAAMAAAMAHpWYCQAAAAFCAQEBYAAAAwCQAAADAAADAB6giEWWVmq8rmgIAAADAAgAAAMA8EAAAAABRAHBc9CJAAABKAGvCGDy413/s7n25SriwA==",
    }
    return base64.b64decode(samples[(color, size)])


def wxgf(*partitions, header_size=15):
    header = b"wxgf" + bytes([header_size]) + b"\x00" * (header_size - 5)
    return header + b"".join(len(part).to_bytes(4, "big") + part for part in partitions)


class WxgfConversionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.green = encode_hevc((10, 125, 35))
        cls.red = encode_hevc((190, 30, 20))
        cls.white = encode_hevc((255, 255, 255))
        cls.black = encode_hevc((0, 0, 0))

    def convert(self, payload):
        output = conversion.convert_wxgf(payload)
        image = Image.open(io.BytesIO(output))
        image.load()
        return output, image

    def error(self, payload, *, code=None, **kwargs):
        with self.assertRaises(conversion.ImageConversionError) as caught:
            conversion.convert_wxgf(payload, **kwargs)
        if code is not None:
            self.assertEqual(caught.exception.code, code)

    def test_real_bundled_hevc_single_partition_converts_to_valid_png(self):
        payload = wxgf(self.green)
        output, image = self.convert(payload)
        self.assertTrue(output.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual((image.format, image.size), ("PNG", (32, 24)))
        actual = image.convert("RGB").getpixel((1, 1))
        self.assertTrue(all(abs(a - b) < 8 for a, b in zip(actual, (10, 125, 35))), actual)

    def test_nonstandard_valid_header_size_is_respected(self):
        output, image = self.convert(wxgf(self.green, header_size=31))
        self.assertEqual(image.size, (32, 24))
        self.assertTrue(output.startswith(b"\x89PNG"))

    def test_five_byte_header_with_real_length_framed_hevc_is_accepted(self):
        payload = wxgf(self.green, header_size=5)
        output, image = self.convert(payload)
        self.assertEqual(image.size, (32, 24))
        self.assertTrue(output.startswith(b"\x89PNG"))

    def test_zero_search_offset_with_real_length_framed_hevc_is_accepted(self):
        # Public findDataPartition uses this byte as the search start, without
        # requiring it to follow the magic or to be at least 15.
        payload = bytearray(wxgf(self.green, header_size=5))
        payload[4] = 0
        output, image = self.convert(bytes(payload))
        self.assertEqual(image.size, (32, 24))
        self.assertTrue(output.startswith(b"\x89PNG"))

    def test_static_chooses_largest_partition_without_decoding_small_junk(self):
        small = b"\x00\x00\x00\x01\x40\x01\x00"
        payload = wxgf(small, self.green)
        output, image = self.convert(payload)
        self.assertEqual(image.size, (32, 24))
        self.assertEqual(image.format, "PNG")

    def test_real_mask_and_picture_partitions_create_transparent_gif(self):
        _, image = self.convert(wxgf(self.black, self.red))
        self.assertEqual((image.format, image.size), ("GIF", (32, 24)))
        self.assertEqual(image.convert("RGBA").getpixel((2, 2))[3], 0)

    def test_real_two_mask_image_pairs_create_two_frame_animation(self):
        _, image = self.convert(wxgf(self.white, self.green, self.white, self.red))
        self.assertEqual(image.format, "GIF")
        self.assertEqual(image.n_frames, 2)
        image.seek(0)
        first = image.convert("RGBA").getpixel((2, 2))
        image.seek(1)
        second = image.convert("RGBA").getpixel((2, 2))
        self.assertNotEqual(first[:3], second[:3])
        self.assertEqual(first[3], 255)
        self.assertEqual(second[3], 255)

    def test_original_wxgf_checksum_is_checked_before_derived_png(self):
        payload = wxgf(self.green)
        checksum = hashlib.md5(payload).hexdigest()
        decoded, reason, code = chat_media._decode_image(payload, expected_md5=checksum)
        self.assertIsNone(reason)
        self.assertIsNone(code)
        self.assertEqual(decoded[1], "png")
        self.assertNotEqual(hashlib.md5(decoded[0]).hexdigest(), checksum)

    def test_wrong_original_checksum_rejects_before_transcoding(self):
        with mock.patch.object(conversion, "convert_wxgf", side_effect=AssertionError("must not transcode mismatched source")):
            decoded, _, code = chat_media._decode_image(wxgf(self.green), expected_md5="0" * 32)
        self.assertIsNone(decoded)
        self.assertEqual(code, "media_identity_mismatch")

    def test_source_callback_receives_original_wxgf_and_no_derived_png(self):
        payload = wxgf(self.green)
        originals = []
        decoded, _, _ = chat_media._decode_image(payload, source_callback=originals.append)
        self.assertEqual(originals, [payload])
        self.assertTrue(decoded[0].startswith(b"\x89PNG"))

    def test_invalid_header_magic_offset_and_empty_partition_fail(self):
        for payload in (b"", b"notwxgf" + bytes(100), b"wxgf" + b"\x2d" + bytes(40),
                        b"wxgf" + b"\xff" + bytes(30), wxgf(b"")):
            with self.subTest(payload=payload[:12]):
                self.error(payload)

    def test_declared_partition_length_beyond_input_is_rejected(self):
        payload = b"wxgf\x0f" + bytes(10) + (100).to_bytes(4, "big") + b"\x00\x00\x00\x01abc"
        self.error(payload)

    def test_valid_framing_with_corrupt_hevc_has_safe_conversion_error(self):
        self.error(wxgf(b"\x00\x00\x00\x01\x40\x01not-a-picture"), code="image_conversion_failed")

    def test_odd_balanced_animation_partition_count_is_rejected(self):
        self.error(wxgf(self.white, self.green, self.red), code="image_conversion_failed")

    def test_mask_picture_dimension_mismatch_is_rejected(self):
        smaller = encode_hevc((200, 20, 20), size=(16, 16))
        self.error(wxgf(self.white, smaller), code="image_conversion_failed")

    def test_partition_budget_accepts_maximum_and_rejects_over_limit(self):
        part = b"\x00\x00\x00\x01\x40\x01x"
        maximum = wxgf(*([part] * conversion.MAX_PARTITIONS))
        self.assertEqual(len(conversion.wxgf_partitions(maximum)), conversion.MAX_PARTITIONS)
        with self.assertRaises(conversion.ImageConversionError) as caught:
            conversion.wxgf_partitions(wxgf(*([part] * (conversion.MAX_PARTITIONS + 1))))
        self.assertEqual(caught.exception.code, "image_conversion_limit")

    def test_input_byte_limit_rejects_before_codec_launch(self):
        with mock.patch.object(conversion, "MAX_BYTES", 64):
            self.error(wxgf(self.green))

    def test_cancellation_before_parse_propagates_without_conversion(self):
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(SnapshotCancelled):
            conversion.convert_wxgf(wxgf(self.green), cancel=cancel)

    def test_cancellation_after_frames_propagates_before_output(self):
        cancel = threading.Event()
        def decoded(*args):
            cancel.set()
            return [Image.new("RGB", (32, 24), "green")]
        with mock.patch.object(conversion, "_frames", side_effect=decoded):
            with self.assertRaises(SnapshotCancelled):
                conversion.convert_wxgf(wxgf(self.green), cancel=cancel)

    def test_missing_bundled_decoder_is_distinguished(self):
        with tempfile.TemporaryDirectory(prefix="missing-wxgf-decoder-synthetic-") as directory:
            self.error(wxgf(self.green), code="image_converter_unavailable", bundle_dir=directory)

    def test_no_pyav_dependency_is_needed(self):
        with mock.patch.dict(sys.modules, {"av": None}):
            _, image = self.convert(wxgf(self.green))
        self.assertEqual(image.size, (32, 24))

    def test_process_launch_failure_is_distinguished(self):
        with mock.patch.object(conversion.subprocess, "Popen", side_effect=OSError):
            self.error(wxgf(self.green), code="image_converter_unavailable")

    def test_output_byte_limit_rejects_large_derived_output(self):
        rng = random.Random(23)
        image = Image.frombytes("RGB", (64, 64), rng.randbytes(64 * 64 * 3))
        tiny = wxgf(b"\x00\x00\x00\x01\x40\x01x")
        with mock.patch.object(conversion, "MAX_BYTES", 1000), mock.patch.object(conversion, "_frames", return_value=[image]):
            self.error(tiny, code="image_conversion_limit")

    def test_static_multiple_decoded_frames_is_rejected(self):
        frames = [Image.new("RGB", (16, 16)) for _ in range(2)]
        with mock.patch.object(conversion, "_frames", return_value=frames):
            self.error(wxgf(self.green), code="image_conversion_failed")

    def test_animation_total_pixel_limit_is_bounded(self):
        frames = [Image.new("RGB", (32, 24))]
        with mock.patch.object(conversion, "MAX_TOTAL_PIXELS", 1000), mock.patch.object(conversion, "_frames", return_value=frames):
            self.error(wxgf(self.white, self.green), code="image_conversion_limit")

    def test_no_path_ffmpeg_or_numpy_is_needed_for_real_conversion(self):
        with mock.patch.dict("os.environ", {"PATH": ""}), mock.patch.dict(sys.modules, {"numpy": None}):
            _, image = self.convert(wxgf(self.green))
        self.assertEqual(image.size, (32, 24))


class DecodedFrameBoundsTests(unittest.TestCase):
    def frames(self, dimensions):
        pictures = []
        for width, height in dimensions:
            stream = io.BytesIO()
            Image.new("RGB", (width, height)).save(stream, format="PNG")
            pictures.append(stream.getvalue())
        return b"".join(pictures)

    def test_per_frame_pixel_limit_precedes_pillow_allocation(self):
        data = self.frames([(11, 10)])
        with mock.patch.object(conversion, "MAX_PIXELS", 100), \
                mock.patch.object(Image, "open", side_effect=AssertionError("must reject before decode")):
            with self.assertRaises(conversion.ImageConversionError) as caught:
                conversion._png_frames(data, None)
        self.assertEqual(caught.exception.code, "image_conversion_limit")

    def test_frame_count_limit_precedes_excess_frame_allocation(self):
        data = self.frames([(10, 10)] * 3)
        with mock.patch.object(conversion, "MAX_FRAMES", 2):
            with self.assertRaises(conversion.ImageConversionError) as caught:
                conversion._png_frames(data, None)
        self.assertEqual(caught.exception.code, "image_conversion_limit")

    def test_total_frame_pixel_limit_precedes_excess_allocation(self):
        data = self.frames([(10, 10)] * 2)
        with mock.patch.object(conversion, "MAX_TOTAL_PIXELS", 150):
            with self.assertRaises(conversion.ImageConversionError) as caught:
                conversion._png_frames(data, None)
        self.assertEqual(caught.exception.code, "image_conversion_limit")

    def test_truncated_png_stream_and_invalid_chunk_length_are_rejected(self):
        payload = self.frames([(10, 10)])
        invalid = bytearray(payload)
        invalid[8:12] = (len(payload) + 1).to_bytes(4, "big")
        for data in (b"", payload[:32], payload[:-2], bytes(invalid), payload + b"trailing"):
            with self.subTest(length=len(data)):
                with self.assertRaises(conversion.ImageConversionError):
                    conversion._png_frames(data, None)


class CodecProcessLifetimeTests(unittest.TestCase):
    def process(self):
        process = mock.Mock(returncode=0)
        process.poll.return_value = None
        process.stdin.closed = False
        return process

    def run_frames(self, process, **patches):
        decoder = APP / "resources" / "image" / "runtime" / "ffmpeg.exe"
        with mock.patch.object(conversion.subprocess, "Popen", return_value=process) as launch, \
                mock.patch.multiple(conversion, **patches):
            conversion._frames(decoder, b"synthetic-hevc", None)
        return launch

    def test_active_decode_cancel_kills_waits_and_closes_the_owned_process(self):
        process, cancel = self.process(), threading.Event()
        def cancelled(**kwargs):
            cancel.set()
            raise subprocess.TimeoutExpired("synthetic codec", .1)
        process.communicate.side_effect = cancelled
        with mock.patch.object(conversion.subprocess, "Popen", return_value=process):
            with self.assertRaises(SnapshotCancelled):
                conversion._frames(APP / "synthetic-ffmpeg.exe", b"synthetic", cancel)
        process.kill.assert_called_once()
        process.wait.assert_called_once_with(timeout=5)
        process.stdin.close.assert_called_once()

    def test_decode_timeout_kills_and_waits_for_process(self):
        process = self.process()
        process.communicate.side_effect = subprocess.TimeoutExpired("synthetic codec", .1)
        with self.assertRaises(conversion.ImageConversionError) as caught:
            self.run_frames(process, MAX_DECODE_SECONDS=-1)
        self.assertEqual(caught.exception.code, "image_conversion_limit")
        process.kill.assert_called_once()
        process.wait.assert_called_once_with(timeout=5)

    def test_output_limit_rejects_before_reading_or_decoding_frames(self):
        process = self.process()
        def launch(command, **kwargs):
            kwargs["stdout"].write(b"x" * 65)
            return process
        with mock.patch.object(conversion, "MAX_BYTES", 64), \
                mock.patch.object(conversion.subprocess, "Popen", side_effect=launch), \
                mock.patch.object(conversion, "_png_frames", side_effect=AssertionError("must bound output first")):
            with self.assertRaises(conversion.ImageConversionError) as caught:
                conversion._frames(APP / "synthetic-ffmpeg.exe", b"synthetic", None)
        self.assertEqual(caught.exception.code, "image_conversion_limit")
        process.kill.assert_called_once()

    def test_command_is_hidden_single_thread_and_uses_only_hevc_pipe_input(self):
        process = self.process()
        picture = io.BytesIO()
        Image.new("RGB", (2, 2)).save(picture, "PNG")
        def launch(command, **kwargs):
            kwargs["stdout"].write(picture.getvalue())
            return process
        with mock.patch.object(conversion.subprocess, "Popen", side_effect=launch) as opened:
            decoded = conversion._frames(APP / "synthetic-ffmpeg.exe", b"synthetic", None)
        self.assertEqual(decoded[0].size, (2, 2))
        command = opened.call_args.args[0]
        self.assertEqual(command[command.index("-protocol_whitelist") + 1], "pipe")
        self.assertEqual(command[command.index("-i") + 1], "pipe:0")
        self.assertEqual(command[-1], "pipe:1")
        self.assertEqual(command[command.index("-max_pixels") + 1], str(conversion.MAX_PIXELS))
        self.assertEqual(command[command.index("-frames:v") + 1], str(conversion.MAX_FRAMES + 1))
        self.assertEqual(opened.call_args.kwargs["creationflags"], getattr(subprocess, "CREATE_NO_WINDOW", 0))


class CodecIntegrityTests(unittest.TestCase):
    def test_tampered_decoder_is_rejected_before_launch(self):
        with tempfile.TemporaryDirectory(prefix="tampered-codec-synthetic-") as directory:
            root = Path(directory)
            codec = root / "resources" / "image" / "runtime" / "ffmpeg.exe"
            codec.parent.mkdir(parents=True)
            codec.write_bytes(b"synthetic modified executable")
            (root / "resources" / "resource-manifest.json").write_text(json.dumps({"files": [
                {"path": conversion.CODEC_RESOURCE, "sha256": "0" * 64}]}), encoding="utf-8")
            with mock.patch.object(conversion.subprocess, "Popen", side_effect=AssertionError("must not launch")):
                with self.assertRaises(conversion.ImageConversionError) as caught:
                    conversion.convert_wxgf(wxgf(encode_hevc()), bundle_dir=root)
            self.assertEqual(caught.exception.code, "image_converter_unavailable")

    def test_single_bundled_executable_can_be_validated_without_a_codec_wheel(self):
        with tempfile.TemporaryDirectory(prefix="single-codec-synthetic-") as directory:
            root = Path(directory)
            codec = root / "resources" / "image" / "runtime" / "ffmpeg.exe"
            codec.parent.mkdir(parents=True)
            payload = b"synthetic single-file codec"
            codec.write_bytes(payload)
            (root / "resources" / "resource-manifest.json").write_text(json.dumps({"files": [
                {"path": conversion.CODEC_RESOURCE, "sha256": hashlib.sha256(payload).hexdigest()}]}), encoding="utf-8")
            self.assertEqual(conversion._codec_path(root), codec)
            codec.write_bytes(b"synthetic changed codec")
            with self.assertRaises(conversion.ImageConversionError):
                conversion._codec_path(root)


if __name__ == "__main__":
    unittest.main()
