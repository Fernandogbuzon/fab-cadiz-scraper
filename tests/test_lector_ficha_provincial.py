"""La lectura de grupos provinciales aprovecha la respuesta a la consulta normal de CLUB."""

from email.message import Message
from io import BytesIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from urllib.error import HTTPError
from unittest.mock import AsyncMock, Mock, patch

from lxml import html

import marcadores_club as club
from tests.test_marcadores_club import CONFIG, FICHA, HTML_FICHA, PARTIDO, URL


def fila(local="CB El Puerto", ml=64, mv=45, *, visitante="Baloncesto Jerez", estado=""):
    return (
        f'<tr {estado}><td>{local}</td><td class="puntos_locales">{ml}</td>'
        f'<td class="puntos_visitantes">{mv}</td><td>{visitante}</td>'
        "<td><strong>29/11/2026<br>10:30</strong></td>"
        '<td><a href="mailto:contacto@example.org">Contacto privado</a></td></tr>'
    )


def ficha_grupos(total, otras):
    inicio = HTML_FICHA.index('    <header id="pestana_calendario_')
    fin = HTML_FICHA.index("  </div></div>")
    plantilla = HTML_FICHA[inicio:fin].replace("</tbody>", otras + "</tbody>")
    grupos = [
        plantilla.replace("45357", str(45357 + i)).replace("GRUPO B", f"GRUPO {i}" if i else "GRUPO B")
        for i in range(total)
    ]
    panel = HTML_FICHA[:inicio] + "".join(grupos) + HTML_FICHA[fin:]
    return (
        "<html><head><title>Resultados ADESA 80 - Federación Andaluza de Baloncesto - Delegación de Cádiz</title>"
        '<meta name="application-name" content="Federación Andaluza de Baloncesto"></head>'
        '<body><form id="aspnetForm" action="./adesa-80">'
        '<a href="/cadiz/delegacion-competicion-2741/comp-copa-andalucia-b">Comp. Copa Andalucía B</a>'
        + panel
        + "</form></body></html>"
    )


def respuesta(texto):
    r = BytesIO(texto.encode())
    r.status, r.url, r.headers = 200, FICHA, Message()
    return r


