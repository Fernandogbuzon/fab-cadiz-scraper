import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse

import scraper_precheck as precheck


NOW = datetime(2026, 10, 16, 23, 30, tzinfo=timezone.utc)
CONFIG = {
    "season": "2026-2027",
    "team_name": "ADESA 80",
    "match_duration_hours": 1,
    "retry_window_hours": 24,
}


class Response(io.BytesIO):
    def __init__(self, rows, content_range=""):
        super().__init__(json.dumps(rows).encode("utf-8"))
        self.headers = {"Content-Range": content_range}


class RestRowsTests(unittest.TestCase):
    def setUp(self):
        self.environment = patch.dict(os.environ, {
            "CENTRAL_SUPABASE_URL": "https://example.invalid/",
            "CENTRAL_SUPABASE_SERVICE_KEY": "test-service-key",
        }, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def test_reads_all_rows_when_server_page_cap_is_below_requested_limit(self):
        pages = [
            Response([{"match_key": "a"}, {"match_key": "b"}], "0-1/3"),
            Response([{"match_key": "c"}], "2-2/3"),
        ]
        with patch.object(precheck, "urlopen", side_effect=pages) as request:
            rows = precheck.rest_rows("matches", {"select": "match_key", "es_resultado": "eq.false"})

        self.assertEqual([row["match_key"] for row in rows], ["a", "b", "c"])
        self.assertEqual(request.call_count, 2)
        queries = [parse_qs(urlparse(call.args[0].full_url).query) for call in request.call_args_list]
        self.assertEqual([query["offset"] for query in queries], [["0"], ["2"]])
        for call, query in zip(request.call_args_list, queries):
            self.assertEqual(query["es_resultado"], ["eq.false"])
            self.assertEqual(query["order"], ["match_key.asc"])
            self.assertEqual(call.args[0].get_header("Prefer"), "count=exact")
            self.assertEqual(call.kwargs["timeout"], 20)

    def test_exact_total_avoids_an_extra_empty_request(self):
        rows = [{"match_key": str(index)} for index in range(precheck.PAGE_SIZE)]
        with patch.object(precheck, "urlopen", return_value=Response(rows, "0-499/500")) as request:
            self.assertEqual(precheck.rest_rows("matches", {}), rows)
        request.assert_called_once()

    def test_missing_total_reads_until_empty_page_even_with_short_pages(self):
        pages = [Response([{"match_key": "a"}], "0-0/*"), Response([])]
        with patch.object(precheck, "urlopen", side_effect=pages) as request:
            self.assertEqual(precheck.rest_rows("matches", {}), [{"match_key": "a"}])
        self.assertEqual(request.call_count, 2)
        last_query = parse_qs(urlparse(request.call_args.args[0].full_url).query)
        self.assertEqual(last_query["offset"], ["1"])

    def test_network_failure_propagates_instead_of_becoming_no_pending(self):
        with patch.object(precheck, "urlopen", side_effect=URLError("unavailable")):
            with self.assertRaises(URLError):
                precheck.rest_rows("matches", {})

    def test_probe_reads_no_match_rows_and_does_not_count_the_table(self):
        with patch.object(precheck, "urlopen", return_value=Response([])) as request:
            precheck.comprobar_central()
        request.assert_called_once()
        consulta = request.call_args.args[0]
        self.assertEqual(parse_qs(urlparse(consulta.full_url).query), {"select": ["match_key"], "limit": ["0"]})
        self.assertIsNone(consulta.get_header("Prefer"))

    def test_calendar_storage_selection_uses_sqlite_only_for_a_central_402(self):
        quota = HTTPError("https://example.invalid/", 402, "Payment Required", {}, io.BytesIO())
        forbidden = HTTPError("https://example.invalid/", 403, "Forbidden", {}, io.BytesIO())
        with tempfile.TemporaryDirectory() as carpeta:
            salida = Path(carpeta) / "github-output"
            with patch.dict(os.environ, {"GITHUB_OUTPUT": str(salida)}), patch.object(
                precheck, "urlopen", side_effect=[Response([]), quota, forbidden]
            ) as request:
                precheck.elegir_destino_calendario()
                precheck.elegir_destino_calendario()
                with self.assertRaises(HTTPError):
                    precheck.elegir_destino_calendario()
            self.assertEqual(request.call_count, 3)
            self.assertEqual(salida.read_text().splitlines(), ["destino=central", "destino=temporada-provincial-sqlite"])

    def test_402_is_identified_without_logging_raw_provider_content(self):
        for reason, label in (("exceed_egress_quota", "transferencia"), ("overdue_payment", "HTTP 402")):
            body = io.BytesIO(json.dumps({"message": reason + " unexpected-provider-detail"}).encode())
            error = HTTPError("https://example.invalid/", 402, "Payment Required", {}, body)
            with self.subTest(reason=reason), patch.object(precheck, "urlopen", side_effect=error):
                with self.assertRaisesRegex(RuntimeError, label) as raised:
                    precheck.rest_rows("matches", {})
                self.assertNotIn("unexpected-provider-detail", str(raised.exception))

    def test_detector_uses_sqlite_only_on_central_402_and_only_when_enabled(self):
        quota = precheck.CentralRestringida("Supabase CENTRAL: cuota de transferencia agotada (HTTP 402).")
        forbidden = HTTPError("https://example.invalid/", 403, "Forbidden", {}, io.BytesIO())
        with tempfile.TemporaryDirectory() as carpeta:
            datos = Path(carpeta)
            (datos / "team_config.json").write_text(json.dumps(CONFIG))
            salida = datos / "output"
            with patch.dict(os.environ, {"GITHUB_OUTPUT": str(salida)}), patch.object(precheck, "SCRIPT_DIR", datos), \
                    patch.object(precheck, "fetch_context", side_effect=[quota, forbidden, quota, ([], {})]) as fetch:
                with self.assertRaises(precheck.CentralRestringida):
                    precheck.main()
                with self.assertRaises(HTTPError):
                    precheck.main(respaldo_provincial=True)
                self.assertFalse(salida.exists())
                precheck.main(respaldo_provincial=True)
                self.assertEqual(salida.read_text().splitlines(), ["destino=temporada-provincial-sqlite", "temporada=2026-2027"])
                salida.unlink()
                precheck.main(respaldo_provincial=True)
                self.assertEqual(salida.read_text().splitlines(), ["destino=central", "pendientes=false", "num=0"])
            self.assertEqual(fetch.call_count, 4)

    def test_unexpected_response_fails(self):
        with patch.object(precheck, "urlopen", return_value=Response({"message": "failure"})):
            with self.assertRaisesRegex(RuntimeError, "Respuesta inesperada"):
                precheck.rest_rows("matches", {})

    def test_missing_configuration_fails_without_network(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(precheck, "urlopen") as request:
            with self.assertRaisesRegex(RuntimeError, "no configurado"):
                precheck.rest_rows("matches", {})
        request.assert_not_called()


class FetchContextTests(unittest.TestCase):
    def test_spring_dst_lookback_includes_every_still_eligible_match_date(self):
        # The spring change removes one local hour. A real 25-hour window
        # starts on March 28, although local wall-clock subtraction says 29.
        now = datetime(2026, 3, 30, 1, 30, tzinfo=precheck.MADRID)
        with patch.object(precheck, "rest_rows", return_value=[]) as read:
            precheck.fetch_context(CONFIG, now)
        self.assertEqual(
            read.call_args.args[1]["and"],
            "(fecha_iso.gte.2026-03-28,fecha_iso.lte.2026-03-30)",
        )

    def test_filters_season_local_dates_team_and_only_requests_retries_for_valid_kickoffs(self):
        matches = [
            {"match_key": "season-a", "fecha": "16/10/2026", "hora": "18:00"},
            {"match_key": "sin-hora", "fecha": "16/10/2026", "hora": ""},
            {"match_key": "season-b", "fecha": "16/10/2026", "hora": "19:30"},
        ]
        retry_rows = [{"match_key": "season-b", "intento": 2, "ultimo": NOW.isoformat()}]
        with patch.object(precheck, "rest_rows", side_effect=[matches, retry_rows]) as read:
            found, retries = precheck.fetch_context(CONFIG, NOW)

        self.assertEqual(found, matches)
        self.assertEqual(retries, {"season-b": {"intentos": 2, "ultimo": NOW.isoformat()}})
        table, params = read.call_args_list[0].args
        self.assertEqual(table, "matches")
        self.assertEqual(params["competitions.season"], "eq.2026-2027")
        self.assertEqual(params["es_resultado"], "eq.false")
        self.assertEqual(params["hora"], "like.*:*")
        self.assertEqual(params["estado"], "in.(proximo,en_curso,esperando_resultado)")
        self.assertEqual(params["and"], "(fecha_iso.gte.2026-10-16,fecha_iso.lte.2026-10-17)")
        self.assertEqual(params["or"], "(local.ilike.*ADESA*,visitante.ilike.*ADESA*)")
        self.assertEqual(read.call_args_list[1].args, ("scraper_retries", {
            "select": "match_key,intento,ultimo",
            "match_key": 'in.("season-a","season-b")',
        }))

    def test_returns_all_matches_without_reading_retries_when_no_kickoff_is_valid(self):
        matches = [{"match_key": str(i), "fecha": "16/10/2026", "hora": hora}
                   for i, hora in enumerate(("", None, "25:00"))]
        with patch.object(precheck, "rest_rows", return_value=matches) as read:
            self.assertEqual(precheck.fetch_context(CONFIG, NOW), (matches, {}))
        read.assert_called_once()
        self.assertEqual(read.call_args.args[0], "matches")

    def test_expired_and_future_windows_skip_retry_read_and_keep_matches(self):
        now = datetime(2026, 12, 12, 21, tzinfo=precheck.MADRID)
        cfg = {**CONFIG, "match_duration_hours": 2, "retry_window_hours": 3}
        matches = [
            {"match_key": "expired", "fecha": "12/12/2026", "hora": "15:59:59"},
            {"match_key": "after-snapshot", "fecha": "12/12/2026", "hora": "19:15"},
        ]
        with patch.object(precheck, "rest_rows", side_effect=[matches]) as read:
            self.assertEqual(precheck.fetch_context(cfg, now), (matches, {}))
        read.assert_called_once()

        # The last instant of the configured retry window is still eligible.
        matches[0]["hora"] = "16:00"
        with patch.object(precheck, "rest_rows", side_effect=[matches, []]) as read:
            precheck.fetch_context(cfg, now)
        self.assertEqual(read.call_args.args[1]["match_key"], 'in.("expired")')

    def test_watch_all_clubs_removes_team_filter_and_skips_retries_when_empty(self):
        with patch.object(precheck, "rest_rows", return_value=[]) as read:
            self.assertEqual(precheck.fetch_context({**CONFIG, "watch_all_clubs": True}, NOW), ([], {}))
        read.assert_called_once()
        self.assertNotIn("or", read.call_args.args[1])

    def test_retry_requests_are_bounded_and_deduplicate_match_keys(self):
        keys = [f"match-{index:02d}" for index in range(21)]
        matches = [{"match_key": key, "fecha": "16/10/2026", "hora": "18:00"} for key in keys + [keys[0]]]
        with patch.object(precheck, "rest_rows", side_effect=[matches, [], []]) as read:
            precheck.fetch_context(CONFIG, NOW)
        self.assertEqual(read.call_count, 3)
        filters = [call.args[1]["match_key"] for call in read.call_args_list[1:]]
        requested_keys = [json.loads("[" + value[4:-1] + "]") for value in filters]
        self.assertEqual([len(batch) for batch in requested_keys], [20, 1])
        self.assertEqual([key for batch in requested_keys for key in batch], keys)


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "pending.json"
        self.snapshot = {
            "created_at": (NOW - timedelta(minutes=3)).isoformat(),
            "config": dict(CONFIG),
            "matches": [{"match_key": "match-a"}],
            "retries": {"match-a": {"intentos": 1, "ultimo": NOW.isoformat()}},
        }
        self.environment = patch.dict(os.environ, {"SCRAPER_PENDING_FILE": str(self.path)})
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def write_snapshot(self, **changes):
        self.path.write_text(json.dumps({**self.snapshot, **changes}), encoding="utf-8")

    def test_fresh_matching_snapshot_avoids_duplicate_database_reads(self):
        self.write_snapshot()
        with patch.object(precheck, "utc_now", return_value=NOW), patch.object(precheck, "fetch_context") as fetch:
            self.assertEqual(precheck.load_context(dict(CONFIG)), (self.snapshot["matches"], self.snapshot["retries"]))
        fetch.assert_not_called()

    def test_snapshot_keeps_retry_history_when_first_due_crosses_the_autumn_clock_change(self):
        created = datetime(2026, 10, 25, 0, 55, tzinfo=timezone.utc)
        first_due = datetime(2026, 10, 25, 1, 5, tzinfo=timezone.utc)
        match = {"fecha": "25/10/2026", "local": "ADESA 80", "visitante": "CB Cádiz",
                 "estado": "proximo", "es_resultado": False}
        matches = [{**match, "match_key": key, "hora": hour}
                   for key, hour in (("ready", "01:20"), ("soon", "02:05"), ("later", "03:00"))]
        retry = {"match_key": "soon", "intento": 2, "ultimo": created.isoformat()}
        (Path(self.directory.name) / "team_config.json").write_text(json.dumps(CONFIG), encoding="utf-8")
        with patch.object(precheck, "utc_now", return_value=created), \
                patch.object(precheck, "SCRIPT_DIR", Path(self.directory.name)), \
                patch.object(precheck, "rest_rows", side_effect=[matches, [retry]]) as read, \
                patch("sys.stdout", new_callable=io.StringIO):
            precheck.main()
        self.assertEqual(read.call_args.args[1]["match_key"], 'in.("ready","soon")')
        with patch.object(precheck, "utc_now", return_value=first_due), \
                patch.object(precheck, "fetch_context") as fetch:
            found, retries = precheck.load_context(CONFIG)
        fetch.assert_not_called()
        self.assertEqual(found, matches)
        self.assertEqual(retries["soon"], {"intentos": 2, "ultimo": created.isoformat()})
        due = precheck.pending_matches(found, retries, CONFIG, first_due)
        self.assertEqual([p["pid"] for p in due], ["ready", "soon"])

    def test_stale_future_or_different_config_refetches(self):
        variants = [
            {"created_at": (NOW - timedelta(minutes=15)).isoformat()},
            {"created_at": (NOW + timedelta(seconds=1)).isoformat()},
            {"config": {**CONFIG, "season": "2025-2026"}},
            {"config": {**CONFIG, "watch_all_clubs": True}},
        ]
        for changes in variants:
            with self.subTest(changes=changes):
                self.write_snapshot(**changes)
                with patch.object(precheck, "utc_now", return_value=NOW), patch.object(precheck, "fetch_context", return_value=([], {})) as fetch:
                    self.assertEqual(precheck.load_context(CONFIG), ([], {}))
                fetch.assert_called_once_with(CONFIG)

    def test_missing_snapshot_fetches_current_database_state(self):
        with patch.object(precheck, "fetch_context", return_value=([], {})) as fetch:
            self.assertEqual(precheck.load_context(CONFIG), ([], {}))
        fetch.assert_called_once_with(CONFIG)

    def test_main_with_no_due_matches_outputs_false_without_snapshot(self):
        (Path(self.directory.name) / "team_config.json").write_text(json.dumps(CONFIG), encoding="utf-8")
        output = Path(self.directory.name) / "output"
        with patch.dict(os.environ, {"GITHUB_OUTPUT": str(output)}), \
                patch.object(precheck, "SCRIPT_DIR", Path(self.directory.name)), \
                patch.object(precheck, "utc_now", return_value=NOW), \
                patch.object(precheck, "fetch_context", return_value=([], {})), \
                patch("sys.stdout", new_callable=io.StringIO):
            precheck.main()
        self.assertEqual(output.read_text(encoding="utf-8"), "pendientes=false\nnum=0\n")
        self.assertFalse(self.path.exists())

    def test_main_database_failure_does_not_output_successful_empty_state(self):
        (Path(self.directory.name) / "team_config.json").write_text(json.dumps(CONFIG), encoding="utf-8")
        output = Path(self.directory.name) / "output"
        with patch.dict(os.environ, {"GITHUB_OUTPUT": str(output)}), \
                patch.object(precheck, "SCRIPT_DIR", Path(self.directory.name)), \
                patch.object(precheck, "fetch_context", side_effect=URLError("unavailable")):
            with self.assertRaises(URLError):
                precheck.main()
        self.assertFalse(output.exists())
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
