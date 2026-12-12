import os
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, call, patch

from agenda_club import AgendaClub
import marcadores_club as club

INICIO = datetime(2026, 12, 12, 17, tzinfo=timezone.utc)  # 18:00 Madrid
PARTIDO = {"id": "p1", "group_id": "g1", "hora": "18:00", "fecha": "12/12/2026",
           "local": "ADESA 80", "visitante": "Rival", "competicion": "Copa", "categoria": "Cadete",
           "fase": "Regular", "grupo": "A", "temporada": "2026-2027", "jornada": "Jornada 4"}
CONFIG = {"team_name": "ADESA 80", "season": "2026-2027",
          "club_results_url": "https://www.andaluzabaloncesto.org/cadiz/resultados-club-196/adesa-80",
          "competitions": ["https://www.andaluzabaloncesto.org/cadiz/delegacion-competicion-1/copa"]}


class Agenda(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporal = TemporaryDirectory()
        self.addCleanup(temporal.cleanup)
        self.ruta = Path(temporal.name) / "agenda.json"
        self.agenda = AgendaClub(self.ruta)

    def preparar(self):
        self.agenda.actualizar({"inicios": [INICIO.isoformat(), INICIO.isoformat()]}, INICIO)
        self.agenda.ficha_disponible(INICIO)

    def test_solo_mientras_club_puede_admitir_el_marcador(self):
        self.preparar()
        releida = AgendaClub(self.ruta)
        for minutos, esperado in ((119, False), (120, True), (360, True), (361, False)):
            self.assertEqual(bool(releida.activos(INICIO + timedelta(minutes=minutos))), esperado)
        releida.interrumpir_rapidos()
        self.assertFalse(AgendaClub(self.ruta).activos(INICIO + timedelta(hours=2)))

    def test_agenda_y_confirmacion_de_acceso_caducan_por_separado(self):
        ahora = INICIO + timedelta(hours=2)
        for horas_agenda, dias_ficha in ((17, 1), (2, 8)):
            self.agenda.actualizar({"inicios": [INICIO.isoformat()]}, ahora-timedelta(hours=horas_agenda))
            self.agenda.ficha_disponible(ahora-timedelta(days=dias_ficha))
            self.assertFalse(self.agenda.activos(ahora))

    def test_un_horario_sigue_activo_mientras_quede_otro_partido(self):
        self.preparar()
        ahora = INICIO + timedelta(hours=3)
        otro = {**PARTIDO, "id": "p2"}
        antiguo = {**PARTIDO, "fecha": "09/12/2026"}
        sin_hora = {**PARTIDO, "hora": ""}
        self.assertEqual(self.agenda.pendientes_rapidos([antiguo, otro, sin_hora], ahora, lista_completa=True), [otro])
        self.agenda.pendientes_rapidos([], ahora, lista_completa=False)
        self.assertTrue(AgendaClub(self.ruta).activos(ahora))
        self.agenda.pendientes_rapidos([antiguo, sin_hora], ahora, lista_completa=True)
        self.assertFalse(AgendaClub(self.ruta).activos(ahora))

    def entorno_reanudacion(self, hasta):
        carpeta = self.ruta.parent
        pausa = carpeta / "pausa.json"
        pausa.write_text(json.dumps({"hasta": hasta.isoformat()}))
        return {"FAB_RITMO_CLUB": "rapido", "FAB_ESTADO_CLUB": str(self.ruta), "FAB_PAUSA_ARCHIVO": str(pausa),
                "GITHUB_OUTPUT": str(carpeta / "salida"), "RUNNER_TEMP": str(carpeta), "FAB_PENDIENTES_ARCHIVO": ""}

    async def test_tras_la_pausa_el_rapido_usa_el_snapshot_completo_y_una_sola_ficha(self):
        ahora = INICIO + timedelta(hours=2)
        env = self.entorno_reanudacion(ahora)
        # La agenda antigua carece de pausa_atendida y la denegación previa deshabilitó la ficha.
        self.ruta.write_text(json.dumps({"leida": 0, "ficha_ok": 0, "inicios": []}))
        (self.ruta.parent / "team_config.json").write_text(json.dumps(CONFIG))
        antiguo = {**PARTIDO, "fecha": "09/12/2026", "hora": ""}
        reciente = {**PARTIDO, "id": "p2", "competicion": antiguo["competicion"], "grupo": "B", "group_id": "g2"}
        partidos = [antiguo, reciente]
        with patch.dict(os.environ, env), patch.object(club, "utc_now", return_value=ahora), \
                patch.object(club, "api_club", side_effect=[{"partidos": partidos}, {"inicios": [INICIO.isoformat()]}]) as api:
            await club.main(comprobar=True)
            self.assertEqual(api.call_args_list, [call(), call(agenda=True)])
        salida = dict(linea.split("=", 1) for linea in Path(env["GITHUB_OUTPUT"]).read_text().splitlines())
        self.assertEqual((salida["ritmo"], salida["pendientes"]), ("reanudar", "true"))
        archivo = self.ruta.parent / salida["archivo"]
        self.assertEqual(json.loads(archivo.read_text()), partidos)
        clave = ("1", "copa", "cadete", "regular", "a")
        fila = {**antiguo, "es_resultado": True, "marcador_local": 67, "marcador_visitante": 61}
        with patch.dict(os.environ, {**env, "FAB_RITMO_CLUB": salida["ritmo"], "FAB_PENDIENTES_ARCHIVO": archivo.name}), \
                patch.object(club, "utc_now", return_value=ahora), \
                patch.object(club, "__file__", str(self.ruta.parent / "marcadores_club.py")), \
                patch.object(club, "leer_ficha_club", return_value={clave: [fila]}) as ficha, \
                patch.object(club, "abrir_navegador", new_callable=AsyncMock) as navegador, \
                patch.object(club, "api_club", return_value={"guardados": 1}) as api:
            await club.main()
            ficha.assert_called_once()
            navegador.assert_not_awaited()
            api.assert_called_once()
            publicado = api.call_args.args[0]["resultados"]
            self.assertEqual([(r["id"], r["marcador_local"], r["marcador_visitante"]) for r in publicado],
                             [("p1", 67, 61)])
        self.assertFalse(archivo.exists())
        self.assertTrue(AgendaClub(self.ruta).activos(ahora))

    async def test_sin_pendientes_un_vencimiento_se_consume_una_vez_aunque_antes_hubiera_ventana(self):
        self.preparar()
        ahora = INICIO + timedelta(hours=2)
        env = self.entorno_reanudacion(ahora)
        with patch.dict(os.environ, env), patch.object(club, "utc_now", return_value=ahora), \
                patch.object(club, "api_club", return_value={"partidos": []}) as api, \
                patch.object(club, "leer_ficha_club") as ficha:
            await club.main(comprobar=True)
            await club.main(comprobar=True)
            api.assert_called_once_with()
            ficha.assert_not_called()
        self.assertFalse(AgendaClub(self.ruta).activos(ahora))
        self.assertEqual(Path(env["GITHUB_OUTPUT"]).read_text().splitlines(), ["pendientes=false"] * 2)

    async def test_error_de_club_se_reintenta_en_el_general_no_en_cada_tick_rapido(self):
        self.preparar()
        hasta = INICIO + timedelta(hours=2)
        env = self.entorno_reanudacion(hasta)
        with patch.dict(os.environ, env), patch.object(club, "utc_now", return_value=hasta), \
                patch.object(club, "api_club", side_effect=[OSError("CLUB no disponible"),
                                                         {"partidos": []}, {"inicios": []}]) as api:
            with self.assertRaisesRegex(OSError, "no disponible"):
                await club.main(comprobar=True)
            await club.main(comprobar=True)
            self.assertEqual(api.call_args_list, [call()])
            with patch.dict(os.environ, {"FAB_RITMO_CLUB": "general"}):
                await club.main(comprobar=True)
            self.assertEqual(api.call_args_list, [call(), call(), call(agenda=True)])

    async def test_general_atiende_el_vencimiento_y_una_segunda_pausa_respeta_su_propia_fecha(self):
        ahora = INICIO + timedelta(hours=2)
        env = self.entorno_reanudacion(ahora)
        with patch.dict(os.environ, env), patch.object(club, "utc_now", return_value=ahora), \
                patch.object(club, "api_club", side_effect=[{"partidos": [PARTIDO]}, {"inicios": []}]) as api:
            with patch.dict(os.environ, {"FAB_RITMO_CLUB": "general"}):
                await club.main(comprobar=True)
            self.assertIn("ritmo=general", Path(env["GITHUB_OUTPUT"]).read_text().splitlines())
            await club.main(comprobar=True)
            self.assertEqual(api.call_count, 2)
        siguiente = ahora + timedelta(minutes=45)
        env = self.entorno_reanudacion(siguiente)
        with patch.dict(os.environ, env), patch.object(club, "api_club", return_value={"partidos": []}) as api:
            with patch.object(club, "utc_now", return_value=siguiente - timedelta(microseconds=1)):
                await club.main(comprobar=True)
                api.assert_not_called()
            with patch.object(club, "utc_now", return_value=siguiente):
                await club.main(comprobar=True)
                await club.main(comprobar=True)
                api.assert_called_once_with()

    async def test_un_tick_sin_ventana_no_consulta_club_ni_fab(self):
        self.agenda.actualizar({"inicios": [INICIO.isoformat()]}, INICIO)
        with patch.dict(os.environ, {"FAB_RITMO_CLUB": "rapido", "FAB_ESTADO_CLUB": str(self.ruta),
                                     "GITHUB_OUTPUT": ""}), patch.object(club, "api_club") as api, \
                patch.object(club, "recuperar", new_callable=AsyncMock) as recuperar, \
                patch.object(club, "utc_now", return_value=INICIO + timedelta(hours=2)):
            await club.main(comprobar=True)
            api.assert_not_called()
            recuperar.assert_not_awaited()

    async def test_restriccion_de_la_ficha_desactiva_rapidos_y_registra_la_pausa(self):
        self.preparar()
        temporal = self.ruta.parent / "fab-pendientes-prueba"
        temporal.write_text(json.dumps([PARTIDO]))
        ahora = INICIO + timedelta(hours=2)
        error = club.FuenteRestringida("HTTP 429")
        error.retry_after = "900"
        env = {"FAB_RITMO_CLUB": "rapido", "FAB_ESTADO_CLUB": str(self.ruta),
               "FAB_PENDIENTES_ARCHIVO": temporal.name, "RUNNER_TEMP": str(temporal.parent)}
        with patch.dict(os.environ, env), patch.object(club, "utc_now", return_value=ahora), \
                patch.object(club, "recuperar", new_callable=AsyncMock, side_effect=error), \
                patch.object(club, "registrar_restriccion") as registrar, patch.object(club, "api_club") as api:
            with self.assertRaises(club.FuenteRestringida):
                await club.main()
            registrar.assert_called_once_with("900", diagnostico=None)
            api.assert_not_called()
        self.assertFalse(AgendaClub(self.ruta).activos(ahora))

    async def test_rapido_lee_una_ficha_y_deja_los_grupos_para_la_general(self):
        leer, publicar = AsyncMock(), Mock()
        with patch.object(club, "leer_ficha_club", return_value={}) as ficha:
            await club.recuperar([PARTIDO, {**PARTIDO, "id": "p2", "grupo": "B"}], CONFIG, leer,
                                 publicar, solo_ficha=True)
            ficha.assert_called_once()
            leer.assert_not_awaited()
            publicar.assert_not_called()
        with patch.object(club, "leer_ficha_club", side_effect=ValueError("Sin calendario")):
            with self.assertRaises(ValueError):
                await club.recuperar([PARTIDO], CONFIG, leer, publicar, solo_ficha=True)
            leer.assert_not_awaited()