class LectorProvincial(unittest.IsolatedAsyncioTestCase):
    async def test_veinte_grupos_un_get_y_un_analisis_solo_las_entregas_de_adesa_van_a_club(self):
        fuente = Mock()
        fuente.open.return_value = respuesta(ficha_grupos(20, fila()))
        with TemporaryDirectory() as tmp:
            destino, recibos, salida = (Path(tmp) / s for s in ("ficha-provincial.json", "club.json", "outputs"))
            entorno = {
                "FAB_FICHA_PROVINCIAL": str(destino),
                "FAB_RECIBOS_PROVINCIA": str(recibos),
                "GITHUB_OUTPUT": str(salida),
            }
            with (
                patch.dict(os.environ, entorno, clear=True),
                patch.object(club, "build_opener", return_value=fuente),
                patch.object(html, "fromstring", wraps=html.fromstring) as analizar,
                patch.object(club, "api_club", side_effect=[{"partidos": [PARTIDO]}, {"guardados": 1}]) as api,
            ):
                await club.main()
            fuente.open.assert_called_once_with(FICHA, timeout=30)
            analizar.assert_called_once()
            self.assertEqual(api.call_count, 2)
            self.assertEqual([r["id"] for r in json.loads(recibos.read_text())["recibos"]], [PARTIDO["id"]])
            self.assertIn("ficha_provincial=true", salida.read_text())
            self.assertNotIn("contacto", destino.read_text().lower())
            lote = json.loads(destino.read_text())
            self.assertEqual(set(lote), {"version", "temporada", "fuente", "partidos"})
            self.assertEqual((lote["version"], lote["fuente"], lote["temporada"]), (1, FICHA, CONFIG["season"]))
            esperados = dict(
                competicion="Comp. Copa Andalucía B",
                categoria="Minibasket Masculino",
                fase="REGULAR",
                url_competicion=URL,
                local="CB El Puerto",
                visitante="Baloncesto Jerez",
                marcador_local=64,
                marcador_visitante=45,
                fecha="29/11/2026",
                jornada="Jornada 5 - 29/11/2026",
                finalizado_explicito=False,
            )
            self.assertEqual(
                lote["partidos"], [dict(esperados, grupo=f"GRUPO {i}" if i else "GRUPO B") for i in range(20)]
            )

    async def test_solo_marcadores_definitivos_sin_ambiguedad_con_competicion_verificada(self):
        filas = "".join(
            [
                fila("Provisional", estado='class="estado-en-juego"'),
                fila("Suspendido", estado='data-estado="Suspendido"'),
                fila("Sin marcador", ml="", mv=""),
                fila("Sin cierre", 0, 0),
                fila("Cero válido", 0, 0, estado='data-estado="Finalizado"'),
                fila("Repetido"),
                fila("Repetido", ml=""),
                fila("Con contacto@example.org"),
                fila("Sin club", visitante="ADESA80 VERDE"),
                fila("Con fecha incorrecta").replace("29/11/2026", "31/11/2026"),
                fila("Otra temporada").replace("29/11/2026", "29/11/2025"),
                fila("Mes ilegible").replace("29/11/2026", "1/" + "9" * 50 + "/2026"),
            ]
        )
        documento = ficha_grupos(1, filas)
        for config, esperados in (
            (CONFIG, ["Cero válido"]),
            ({**CONFIG, "competitions": [URL.replace("2741", "2740")]}, []),
        ):
            fuente, fallback, entrega = Mock(), AsyncMock(), Mock(return_value={"guardados": 1})
            fuente.open.return_value = respuesta(documento)
            partidos = []
            with patch.object(club, "build_opener", return_value=fuente):
                await club.recuperar(
                    [PARTIDO],
                    {**config, "club_results_url": FICHA},
                    fallback,
                    entrega,
                    solo_ficha=True,
                    partidos_ficha=partidos,
                )
            self.assertEqual([p["local"] for p in partidos], esperados)
            if partidos:
                self.assertIs(partidos[0]["finalizado_explicito"], True)
                entrega.assert_called_once()
            fuente.open.assert_called_once()
            fallback.assert_not_awaited()

    async def test_contexto_ambiguo_o_ajeno_solo_conserva_la_entrega_de_club(self):
        documento = ficha_grupos(1, fila())
        cambios = [
            ("Delegación de Cádiz", "Delegación de Sevilla"),
            ("Resultados ADESA 80", "Resultados CB Jerez"),
            ('name="application-name"', 'name="description"'),
            ('action="./adesa-80"', 'action="./otro-club"'),
            ('href="/cadiz/', 'href="/sevilla/'),
            (">Comp. Copa Andalucía B</a>", ">Liga distinta</a>"),
            ("</table>", '</table><div id="repetido"></div><div id="repetido"></div>'),
        ]
        for anterior, nuevo in cambios:
            with self.subTest(cambio=anterior):
                fuente, fallback, entrega = Mock(), AsyncMock(), Mock(return_value={"guardados": 1})
                fuente.open.return_value = respuesta(documento.replace(anterior, nuevo))
                provinciales = []
                with patch.object(club, "build_opener", return_value=fuente):
                    errores = await club.recuperar(
                        [PARTIDO],
                        {**CONFIG, "club_results_url": FICHA},
                        fallback,
                        entrega,
                        partidos_ficha=provinciales,
                    )
                self.assertFalse(errores)
                self.assertEqual(provinciales, [])
                fuente.open.assert_called_once()
                entrega.assert_called_once()
                fallback.assert_not_awaited()

    async def test_bloqueo_no_produce_lote_ni_consulta_calendarios(self):
        for error in (HTTPError(FICHA, 403, "denegada", {}, None), "<title>Just a moment</title>"):
            fuente, fallback, entrega = Mock(), AsyncMock(), Mock()
            if isinstance(error, str):
                fuente.open.return_value = respuesta(error)
            else:
                fuente.open.side_effect = error
            observaciones = []
            with (
                patch.object(club, "build_opener", return_value=fuente),
                self.assertRaises(club.FuenteRestringida),
            ):
                await club.recuperar(
                    [PARTIDO],
                    {**CONFIG, "club_results_url": FICHA},
                    fallback,
                    entrega,
                    partidos_ficha=observaciones,
                )
            fuente.open.assert_called_once()
            fallback.assert_not_awaited()
            entrega.assert_not_called()
            self.assertEqual(observaciones, [])

    async def test_sin_pendientes_no_hay_lectura_ni_lote(self):
        with (
            TemporaryDirectory() as tmp,
            patch.dict(os.environ, {"FAB_FICHA_PROVINCIAL": str(Path(tmp) / "lote")}, clear=True),
            patch.object(club, "api_club", return_value={"partidos": []}),
            patch.object(club, "build_opener") as transporte,
        ):
            await club.main()
            self.assertEqual(list(Path(tmp).iterdir()), [])
            transporte.assert_not_called()
