"""Public WeChat 4 media schemas on synthetic bytes/SQLite; no account access.

Message packed fields are documented in chatlog's packedinfo.proto at commit
a7162bca9454fa43b5950a2414670983fe180e56: image=(3,4), video=(4,8).
The resource binding and (2,1) protobuf fields are documented in wx-cli-again's
src/attachment/resolver.rs at 077a54cbfe679bda963cd038d8440422907fc797.
Fixtures intentionally avoid that project's latest-row and arbitrary-hex
fallbacks. All hashes, usernames, timestamps and database rows below are fake.
"""
from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import threading
import unittest

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
sys.path.insert(0, str(APP / "backend"))

import chat_media_index as index  # noqa: E402
from sns_snapshot import SnapshotCancelled  # noqa: E402


MD5_A = "0123456789abcdef0123456789abcdef"
MD5_B = "fedcba9876543210fedcba9876543210"


def varint(value):
    result = bytearray()
    while value >= 128:
        result.append((value & 127) | 128)
        value >>= 7
    result.append(value)
    return bytes(result)


def length_field(number, value):
    return varint(number * 8 + 2) + varint(len(value)) + value


def scalar_field(number, value):
    return varint(number * 8) + varint(value)


def packed(md5=MD5_A, *, kind="image", source="message"):
    top, inner = ((3, 4) if kind == "image" else (4, 8)) if source == "message" else (2, 1)
    return length_field(top, length_field(inner, md5.encode("ascii")))


def reference(md5=MD5_A, *, kind="image", source="message"):
    return {"kind": kind, "md5": md5.lower(),
            "source": "message_packed_info" if source == "message" else "message_resource"}


def resource_record(**changes):
    record = {"conversation_username": "synthetic-peer", "local_id": "23",
              "create_time": 1794009600, "local_type": "3", "base_type": 3}
    record.update(changes)
    return record


def resource_db(connection):
    """Only columns used by the pinned public resource query are asserted."""
    connection.execute("CREATE TABLE ChatName2Id(user_name TEXT)")
    connection.execute("CREATE TABLE MessageResourceInfo("
                       "chat_id INTEGER,message_local_id INTEGER,"
                       "message_create_time INTEGER,message_local_type INTEGER,packed_info BLOB)")
    connection.executemany("INSERT INTO ChatName2Id(rowid,user_name) VALUES(?,?)",
                           [(7, "synthetic-peer"), (19, "synthetic-other")])


def resource_row(connection, *, chat_id=7, local_id=23, create_time=1794009600,
                 local_type=3, blob=None):
    blob = packed(source="resource") if blob is None else blob
    connection.execute("INSERT INTO MessageResourceInfo VALUES(?,?,?,?,?)",
                       (chat_id, local_id, create_time, local_type, blob))


