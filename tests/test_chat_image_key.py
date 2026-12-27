"""Windows image-key tests use fake APIs and synthetic memory exclusively."""
from __future__ import annotations

import ctypes as ct
import hashlib
import io
import json
from pathlib import Path
import struct
import sys
import threading
import unittest
from unittest import mock

from PIL import Image

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
sys.path.insert(0, str(APP / "backend"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import chat_image_key as image_key  # noqa: E402
import chat_media  # noqa: E402
from sns_snapshot import MBI, SnapshotCancelled  # noqa: E402
from test_chat_media_recovery import v2_container  # noqa: E402


KEY_A = b"synthetic-key-16"
KEY_B = b"other-key-000000"
# Newly generated fixtures; these are alphanumeric shapes, not account keys.
INLINE_KEY = b"Ab12Cd34Ef56Gh78"
INLINE_TOKEN = INLINE_KEY + b"Z9" * 8
PID = 7613
BASE = 0x20000
KEY_POINTER = 0x9000000


def image_payload(*, key=KEY_A, format="PNG", xor_tail=None):
    stream = io.BytesIO()
    Image.new("RGB", (24, 16), (40, 90, 60)).save(stream, format=format)
    if xor_tail is None:
        xor_tail = 2 if format == "JPEG" else 0
    return v2_container(stream.getvalue(), key=key, xor_tail=xor_tail)


def key_object(pointer=KEY_POINTER, length=32, capacity=47):
    return struct.pack("<QQQQ", pointer, 0, length, capacity)


class FakeMemoryAPI:
    """No native calls: every pointer is resolved against these owned bytes."""
    def __init__(self):
        self.regions = []
        self.keys = {}
        self.open_calls, self.query_calls, self.read_calls, self.closed = [], [], [], []
        self.handle = 12345
        self.read_overrides = {}
        self.read_error = None
        self.on_read = None
        self.close_return = True

    def region(self, data, *, base=BASE, state=0x1000, kind=0x20000, protect=0x04):
        self.regions.append({"base": base, "data": bytes(data), "state": state, "kind": kind, "protect": protect})
        self.regions.sort(key=lambda r: r["base"])

    def OpenProcess(self, rights, inherit, pid):
        self.open_calls.append((rights, inherit, pid))
        return self.handle

    def VirtualQueryEx(self, handle, address, output, size):
        self.query_calls.append((handle, address.value or 0))
        for region in self.regions:
            if region["base"] + len(region["data"]) > (address.value or 0):
                value = ct.cast(output, ct.POINTER(MBI)).contents
                value.base = region["base"]
                value.size = len(region["data"])
                value.state, value.kind, value.protect = region["state"], region["kind"], region["protect"]
                return size
        return 0

    def ReadProcessMemory(self, handle, address, output, amount, count):
        pointer = address.value
        self.read_calls.append((handle, pointer, amount))
        if self.read_error is not None:
            raise self.read_error
        if self.on_read is not None:
            self.on_read(pointer, amount)
        success = True
        if pointer in self.read_overrides:
            data, success = self.read_overrides[pointer]
        elif pointer in self.keys:
            data = self.keys[pointer][:amount]
        else:
            data = b""
            for region in self.regions:
                offset = pointer - region["base"]
                if 0 <= offset < len(region["data"]):
                    data = region["data"][offset:offset + amount]
                    break
        data = data[:amount]
        if data:
            ct.memmove(output, data, len(data))
        ct.cast(count, ct.POINTER(ct.c_size_t)).contents.value = len(data)
        return success

    def CloseHandle(self, handle):
        self.closed.append(handle)
        return self.close_return


class ImageKeyScanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.png = image_payload()
        cls.jpeg = image_payload(format="JPEG")

    def setUp(self):
        self.api = FakeMemoryAPI()
        self.factory = mock.patch.object(image_key, "windows_api", return_value=self.api).start()
        self.addCleanup(mock.patch.stopall)
        # Fails immediately if a future implementation bypasses the fake API.
        mock.patch("ctypes.WinDLL", side_effect=AssertionError("No real Windows library in this test")).start()

    def valid_memory(self, *, pointer=KEY_POINTER, key=KEY_A):
        self.api.region(b"x" * 24 + key_object(pointer) + b"x" * 64)
        self.api.keys[pointer] = key + b"synthetic-pad-16"

    def test_selected_pid_and_read_only_rights_are_used_and_handle_closed(self):
        self.valid_memory()
        self.assertEqual(image_key.find_image_key(PID, self.png), KEY_A)
        self.assertEqual(self.api.open_calls, [(0x0400 | 0x0010, False, PID)])
        self.assertEqual(self.api.closed, [self.api.handle])
        self.assertTrue(all(handle == self.api.handle for handle, *_ in self.api.read_calls))

    def test_public_pointer_length32_capacity47_pattern_is_required(self):
        self.api.region(b"x" * 24 + key_object(length=31) + key_object(capacity=48) + b"x" * 64)
        self.api.keys[KEY_POINTER] = KEY_A + bytes(16)
        self.assertIsNone(image_key.find_image_key(PID, self.png))
        self.assertFalse(any(pointer == KEY_POINTER for _, pointer, _ in self.api.read_calls))

    def test_pattern_spanning_real_four_mib_block_boundary_is_found(self):
        data = bytearray(b"x" * (image_key.CHUNK_BYTES + 128))
        offset = image_key.CHUNK_BYTES - 15
        data[offset:offset + 32] = key_object()
        self.api.region(data)
        self.api.keys[KEY_POINTER] = KEY_A + bytes(16)
        self.assertEqual(image_key.find_image_key(PID, self.png), KEY_A)
        self.assertTrue(any(pointer == BASE + image_key.CHUNK_BYTES for _, pointer, _ in self.api.read_calls))

    def test_wrong_key_candidate_is_checked_before_correct_key(self):
        wrong_pointer = KEY_POINTER + 4096
        self.api.region(b"x" * 24 + key_object() + b"x" * 24 + key_object(wrong_pointer) + b"x" * 24)
        self.api.keys[KEY_POINTER] = KEY_A + bytes(16)
        self.api.keys[wrong_pointer] = KEY_B + bytes(16)
        self.assertEqual(image_key.find_image_key(PID, self.png), KEY_A)
        reads = [pointer for _, pointer, amount in self.api.read_calls if amount == 32]
        self.assertEqual(reads, [wrong_pointer, KEY_POINTER])

    def test_contiguous_ascii32_material_is_found_without_pointer_layout(self):
        self.api.region(b"\0" + INLINE_TOKEN + b"\0")
        self.assertEqual(image_key.find_image_key(PID, image_payload(key=INLINE_KEY)), INLINE_KEY)
        self.assertEqual(len(self.api.read_calls), 1)
        self.assertEqual(self.api.open_calls, [(0x0400 | 0x0010, False, PID)])

    def test_contiguous_utf16le32_material_is_found_without_pointer_layout(self):
        self.api.region(b"\0\0" + INLINE_TOKEN.decode().encode("utf-16le") + b"\0\0")
        self.assertEqual(image_key.find_image_key(PID, image_payload(key=INLINE_KEY)), INLINE_KEY)
        self.assertEqual(len(self.api.read_calls), 1)

    def test_complete_inline_object_at_owned_region_edges_is_valid(self):
        for data in (INLINE_TOKEN, INLINE_TOKEN.decode().encode("utf-16le")):
            with self.subTest(length=len(data)):
                self.api.regions = []
                self.api.region(data)
                self.assertEqual(image_key.find_image_key(PID, image_payload(key=INLINE_KEY)), INLINE_KEY)

    def test_ascii31_and_ascii33_are_not_sliced_into_key_candidates(self):
        payload = image_payload(key=INLINE_KEY)
        for length in (31, 33, 96):
            with self.subTest(length=length):
                self.api.regions = []
                self.api.region(b"\0" + INLINE_KEY + b"Z" * (length - 16) + b"\0")
                self.assertIsNone(image_key.find_image_key(PID, payload))

    def test_utf16le33_is_not_sliced_into_key_candidate(self):
        self.api.region(b"\0\0" + (INLINE_TOKEN + b"Z").decode().encode("utf-16le") + b"\0\0")
        self.assertIsNone(image_key.find_image_key(PID, image_payload(key=INLINE_KEY)))

    def test_ascii_and_utf16le_keys_crossing_chunk_boundary_are_found(self):
        for token, offset in ((INLINE_TOKEN, 115), (INLINE_TOKEN.decode().encode("utf-16le"), 91)):
            with self.subTest(length=len(token)):
                self.api.regions, self.api.read_calls = [], []
                data = bytearray(384)
                data[offset:offset + len(token)] = token
                self.api.region(data)
                with mock.patch.object(image_key, "CHUNK_BYTES", 128):
                    self.assertEqual(image_key.find_image_key(PID, image_payload(key=INLINE_KEY)), INLINE_KEY)
                self.assertEqual([pointer for _, pointer, _ in self.api.read_calls], [BASE, BASE + 128])

    def test_unknown_next_chunk_does_not_supply_false_ascii_boundary(self):
        data = bytearray(384)
        data[96:129] = INLINE_TOKEN + b"Z"
        self.api.region(data)
        with mock.patch.object(image_key, "CHUNK_BYTES", 128):
            self.assertIsNone(image_key.find_image_key(PID, image_payload(key=INLINE_KEY)))

    def test_unknown_next_chunk_does_not_supply_false_utf16_boundary(self):
        data = bytearray(384)
        token = (INLINE_TOKEN + b"Z").decode().encode("utf-16le")
        data[64:64 + len(token)] = token
        self.api.region(data)
        with mock.patch.object(image_key, "CHUNK_BYTES", 128):
            self.assertIsNone(image_key.find_image_key(PID, image_payload(key=INLINE_KEY)))

    def test_partial_read_does_not_join_inline_key_across_gap(self):
        self.api.region(bytes(384))
        self.api.read_overrides[BASE] = (bytes(64) + INLINE_TOKEN[:20], False)
        self.api.read_overrides[BASE + 128] = (INLINE_TOKEN[20:] + bytes(116), True)
        with mock.patch.object(image_key, "CHUNK_BYTES", 128):
            self.assertIsNone(image_key.find_image_key(PID, image_payload(key=INLINE_KEY)))

    def test_pointer_and_inline_candidates_share_one_validation_budget(self):
        self.api.region(b"\0" + INLINE_TOKEN + b"\0" + key_object() + b"\0")
        self.api.keys[KEY_POINTER] = KEY_B + bytes(16)
        diagnostics = []
        with mock.patch.object(image_key, "MAX_KEY_CANDIDATES", 1):
            self.assertIsNone(image_key.find_image_key(PID, image_payload(key=INLINE_KEY), diagnostic=diagnostics.append))
        self.assertEqual(sum(amount == 32 for _, _, amount in self.api.read_calls), 1)
        self.assertEqual(diagnostics[-1]["error_code"], "image_key_scan_limit")

    def test_duplicate_inline_key_material_is_validated_only_once(self):
        self.api.region(b"\0" + INLINE_TOKEN + b"\0" + INLINE_KEY + b"Y8" * 8 + b"\0")
        with mock.patch.object(image_key, "_valid_candidate", return_value=False) as verify:
            self.assertIsNone(image_key.find_image_key(PID, self.png))
        verify.assert_called_once_with(self.png, INLINE_KEY)

    def test_pointer_reads_are_included_in_total_byte_budget(self):
        self.valid_memory()
        budget = len(self.api.regions[0]["data"]) + 31
        diagnostics = []
        with mock.patch.object(image_key, "MAX_SCAN_BYTES", budget):
            self.assertIsNone(image_key.find_image_key(PID, self.png, diagnostic=diagnostics.append))
        self.assertLessEqual(sum(amount for _, _, amount in self.api.read_calls), budget)
        self.assertFalse(any(pointer == KEY_POINTER for _, pointer, _ in self.api.read_calls))
        self.assertEqual(diagnostics[-1]["error_code"], "image_key_scan_limit")

    def test_unreadable_region_queries_are_also_bounded(self):
        for index in range(4):
            self.api.region(bytes(32), base=BASE + index * 4096, state=0x2000)
        diagnostics = []
        with mock.patch.object(image_key, "MAX_REGIONS", 2):
            self.assertIsNone(image_key.find_image_key(PID, self.png, diagnostic=diagnostics.append))
        self.assertEqual(len(self.api.query_calls), 2)
        self.assertFalse(self.api.read_calls)
        self.assertEqual(diagnostics[-1]["error_code"], "image_key_scan_limit")

    def test_v2_jpeg_is_completely_decoded_before_key_return(self):
        self.valid_memory()
        self.assertEqual(image_key.find_image_key(PID, self.jpeg), KEY_A)
        decoded, _, _ = chat_media._decode_image(self.jpeg, image_key=KEY_A)
        self.assertEqual(decoded[1], "jpeg")

    def test_v2_png_signature_without_valid_full_image_rejects_candidate(self):
        malformed = v2_container(b"\x89PNG\r\n\x1a\n" + b"invalid-image-body" * 4)
        self.valid_memory()
        self.assertIsNone(image_key.find_image_key(PID, malformed))

    def test_valid_webp_aes_is_not_rejected_because_xor_tail_is_unknown(self):
        payload = image_payload(format="WEBP", xor_tail=2)
        self.valid_memory()
        self.assertEqual(image_key.find_image_key(PID, payload), KEY_A)
        decoded, _, _ = chat_media._decode_image(payload, image_key=KEY_A, xor_key=0x5A)
        self.assertIsNotNone(decoded)
        checksum = hashlib.md5(decoded[0]).hexdigest()
        # Pillow tolerates some corrupted WebP tail bits. Resource identity,
        # rather than decoder success alone, is required for an original.
        decoded, _, _ = chat_media._decode_image(payload, image_key=KEY_A, xor_key=0x00,
                                                expected_md5=checksum)
        self.assertIsNone(decoded, "An AES candidate does not bypass full-media validation")

    def test_generic_riff_wave_is_not_accepted_as_webp_key_probe(self):
        plain = b"RIFF" + (56).to_bytes(4, "little") + b"WAVEfmt " + bytes(48)
        self.valid_memory()
        self.assertIsNone(image_key.find_image_key(PID, v2_container(plain, xor_tail=2)))

    def test_webp_riff_length_must_match_bounded_decoded_container(self):
        stream = io.BytesIO()
        Image.new("RGB", (24, 16), (40, 90, 60)).save(stream, format="WEBP")
        plain = bytearray(stream.getvalue())
        plain[4:8] = (99999).to_bytes(4, "little")
        self.valid_memory()
        self.assertIsNone(image_key.find_image_key(PID, v2_container(bytes(plain), xor_tail=2)))

    def test_valid_magic_with_invalid_aes_padding_rejects_candidate(self):
        payload = bytearray(image_payload(format="WEBP", xor_tail=2))
        payload[31] ^= 1
        self.valid_memory()
        self.assertIsNone(image_key.find_image_key(PID, bytes(payload)))

    def test_declared_aes_length_must_agree_with_pkcs7_padding(self):
        payload = bytearray(image_payload(format="WEBP", xor_tail=2))
        payload[6:10] = (17).to_bytes(4, "little")
        self.valid_memory()
        self.assertIsNone(image_key.find_image_key(PID, bytes(payload)))

    def test_wxgf_prefix_candidate_still_requires_export_body_conversion(self):
        plain = b"wxgf\x0f" + bytes(10) + b"not-a-valid-container" * 4
        payload = v2_container(plain)
        self.valid_memory()
        self.assertEqual(image_key.find_image_key(PID, payload), KEY_A)
        decoded, _, code = chat_media._decode_image(payload, image_key=KEY_A)
        self.assertIsNone(decoded)
        self.assertEqual(code, "image_conversion_failed")

    def test_wxgf_impossible_header_offset_rejects_candidate(self):
        malformed = v2_container(b"wxgf\xff" + bytes(70))
        self.valid_memory()
        self.assertIsNone(image_key.find_image_key(PID, malformed))

    def test_wxgf_zero_and_five_search_offsets_are_valid_candidates(self):
        self.valid_memory()
        for offset in (0, 5):
            with self.subTest(offset=offset):
                payload = v2_container(b"wxgf" + bytes([offset]) + bytes(70))
                self.assertEqual(image_key.find_image_key(PID, payload), KEY_A)

    def test_guard_noaccess_uncommitted_and_nonprivate_regions_are_skipped(self):
        for settings in ({"protect": 0x104}, {"protect": 0x01}, {"state": 0x2000},
                         {"kind": 0x1000000}, {"kind": 0x40000}, {"protect": 0x10}):
            with self.subTest(settings=settings):
                self.api.regions, self.api.read_calls = [], []
                self.api.region(b"x" * 24 + key_object() + b"x" * 64, **settings)
                self.api.keys[KEY_POINTER] = KEY_A + bytes(16)
                self.assertIsNone(image_key.find_image_key(PID, self.png))
                self.assertFalse(self.api.read_calls)

    def test_readable_private_readonly_region_is_scanned(self):
        self.api.region(b"x" * 24 + key_object() + b"x" * 64, protect=0x02)
        self.api.keys[KEY_POINTER] = KEY_A + bytes(16)
        self.assertEqual(image_key.find_image_key(PID, self.png), KEY_A)

    def test_partial_read_cannot_join_pattern_across_unread_gap(self):
        prefix = key_object()[:20]
        suffix = key_object()[20:]
        self.api.region(b"x" * 256)
        self.api.read_overrides[BASE] = (b"x" * 60 + prefix, False)
        self.api.read_overrides[BASE + 128] = (suffix + b"x" * (128 - len(suffix)), True)
        self.api.keys[KEY_POINTER] = KEY_A + bytes(16)
        with mock.patch.object(image_key, "CHUNK_BYTES", 128):
            self.assertIsNone(image_key.find_image_key(PID, self.png))
        self.assertFalse(any(pointer == KEY_POINTER for _, pointer, _ in self.api.read_calls))

    def test_zero_read_clears_overlap_before_next_block(self):
        self.api.region(b"x" * 384)
        self.api.read_overrides[BASE] = (b"x" * 108 + key_object()[:20], True)
        self.api.read_overrides[BASE + 128] = (b"", False)
        self.api.read_overrides[BASE + 256] = (key_object()[20:] + b"x" * 116, True)
        self.api.keys[KEY_POINTER] = KEY_A + bytes(16)
        with mock.patch.object(image_key, "CHUNK_BYTES", 128):
            self.assertIsNone(image_key.find_image_key(PID, self.png))

    def test_partial_candidate32byte_read_is_not_accepted(self):
        self.valid_memory()
        self.api.keys[KEY_POINTER] = KEY_A
        self.assertIsNone(image_key.find_image_key(PID, self.png))

    def test_duplicate_pointer_is_read_only_once(self):
        self.api.region(b"x" * 24 + key_object() * 5 + b"x" * 64)
        self.api.keys[KEY_POINTER] = KEY_B + bytes(16)
        self.assertIsNone(image_key.find_image_key(PID, self.png))
        self.assertEqual(sum(pointer == KEY_POINTER for _, pointer, _ in self.api.read_calls), 1)

    def test_invalid_low_and_high_key_pointers_are_not_read(self):
        self.api.region(b"x" * 24 + key_object(1) + key_object(0x7FFFFFFFFFFF) + b"x" * 64)
        self.assertIsNone(image_key.find_image_key(PID, self.png))
        self.assertEqual(len(self.api.read_calls), 1)

    def test_openprocess_failure_does_not_close_null_handle(self):
        self.api.handle = 0
        diagnostics = []
        with self.assertRaises(OSError):
            image_key.find_image_key(PID, self.png, diagnostic=diagnostics.append)
        self.assertFalse(self.api.closed)
        self.assertEqual(diagnostics[-1]["error_code"], "image_key_process_unreadable")

    def test_zero_byte_memory_reads_have_specific_unreadable_diagnostic(self):
        self.valid_memory()
        self.api.read_overrides[BASE] = (b"", False)
        diagnostics = []
        self.assertIsNone(image_key.find_image_key(PID, self.png, diagnostic=diagnostics.append))
        self.assertEqual(diagnostics[-1]["error_code"], "image_key_process_unreadable")

    def test_completed_scan_without_valid_key_has_nonresident_diagnostic(self):
        self.api.region(bytes(128))
        diagnostics = []
        self.assertIsNone(image_key.find_image_key(PID, self.png, diagnostic=diagnostics.append))
        self.assertEqual(diagnostics[-1]["error_code"], "image_key_not_resident")
        encoded = json.dumps(diagnostics)
        self.assertNotIn(str(PID), encoded)
        self.assertNotIn(str(BASE), encoded)
        self.assertNotIn(KEY_A.decode(), encoded)

    def test_failed_full_pointer_read_is_not_accepted(self):
        self.valid_memory()
        self.api.read_overrides[KEY_POINTER] = (KEY_A + bytes(16), False)
        self.assertIsNone(image_key.find_image_key(PID, self.png))

    def test_read_failure_closes_handle(self):
        self.valid_memory()
        self.api.read_error = OSError("synthetic read failure")
        with self.assertRaises(OSError):
            image_key.find_image_key(PID, self.png)
        self.assertEqual(self.api.closed, [self.api.handle])

    def test_closehandle_false_return_still_invokes_owned_handle_cleanup(self):
        self.valid_memory()
        self.api.close_return = False
        self.assertEqual(image_key.find_image_key(PID, self.png), KEY_A)
        self.assertEqual(self.api.closed, [self.api.handle])

    def test_cancellation_during_memory_read_closes_handle(self):
        self.valid_memory()
        cancel = threading.Event()
        self.api.on_read = lambda pointer, amount: cancel.set()
        with self.assertRaises(SnapshotCancelled):
            image_key.find_image_key(PID, self.png, cancel=cancel)
        self.assertEqual(self.api.closed, [self.api.handle])

    def test_preexisting_cancellation_never_opens_process(self):
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(SnapshotCancelled):
            image_key.find_image_key(PID, self.png, cancel=cancel)
        self.factory.assert_not_called()
        self.assertFalse(self.api.open_calls)

    def test_invalid_pid_or_v2_payload_never_opens_process(self):
        for pid, payload in ((True, self.png), (0, self.png), (-1, self.png), (2**32, self.png),
                             ("7613", self.png), (PID, b"not-v2"), (PID, self.png[:30])):
            with self.subTest(pid=pid, size=len(payload)):
                self.assertIsNone(image_key.find_image_key(pid, payload))
        self.factory.assert_not_called()

    def test_scan_byte_limit_bounds_read_and_closes_handle(self):
        self.api.region(b"x" * 128 + key_object() + b"x" * 128)
        self.api.keys[KEY_POINTER] = KEY_A + bytes(16)
        with mock.patch.object(image_key, "MAX_SCAN_BYTES", 64):
            self.assertIsNone(image_key.find_image_key(PID, self.png))
        self.assertEqual(self.api.read_calls, [(self.api.handle, BASE, 64)])
        self.assertEqual(self.api.closed, [self.api.handle])

    def test_key_candidate_limit_stops_without_unbounded_pointer_reads(self):
        self.api.region(b"x" * 24 + key_object(KEY_POINTER) + key_object(KEY_POINTER + 4096) + b"x" * 24)
        self.api.keys[KEY_POINTER] = self.api.keys[KEY_POINTER + 4096] = KEY_B + bytes(16)
        with mock.patch.object(image_key, "MAX_KEY_CANDIDATES", 1):
            self.assertIsNone(image_key.find_image_key(PID, self.png))
        self.assertEqual(sum(amount == 32 for _, _, amount in self.api.read_calls), 1)

    def test_time_limit_closes_process_before_scanning(self):
        self.valid_memory()
        with mock.patch.object(image_key.time, "monotonic", side_effect=[0, 31]):
            self.assertIsNone(image_key.find_image_key(PID, self.png))
        self.assertFalse(self.api.read_calls)
        self.assertEqual(self.api.closed, [self.api.handle])

    def test_progress_never_exposes_addresses_keys_or_memory(self):
        self.valid_memory()
        progress = []
        self.assertEqual(image_key.find_image_key(PID, self.png, progress=progress.append), KEY_A)
        self.assertTrue(progress)
        allowed = {"phase", "stage", "unit", "detail", "completed", "total"}
        self.assertTrue(all(set(item) == allowed for item in progress))
        output = json.dumps(progress)
        for secret in (KEY_A.decode(), KEY_A.hex(), str(KEY_POINTER), hex(KEY_POINTER), str(BASE)):
            self.assertNotIn(secret, output)


class ValidatedProviderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.payload_a = image_payload()
        cls.payload_b = image_payload(key=KEY_B)

    def setUp(self):
        mock.patch("ctypes.WinDLL", side_effect=AssertionError("No real process access")).start()
        mock.patch.object(image_key, "windows_api", side_effect=AssertionError("Provider must use mocked scan")).start()
        self.addCleanup(mock.patch.stopall)

    def test_valid_cached_key_avoids_second_scan_and_remains_bound(self):
        binding = mock.Mock()
        provider = image_key.ValidatedImageKeyProvider(PID, binding_check=binding)
        with mock.patch.object(image_key, "find_image_key", return_value=KEY_A) as scan:
            self.assertEqual(provider(self.payload_a), KEY_A)
            self.assertEqual(provider(self.payload_a), KEY_A)
        self.assertEqual(scan.call_count, 1)
        self.assertEqual(scan.call_args.args[:2], (PID, self.payload_a))
        self.assertEqual(binding.call_count, 3)

    def test_two_different_verified_keys_are_cached_in_ram(self):
        provider = image_key.ValidatedImageKeyProvider(PID)
        with mock.patch.object(image_key, "find_image_key", side_effect=[KEY_A, KEY_B]) as scan:
            self.assertEqual(provider(self.payload_a), KEY_A)
            self.assertEqual(provider(self.payload_b), KEY_B)
            self.assertEqual(provider(self.payload_a), KEY_A)
            self.assertEqual(provider(self.payload_b), KEY_B)
        self.assertEqual(scan.call_count, 2)

    def test_no_key_is_scanned_at_most_twice(self):
        provider = image_key.ValidatedImageKeyProvider(PID)
        with mock.patch.object(image_key, "find_image_key", return_value=None) as scan:
            for _ in range(5):
                self.assertIsNone(provider(self.payload_a))
        self.assertEqual(scan.call_count, 2)

    def test_clear_erases_ram_keys_without_resetting_two_scan_budget(self):
        provider = image_key.ValidatedImageKeyProvider(PID)
        with mock.patch.object(image_key, "find_image_key", side_effect=[KEY_A, KEY_A]) as scan:
            self.assertEqual(provider(self.payload_a), KEY_A)
            provider.clear()
            self.assertFalse(provider._keys)
            self.assertEqual(provider(self.payload_a), KEY_A)
            provider.clear()
            self.assertIsNone(provider(self.payload_a))
        self.assertEqual(scan.call_count, 2)

    def test_repr_never_exposes_cached_key_or_pid(self):
        provider = image_key.ValidatedImageKeyProvider(PID)
        with mock.patch.object(image_key, "find_image_key", return_value=KEY_A):
            provider(self.payload_a)
        self.assertEqual(repr(provider), "<ValidatedImageKeyProvider>")
        self.assertNotIn(KEY_A.decode(), repr(provider))
        self.assertNotIn(str(PID), repr(provider))

    def test_provider_progress_and_cancel_are_forwarded_to_bound_scan(self):
        progress, cancel = mock.Mock(), threading.Event()
        provider = image_key.ValidatedImageKeyProvider(PID, progress=progress)
        with mock.patch.object(image_key, "find_image_key", return_value=KEY_A) as scan:
            provider(self.payload_a, cancel=cancel)
        self.assertEqual(scan.call_args.kwargs, {"cancel": cancel, "progress": progress,
                         "diagnostic": provider._diagnostic})

    def test_unverified_scanner_result_never_poison_provider_cache(self):
        provider = image_key.ValidatedImageKeyProvider(PID)
        with mock.patch.object(image_key, "find_image_key", return_value=KEY_B):
            self.assertIsNone(provider(self.payload_a))
        self.assertFalse(provider._keys)
        self.assertEqual(provider.last_error_code, "image_key_not_resident")

    def test_provider_reports_scan_diagnostics_and_resets_on_success(self):
        provider = image_key.ValidatedImageKeyProvider(PID)
        def scan(pid, payload, **kwargs):
            kwargs["diagnostic"]({"error_code": "image_key_process_unreadable", "reason": "合成进程不可读"})
            return None
        with mock.patch.object(image_key, "find_image_key", side_effect=scan):
            self.assertIsNone(provider(self.payload_a))
        self.assertEqual((provider.last_error_code, provider.last_error_reason),
                         ("image_key_process_unreadable", "合成进程不可读"))
        with mock.patch.object(image_key, "find_image_key", return_value=KEY_A):
            self.assertEqual(provider(self.payload_a), KEY_A)
        self.assertIsNone(provider.last_error_code)
        self.assertIsNone(provider.last_error_reason)

    def test_exhausted_export_scan_budget_has_specific_diagnostic(self):
        provider = image_key.ValidatedImageKeyProvider(PID)
        with mock.patch.object(image_key, "find_image_key", return_value=None) as scan:
            for _ in range(3):
                self.assertIsNone(provider(self.payload_a))
        self.assertEqual(scan.call_count, 2)
        self.assertEqual(provider.last_error_code, "image_key_scan_limit")

    def test_verified_local_hints_avoid_process_scan_and_supply_xor(self):
        hints, binding = mock.Mock(), mock.Mock()
        hints.image_material.return_value = (KEY_A, 0x5A, bytes(16))
        provider = image_key.ValidatedImageKeyProvider(PID, local_hints=hints, binding_check=binding)
        cancel = threading.Event()
        with mock.patch.object(image_key, "find_image_key", side_effect=AssertionError("no process scan")):
            self.assertEqual(provider(self.payload_a, cancel=cancel), KEY_A)
        hints.image_material.assert_called_once_with(self.payload_a, cancel=cancel)
        self.assertEqual(binding.call_count, 2)
        self.assertEqual(provider.last_xor_key, 0x5A)
        self.assertIsNone(provider.last_error_code)
        self.assertEqual(provider._attempts, 0)

    def test_wrong_local_hint_falls_back_to_bound_process_scan(self):
        hints, binding = mock.Mock(), mock.Mock()
        hints.image_material.return_value = (KEY_B, 0x5A, bytes(16))
        provider = image_key.ValidatedImageKeyProvider(PID, local_hints=hints, binding_check=binding)
        with mock.patch.object(image_key, "find_image_key", return_value=KEY_A) as scan:
            self.assertEqual(provider(self.payload_a), KEY_A)
        scan.assert_called_once()
        self.assertEqual(binding.call_count, 3)
        self.assertIsNone(provider.last_xor_key)

    def test_missing_local_hint_after_previous_success_clears_last_xor(self):
        hints = mock.Mock()
        hints.image_material.side_effect = [(KEY_A, 0x5A, bytes(16)), None]
        provider = image_key.ValidatedImageKeyProvider(PID, local_hints=hints)
        with mock.patch.object(image_key, "find_image_key", side_effect=AssertionError("cached key only")):
            self.assertEqual(provider(self.payload_a), KEY_A)
            self.assertEqual(provider.last_xor_key, 0x5A)
            self.assertEqual(provider(self.payload_a), KEY_A)
        self.assertIsNone(provider.last_xor_key)

    def test_changed_binding_after_local_hint_never_returns_or_caches_key(self):
        hints = mock.Mock()
        hints.image_material.return_value = (KEY_A, 0x5A, bytes(16))
        binding = mock.Mock(side_effect=[None, ValueError("synthetic stale hint binding")])
        provider = image_key.ValidatedImageKeyProvider(PID, local_hints=hints, binding_check=binding)
        with self.assertRaises(ValueError):
            provider(self.payload_a)
        self.assertFalse(provider._keys)
        self.assertIsNone(provider.last_xor_key)

    def test_sticker_key_is_delegated_under_before_and_after_binding_checks(self):
        hints, binding = mock.Mock(), mock.Mock()
        hints.sticker_key.return_value = INLINE_KEY
        provider = image_key.ValidatedImageKeyProvider(PID, local_hints=hints, binding_check=binding)
        payload, hashes, cancel = b"synthetic-cbc-payload", ["0" * 32], threading.Event()
        self.assertEqual(provider.sticker_key(payload, hashes, cancel=cancel), INLINE_KEY)
        hints.sticker_key.assert_called_once_with(payload, hashes, cancel=cancel)
        self.assertEqual(binding.call_count, 2)
        self.assertEqual(provider._attempts, 0)

    def test_stale_binding_after_sticker_hint_does_not_return_key(self):
        hints = mock.Mock()
        hints.sticker_key.return_value = INLINE_KEY
        binding = mock.Mock(side_effect=[None, ValueError("synthetic stale sticker binding")])
        provider = image_key.ValidatedImageKeyProvider(PID, local_hints=hints, binding_check=binding)
        with self.assertRaises(ValueError):
            provider.sticker_key(b"synthetic-cbc-payload", ["0" * 32])

    def test_clear_erases_provider_and_local_hint_material(self):
        hints = mock.Mock()
        hints.image_material.return_value = (KEY_A, 0x5A, bytes(16))
        provider = image_key.ValidatedImageKeyProvider(PID, local_hints=hints)
        self.assertEqual(provider(self.payload_a), KEY_A)
        provider.clear()
        self.assertFalse(provider._keys)
        self.assertIsNone(provider.last_xor_key)
        hints.clear.assert_called_once()

    def test_preexisting_cancel_prevents_binding_and_scan(self):
        cancel, binding = threading.Event(), mock.Mock()
        cancel.set()
        provider = image_key.ValidatedImageKeyProvider(PID, binding_check=binding)
        with mock.patch.object(image_key, "find_image_key") as scan:
            with self.assertRaises(SnapshotCancelled):
                provider(self.payload_a, cancel=cancel)
        scan.assert_not_called()
        binding.assert_not_called()

    def test_stale_binding_after_scan_does_not_cache_or_return_key(self):
        binding = mock.Mock(side_effect=[None, ValueError("synthetic stale binding")])
        provider = image_key.ValidatedImageKeyProvider(PID, binding_check=binding)
        with mock.patch.object(image_key, "find_image_key", return_value=KEY_A):
            with self.assertRaises(ValueError):
                provider(self.payload_a)
        self.assertFalse(provider._keys)

    def test_non_v2_payload_does_not_consume_scan_budget(self):
        provider = image_key.ValidatedImageKeyProvider(PID)
        with mock.patch.object(image_key, "find_image_key", return_value=KEY_A) as scan:
            self.assertIsNone(provider(b"plain PNG"))
            self.assertEqual(provider(self.payload_a), KEY_A)
        self.assertEqual(scan.call_count, 1)


if __name__ == "__main__":
    unittest.main()
