"""Exercise the real JSONL worker pipe, including background-job shutdown."""
from __future__ import annotations

from contextlib import contextmanager, redirect_stderr
import io
import json
from pathlib import Path
import queue
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

APP_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from desktop_backend import DesktopBackend, FINAL_STATES, JobCancelled
import analysis_export
import desktop_worker as worker
from test_desktop_backend import analysis_tables, dataset_rows


def request(identifier, method, **params):
    return json.dumps({"id": identifier, "method": method, "params": params}, ensure_ascii=False) + "\n"


class DesktopWorkerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="mygo-worker-中文-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def run_pipe(self, text, **kwargs):
        output = io.StringIO()
        worker.serve(io.StringIO(text), output, demo=True, data_dir=self.root / "state", **kwargs)
        return [json.loads(line) for line in output.getvalue().splitlines()]

    def test_bad_requests_do_not_kill_subsequent_valid_request(self):
        packets = self.run_pipe(
            '{bad-json}\n[]\n{"method":"status"}\n'
            '{"id":"a","method":"describe","params":[]}\n'
            '{"id":"b","method":10}\n'
            + request("c", "unknown_operation") + request("ok", "describe") + request("end", "shutdown"))
        self.assertEqual([row.get("error", {}).get("code") for row in packets[:6]],
                         ["invalid_json", "invalid_request", "invalid_request", "invalid_params", "invalid_request", "unknown_method"])
        self.assertEqual(packets[-2]["id"], "ok")
        self.assertTrue(packets[-2]["result"]["demo"])
        self.assertTrue(packets[-1]["result"]["closed"])

    def test_oversized_request_is_drained_before_next_line(self):
        with mock.patch.object(worker, "MAX_REQUEST_CHARS", 128):
            packets = self.run_pipe('x' * 500 + "\n" + request("ok", "describe"))
        self.assertEqual(packets[0]["error"]["code"], "request_too_large")
        self.assertEqual(packets[1]["id"], "ok")
        self.assertEqual(packets[1]["result"]["protocol_version"], 1)

    def test_legacy_prints_go_to_stderr_while_job_events_remain_json(self):
        class NoisyBackend(DesktopBackend):
            def _run_connect(self, plan, cancel):
                print("legacy background diagnostic")
                return super()._run_connect(plan, cancel)

            def describe(self, params=None):
                print("legacy foreground diagnostic")
                return super().describe(params)

        backend = NoisyBackend(demo=True, data_dir=self.root / "state")
        self.addCleanup(backend.shutdown)
        lines = iter([request("connect", "connect", account_id="demo-personal"), request("describe", "describe"), ""])

        class Input:
            def readline(self, _limit):
                if backend._thread:
                    backend._thread.join(timeout=5)
                return next(lines)

        output, errors = io.StringIO(), io.StringIO()
        with redirect_stderr(errors):
            worker.serve(Input(), output, backend=backend)
        packets = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertTrue(any(p.get("event") == "job" and p["data"]["state"] == "succeeded" for p in packets))
        self.assertEqual([p["id"] for p in packets if "id" in p], ["connect", "describe"])
        self.assertNotIn("legacy", output.getvalue())
        self.assertIn("legacy foreground", errors.getvalue())
        self.assertIn("legacy background", errors.getvalue())

    def test_eof_and_shutdown_cancel_join_and_close_an_active_session(self):
        for ending in ("", request("end", "shutdown")):
            with self.subTest(ending=bool(ending)):
                started = threading.Event()
                session = mock.Mock()

                class HeldBackend(DesktopBackend):
                    def _run_read(self, plan, cancel):
                        self._service = session
                        started.set()
                        if not cancel.wait(5):
                            raise RuntimeError("test shutdown was not delivered")
                        raise JobCancelled()

                backend = HeldBackend(demo=True, data_dir=self.root / ("state-" + str(bool(ending))))
                self.addCleanup(backend.shutdown)
                lines = iter([request("connect", "connect", account_id="demo-personal"),
                              request("read", "start_job", action="read", domain="chat"), ending])
                ordinal = 0

                class Input:
                    def readline(self, _limit):
                        nonlocal ordinal
                        if ordinal == 1:
                            backend._thread.join(timeout=5)
                        elif ordinal == 2:
                            started.wait(5)
                        ordinal += 1
                        return next(lines)

                output = io.StringIO()
                worker.serve(Input(), output, backend=backend)
                packets = [json.loads(line) for line in output.getvalue().splitlines()]
                self.assertTrue(started.is_set())
                self.assertFalse(backend._thread.is_alive())
                self.assertIsNone(backend._binding)
                session.close.assert_called_once_with()
                self.assertEqual(backend.get_job()["state"], "cancelled")
                if ending:
                    self.assertTrue(next(p for p in packets if p.get("id") == "end")["result"]["closed"])

    def test_real_worker_selftest_imports_production_modules_without_tk(self):
        process = subprocess.run([sys.executable, "-B", str(APP_DIR / "backend" / "desktop_worker.py"), "--self-test"],
                                 cwd=APP_DIR, capture_output=True, text=True, encoding="utf-8", timeout=30,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual(process.returncode, 0, process.stderr)
        packets = [json.loads(line) for line in process.stdout.splitlines()]
        self.assertEqual(len(packets), 1)
        result = packets[0]["result"]
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["checks"]["backend_imports"])
        self.assertTrue(result["checks"]["no_tk"])
        self.assertTrue(result["checks"]["demo_export"])
        self.assertTrue(result["checks"]["resource_hashes"])
        self.assertTrue(result["checks"]["node_wasm"])
        previous_checks = {
            "backend_imports", "no_tk", "resources", "resource_hashes", "node_wasm", "demo_connect",
            "demo_read", "demo_export", "demo_analysis", "demo_account_analysis", "moments_default_single_directory",
            "chat_reader", "chat_measured_progress", "chat_search", "chat_protocol_cleaned", "chat_clean_record",
            "chat_independent_export", "chat_default_single_directory", "chat_export_content_fields",
            "chat_all_independent_directories", "job_events", "jsonl_protocol",
        }
        calendar_checks = {
            "chat_group_sender_prefix_cleaned", "chat_group_sender_raw_retained", "chat_calendar_dates",
            "chat_calendar_day_filter", "chat_calendar_clear_filter", "chat_calendar_cursor_bound",
            "chat_calendar_export_complete",
        }
        moments_checks = {"moments_analysis_disabled", "moments_analysis_preference_preserved"}
        moments_preview_checks = {"moments_preview_reader", "moments_preview_local_png", "moments_preview_avatar",
                                  "moments_preview_remote_opt_in", "moments_preview_source_bound"}
        on_demand_checks = {
            "chat_on_demand_catalog", "chat_on_demand_prepare", "chat_on_demand_export",
        }
        persistent_checks = {"persistent_database_capture", "persistent_database_reuse"}
        reading_checks = {"chat_reading_only_default", "chat_reading_only_resources"}
        media_checks = {"chat_silk_voice_decode", "chat_media_complete_export", "chat_media_image_file",
                        "chat_media_voice_files", "chat_media_resource_inventory", "chat_media_statuses",
                        "chat_media_packed_image", "chat_media_packed_video", "chat_media_resource_binding",
                        "chat_media_v3_hardlink", "chat_media_v2_image", "chat_media_wxgf_conversion",
                        "chat_media_plain_voice_database", "chat_media_signed_voice_id",
                        "chat_media_original_sources", "chat_media_synthetic_key_lifetime",
                        "chat_media_sticker_cache", "chat_media_local_key_hints",
                        "chat_media_hint_account_validation"}
        self.assertEqual(set(result["checks"]),
                         previous_checks | calendar_checks | moments_checks | moments_preview_checks | on_demand_checks | persistent_checks | reading_checks | media_checks)
        self.assertEqual(len(result["checks"]), 62)
        self.assertTrue(all(value is True for value in result["checks"].values()))
        self.assertEqual(result["details"]["chat_calendar_fixture"], {
            "group_message_count": 5, "all_message_count": 13, "date_timezone": "UTC+08:00", "synthetic_only": True})
        self.assertEqual(result["details"]["moments_preview_fixture"], {
            "synthetic_only": True, "post_count": 40, "media_count": 81, "thumbnail_dimensions": [720, 480]})

    def test_calendar_selftest_detects_missing_days_through_real_backend_dispatch(self):
        original = DesktopBackend.dispatch
        def missing_days(backend, method, params=None):
            result = original(backend, method, params)
            if method == "chat.dates":
                return {**result, "items": []}
            return result
        with mock.patch.object(DesktopBackend, "dispatch", new=missing_days):
            checks, details = worker._calendar_group_selftest(self.root)
        self.assertEqual(len(checks), 7)
        self.assertFalse(checks["chat_calendar_dates"])
        self.assertTrue(checks["chat_group_sender_prefix_cleaned"])
        self.assertTrue(checks["chat_group_sender_raw_retained"])
        self.assertTrue(checks["chat_calendar_day_filter"])
        self.assertTrue(checks["chat_calendar_clear_filter"])
        self.assertTrue(checks["chat_calendar_cursor_bound"])
        self.assertTrue(checks["chat_calendar_export_complete"])
        self.assertNotIn("error_type", details)

    def test_moments_selftest_detects_missing_search_or_month_data(self):
        for damaged in ("search", "months"):
            with self.subTest(damaged=damaged):
                backend = DesktopBackend(demo=True, data_dir=self.root / damaged)
                self.addCleanup(backend.shutdown)
                worker._wait_for_job(backend, backend.connect({"account_id": "demo-personal"}))
                worker._wait_for_job(backend, backend.start_job({"domain": "moments", "action": "read"}))
                album_id = backend.list_items({"domain": "moments"})["items"][-1]["id"]
                original = backend.dispatch

                def missing(method, params=None):
                    result = original(method, params)
                    if damaged == "months" and method == "moments.months":
                        return {**result, "items": []}
                    if damaged == "search" and method == "moments.posts" and (params or {}).get("query") == "第 35 条动态":
                        return {**result, "items": [], "total": 0}
                    return result

                with mock.patch.object(backend, "dispatch", side_effect=missing):
                    checks, details = worker._moments_preview_selftest(backend, album_id)
                self.assertFalse(checks["moments_preview_reader"])
                self.assertTrue(checks["moments_preview_avatar"])
                self.assertTrue(checks["moments_preview_local_png"])
                self.assertTrue(checks["moments_preview_remote_opt_in"])
                self.assertNotIn("error_type", details)

    def test_original_image_checksum_requires_a_recognized_source_trailer(self):
        import chat_content
        import chat_media
        checksum = "1234567890abcdef1234567890abcdef"
        image_xml = f'<msg><img md5="{checksum}"/></msg>'
        recognized = image_xml + '\n<msgsource><silence>1</silence></msgsource>'
        opaque = image_xml + '<msgsource><synthetic>opaque</synthetic></msgsource>'
        self.assertEqual(chat_content.parse_message_content(recognized, 3)["content_parse_status"], "ok")
        self.assertEqual(chat_media.ChatMediaResolver._references("image", {"content": recognized})[1], checksum)
        self.assertIsNone(chat_media.ChatMediaResolver._references("image", {"content": opaque})[1])
        self.assertEqual(chat_content.parse_message_content(opaque, 3)["content_parse_status"], "malformed")

    def test_media_selftest_rejects_unverified_hardlink_quality(self):
        import chat_media
        original = chat_media.ChatMediaResolver._image

        def cache_only(resolver, *args, **kwargs):
            asset = original(resolver, *args, **kwargs)
            if kwargs.get("storage_id") and asset.get("quality") == "full_image":
                return {**asset, "quality": "local_cache", "full_image_status": "unknown"}
            return asset

        with mock.patch.object(chat_media.ChatMediaResolver, "_image", new=cache_only):
            checks, details = worker._chat_media_selftest(self.root)
        self.assertFalse(checks["chat_media_v3_hardlink"])
        self.assertTrue(checks["chat_media_packed_image"])
        self.assertTrue(checks["chat_media_v2_image"])
        self.assertTrue(checks["chat_media_original_sources"])
        self.assertNotIn("error_type", details)

    def test_invalid_utf8_returns_safe_error_and_exits(self):
        process = subprocess.run([sys.executable, "-B", str(APP_DIR / "backend" / "desktop_worker.py"), "--demo",
                                  "--data-dir", str(self.root / "state")],
                                 cwd=APP_DIR, input=b"\xff\n", capture_output=True, timeout=10,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual(process.returncode, 0, process.stderr)
        packet = json.loads(process.stdout.decode("utf-8"))
        self.assertEqual(packet["error"]["code"], "invalid_encoding")

    @contextmanager
    def child_pipe(self):
        process = subprocess.Popen([sys.executable, "-B", str(APP_DIR / "backend" / "desktop_worker.py"), "--demo",
                                    "--data-dir", str(self.root / "state")],
                                   cwd=APP_DIR, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True, encoding="utf-8", bufsize=1,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        packets = queue.Queue()
        events = []

        def read_stdout():
            try:
                for line in process.stdout:
                    packets.put(json.loads(line))
            except Exception as error:
                packets.put(error)

        reader = threading.Thread(target=read_stdout, daemon=True)
        reader.start()
        sequence = 0

        def next_packet():
            packet = packets.get(timeout=10)
            self.assertIsInstance(packet, dict)
            if packet.get("event") == "job":
                events.append(packet["data"])
            return packet

        def exchange(batch):
            nonlocal sequence
            identifiers, lines, responses = [], [], []
            for method, params in batch:
                sequence += 1
                identifiers.append(str(sequence))
                lines.append(request(str(sequence), method, **params))
            # Send dependent UI actions without waiting between them. The
            # real worker must process them in this exact protocol order.
            process.stdin.write("".join(lines))
            process.stdin.flush()
            while len(responses) < len(identifiers):
                packet = next_packet()
                if "id" in packet:
                    self.assertEqual(packet["id"], identifiers[len(responses)])
                    responses.append(packet)
            return responses

        def rpc(method, **params):
            packet = exchange([(method, params)])[0]
            self.assertNotIn("error", packet)
            return packet["result"]

        def finished(job):
            while True:
                terminal = next((event for event in reversed(events)
                                 if event["id"] == job["id"] and event["state"] in FINAL_STATES), None)
                if terminal:
                    self.assertEqual(terminal["state"], "succeeded", terminal)
                    return terminal
                next_packet()

        try:
            yield rpc, finished, exchange
            process.stdin.close()
            process.wait(timeout=5)
            self.assertEqual(process.returncode, 0, process.stderr.read())
        finally:
            process.stdin.close()
            if process.poll() is None:
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
            reader.join(timeout=2)
            process.stdout.close()
            process.stderr.close()

    def test_demo_round_trip_through_real_child_pipes(self):
        with self.child_pipe() as (rpc, finished, _exchange):
            description = rpc("describe")
            self.assertTrue(description["demo"])
            self.assertIs(description["settings"]["analysis"], True)
            accounts = rpc("discover")["items"]
            finished(rpc("connect", account_id=accounts[0]["id"]))
            finished(rpc("start_job", action="read", domain="chat"))
            rows = rpc("list", domain="chat", query="小林")
            self.assertTrue(rows["loaded"])
            self.assertGreater(rows["total"], 0)
            job = finished(rpc("start_job", domain="chat", scope="selected", selected_ids=[rows["items"][0]["id"]],
                               output=str(self.root / "archive"), format="json"))
            archive = rpc("open_archive_info", job_id=job["id"])
            self.assertTrue(archive["exists"])
            self.assertEqual(archive["html_path"], "")
            data = json.loads((Path(archive["path"]) / "demo-data.json").read_text(encoding="utf-8"))
            self.assertTrue(data["demo"])
            self.assertEqual(len(data["items"]), 1)
            product = Path(archive["path"])
            dataset = analysis_export.check_dataset(product, account_id=accounts[0]["id"], domain="chat", demo=True)
            self.assertGreater(dataset["counts"]["records"], 0)
            self.assertEqual(dataset["counts"]["records"], len(data["records"]))
            self.assertEqual(archive["analysis_path"], str(product / "analysis.html"))
            self.assertEqual(archive["data_path"], str(product / "data"))
            self.assertEqual(len(analysis_tables(product)["records"]["rows"]), len(data["records"]))
            self.assertTrue(job["plan"]["analysis"])
            self.assertFalse(rpc("disconnect")["connected"])
            self.assertTrue(rpc("shutdown")["closed"])

    def test_analysis_setting_persists_and_invalid_pipe_parameters_are_atomic(self):
        with self.child_pipe() as (rpc, finished, exchange):
            settings = rpc("set_settings", analysis=False)
            self.assertIs(settings["analysis"], False)
            for invalid in (None, 0, 1, "false", [], {}):
                with self.subTest(value=invalid):
                    packets = exchange([
                        ("set_settings", {"analysis": invalid, "output": str(self.root / "invalid-output")}),
                        ("describe", {}),
                    ])
                    self.assertEqual(packets[0]["error"]["code"], "invalid_params")
                    self.assertEqual(packets[1]["result"]["settings"], settings)
            connected = finished(rpc("connect", account_id="demo-personal"))
            for invalid in (None, "true", 1):
                packets = exchange([
                    ("start_job", {"domain": "chat", "analysis": invalid, "output": str(self.root / "invalid-output")}),
                    ("status", {}),
                ])
                self.assertEqual(packets[0]["error"]["code"], "invalid_params")
                self.assertEqual(packets[1]["result"]["job"]["id"], connected["id"])
            self.assertFalse((self.root / "invalid-output").exists())
            saved = finished(rpc("start_job", domain="chat", output=str(self.root / "archive")))
            self.assertFalse(saved["plan"]["analysis"])
            product = Path(saved["result"]["output"])
            self.assertFalse((product / "data").exists())
            self.assertFalse((product / "analysis.html").exists())
            archive = rpc("open_archive_info", job_id=saved["id"])
            self.assertEqual((archive.get("analysis_path", ""), archive.get("data_path", "")), ("", ""))
            rpc("shutdown")
        with self.child_pipe() as (rpc, finished, _exchange):
            self.assertIs(rpc("describe")["settings"]["analysis"], False)
            finished(rpc("connect", account_id="demo-personal"))
            saved = finished(rpc("start_job", domain="chat", analysis=True, output=str(self.root / "archive")))
            self.assertTrue(saved["plan"]["analysis"])
            self.assertIs(rpc("describe")["settings"]["analysis"], True)
            product = Path(saved["result"]["output"])
            dataset = analysis_export.check_dataset(product, account_id="demo-personal", domain="chat", demo=True)
            self.assertGreater(dataset["counts"]["records"], 0)
            self.assertTrue((product / "analysis.html").is_file())
            rpc("shutdown")

    def test_moments_pipe_ignores_analysis_true_and_keeps_chat_preference(self):
        with self.child_pipe() as (rpc, finished, _exchange):
            finished(rpc("connect", account_id="demo-personal"))
            finished(rpc("start_job", domain="moments", action="read"))
            album = rpc("list", domain="moments")["items"][0]["id"]
            rpc("set_settings", analysis=True)
            saved = finished(rpc("start_job", domain="moments", selected_ids=[album], analysis=True,
                                 output=str(self.root / "moments-no-analysis")))
            self.assertFalse(saved["plan"]["analysis"])
            product = Path(saved["result"]["output"])
            self.assertTrue((product / "index.html").is_file())
            self.assertFalse((product / "analysis.html").exists())
            self.assertFalse((product / "data").exists())
            self.assertNotIn("data-analysis-entry", (product / "index.html").read_text("utf-8"))
            archive = rpc("open_archive_info", job_id=saved["id"])
            self.assertEqual((archive["analysis_path"], archive["data_path"]), ("", ""))
            self.assertIs(rpc("describe")["settings"]["analysis"], True)
            chat = finished(rpc("start_job", domain="chat", output=str(self.root / "chat-after-moments")))
            self.assertTrue(chat["plan"]["analysis"])
            self.assertTrue((Path(chat["result"]["output"]) / "analysis.html").is_file())
            rpc("shutdown")

    def test_full_demo_pipe_export_contains_owned_eight_table_dataset_and_real_page_rows(self):
        with self.child_pipe() as (rpc, finished, _exchange):
            finished(rpc("connect", account_id="demo-personal"))
            saved = finished(rpc("start_job", domain="full", output=str(self.root / "full-archive")))
            self.assertTrue(saved["plan"]["analysis"])
            result = saved["result"]
            root = Path(result["output"])
            dataset = analysis_export.check_dataset(root, account_id="demo-personal", domain="full", demo=True)
            self.assertEqual(set(dataset["covered_domains"]), {"chat"})
            self.assertEqual(set(dataset["counts"]), set(analysis_export.TABLES))
            tables = analysis_tables(root)
            self.assertEqual(set(tables), set(analysis_export.TABLES))
            self.assertEqual(result["analysis"]["counts"], dataset["counts"])
            self.assertEqual(len(result["domain_results"]), 2)
            for table, count in dataset["counts"].items():
                self.assertEqual(count, len(tables[table]["rows"]), table)
                rows = dataset_rows(root, table)
                self.assertTrue(all(row["account_id"] == "demo-personal" for row in rows))
                self.assertEqual(count, sum(len(dataset_rows(item["output"], table)) for item in result["domain_results"] if item["domain"] == "chat"))
            self.assertGreater(dataset["counts"]["records"], 0)
            self.assertGreater(dataset["counts"]["identities"], 0)
            self.assertEqual(dataset["counts"]["favorite_tags"], 0)
            self.assertEqual(dataset["counts"]["labels"], 0)
            archive = rpc("open_archive_info", account_id="demo-personal", domain="full")
            self.assertEqual(archive["analysis_path"], str(root / "analysis.html"))
            self.assertEqual(archive["data_path"], str(root / "data"))
            self.assertNotIn(".prepare-", json.dumps(result))
            rpc("shutdown")

    def test_removed_domains_are_rejected_through_pipe_while_active_features_keep_serving(self):
        with self.child_pipe() as (rpc, finished, exchange):
            description = rpc("describe")
            self.assertEqual([row["id"] for row in description["domains"]], ["moments", "chat", "full"])
            accounts = rpc("discover")["items"]
            self.assertTrue(all(row["domains"] == ["moments", "chat"] for row in accounts))
            finished(rpc("connect", account_id="demo-personal"))
            calls = [(method, {"domain": domain, "action": action})
                     for domain in ("contacts", "favorites", "media")
                     for method, action in (("list", "read"), ("start_job", "read"),
                                            ("start_job", "export"), ("open_archive_info", "read"))]
            responses = exchange(calls + [("status", {})])
            self.assertEqual([row["error"]["code"] for row in responses[:-1]], ["invalid_domain"] * len(calls))
            self.assertFalse(responses[-1]["result"]["busy"])
            finished(rpc("start_job", action="read", domain="chat"))
            self.assertGreater(rpc("list", domain="chat")["total"], 0)
            rpc("shutdown")

    def test_analysis_failure_is_redacted_and_worker_continues_serving(self):
        import analysis_view
        backend = DesktopBackend(demo=True, data_dir=self.root / "state")
        self.addCleanup(backend.shutdown)
        lines = iter([
            request("connect", "connect", account_id="demo-personal"),
            request("export", "start_job", domain="chat", output=str(self.root / "archive")),
            request("status", "status"), request("end", "shutdown"),
        ])

        class Input:
            def readline(self, _limit):
                if backend._thread:
                    backend._thread.join(timeout=10)
                return next(lines, "")

        secret = "SELECT private-message FROM C:/decrypted-secret.sqlite key=private-token"
        output, errors = io.StringIO(), io.StringIO()
        with (mock.patch.object(backend, "_demo_pause", side_effect=lambda cancel: None),
              mock.patch.object(analysis_view, "build_analysis_page", side_effect=sqlite3.DatabaseError(secret)),
              redirect_stderr(errors)):
            worker.serve(Input(), output, backend=backend)
        packets = [json.loads(line) for line in output.getvalue().splitlines()]
        status = next(packet["result"] for packet in packets if packet.get("id") == "status")
        self.assertEqual(status["job"]["state"], "failed", status)
        self.assertEqual(status["job"]["error"]["code"], "operation_failed")
        self.assertTrue(next(packet["result"] for packet in packets if packet.get("id") == "end")["closed"])
        for text in (output.getvalue(), errors.getvalue()):
            self.assertNotIn("private-message", text)
            self.assertNotIn("decrypted-secret", text)
            self.assertNotIn("private-token", text)

    def test_queued_account_switch_rejects_stale_requests_in_real_worker(self):
        with self.child_pipe() as (rpc, finished, exchange):
            accounts = rpc("discover")["items"]
            first_id, second_id = (account["id"] for account in accounts)
            finished(rpc("connect", account_id=first_id))
            first_read = finished(rpc("start_job", account_id=first_id, action="read", domain="chat"))
            selected_id = rpc("list", domain="chat")["items"][0]["id"]
            stale_output = self.root / "stale-output"
            old_export = {"account_id": first_id, "domain": "chat", "scope": "selected",
                          "selected_ids": [selected_id], "output": str(stale_output), "format": "json"}
            responses = exchange([
                ("select_account", {"account_id": second_id}),
                ("start_job", {"account_id": first_id, "action": "read", "domain": "chat"}),
                ("start_job", old_export),
                ("status", {}),
            ])
            self.assertEqual(responses[0]["result"]["account_id"], second_id)
            self.assertEqual([row["error"]["code"] for row in responses[1:3]], ["stale_account"] * 2)
            status = responses[3]["result"]
            self.assertFalse(status["connected"])
            self.assertEqual(status["loaded_domains"], {})
            self.assertEqual(status["job"]["id"], first_read["id"])
            self.assertFalse(stale_output.exists())

            finished(rpc("connect", account_id=second_id))
            second_read = finished(rpc("start_job", account_id=second_id, action="read", domain="chat"))
            self.assertIn(selected_id, [row["id"] for row in rpc("list", domain="chat")["items"]])
            valid_output = self.root / "current-account-output"
            responses = exchange([
                ("start_job", old_export),
                ("start_job", {"account_id": first_id, "action": "read", "domain": "chat"}),
                ("status", {}),
                ("start_job", {**old_export, "account_id": second_id, "output": str(valid_output)}),
            ])
            self.assertEqual([row["error"]["code"] for row in responses[:2]], ["stale_account"] * 2)
            self.assertEqual(responses[2]["result"]["job"]["id"], second_read["id"])
            exported = finished(responses[3]["result"])
            self.assertEqual(exported["account_id"], second_id)
            self.assertEqual(exported["plan"]["account_id"], second_id)
            product = Path(exported["result"]["output"])
            marker = json.loads((product / ".desktop-product.json").read_text(encoding="utf-8"))
            self.assertEqual(marker["account_id"], second_id)
            self.assertTrue(product.is_relative_to(valid_output))
            self.assertFalse(stale_output.exists())

            responses = exchange([
                ("select_account", {"account_id": first_id}),
                ("start_job", {"account_id": second_id, "action": "read", "domain": "chat"}),
                ("open_archive_info", {"account_id": second_id, "job_id": exported["id"]}),
                ("open_archive_info", {"account_id": first_id, "job_id": exported["id"]}),
                ("status", {}),
            ])
            self.assertEqual([row["error"]["code"] for row in responses[1:4]], ["stale_account"] * 3)
            self.assertEqual(responses[4]["result"]["account_id"], first_id)
            self.assertEqual(responses[4]["result"]["loaded_domains"], {})
            responses = exchange([
                ("select_account", {"account_id": second_id}),
                ("open_archive_info", {"account_id": second_id, "job_id": exported["id"]}),
            ])
            self.assertFalse(responses[0]["result"]["connected"])
            self.assertTrue(responses[1]["result"]["exists"])
            self.assertEqual(responses[1]["result"]["path"], str(product))
            self.assertTrue(rpc("shutdown")["closed"])


    def test_same_account_reconnect_rejects_queued_generation_bound_requests(self):
        with self.child_pipe() as (rpc, finished, exchange):
            account_id = "demo-personal"
            finished(rpc("connect", account_id=account_id))
            old_generation = rpc("status")["source_generation"]
            rpc("set_settings", account_id=account_id, source_generation=old_generation,
                output=str(self.root / "saved-output"), analysis=False)
            first_read = finished(rpc("start_job", account_id=account_id, source_generation=old_generation,
                                      action="read", domain="chat"))
            self.assertEqual(first_read["source_generation"], old_generation)
            selected = rpc("list", account_id=account_id, source_generation=old_generation, domain="chat")["items"][0]["id"]
            reconnect = finished(rpc("connect", account_id=account_id))
            current = rpc("status", account_id=account_id)
            generation = current["source_generation"]
            self.assertGreater(generation, old_generation)
            self.assertTrue(current["connected"])
            self.assertEqual(current["loaded_domains"], {})
            output = self.root / "stale-generation-output"
            stale = {"account_id": account_id, "source_generation": old_generation, "domain": "chat",
                     "scope": "selected", "selected_ids": [selected], "output": str(output), "analysis": True}
            baseline_settings = rpc("describe")["settings"]
            baseline_file = (self.root / "state/settings.json").read_bytes()
            last_job = reconnect
            for reloaded in (False, True):
                if reloaded:
                    last_job = finished(rpc("start_job", account_id=account_id, source_generation=generation,
                                            action="read", domain="chat"))
                    rows = rpc("list", account_id=account_id, source_generation=generation, domain="chat")
                    self.assertIn(selected, [row["id"] for row in rows["items"]])
                    self.assertEqual(rows["source_generation"], generation)
                responses = exchange([
                    ("start_job", {**stale, "action": "read"}),
                    ("start_job", stale),
                    ("list", stale),
                    ("status", stale),
                    ("set_settings", stale),
                    ("status", {"account_id": account_id, "source_generation": generation}),
                    ("describe", {}),
                ])
                self.assertEqual([row["error"]["code"] for row in responses[:5]], ["stale_source"] * 5)
                self.assertEqual(responses[5]["result"]["job"]["id"], last_job["id"])
                self.assertEqual(responses[6]["result"]["settings"], baseline_settings)
                self.assertEqual((self.root / "state/settings.json").read_bytes(), baseline_file)
                self.assertFalse(output.exists())
            valid_output = self.root / "fresh-generation-output"
            exported = finished(rpc("start_job", **{**stale, "source_generation": generation,
                                                      "output": str(valid_output), "analysis": False}))
            self.assertEqual(exported["plan"]["source_generation"], generation)
            self.assertEqual(exported["source_generation"], generation)
            self.assertEqual(exported["plan"]["selected_ids"], [selected])
            product = Path(exported["result"]["output"])
            self.assertTrue(product.is_relative_to(valid_output))
            payload = json.loads((product / "demo-data.json").read_text("utf-8"))
            self.assertEqual(len(payload["records"]), 3)
            self.assertTrue(rpc("shutdown")["closed"])

    def test_invalid_generation_types_are_rejected_atomically_in_the_real_pipe(self):
        with self.child_pipe() as (rpc, finished, exchange):
            account_id = "demo-personal"
            finished(rpc("connect", account_id=account_id))
            generation = rpc("status")["source_generation"]
            rpc("set_settings", account_id=account_id, source_generation=generation,
                output=str(self.root / "saved-output"), analysis=True)
            read = finished(rpc("start_job", account_id=account_id, source_generation=generation,
                                action="read", domain="chat"))
            before = rpc("describe")["settings"]
            before_file = (self.root / "state/settings.json").read_bytes()
            output = self.root / "invalid-generation-output"
            for invalid in (None, False, True, -1, 1.5, 2.0, "2", [], {}):
                with self.subTest(source_generation=invalid):
                    params = {"account_id": account_id, "source_generation": invalid, "domain": "chat",
                              "output": str(output), "analysis": False}
                    responses = exchange([
                        ("status", params), ("list", params), ("set_settings", params),
                        ("start_job", {**params, "action": "read"}), ("start_job", params),
                        ("status", {}), ("describe", {}),
                    ])
                    self.assertEqual([row["error"]["code"] for row in responses[:5]], ["invalid_params"] * 5)
                    self.assertEqual(responses[5]["result"]["job"]["id"], read["id"])
                    self.assertEqual(responses[5]["result"]["source_generation"], generation)
                    self.assertEqual(responses[6]["result"]["settings"], before)
                    self.assertEqual((self.root / "state/settings.json").read_bytes(), before_file)
                    self.assertFalse(output.exists())
            self.assertTrue(rpc("shutdown")["closed"])


if __name__ == "__main__":
    unittest.main()
