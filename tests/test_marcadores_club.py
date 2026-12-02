import os
import unittest
from urllib.parse import parse_qs
from unittest.mock import AsyncMock, Mock, patch

import marcadores_club as club


URL = "https://www.andaluzabaloncesto.org/cadiz/delegacion-competicion-2741/comp-copa-andalucia-b"
CONFIG = {"team_name": "ADESA 80", "season": "2026-2027", "competitions": [URL]}
PARTIDO = {
    "id": "p1", "group_id": "g1", "fecha": "29/11/2026", "hora": "10:30", "jornada": "Jornada 5",
    "local": "ADESA 80", "visitante": "UBJerez BLANCO", "competicion": "Comp Copa Andalucia B",
    "categoria": "Minibasket Masculino", "fase": "REGULAR", "grupo": "GRUPO-B", "temporada": "2026-2027",
}
FILA = {
    "fecha": "29/11/2026", "local": "ADESA 80", "visitante": "UBJerez BLANCO",
    "marcador_local": 58, "marcador_visitante": 29, "es_resultado": True,
}


class Recuperacion(unittest.IsolatedAsyncioTestCase):
    async def ejecutar(self, partidos, filas):
        fuente = AsyncMock(side_effect=filas)
        guardar = Mock(return_value={"guardados": 1})
        errores = await club.recuperar(partidos, CONFIG, fuente, guardar, turno=0)
        return errores, fuente, guardar

    async def test_un_grupo_se_lee_una_vez_y_solo_se_guarda_el_marcador_oficial(self):
        otro = {**PARTIDO, "id": "p2", "visitante": "Otro"}
        errores, fuente, guardar = await self.ejecutar([PARTIDO, otro], [[FILA, {**FILA, "visitante": "Otro", "es_resultado": False}]])
        self.assertFalse(errores)
        fuente.assert_awaited_once_with(URL, PARTIDO["categoria"], PARTIDO["fase"], PARTIDO["grupo"])
        guardar.assert_called_once_with({"resultados": [{
            "id": "p1", "group_id": "g1", "local": PARTIDO["local"], "visitante": PARTIDO["visitante"],
            "fecha": "29/11/2026", "marcador_local": 58, "marcador_visitante": 29, "fuente": URL,
        }]})

    async def test_no_infiere_resultados_ambiguos_parciales_o_de_otro_partido(self):
        for filas in ([FILA, FILA], [{**FILA, "marcador_visitante": None}],
                      [{**FILA, "marcador_local": 0, "marcador_visitante": 0}],
                      [{**FILA, "local": FILA["visitante"], "visitante": FILA["local"]}],
                      [{**FILA, "fecha": "22/11/2026"}], [{**FILA, "visitante": "UBJerez ROJO"}]):
            with self.subTest(filas=filas):
                _, _, guardar = await self.ejecutar([PARTIDO], [filas])
                guardar.assert_not_called()

    async def test_protege_identidad_de_candidato_duplicado_y_no_mezcla_grupos_homonimos(self):
        for otro in ({**PARTIDO, "id": "p2"}, {**PARTIDO, "id": "p2", "group_id": "g2"}):
            errores, _, guardar = await self.ejecutar([PARTIDO, otro], [[FILA]])
            self.assertTrue(errores)
            guardar.assert_not_called()

    async def test_errores_visibles_no_impiden_publicar_otras_fuentes_validas(self):
        segundo = {**PARTIDO, "id": "p2", "group_id": "g2", "grupo": "Único"}
        errores, _, guardar = await self.ejecutar([PARTIDO, segundo], [RuntimeError("Grupo ilegible"), [FILA]])
        self.assertTrue(errores)
        self.assertEqual(guardar.call_count, 1)
        self.assertEqual(guardar.call_args.args[0]["resultados"][0]["id"], "p2")

    async def test_bloqueo_explicito_frena_la_fuente(self):
        segundo = {**PARTIDO, "id": "p2", "group_id": "g2", "grupo": "Otro"}
        errores, fuente, guardar = await self.ejecutar([PARTIDO, segundo], [club.FuenteRestringida("HTTP 403")])
        self.assertTrue(errores)
        self.assertEqual(fuente.await_count, 1)
        guardar.assert_not_called()

    async def test_solo_competiciones_configuradas_de_temporada_y_partidos_del_club(self):
        for cambios in ({"competicion": "https://otra.test"}, {"temporada": "2025-2026"}, {"local": "ADESA 800"}):
            errores, fuente, guardar = await self.ejecutar([{**PARTIDO, **cambios}], [])
            self.assertTrue(errores)
            fuente.assert_not_awaited()
            guardar.assert_not_called()

    async def test_una_pagina_vacia_no_equivale_a_un_partido_pendiente(self):
        errores, _, guardar = await self.ejecutar([PARTIDO], [[]])
        self.assertTrue(errores)
        guardar.assert_not_called()

    def test_selectores_por_texto_exacto_incluyen_acentos_guiones_y_rechazan_ambiguedad(self):
        opciones = [{"value": "A", "text": "Grupo A"}, {"value": "B", "text": "Grupo B"}]
        self.assertEqual(club.opcion_unica(opciones, "GRUPO-B"), "B")
        for valor, candidatos in [("Grupo", opciones), ("Grupo-B", [*opciones, {"value": "C", "text": "Grupo B"}])]:
            with self.assertRaises(ValueError):
                club.opcion_unica(candidatos, valor)

    def test_comprueba_respuesta_real_y_no_entrega_token_en_redirecciones(self):
        for codigo in (403, 429):
            with self.assertRaises(club.FuenteRestringida):
                club.comprobar_respuesta(Mock(status=codigo, headers={}), URL)
        with self.assertRaises(club.FuenteRestringida):
            club.comprobar_respuesta(Mock(status=200, headers={"cf-mitigated": "challenge"}), URL)
        with self.assertRaises(RuntimeError):
            club.comprobar_respuesta(Mock(status=200, headers={}, url="https://otro.test"), URL)
        self.assertIsNone(club.SinRedirecciones().redirect_request(None, None, 302, "", {}, "https://otro.test"))

    async def test_precheck_y_lista_vacia_no_arrancan_navegador_ni_escriben(self):
        with patch.object(club, "api_club", return_value={"partidos": []}) as api:
            await club.main()
            api.assert_called_once_with()
        with patch.object(club, "api_club", return_value={"partidos": [PARTIDO]}) as api:
            await club.main(comprobar=True)
            api.assert_called_once_with()

    async def test_acepta_el_cero_cero_explicito_y_respeta_el_numero_de_jornada(self):
        cero = {**FILA, "marcador_local": 0, "marcador_visitante": 0, "finalizado_explicito": True}
        err, _, guardar = await self.ejecutar([PARTIDO], [[{**cero, "jornada": "Jornada 05 - 29/11/2026"}]])
        self.assertFalse(err)
        self.assertEqual(guardar.call_count, 1)
        err, _, guardar = await self.ejecutar([PARTIDO], [[{**cero, "jornada": "Jornada 7 - 29/11/2026"}]])
        self.assertTrue(err)
        guardar.assert_not_called()

    async def test_todos_los_grupos_tienen_turno_aunque_cada_primera_pagina_de_403(self):
        partidos = [{**PARTIDO, "grupo": str(indice), "id": str(indice), "group_id": str(indice)}
                    for indice in range(club.MAX_GRUPOS + 1)]
        visitados = []
        for turno in range(len(partidos)):
            fuente = AsyncMock(side_effect=club.FuenteRestringida("HTTP 403"))
            await club.recuperar(partidos, CONFIG, fuente, Mock(), turno=turno)
            visitados.append(fuente.await_args.args[-1])
        self.assertEqual(set(visitados), {p["grupo"] for p in partidos})

    async def test_conflicto_de_una_entrega_no_bloquea_las_demas(self):
        otro = {**PARTIDO, "id": "p2", "visitante": "Otro"}
        guardar = Mock(side_effect=[RuntimeError("HTTP 409"), {"guardados": 1}])
        fuente = AsyncMock(return_value=[FILA, {**FILA, "visitante": "Otro"}])
        errores = await club.recuperar([PARTIDO, otro], CONFIG, fuente, guardar)
        self.assertEqual(len(errores), 1)
        self.assertEqual(guardar.call_count, 2)