class PackedMediaReferenceTests(unittest.TestCase):
    def invalid(self, blob, *, kind="image", source="message"):
        with self.assertRaises(index.MediaIndexError) as caught:
            index.parse_packed_media(blob, kind, source=source)
        self.assertEqual(caught.exception.code, "media_reference_invalid")

    def test_message_image_public_field_three_subfield_four(self):
        self.assertEqual(index.parse_packed_media(packed(), "image"), reference())

    def test_message_video_public_field_four_subfield_eight(self):
        self.assertEqual(index.parse_packed_media(packed(kind="video"), "video"), reference(kind="video"))

    def test_resource_public_field_two_subfield_one_is_kind_bound(self):
        for kind in ("image", "video"):
            with self.subTest(kind=kind):
                self.assertEqual(index.parse_packed_media(packed(source="resource"), kind, source="resource"),
                                 reference(kind=kind, source="resource"))

    def test_uppercase_hash_is_normalized_at_trusted_location(self):
        for source in ("message", "resource"):
            with self.subTest(source=source):
                self.assertEqual(index.parse_packed_media(packed(MD5_A.upper(), source=source), "image", source=source),
                                 reference(source=source))

    def test_empty_or_absent_packed_data_has_no_reference(self):
        for blob in (None, b""):
            with self.subTest(blob=blob):
                self.assertIsNone(index.parse_packed_media(blob, "image"))

    def test_type_and_version_values_are_not_hard_coded(self):
        for type_value, version in ((106, 14), (107, 15), (0, 0)):
            with self.subTest(type_value=type_value, version=version):
                blob = scalar_field(1, type_value) + scalar_field(2, version) + packed()
                self.assertEqual(index.parse_packed_media(blob, "image"), reference())

    def test_requested_kind_is_not_read_from_another_message_node(self):
        self.assertIsNone(index.parse_packed_media(packed(kind="video"), "image"))
        self.assertIsNone(index.parse_packed_media(packed(), "video"))

    def test_message_and_resource_schema_sources_do_not_cross_match(self):
        self.assertIsNone(index.parse_packed_media(packed(source="resource"), "image"))
        self.assertIsNone(index.parse_packed_media(packed(), "image", source="resource"))

    def test_unknown_wire_fields_are_skipped_without_changing_reference(self):
        unknown = (scalar_field(9, 2**50) + varint(10 * 8 + 1) + b"12345678"
                   + varint(11 * 8 + 5) + b"1234" + length_field(12, b"opaque-data"))
        self.assertEqual(index.parse_packed_media(unknown + packed() + unknown, "image"), reference())

    def test_raw_hex_in_unknown_field_does_not_create_reference(self):
        self.assertIsNone(index.parse_packed_media(length_field(9, MD5_A.encode("ascii")), "image"))

    def test_complete_trusted_marker_inside_opaque_unknown_field_is_not_scanned(self):
        for source in ("message", "resource"):
            with self.subTest(source=source):
                opaque = length_field(15, b"prefix" + packed(source=source) + b"suffix")
                self.assertIsNone(index.parse_packed_media(opaque, "image", source=source))

    def test_trusted_nested_marker_inside_unknown_child_is_not_scanned(self):
        blob = length_field(3, length_field(15, length_field(4, MD5_A.encode("ascii"))))
        self.assertIsNone(index.parse_packed_media(blob, "image"))

    def test_real_hash_ignores_different_hash_in_untrusted_fields(self):
        opaque = length_field(15, packed(MD5_B)) + length_field(16, MD5_B.encode("ascii"))
        self.assertEqual(index.parse_packed_media(opaque + packed() + opaque, "image"), reference())

    def test_identical_repeated_top_level_references_deduplicate(self):
        self.assertEqual(index.parse_packed_media(packed() + packed(), "image"), reference())

    def test_conflicting_repeated_top_level_references_are_invalid(self):
        for source in ("message", "resource"):
            with self.subTest(source=source):
                self.invalid(packed(source=source) + packed(MD5_B, source=source), source=source)

    def test_conflicting_repeated_inner_md5_fields_are_invalid(self):
        self.invalid(length_field(3, length_field(4, MD5_A.encode()) + length_field(4, MD5_B.encode())))

    def test_identical_repeated_inner_md5_fields_deduplicate(self):
        blob = length_field(3, length_field(4, MD5_A.encode()) + length_field(4, MD5_A.encode()))
        self.assertEqual(index.parse_packed_media(blob, "image"), reference())

    def test_known_md5_requires_exact_ascii_hex_length(self):
        for value in (b"", b"a" * 31, b"a" * 33, b"g" * 32, b"\xff" * 32, b" " + b"a" * 31):
            with self.subTest(value=value):
                self.invalid(length_field(3, length_field(4, value)))

    def test_invalid_top_level_wire_data_is_rejected(self):
        for blob in (b"\x00", b"\x80", b"\x80" * 11, b"\x0b", b"\x0c", b"\x0e", b"\x0f",
                     b"\x09" + b"0" * 7, b"\x0d" + b"0" * 3, b"\x4a\x05abc"):
            with self.subTest(blob=blob):
                self.invalid(blob)

    def test_invalid_nested_wire_data_is_rejected(self):
        for payload in (b"\x00", b"\x80", b"\x22\x20short", b"\x23"):
            with self.subTest(payload=payload):
                self.invalid(length_field(3, payload))

    def test_known_container_and_md5_fields_require_length_wire(self):
        self.invalid(scalar_field(3, 1))
        self.invalid(length_field(3, scalar_field(4, 1)))
        self.invalid(scalar_field(2, 1), source="resource")
        self.invalid(length_field(2, scalar_field(1, 1)), source="resource")

    def test_uint64_varint_overflow_and_invalid_field_number_are_rejected(self):
        self.invalid(b"\x48" + b"\xff" * 9 + b"\x02")
        self.invalid(varint((1 << 29) * 8) + b"\x00")
        valid_unknown = scalar_field((1 << 29) - 1, (1 << 64) - 1)
        self.assertIsNone(index.parse_packed_media(valid_unknown, "image"))

    def test_exact_nested_field_budget_accepts_trusted_reference(self):
        blob = scalar_field(9, 0) * (index.MAX_PACKED_FIELDS - 2) + packed()
        self.assertEqual(index.parse_packed_media(blob, "image"), reference())

    def test_unknown_source_and_kind_are_rejected(self):
        self.invalid(packed(), source="unknown")
        self.invalid(packed(), kind="file")

    def test_bytes_bytearray_and_byte_memoryview_return_same_reference(self):
        for blob in (packed(), bytearray(packed()), memoryview(packed())):
            with self.subTest(type=type(blob).__name__):
                self.assertEqual(index.parse_packed_media(blob, "image"), reference())

    def test_valid_reference_does_not_hide_truncated_trailing_data(self):
        self.invalid(packed() + b"\x4a\x80")

    def test_opaque_unknown_child_is_not_validated_as_nested_protobuf(self):
        blob = length_field(15, b"\x00\x80\xff") + packed()
        self.assertEqual(index.parse_packed_media(blob, "image"), reference())

    def test_field_budget_boundary_without_known_nested_fields(self):
        unit = scalar_field(9, 0)
        self.assertIsNone(index.parse_packed_media(unit * index.MAX_PACKED_FIELDS, "image"))
        self.invalid(unit * (index.MAX_PACKED_FIELDS + 1))

    def test_nested_fields_count_toward_global_budget(self):
        blob = scalar_field(9, 0) * index.MAX_PACKED_FIELDS + packed()
        self.invalid(blob)

    def test_byte_budget_boundary_on_opaque_length_field(self):
        length = index.MAX_PACKED_BYTES - 4
        blob = length_field(9, b"a" * length)
        self.assertEqual(len(blob), index.MAX_PACKED_BYTES)
        self.assertIsNone(index.parse_packed_media(blob, "image"))
        self.invalid(blob + b"\x48\x00")

    def test_result_never_contains_opaque_key_or_packed_bytes(self):
        blob = packed() + length_field(15, b"synthetic-key-not-for-output")
        result = index.parse_packed_media(blob, "image")
        self.assertEqual(set(result), {"kind", "md5", "source"})
        self.assertEqual(result, reference())


