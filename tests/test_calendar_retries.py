import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import scraper_competicion as calendar
from scraper_common import build_match_key, seasonal_match_key


class CalendarQuery:
    def __init__(self, database, table):
        self.database = database
        self.table = table
        self.columns = None
        self.deleted = False
        self.keys = []
        self.filters = []
        self.limit_value = None

    @property
    def not_(self):
        return self

    def select(self, columns, **kwargs):
        self.columns = columns
        return self

    def delete(self):
        self.deleted = True
        return self

    def in_(self, column, values):
        self.keys = list(values)
        return self

    def eq(self, column, value):
        self.filters.append((column, value))
        return self

    def order(self, column):
        return self

    def range(self, start, end):
        self.bounds = slice(start, end + 1)
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    def upsert(self, rows, **kwargs):
        return self

    def execute(self):
        if self.table == "competitions" and self.columns == "season":
            return SimpleNamespace(data=[{"season": temporada} for temporada in self.database.source_seasons])
        if self.table == "content_hashes":
            return SimpleNamespace(data=[{"content_hash": self.database.stored_hash}] if self.database.stored_hash else [])
        if self.table == "scraper_retries" and self.deleted:
            self.database.events.append(("retry-delete", self.keys))
            if self.database.fail_delete:
                raise RuntimeError("retry storage unavailable")
            self.database.deleted_batches.append(self.keys)
            return SimpleNamespace(data=[])
        if self.table == "matches" and self.columns:
            if self.database.fail_cleanup:
                raise RuntimeError("match lookup unavailable")
            group = dict(self.filters)["group_id"]
            rows = [row for row in self.database.previous if row.get("group_id", group) == group]
            return SimpleNamespace(data=rows[self.bounds], count=len(rows))
        if self.table == "standings":
            self.database.events.append(("standings", None))
            if self.database.fail_standings:
                raise RuntimeError("standings storage unavailable")
        return SimpleNamespace(data=[{"match_key": key} for key in self.database.current_keys])


class CalendarRpc:
    def __init__(self, database, params):
        self.database = database
        self.params = params

    def execute(self):
        self.database.events.append(("hash-stamp", None))
        if self.database.fail_hash:
            raise RuntimeError("hash storage unavailable")
        self.database.stored_hash = self.params["p_new_hash"]
        return SimpleNamespace(data=True)


class CalendarDatabase:
    def __init__(self, previous):
        self.previous = previous
        self.source_seasons = []
        self.current_keys = []
        self.written = []
        self.events = []
        self.deleted_batches = []
        self.fail_delete = False
        self.fail_upsert = False
        self.fail_cleanup = False
        self.fail_standings = False
        self.fail_hash = False
        self.stored_hash = None
        self.queries = []
        self.rpc_calls = []

    def table(self, name):
        query = CalendarQuery(self, name)
        self.queries.append(query)
        return query

    def rpc(self, name, params):
        self.rpc_calls.append((name, params))
        return CalendarRpc(self, params)

    def write_matches(self, database, rows):
        self.events.append(("upsert", None))
        if self.fail_upsert:
            raise RuntimeError("match storage unavailable")
        self.written = rows
        self.current_keys = [row["match_key"] for row in rows]
        return True


class CalendarRetryTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(calendar, "SEASON", "2026-2027"))

    def make_match(self, visitor="CB Cadiz", hour="16:00"):
        return {
            "fecha": "16/10/2026", "hora": hour, "local": "ADESA 80", "visitante": visitor,
            "es_resultado": False, "marcador_local": None, "marcador_visitante": None,
        }

    def previous(self, match, hour="18:00", state="esperando_resultado"):
        return {
            "local": match["local"],
            "visitante": match["visitante"],
            "match_key": seasonal_match_key(calendar.SEASON, "copa", match["fecha"], match["local"], match["visitante"], "Junior"),
            "hora": hour,
            "estado": state,
        }

    def save(self, database, matches, unchanged=False, standings=None):
        with patch.object(calendar, "get_supabase", return_value=database), \
             patch.object(calendar, "_upsert_competition", return_value="competition-id"), \
             patch.object(calendar, "_upsert_category", return_value="category-id"), \
             patch.object(calendar, "_upsert_group", return_value="group-id"), \
             patch.object(calendar, "_grupo_sin_cambios", return_value=unchanged), \
             patch.object(calendar, "logger"), \
             patch.object(calendar, "_upsert_matches_batch", side_effect=database.write_matches):
            return calendar.guardar_supabase(matches, standings or {}, "Junior", "Grupo A", "Regular", "Copa", "copa", "https://example.test/copa")

    def test_legacy_key_owned_by_another_group_is_not_reused(self):
        match = self.make_match()
        other = {**self.previous(match), "group_id": "other-group"}
        db = CalendarDatabase([other])
        self.save(db, [match])
        scoped_key = db.written[0]["match_key"]
        self.assertNotEqual(scoped_key, other["match_key"])
        self.assertEqual(db.deleted_batches, [])
        again = CalendarDatabase([other, db.written[0]])
        self.save(again, [match])
        self.assertEqual(again.written[0]["match_key"], scoped_key)

    def test_changed_hour_resets_budget_in_both_directions_and_reopens_waiting_matches(self):
        earlier = self.make_match("CB Earlier", "16:00")
        later = self.make_match("CB Later", "20:00")
        database = CalendarDatabase([self.previous(earlier), self.previous(later, state="aplazado")])
        self.assertTrue(self.save(database, [earlier, later]))
        self.assertEqual({row["estado"] for row in database.written}, {"proximo"})
        self.assertEqual(set(database.deleted_batches[0]), {row["match_key"] for row in database.previous})
        self.assertEqual([event[0] for event in database.events], ["retry-delete", "upsert", "hash-stamp"])

    def test_unchanged_hour_preserves_status_and_budget_and_new_matches_have_no_retry_to_clear(self):
        unchanged = self.make_match(hour="18:00")
        new = self.make_match("CB New")
        database = CalendarDatabase([self.previous(unchanged, state="aplazado")])
        self.save(database, [unchanged, new])
        self.assertEqual(database.written[0]["estado"], "aplazado")
        self.assertEqual(database.written[1]["estado"], "proximo")
        self.assertEqual(database.deleted_batches, [])

    def test_cancelled_status_survives_changed_hour(self):
        match = self.make_match()
        database = CalendarDatabase([self.previous(match, state="cancelado")])
        self.save(database, [match])
        self.assertEqual(database.written[0]["estado"], "cancelado")

    def test_retry_deletion_is_bounded_to_changed_match_keys_and_batches_of_fifty(self):
        matches = [self.make_match(f"CB {index}") for index in range(51)]
        previous = [self.previous(match) for match in matches]
        unrelated = {"match_key": "unrelated-match", "hora": "18:00", "estado": "esperando_resultado"}
        database = CalendarDatabase(previous + [unrelated])
        self.save(database, matches)
        self.assertEqual([len(batch) for batch in database.deleted_batches], [50, 1])
        self.assertEqual({key for batch in database.deleted_batches for key in batch}, {row["match_key"] for row in previous})

    def test_failed_match_upsert_resets_only_changed_retry_and_never_stamps_hash(self):
        match = self.make_match()
        database = CalendarDatabase([self.previous(match)])
        database.fail_upsert = True
        with self.assertRaises(RuntimeError):
            self.save(database, [match])
        self.assertEqual(database.deleted_batches, [[database.previous[0]["match_key"]]])
        self.assertEqual(database.rpc_calls, [])
        self.assertEqual(database.stored_hash, None)

    def test_retry_deletion_failure_is_reported(self):
        match = self.make_match()
        database = CalendarDatabase([self.previous(match)])
        database.fail_delete = True
        with self.assertRaises(RuntimeError):
            self.save(database, [match])
        self.assertEqual(database.written, [])
        self.assertEqual(database.rpc_calls, [])

    def test_unchanged_group_hash_skips_match_and_retry_writes(self):
        match = self.make_match()
        database = CalendarDatabase([self.previous(match)])
        self.assertFalse(self.save(database, [match], unchanged=True))
        self.assertEqual(database.events, [])

    def test_partial_score_or_calendar_containing_only_byes_cannot_replace_saved_group(self):
        valid = self.make_match()
        broken = {**self.make_match("CB Puerto"), "marcador_local": 42}
        for incoming in ([valid, broken], [self.make_match("DESCANSA")], []):
            with self.subTest(incoming=incoming):
                database = CalendarDatabase([self.previous(valid, state="finalizado")])
                with self.assertRaisesRegex(RuntimeError, "incompleto"):
                    self.save(database, incoming)
                self.assertEqual(database.events, [])
                self.assertEqual(database.queries, [])

    def test_stale_mixed_or_undated_calendar_cannot_write_into_new_season(self):
        partido = self.make_match()
        viejo = {**partido, "fecha": "30/06/2026"}
        sin_fecha = {**partido, "fecha": ""}
        for grupo in ([viejo], [viejo, partido], [sin_fecha], [{**partido, "fecha": "01/07/2027"}]):
            with self.subTest(grupo=grupo):
                db = CalendarDatabase([])
                with self.assertRaisesRegex(calendar.CalendarioIncompleto, "2026-2027"):
                    self.save(db, grupo)
                self.assertEqual([q.table for q in db.queries], ["competitions"])
                self.assertEqual(db.events, [])
        db = CalendarDatabase([])
        self.assertTrue(self.save(db, [sin_fecha, {**partido, "fecha": "01/07/2026"}]))
        self.assertEqual(len(db.written), 2)

    def test_published_competition_id_keeps_postponed_july_game_in_its_original_season(self):
        normal = self.make_match()
        aplazado = {**self.make_match("CB Puerto"), "fecha": "12/07/2027"}
        db = CalendarDatabase([])
        db.source_seasons = ["2026-2027"]
        self.assertTrue(self.save(db, [normal, aplazado]))
        self.assertEqual(len(db.written), 2)
        with patch.object(calendar, "SEASON", "2027-2028"):
            with self.assertRaises(calendar.CalendarioIncompleto):
                self.save(db, [aplazado])
            self.assertEqual(len(db.written), 2)

    def test_reused_id_requires_verified_url_and_season_and_consistent_new_calendar(self):
        normal = self.make_match()
        siguiente = {**normal, "fecha": "16/10/2027"}
        db = CalendarDatabase([])
        db.source_seasons = ["2026-2027"]
        with patch.object(calendar, "SEASON", "2027-2028"):
            with self.assertRaisesRegex(calendar.CalendarioIncompleto, "competition_season_overrides"):
                self.save(db, [siguiente])
            with patch.dict(calendar._CFG, competition_season_overrides={"https://example.test/copa": "2027-2028"}):
                for calendario in ([normal], [normal, siguiente]):
                    with self.assertRaises(calendar.CalendarioIncompleto):
                        self.save(db, calendario)
                self.assertEqual(db.written, [])
                self.assertTrue(self.save(db, [siguiente]))
                self.assertTrue(db.written[0]["match_key"].startswith("2027-2028_"))
                with patch.object(calendar, "SEASON", "2026-2027"):
                    with self.assertRaises(calendar.CalendarioIncompleto):
                        self.save(db, [siguiente])

    def test_invalid_historical_final_returns_to_pending_and_allows_next_scores(self):
        partido = self.make_match()
        corregido = {**partido, "es_resultado": True, "marcador_local": 74, "marcador_visitante": 67}
        for ml, mv in [(None, None), (64, None), (-1, 23), (True, 16)]:
            db = CalendarDatabase([{**self.previous(partido, state="finalizado"), "marcador_local": ml, "marcador_visitante": mv}])
            self.save(db, [partido, {**corregido, "visitante": "CB Nuevo"}])
            self.assertEqual((db.written[0]["estado"], db.written[0]["marcador_local"]), ("proximo", None))
            self.assertEqual(db.written[1]["marcador_local"], 74)

    def test_mismatch_in_historical_teams_preserves_row_and_never_reverses_an_unrelated_score(self):
        partido = self.make_match()
        anterior = {**self.previous(partido, state="finalizado"), "visitante": "Puerto",
                    "marcador_local": 64, "marcador_visitante": 61}
        db = CalendarDatabase([anterior])
        nuevo = {**self.make_match("Jerez"), "es_resultado": True, "marcador_local": 53, "marcador_visitante": 51}
        self.save(db, [partido, nuevo])
        self.assertEqual([fila["visitante"] for fila in db.written], ["Jerez"])
        self.assertFalse(any(q.deleted and q.table == "matches" for q in db.queries))
        self.assertNotEqual(db.stored_hash, calendar._hash_partidos([partido, nuevo]))

    def test_missing_historical_score_preserves_its_id_and_allows_new_scores_in_same_group(self):
        primero = self.make_match()
        clave = build_match_key(primero["fecha"], primero["local"], primero["visitante"], "Junior")
        anterior = {**primero, "match_key": clave, "estado": "finalizado", "es_resultado": True,
                    "marcador_local": 53, "marcador_visitante": 41}
        nuevo = {**self.make_match("CB Puerto"), "es_resultado": True,
                 "marcador_local": 61, "marcador_visitante": 60}
        omitido = {**primero, "visitante": primero["local"], "local": primero["visitante"]}
        db = CalendarDatabase([anterior])
        with patch.object(calendar, "calcular_clasificacion", wraps=calendar.calcular_clasificacion) as clasificar:
            self.save(db, [omitido, nuevo])
        conservado, recibido = db.written
        self.assertEqual((conservado["match_key"], conservado["marcador_local"], conservado["marcador_visitante"]),
                         (clave, 41, 53))
        self.assertEqual((recibido["marcador_local"], recibido["marcador_visitante"]), (61, 60))
        resumen = calendar.calcular_clasificacion(*clasificar.call_args.args)["clasificacion"]
        adesa = next(fila for fila in resumen if fila["equipo"] == "ADESA 80")
        self.assertEqual((adesa["partidos_ganados"], adesa["puntos_favor"]), (2, 114))

    def test_unconfirmed_zero_remains_pending_until_explicitly_finished(self):
        fila = {**self.make_match(), "es_resultado": True, "marcador_local": 0, "marcador_visitante": 0}
        db = CalendarDatabase([])
        self.save(db, [fila])
        pendiente = db.written[0]
        self.assertEqual((pendiente["estado"], pendiente["marcador_local"]), ("proximo", None))
        confirmado = {**fila, "finalizado_explicito": True}
        self.assertNotEqual(calendar._hash_partidos([fila]), calendar._hash_partidos([confirmado]))
        db = CalendarDatabase([pendiente])
        self.save(db, [confirmado])
        final = db.written[0]
        self.assertEqual((final["estado"], final["marcador_local"], final["marcador_visitante"]), ("finalizado", 0, 0))
        db = CalendarDatabase([final])
        self.save(db, [self.make_match()])
        conservado = db.written[0]
        self.assertEqual((conservado["estado"], conservado["marcador_local"], conservado["marcador_visitante"]), ("finalizado", 0, 0))

    def test_conflicting_rows_do_not_overwrite_results_or_count_an_encounter_twice(self):
        primero = {**self.make_match(), "es_resultado": True, "marcador_local": 68, "marcador_visitante": 59}
        db = CalendarDatabase([])
        with self.assertRaisesRegex(calendar.CalendarioIncompleto, "contradictorios"):
            self.save(db, [primero, {**primero, "marcador_visitante": 61}])
        self.assertEqual(db.events, [])
        with patch.object(calendar, "calcular_clasificacion", wraps=calendar.calcular_clasificacion) as clasificar:
            self.save(db, [primero, dict(primero)])
        self.assertEqual(len(db.written), 1)
        self.assertEqual(len(clasificar.call_args.args[0]), 1)

    def test_un_provisional_no_se_publica_ni_puntua_y_se_detecta_el_cierre_posterior(self):
        for ml, mv, estado in ((0, 0, ""), (60, 42, "En curso")):
            with self.subTest(ml=ml, mv=mv):
                pendiente = {**self.make_match(), "marcador_local": ml, "marcador_visitante": mv,
                             "es_resultado": True, "estado": estado}
                final = {**pendiente, "estado": "finalizado", "finalizado_explicito": True}
                db = CalendarDatabase([])
                self.save(db, [pendiente])
                self.assertEqual((db.written[0]["marcador_local"], db.written[0]["marcador_visitante"],
                                  db.written[0]["es_resultado"], db.written[0]["estado"]), (None, None, False, "proximo"))
                self.assertEqual(calendar.calcular_clasificacion([pendiente], "Junior", "Regular", "A")["clasificacion"], [])
                self.assertNotEqual(calendar._hash_partidos([pendiente]), calendar._hash_partidos([final]))
                self.save(db, [final])
                self.assertEqual((db.written[0]["marcador_local"], db.written[0]["marcador_visitante"],
                                  db.written[0]["es_resultado"], db.written[0]["estado"]), (ml, mv, True, "finalizado"))

    def test_hash_comparison_is_read_only_and_scoped_to_the_group(self):
        database = CalendarDatabase([])
        database.stored_hash = "previous-hash"
        self.assertTrue(calendar._grupo_sin_cambios(database, "group-id", "previous-hash"))
        self.assertFalse(calendar._grupo_sin_cambios(database, "group-id", "new-hash"))
        self.assertEqual(database.rpc_calls, [])
        self.assertEqual(database.stored_hash, "previous-hash")
        query = database.queries[-1]
        self.assertEqual(query.columns, "content_hash")
        self.assertEqual(query.filters, [("entity_type", "group"), ("entity_id", "group-id")])
        self.assertEqual(query.limit_value, 1)

    def test_hash_stamps_after_standings_and_all_other_writes(self):
        match = self.make_match()
        database = CalendarDatabase([self.previous(match)])
        self.save(database, [match], standings={"clasificacion": [{"equipo": "ADESA 80", "posicion": 1}]})
        self.assertEqual([event[0] for event in database.events], ["retry-delete", "upsert", "standings", "standings", "hash-stamp"])
        self.assertEqual(database.stored_hash, calendar._hash_partidos([match]))

    def test_cleanup_or_standings_failure_never_stamps_hash(self):
        for failure in ["fail_cleanup", "fail_standings"]:
            with self.subTest(failure=failure):
                match = self.make_match()
                database = CalendarDatabase([self.previous(match)])
                setattr(database, failure, True)
                with self.assertRaises(RuntimeError):
                    self.save(database, [match], standings={"clasificacion": [{"equipo": "ADESA 80"}]})
                self.assertEqual(database.rpc_calls, [])

    def test_hash_stamp_failure_keeps_data_and_allows_safe_repetition(self):
        match = self.make_match()
        database = CalendarDatabase([self.previous(match)])
        database.fail_hash = True
        self.assertTrue(self.save(database, [match]))
        self.assertEqual(len(database.written), 1)
        self.assertIsNone(database.stored_hash)


class CalendarFailureTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_incomplete_group_preserves_its_data_and_allows_the_next_group(self):
        page = MagicMock()
        page.url = "https://example.test/competition"
        page.goto = AsyncMock()
        page.locator.return_value.count = AsyncMock(return_value=0)
        def opciones(*nombres):
            return [{"text": nombre, "value": nombre} for nombre in nombres]
        errores = []
        with (
            patch.object(calendar, "abrir_pagina", AsyncMock()),
            patch.object(calendar, "esperar_pagina", AsyncMock(return_value=True)),
            patch.object(calendar, "esperar_dropdown_con_opciones", AsyncMock()),
            patch.object(calendar, "pausa", AsyncMock()),
            patch.object(calendar, "obtener_nombre_competicion", AsyncMock(return_value="Copa")),
            patch.object(calendar, "seleccionar_dropdown", AsyncMock(return_value=True)),
            patch.object(calendar, "obtener_opciones", AsyncMock(side_effect=[
                opciones("Junior"), opciones("Regular"), opciones("A", "B"),
            ])),
            patch.object(calendar, "extraer_partidos_pagina", AsyncMock(side_effect=[
                RuntimeError("Jornada sin tabla"), [{
                    "local": "CB Cádiz", "visitante": "CB Puerto", "fecha": "29/11/2026", "hora": "18:00",
                    "marcador_local": 72, "marcador_visitante": 69, "es_resultado": True,
                    "pabellon": "Municipal", "jornada": "Jornada 3",
                }],
            ])),
            patch.object(calendar, "calcular_clasificacion", return_value={}),
            patch.object(calendar, "guardar_supabase", return_value=True) as guardar,
        ):
            total = await calendar.scrape_una_competicion(page, page.url, errores_grupo=errores)
        self.assertEqual(total, (1, "Copa", 1, 0))
        self.assertEqual([e["grupo"] for e in errores], ["A"])
        self.assertIn("Jornada sin tabla", errores[0]["error"])
        guardar.assert_called_once()
        self.assertEqual(guardar.call_args.args[3], "B")

    async def test_quota_failure_in_direct_calendar_run_never_opens_chromium(self):
        sb = MagicMock()
        sb.table.return_value.insert.return_value.execute.side_effect = RuntimeError("exceed_egress_quota")
        with patch.object(calendar, "get_supabase", return_value=sb), \
             patch.object(calendar, "crear_browser", new_callable=AsyncMock) as browser:
            with self.assertRaisesRegex(RuntimeError, "cuota de transferencia"):
                await calendar.scrape_todas()
        browser.assert_not_awaited()

    async def test_browser_start_failure_finishes_the_admin_run(self):
        with patch.object(calendar, "_run_comenzar", return_value="run-id"), \
             patch.object(calendar, "_run_finalizar") as finalize, \
             patch.object(calendar, "crear_browser", new=AsyncMock(side_effect=RuntimeError("Chromium no disponible"))):
            with self.assertRaisesRegex(RuntimeError, "Chromium"):
                await calendar.scrape_todas()
        self.assertEqual(finalize.call_args.args[:2], ("run-id", "failed"))
        self.assertEqual(finalize.call_args.kwargs["errors"], [{"error": "Chromium no disponible"}])

    async def test_partial_failure_is_visible_while_other_competitions_finish(self):
        urls = [f"https://example.test/competition-{index}" for index in range(3)]
        page = SimpleNamespace(goto=AsyncMock())
        browser = SimpleNamespace(close=AsyncMock())
        playwright = SimpleNamespace(stop=AsyncMock())
        with patch.object(calendar, "COMPETITIONS_FROM_DB", False), \
             patch.object(calendar, "COMPETICIONES", urls), \
             patch.object(calendar, "logger"), \
             patch.object(calendar, "_run_comenzar", return_value="run-id"), \
             patch.object(calendar, "_run_finalizar") as finalize, \
             patch.object(calendar, "crear_browser", new=AsyncMock(return_value=(playwright, browser, None, page))), \
             patch.object(calendar, "resolver_urls_actuales", new=AsyncMock(return_value=urls)), \
             patch.object(calendar, "pausa", new=AsyncMock()), \
             patch.object(calendar, "scrape_una_competicion", new=AsyncMock(side_effect=[
                 (2, "first", 1, 0), RuntimeError("second competition failed"), (3, "third", 1, 0),
             ])) as scrape:
            self.assertTrue(await calendar.scrape_todas())
        self.assertEqual(scrape.await_count, 3)
        self.assertEqual([call.args[1] for call in scrape.await_args_list], urls)
        self.assertEqual(finalize.call_args.args, ("run-id", "failed"))
        self.assertEqual(finalize.call_args.kwargs["comps"], 3)
        self.assertEqual(finalize.call_args.kwargs["matches_upserted"], 5)
        self.assertEqual(finalize.call_args.kwargs["groups_scraped"], 2)
        self.assertEqual(finalize.call_args.kwargs["errors"], [{"url": urls[1], "error": "second competition failed"}])
        browser.close.assert_awaited_once()
        playwright.stop.assert_awaited_once()

    async def test_denegacion_de_la_primera_competicion_detiene_el_calendario(self):
        urls = ["https://fab.test/delegacion-competicion-1/a", "https://fab.test/delegacion-competicion-2/b"]
        for paralelo in (False, True):
            with (
                self.subTest(paralelo=paralelo),
                patch.object(calendar, "COMPETITIONS_FROM_DB", False),
                patch.object(calendar, "COMPETICIONES", urls),
                patch.object(calendar, "_run_comenzar"),
                patch.object(calendar, "_run_finalizar") as finalizar,
                patch.object(calendar, "registrar_restriccion") as registrar,
                patch.object(calendar, "crear_browser", AsyncMock(return_value=(AsyncMock(), AsyncMock(), None, None))),
                patch.object(calendar, "resolver_urls_actuales", AsyncMock(return_value=urls)),
                patch.object(calendar, "scrape_una_competicion", AsyncMock(side_effect=calendar.FuenteRestringida("HTTP 403"))) as leer,
                patch.object(calendar, "guardar_supabase") as guardar,
                self.assertRaises(calendar.FuenteRestringida),
            ):
                await calendar.scrape_todas(parallel=paralelo)
            self.assertEqual([llamada.args[1] for llamada in leer.await_args_list], [urls[0]])
            guardar.assert_not_called()
            registrar.assert_called_once_with(None)
            self.assertEqual(finalizar.call_args.args[1], "failed")

    async def test_initial_page_load_failure_raises_instead_of_empty_success(self):
        page = SimpleNamespace(goto=AsyncMock(), url="https://example.test/competition")
        with patch.object(calendar, "logger"), \
             patch.object(calendar, "abrir_pagina", AsyncMock()), \
             patch.object(calendar, "esperar_pagina", new=AsyncMock(return_value=False)):
            with self.assertRaisesRegex(RuntimeError, "No se pudo cargar"):
                await calendar.scrape_una_competicion(page, page.url)

    async def test_missing_categories_raises_instead_of_empty_success(self):
        page = SimpleNamespace(goto=AsyncMock(), url="https://example.test/competition")
        with patch.object(calendar, "logger"), \
             patch.object(calendar, "abrir_pagina", AsyncMock()), \
             patch.object(calendar, "esperar_pagina", new=AsyncMock(return_value=True)), \
             patch.object(calendar, "esperar_dropdown_con_opciones", new=AsyncMock()), \
             patch.object(calendar, "pausa", new=AsyncMock()), \
             patch.object(calendar, "obtener_nombre_competicion", new=AsyncMock(return_value="Copa")), \
             patch.object(calendar, "obtener_opciones", new=AsyncMock(return_value=[{"value": "", "text": "Seleccionar"}])):
            with self.assertRaisesRegex(RuntimeError, "no tiene categorías"):
                await calendar.scrape_una_competicion(page, page.url)
            self.assertEqual(await calendar.scrape_una_competicion(page, page.url, solo_grupos_club=True),
                             (0, "Copa", 0, 0))


if __name__ == "__main__":
    unittest.main()