@unittest.skipUnless(os.environ.get("PROBAR_NAVEGADOR_FAB") == "1", "requiere Chromium instalado")
class CalendarioEnNavegador(unittest.IsolatedAsyncioTestCase):
    async def test_postbacks_y_extraccion_real_sin_conexiones_externas(self):
        from playwright.async_api import async_playwright
        valores = {"DDLCategorias": "Minibasket Masculino", "DDLFases": "REGULAR", "DDLGrupos": "GRUPO B"}
        marcador = ["58", "29"]
        estado_partido = [""]
        peticiones = []

        async def documento(ruta):
            self.assertEqual(ruta.request.url, URL)
            peticiones.append(ruta.request.method)
            estado = parse_qs(ruta.request.post_data or "")
            controles = []
            for campo, opcion in valores.items():
                nombre = "form$" + campo
                seleccionado = " selected" if estado.get(nombre) == ["2"] else ""
                controles.append(f'<select name="{nombre}" onchange="this.form.submit()">'
                                 f'<option value="1">Otro</option><option value="2"{seleccionado}>{opcion}</option></select>')
            tabla = f"""<div id="calendario"><header class="nombre_tabla"><h4>CALENDARIO</h4></header>
                <header class="nombre_tabla"><h5>Jornada 5</h5></header>
                <div class="table-responsive"><table><tbody><tr data-estado="{estado_partido[0]}"><td>ADESA 80</td><td>{marcador[0]}</td>
                <td>{marcador[1]}</td><td>UBJerez BLANCO</td><td><strong>29/11/2026<br>10:30</strong></td>
                <td>Local</td></tr></tbody></table></div></div>"""
            pestana = '<button id="calendario-tab" onclick="this.after(document.querySelector(\'template\').content.cloneNode(true))">Calendario</button>'
            await ruta.fulfill(content_type="text/html; charset=utf-8", body='<form method="post">' + "".join(controles)
                               + "</form>" + pestana + "<template>" + tabla + "</template>")

        async with async_playwright() as pw:
            navegador = await pw.chromium.launch()
            try:
                pagina = await navegador.new_page()
                await pagina.route("**/*", documento)
                filas = await club.leer_grupo(pagina, URL, "Minibasket Masculino", "Regular", "GRUPO-B")
                self.assertEqual(peticiones, ["GET", "POST", "POST", "POST"])
                self.assertEqual(filas[0], {**FILA, "hora": "10:30", "jornada": "Jornada 5", "pabellon": "Local"})
                marcador[:] = ["0", "0"]
                for estado, final in (("", False), ("Proximo", False), ("Finalizado", True)):
                    estado_partido[0] = estado
                    filas = await club.leer_grupo(pagina, URL, "Minibasket Masculino", "Regular", "GRUPO-B")
                    self.assertEqual(filas[0].get("finalizado_explicito", False), final)
                for puntos in (["58 parcial", "29"], ["58", ""]):
                    marcador[:] = puntos
                    with self.assertRaisesRegex(Exception, "Marcador (ilegible|incompleto)"):
                        await club.leer_grupo(pagina, URL, "Minibasket Masculino", "Regular", "GRUPO-B")
            finally:
                await navegador.close()

    async def test_jornada_sin_cabecera_no_se_confunde_con_el_titulo(self):
        from playwright.async_api import Error, async_playwright
        from scraper_common import extraer_partidos_pagina

        async with async_playwright() as pw:
            navegador = await pw.chromium.launch()
            try:
                pagina = await navegador.new_page()
                await pagina.set_content("""
                    <div id="calendario"><header class="nombre_tabla"><h4>CALENDARIO</h4></header>
                    <header class="nombre_tabla"><strong>Jornada 5</strong></header>
                    <div class="table-responsive"><table></table></div></div>
                """)
                with self.assertRaisesRegex(Error, "Jornada sin cabecera"):
                    await extraer_partidos_pagina(pagina)
            finally:
                await navegador.close()
