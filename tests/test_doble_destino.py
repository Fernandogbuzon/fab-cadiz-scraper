import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import scraper_competicion as calendario


class CalendarioCompartido(unittest.TestCase):
    def setUp(self):
        carpeta = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.base = carpeta / "temporada.sqlite"
        self.salida = carpeta / "salida"
        self.salida.touch()
        self.configurada = calendario.PROVINCE_BASE_URL + "/delegacion-competicion-1/copa-configurada"
        self.descubierta = calendario.PROVINCE_BASE_URL + "/delegacion-competicion-2/copa-descubierta"
        self.pagina = MagicMock()
        self.pagina.is_closed.return_value = False
        self.pagina.goto = AsyncMock()
        self.navegador = MagicMock()
        self.navegador.close = AsyncMock()
        self.navegador.is_connected.return_value = True
        self.pagina.locator.return_value.count = AsyncMock(return_value=0)
        self.enterContext(patch.dict(os.environ, FAB_PAUSA_ARCHIVO=str(carpeta / "pausa.json"),
                                     GITHUB_OUTPUT=str(self.salida), GITHUB_ENV=str(carpeta / "entorno"),
                                     GITHUB_STEP_SUMMARY=str(carpeta / "resumen")))
        self.enterContext(patch.object(sys, "argv", ["scraper", "--temporada-sqlite", str(self.base), "--espejo-central"]))
        self.enterContext(patch.dict(calendario._CFG, discover_club_competitions=True))
        fila = dict(fecha="29/11/2026", hora="18:00", marcador_local=60, marcador_visitante=58,
                    es_resultado=True, pabellon="Municipal", jornada="Jornada 2")
        self.filas = [
            [dict(fila, local="CB Cádiz", visitante="CB Jerez")],
            [dict(fila, local="ADESA 80", visitante="CB Puerto")],
            [dict(fila, local="CB Arcos", visitante="CB Chiclana")],
        ]

        def simular(nombre, **opciones):
            return self.enterContext(patch.object(calendario, nombre, **opciones))

        def abrir(pagina, url):
            pagina.url = url

        def opciones(pagina, selector):
            nombres = ["Júnior"] if selector == calendario.SEL_CAT else ["Regular"]
            if selector == calendario.SEL_GRUPO:
                nombres = ["A"] if pagina.url == self.configurada else ["A", "B"]
            return [{"text": nombre, "value": nombre} for nombre in nombres]

        simular("COMPETITIONS_FROM_DB", new=False)
        simular("COMPETICIONES", new=[self.configurada])
        simular("_run_comenzar", return_value="run-id")
        self.finalizar = simular("_run_finalizar")
        simular("get_supabase", side_effect=AssertionError("Acceso inesperado a Supabase"))
        simular("crear_browser", new=AsyncMock(return_value=(AsyncMock(), self.navegador, None, self.pagina)))
        self.indice = simular("resolver_urls_actuales", new=AsyncMock(return_value=[self.configurada, self.descubierta]))
        self.abrir = simular("abrir_pagina", new=AsyncMock(side_effect=abrir))
        simular("esperar_pagina", new=AsyncMock(return_value=True))
        simular("esperar_dropdown_con_opciones", new=AsyncMock())
        simular("seleccionar_dropdown", new=AsyncMock(return_value=True))
        self.opciones = simular("obtener_opciones", new=AsyncMock(side_effect=opciones))
        simular("obtener_nombre_competicion", new=AsyncMock(side_effect=["Copa configurada", "Copa descubierta"]))
        simular("pausa", new=AsyncMock())
        self.leer = simular("extraer_partidos_pagina", new=AsyncMock(side_effect=self.filas))
        simular("registrar_aliases_club")
        self.central = simular("guardar_supabase", side_effect=[True, False])

    def comprobar_lecturas(self):
        self.indice.assert_awaited_once()
        self.assertEqual(self.abrir.await_count, 2)
        self.assertEqual(self.leer.await_count, 3)
        with sqlite3.connect(self.base) as db:
            partidos = db.execute("SELECT COUNT(*) FROM partidos WHERE es_resultado=1").fetchone()[0]
        self.assertEqual(partidos, 3)

    def test_una_lectura_para_ambos_destinos_con_los_ambitos_y_metricas_propios(self):
        calendario.main()
        self.comprobar_lecturas()
        self.assertEqual([llamada.args[0][0]["local"] for llamada in self.central.call_args_list],
                         ["CB Cádiz", "ADESA 80"])
        self.finalizar.assert_called_once_with("run-id", "completed", comps=2, groups_scraped=1,
                                              groups_skipped=1, matches_upserted=2, errors=[])
        self.assertEqual(self.salida.read_text().splitlines(),
                         ["central_intentada=true", "provincial_recorrida=true", "provincial_completa=true"])

    def test_una_cuota_sobrevenida_deja_la_provincial_completa(self):
        self.central.side_effect = calendario.CentralRestringida("cuota de transferencia agotada")
        with self.assertRaises(SystemExit):
            calendario.main()
        self.comprobar_lecturas()
        self.central.assert_called_once()
        self.assertEqual(self.finalizar.call_args.args, ("run-id", "failed"))
        self.assertEqual(self.finalizar.call_args.kwargs["matches_upserted"], 0)
        self.assertEqual(self.salida.read_text().splitlines(),
                         ["central_intentada=true", "provincial_recorrida=true", "provincial_completa=true"])

    def test_un_grupo_parcial_no_llega_a_la_reconciliacion_de_central(self):
        self.filas[0].append(dict(self.filas[0][0], local="CB Sin Fecha", fecha="31/02/2026"))
        self.central.side_effect = [True]
        with self.assertRaises(SystemExit):
            calendario.main()
        self.comprobar_lecturas()
        self.central.assert_called_once()
        self.assertEqual(self.central.call_args.args[0][0]["local"], "ADESA 80")
        self.assertEqual(self.salida.read_text().splitlines(), ["central_intentada=true", "provincial_recorrida=true"])
        self.assertEqual(self.finalizar.call_args.args, ("run-id", "failed"))

    def test_denegacion_tras_validar_un_grupo_no_habilita_ninguna_publicacion(self):
        self.leer.side_effect = [self.filas[0], calendario.FuenteRestringida("Acceso restringido en la FAB (HTTP 403)")]
        with self.assertRaisesRegex(SystemExit, "403"):
            calendario.main()
        self.assertEqual(self.leer.await_count, 2)
        self.assertEqual(self.salida.read_text().splitlines(), ["central_intentada=true"])

    def test_navegador_desconectado_invalida_el_recorrido(self):
        self.navegador.is_connected.return_value = False
        with self.assertRaises(SystemExit):
            calendario.main()
        self.comprobar_lecturas()
        self.assertEqual(self.salida.read_text().splitlines(), ["central_intentada=true"])

    def test_torneo_anunciado_sin_categorias_permite_solo_el_delta(self):
        opciones = self.opciones.side_effect
        self.opciones.side_effect = lambda pagina, selector: (
            [] if pagina.url == self.descubierta else opciones(pagina, selector)
        )
        with self.assertRaises(SystemExit):
            calendario.main()
        self.assertEqual(self.abrir.await_count, 2)
        self.leer.assert_awaited_once()
        self.assertEqual(self.salida.read_text().splitlines(), ["central_intentada=true", "provincial_recorrida=true"])

    def test_indice_que_omite_competicion_configurada_no_habilita_delta(self):
        self.indice.return_value = [self.descubierta]
        self.leer.side_effect = self.filas[1:]
        with self.assertRaises(SystemExit):
            calendario.main()
        self.assertEqual(self.leer.await_count, 2)
        self.assertEqual(self.salida.read_text().splitlines(), ["central_intentada=true"])

    def test_ningun_grupo_completo_impide_el_delta_aunque_se_guardaron_filas(self):
        for grupo in self.filas:
            grupo.append(dict(grupo[0], local="CB Sin Fecha", fecha="31/02/2026"))
        with self.assertRaises(SystemExit):
            calendario.main()
        self.comprobar_lecturas()
        self.assertEqual(self.salida.read_text(), "")

    def test_el_espejo_exige_el_destino_provincial(self):
        with patch.object(sys, "argv", ["scraper", "--espejo-central"]), self.assertRaises(SystemExit) as fallo:
            calendario.main()
        self.assertEqual(fallo.exception.code, 2)
        self.central.assert_not_called()
        self.abrir.assert_not_awaited()