class ResourceMediaLookupTests(unittest.TestCase):
    def setUp(self):
        self.connection = sqlite3.connect(":memory:")
        self.addCleanup(self.connection.close)
        resource_db(self.connection)

    def lookup(self, record=None, **kwargs):
        return index.lookup_resource_media(self.connection, resource_record() if record is None else record, **kwargs)

    def error(self, expected_code, record=None, **kwargs):
        with self.assertRaises(index.MediaIndexError) as caught:
            self.lookup(record, **kwargs)
        self.assertEqual(caught.exception.code, expected_code)

    def test_public_resource_schema_exact_binding_returns_trusted_reference(self):
        resource_row(self.connection)
        self.assertEqual(self.lookup(), reference(source="resource"))

    def test_integer_and_exact_decimal_string_identity_fields(self):
        resource_row(self.connection)
        for record in (resource_record(local_id=23, local_type=3),
                       resource_record(local_id="23", local_type="3", create_time="1794009600")):
            with self.subTest(record=record):
                self.assertEqual(self.lookup(record), reference(source="resource"))

    def test_requested_video_kind_uses_same_resource_structure(self):
        resource_row(self.connection, local_type=43)
        self.assertEqual(self.lookup(resource_record(local_type=43, base_type=43), kind="video"),
                         reference(kind="video", source="resource"))

    def test_kind_cannot_override_full_message_type(self):
        resource_row(self.connection)
        self.assertIsNone(self.lookup(kind="video"))

    def test_sqlite_nocase_schema_cannot_relax_exact_username_binding(self):
        self.connection.execute("DROP TABLE ChatName2Id")
        self.connection.execute("CREATE TABLE ChatName2Id(user_name TEXT COLLATE NOCASE)")
        self.connection.execute("INSERT INTO ChatName2Id(rowid,user_name) VALUES(7,'synthetic-peer')")
        resource_row(self.connection)
        self.assertIsNone(self.lookup(resource_record(conversation_username="SYNTHETIC-PEER")))
        self.assertEqual(self.lookup(), reference(source="resource"))

    def test_other_chat_with_same_local_identity_is_never_used(self):
        resource_row(self.connection, chat_id=19, blob=packed(MD5_B, source="resource"))
        self.assertIsNone(self.lookup())
        resource_row(self.connection)
        self.assertEqual(self.lookup(), reference(source="resource"))

    def test_other_time_with_reused_local_id_is_never_used(self):
        resource_row(self.connection, create_time=1794096000, blob=packed(MD5_B, source="resource"))
        self.assertIsNone(self.lookup())
        resource_row(self.connection)
        self.assertEqual(self.lookup(), reference(source="resource"))

    def test_other_local_id_is_never_used(self):
        resource_row(self.connection, local_id=24)
        self.assertIsNone(self.lookup())

    def test_full_local_type_is_bound_without_low32_fallback(self):
        flagged = (1 << 32) | 3
        resource_row(self.connection, local_type=3, blob=packed(MD5_B, source="resource"))
        record = resource_record(local_type=str(flagged))
        self.assertIsNone(self.lookup(record))
        resource_row(self.connection, local_type=flagged)
        self.assertEqual(self.lookup(record), reference(source="resource"))

    def test_username_requires_exact_match_without_prefix_or_case_fallback(self):
        resource_row(self.connection)
        for username in ("synthetic", "synthetic-peer-extra", "SYNTHETIC-PEER", "synthetic-peer' OR 1=1 --"):
            with self.subTest(username=username):
                self.assertIsNone(self.lookup(resource_record(conversation_username=username)))

    def test_missing_association_fields_return_none(self):
        resource_row(self.connection)
        for name in ("conversation_username", "local_id", "create_time", "local_type"):
            record = resource_record()
            del record[name]
            with self.subTest(missing=name):
                self.assertIsNone(self.lookup(record))

    def test_identical_duplicate_exact_rows_deduplicate(self):
        resource_row(self.connection)
        resource_row(self.connection)
        self.assertEqual(self.lookup(), reference(source="resource"))

    def test_conflicting_duplicate_exact_rows_are_ambiguous(self):
        resource_row(self.connection)
        resource_row(self.connection, blob=packed(MD5_B, source="resource"))
        self.error("media_ambiguous")

    def test_conflict_beyond_first_two_rows_is_not_hidden(self):
        for _ in range(5):
            resource_row(self.connection)
        resource_row(self.connection, blob=packed(MD5_B, source="resource"))
        self.error("media_ambiguous")

    def test_bounded_row_limit_and_over_limit_have_explicit_outcomes(self):
        for _ in range(index.MAX_RESOURCE_ROWS):
            resource_row(self.connection)
        self.assertEqual(self.lookup(), reference(source="resource"))
        resource_row(self.connection)
        self.error("media_ambiguous")

    def test_resource_packed_oversize_and_wrong_storage_are_invalid(self):
        for blob in (b"x" * (index.MAX_PACKED_BYTES + 1), MD5_A):
            with self.subTest(storage_type=type(blob).__name__):
                self.connection.execute("DELETE FROM MessageResourceInfo")
                resource_row(self.connection, blob=blob)
                self.error("media_reference_invalid")

    def test_bad_association_does_not_query_database_without_schema(self):
        with closing(sqlite3.connect(":memory:")) as connection:
            for record in (resource_record(local_id=True), resource_record(local_id="bad"),
                           resource_record(local_type=3.0), resource_record(create_time=-1),
                           resource_record(conversation_username="bad\0name")):
                with self.subTest(record=record):
                    self.assertIsNone(index.lookup_resource_media(connection, record))

    def test_absent_or_empty_packed_rows_do_not_create_reference(self):
        resource_row(self.connection, blob=b"")
        self.connection.execute("INSERT INTO MessageResourceInfo VALUES(7,23,1794009600,3,NULL)")
        self.assertIsNone(self.lookup())

    def test_invalid_packed_data_reports_reference_invalid(self):
        resource_row(self.connection, blob=b"\x12\x22\x0a\x20short")
        self.error("media_reference_invalid")

    def test_unknown_opaque_fields_do_not_become_resource_reference(self):
        resource_row(self.connection, blob=length_field(9, packed(source="resource")))
        self.assertIsNone(self.lookup())

    def test_message_schema_blob_is_not_reinterpreted_as_resource_schema(self):
        resource_row(self.connection, blob=packed())
        self.assertIsNone(self.lookup())

    def test_missing_known_tables_reports_schema_unsupported(self):
        for table in ("ChatName2Id", "MessageResourceInfo"):
            with self.subTest(table=table), closing(sqlite3.connect(":memory:")) as connection:
                resource_db(connection)
                connection.execute('DROP TABLE "' + table + '"')
                with self.assertRaises(index.MediaIndexError) as caught:
                    index.lookup_resource_media(connection, resource_record())
                self.assertEqual(caught.exception.code, "media_schema_unsupported")

    def test_missing_known_columns_reports_schema_unsupported(self):
        schemas = [
            ("ChatName2Id", "CREATE TABLE ChatName2Id(other TEXT)"),
            ("MessageResourceInfo", "CREATE TABLE MessageResourceInfo(chat_id INTEGER,message_local_id INTEGER,message_create_time INTEGER,message_local_type INTEGER)"),
            ("MessageResourceInfo", "CREATE TABLE MessageResourceInfo(chat_id INTEGER,message_local_id INTEGER,message_create_time INTEGER,packed_info BLOB)"),
            ("MessageResourceInfo", "CREATE TABLE MessageResourceInfo(chat_id INTEGER,message_local_id INTEGER,message_local_type INTEGER,packed_info BLOB)"),
            ("MessageResourceInfo", "CREATE TABLE MessageResourceInfo(chat_id INTEGER,message_create_time INTEGER,message_local_type INTEGER,packed_info BLOB)"),
            ("MessageResourceInfo", "CREATE TABLE MessageResourceInfo(message_local_id INTEGER,message_create_time INTEGER,message_local_type INTEGER,packed_info BLOB)"),
        ]
        for table, ddl in schemas:
            with self.subTest(ddl=ddl), closing(sqlite3.connect(":memory:")) as connection:
                resource_db(connection)
                connection.execute('DROP TABLE "' + table + '"')
                connection.execute(ddl)
                with self.assertRaises(index.MediaIndexError) as caught:
                    index.lookup_resource_media(connection, resource_record())
                self.assertEqual(caught.exception.code, "media_schema_unsupported")

    def test_cancellation_is_observed_before_query(self):
        resource_row(self.connection)
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(SnapshotCancelled):
            self.lookup(cancel=cancel)

    def test_resource_lookup_does_not_mutate_source_database(self):
        resource_row(self.connection)
        before = list(self.connection.iterdump())
        self.assertEqual(self.lookup(), reference(source="resource"))
        self.assertEqual(list(self.connection.iterdump()), before)


if __name__ == "__main__":
    unittest.main()
