import json
import os
from pathlib import Path
from stat import S_IMODE
from tempfile import TemporaryDirectory
import unittest
from urllib.error import HTTPError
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
FICHA = "https://www.andaluzabaloncesto.org/cadiz/resultados-club-196/adesa-80"
HTML_FICHA = """
<article class="row tarjetas_equipos"><header><h5>ADESA 80</h5></header></article>
<div id="calendarios">
  <header id="pestana_competicion_calendario_2741"><h4>Comp. Copa Andalucía B <span></span></h4></header>
  <div><div id="capa_competicion_calendario_2741">
    <header id="pestana_calendario_45357"><h4>Minibasket Masculino - REGULAR - GRUPO B</h4></header>
    <div id="capa_calendario_45357">
      <header class="nombre_tabla"><h4>CALENDARIO</h4></header>
      <header class="nombre_tabla"><h5><strong>Jornada 5 - 29/11/2026</strong></h5></header>
      <table><tbody><tr class="fila_color_tabla">
        <td>ADESA 80</td><td class="puntos_locales ganador">56</td><td class="puntos_visitantes">54</td>
        <td>UBJerez BLANCO</td><td><strong>29/11/2026<br>10:30</strong></td><td>Local</td>
      </tr></tbody></table>
    </div>
  </div></div>
</div>"""


class Recuperacion(unittest.IsolatedAsyncioTestCase):
    async def con_ficha(self, partidos, documento=HTML_FICHA, filas=(), guardar=None):
        fuente = AsyncMock(side_effect=filas)
        guardar = guardar or Mock(return_value={"guardados": 1})
        with patch.object(club, "leer_ficha_club", return_value=club.extraer_ficha_club(documento, "ADESA 80")) as ficha:
            errores = await club.recuperar(partidos, {**CONFIG, "club_results_url": FICHA}, fuente, guardar, turno=0)
            ficha.assert_called_once_with(FICHA, "ADESA 80")
        return errores, fuente, guardar

    async def test_la_ficha_resuelve_sin_navegador_y_el_calendario_solo_busca_ausentes(self):
        errores, fuente, guardar = await self.con_ficha([PARTIDO])
        self.assertFalse(errores)
        fuente.assert_not_awaited()
        entrega = guardar.call_args.args[0]["resultados"][0]
        self.assertEqual((entrega["fuente"], entrega["marcador_local"], entrega["marcador_visitante"]), (FICHA, 56, 54))
        otro = {**PARTIDO, "id": "p2", "visitante": "Otro"}
        errores, fuente, guardar = await self.con_ficha([PARTIDO, otro], filas=[[FILA, {**FILA, "visitante": "Otro"}]])
        self.assertFalse(errores)
        fuente.assert_awaited_once()
        self.assertEqual([llamada.args[0]["resultados"][0]["fuente"] for llamada in guardar.call_args_list], [FICHA, URL])

    async def test_exige_el_contexto_federativo_y_descarta_marcadores_inseguros(self):
        for anterior, nuevo in (("2741", "2740"), ("Andalucía B", "Andalucía A"), ("GRUPO B", "GRUPO A"),
                                ("REGULAR", "FINAL"), ("Minibasket Masculino", "Infantil Masculino")):
            with self.subTest(nuevo=nuevo):
                _, fuente, guardar = await self.con_ficha([PARTIDO], HTML_FICHA.replace(anterior, nuevo), filas=[[]])
                fuente.assert_awaited_once()
                guardar.assert_not_called()
        for html in (HTML_FICHA.replace(">54<", "><"), HTML_FICHA.replace(">56<", ">0<").replace(">54<", ">0<")):
            errores, fuente, guardar = await self.con_ficha([PARTIDO], html, filas=[[FILA]])
            self.assertFalse(errores)
            fuente.assert_awaited_once()
            entrega = guardar.call_args.args[0]["resultados"][0]
            self.assertEqual((entrega["fuente"], entrega["marcador_local"], entrega["marcador_visitante"]), (URL, 58, 29))
        _, fuente, guardar = await self.con_ficha([PARTIDO], HTML_FICHA.replace("Jornada 5", "Jornada 7"))
        guardar.assert_not_called()
        fuente.assert_not_awaited()
        cero = HTML_FICHA.replace(">56<", ">0<").replace(">54<", ">0<").replace('class="fila_color_tabla"', 'data-estado="Finalizado"')
        _, _, guardar = await self.con_ficha([PARTIDO], cero)
        self.assertEqual(guardar.call_count, 1)

    async def test_entrega_no_confirmada_desde_la_ficha_no_se_repite_en_el_calendario(self):
        errores, fuente, guardar = await self.con_ficha([PARTIDO], guardar=Mock(side_effect=RuntimeError("HTTP 409")))
        self.assertTrue(errores)
        fuente.assert_not_awaited()
        guardar.assert_called_once()

    async def test_si_falla_la_ficha_se_conserva_la_consulta_por_grupo(self):
        fuente = AsyncMock(return_value=[FILA])
        guardar = Mock(return_value={"guardados": 1})
        with patch.object(club, "leer_ficha_club", side_effect=TimeoutError()):
            errores = await club.recuperar([PARTIDO], {**CONFIG, "club_results_url": FICHA}, fuente, guardar)
        self.assertFalse(errores)
        fuente.assert_awaited_once()
        self.assertEqual(guardar.call_args.args[0]["resultados"][0]["fuente"], URL)

    async def test_una_restriccion_en_la_ficha_detiene_las_lecturas(self):
        for estado in (403, 429):
            fuente, guardar = AsyncMock(), Mock()
            with patch.object(club, "build_opener") as cliente:
                cliente.return_value.open.side_effect = HTTPError(FICHA, estado, "restringida", {}, None)
                with self.assertRaises(club.FuenteRestringida):
                    await club.recuperar([PARTIDO], {**CONFIG, "club_results_url": FICHA}, fuente, guardar)
            fuente.assert_not_awaited()
            guardar.assert_not_called()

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
            "fecha": "29/11/2026", "temporada": "2026-2027", "marcador_local": 58, "marcador_visitante": 29, "fuente": URL,
        }]})

    async def test_ficha_con_id_anual_nuevo_y_competicion_descubierta_sin_filtros_web(self):
        nueva = {**PARTIDO, "competicion": "Liguilla provincial"}
        documento = HTML_FICHA.replace("2741", "4001").replace("Comp. Copa Andalucía B", "Liguilla provincial")
        config = {**CONFIG, "club_results_url": FICHA, "discover_club_competitions": True}
        guardar, calendario = Mock(return_value={"guardados": 1}), AsyncMock()
        with patch.object(club, "leer_html_fab", return_value=documento) as fuente:
            errores = await club.recuperar([nueva], config, calendario, guardar)
            fuente.assert_called_once_with(FICHA)
        self.assertFalse(errores)
        calendario.assert_not_awaited()
        self.assertEqual(guardar.call_args.args[0]["resultados"][0]["fuente"], FICHA)

    async def test_consulta_url_vigente_si_la_fab_renumera_competiciones(self):
        nueva = URL.replace("2741", "3999")
        documento = HTML_FICHA.replace("2741", "3999").replace(">54<", "><")
        indice = f'<a href="{nueva}">Comp. Copa Andalucía B</a><a href="https://otro.test/cadiz/delegacion-competicion-3999/comp-copa-andalucia-b">Comp. Copa Andalucía B</a>'
        config = {**CONFIG, "club_results_url": FICHA, "discover_club_competitions": True}
        guardar, calendario = Mock(return_value={"guardados": 1}), AsyncMock(return_value=[FILA])
        with patch.object(club, "leer_html_fab", side_effect=[documento, indice]):
            errores = await club.recuperar([PARTIDO], config, calendario, guardar)
        self.assertFalse(errores)
        calendario.assert_awaited_once_with(nueva, PARTIDO["categoria"], PARTIDO["fase"], PARTIDO["grupo"])
        self.assertEqual(guardar.call_args.args[0]["resultados"][0]["fuente"], nueva)

    async def test_no_consulta_id_caducado_si_la_ficha_ya_publica_otro(self):
        documento = HTML_FICHA.replace("2741", "3999").replace(">54<", "><")
        config = {**CONFIG, "club_results_url": FICHA, "discover_club_competitions": True}
        guardar, calendario = Mock(), AsyncMock()
        with patch.object(club, "leer_html_fab", side_effect=[documento, TimeoutError()]):
            errores = await club.recuperar([PARTIDO], config, calendario, guardar)
        self.assertTrue(errores)
        guardar.assert_not_called()
        calendario.assert_not_awaited()

    async def test_competiciones_descubiertas_homonimas_no_comparten_grupo(self):
        config = {**CONFIG, "club_results_url": FICHA, "discover_club_competitions": True}
        grupos = club.extraer_ficha_club(HTML_FICHA, "ADESA 80")
        clave, filas = next(iter(grupos.items()))
        grupos[("3000", *clave[1:])] = filas
        guardar, calendario = Mock(), AsyncMock()
        with patch.object(club, "leer_ficha_club", return_value=grupos):
            errores = await club.recuperar([PARTIDO], config, calendario, guardar)
        self.assertTrue(errores)
        guardar.assert_not_called()
        calendario.assert_not_awaited()

    async def test_contextos_que_apuntan_al_mismo_selector_son_ambiguos(self):
        otro = {**PARTIDO, "id": "p2", "group_id": "g2", "grupo": "Grupo B"}
        errores, fuente, guardar = await self.ejecutar([PARTIDO, otro], [[FILA], [FILA]])
        self.assertTrue(errores)
        fuente.assert_not_awaited()
        guardar.assert_not_called()

    async def test_separa_dos_filas_solo_si_la_jornada_demuestra_una_unica_coincidencia(self):
        otra = {**FILA, "jornada": "Jornada 6", "marcador_local": 80}
        correcta = {**FILA, "jornada": "Jornada 05 - 29/11/2026"}
        errores, _, guardar = await self.ejecutar([PARTIDO], [[otra, correcta]])
        self.assertFalse(errores)
        self.assertEqual(guardar.call_args.args[0]["resultados"][0]["marcador_local"], 58)
        for duplicada in [correcta, FILA]:
            errores, _, guardar = await self.ejecutar([PARTIDO], [[duplicada, correcta]])
            self.assertTrue(errores)
            guardar.assert_not_called()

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

    def test_ficha_con_challenge_http_200_se_clasifica_como_restriccion(self):
        for aviso in ("<title>Just a moment...</title>", "<form id='challenge-form'></form>"):
            with self.subTest(aviso=aviso), self.assertRaises(club.FuenteRestringida):
                club.extraer_ficha_club(f"<html>{aviso}</html>", "ADESA 80")

    @patch.object(club, "cargar_config", return_value=CONFIG)
    async def test_precheck_y_lista_vacia_no_arrancan_navegador_ni_escriben(self, _config):
        with patch.object(club, "api_club", return_value={"partidos": []}) as api:
            await club.main()
            api.assert_called_once_with(temporada="2026-2027")
        with patch.object(club, "api_club", return_value={"partidos": [PARTIDO]}) as api:
            await club.main(comprobar=True)
            api.assert_called_once_with(temporada="2026-2027")

    @patch.object(club, "cargar_config", return_value=CONFIG)
    async def test_curso_historico_del_precheck_se_conserva_en_la_recuperacion(self, _config):
        temporada = "2024-2025"
        candidato = {**PARTIDO, "temporada": temporada, "fecha": "29/11/2024"}
        with TemporaryDirectory() as temp:
            salida = Path(temp, "outputs")
            with patch.dict(os.environ, {"GITHUB_OUTPUT": str(salida), "RUNNER_TEMP": temp, "FAB_PENDIENTES_ARCHIVO": ""}), \
                    patch.object(club, "api_club", return_value={"partidos": [candidato]}) as api, \
                    patch.object(club, "recuperar", new_callable=AsyncMock, return_value=[]) as recuperar:
                await club.main(comprobar=True, temporada=temporada)
                recuperar.assert_not_awaited()
                opciones = dict(linea.split("=") for linea in salida.read_text().splitlines())
                self.assertEqual(opciones["pendientes"], "true")
                self.assertEqual(opciones["temporada"], temporada)
                os.environ["FAB_PENDIENTES_ARCHIVO"] = opciones["archivo"]
                await club.main(temporada=opciones["temporada"])
                api.assert_called_once_with(temporada=temporada)
                self.assertEqual(recuperar.await_args.args[:2], ([candidato], {**CONFIG, "season": temporada}))

    async def test_temporada_manual_invalida_se_rechaza_antes_de_consultar(self):
        with patch.object(club, "api_club") as api:
            with self.assertRaises(ValueError):
                await club.main(comprobar=True, temporada="2024-2026")
            api.assert_not_called()

    @patch.object(club, "cargar_config", return_value={**CONFIG, "club_results_url": FICHA})
    async def test_comparte_un_solo_get_de_club_y_la_ficha_puede_resolver_sin_navegador(self, _config):
        for restringida in (False, True):
            with self.subTest(restringida=restringida), TemporaryDirectory() as directorio:
                salida = Path(directorio, "outputs")
                with patch.dict(os.environ, {"GITHUB_OUTPUT": str(salida), "RUNNER_TEMP": directorio,
                                             "FAB_PENDIENTES_ARCHIVO": ""}), patch.object(club, "api_club") as api:
                    api.side_effect = [{"partidos": [PARTIDO]}, {"guardados": 1}]
                    await club.main(comprobar=True)
                    campos = dict(linea.split("=", 1) for linea in salida.read_text().splitlines())
                    self.assertEqual(campos["pendientes"], "true")
                    archivo = Path(directorio, campos["archivo"])
                    self.assertEqual(S_IMODE(archivo.stat().st_mode), 0o600)
                    self.assertEqual(json.loads(archivo.read_text()), [PARTIDO])
                    os.environ["FAB_PENDIENTES_ARCHIVO"] = archivo.name
                    with patch.object(club, "abrir_navegador", new_callable=AsyncMock) as navegador, \
                            patch.object(club, "leer_ficha_club") as ficha:
                        if restringida:
                            ficha.side_effect = club.FuenteRestringida("HTTP 403")
                            with self.assertRaisesRegex(club.FuenteRestringida, "403"):
                                await club.main()
                            api.assert_called_once_with(temporada="2026-2027")
                        else:
                            ficha.return_value = club.extraer_ficha_club(HTML_FICHA, "ADESA 80")
                            await club.main()
                            self.assertEqual(api.call_count, 2)
                            self.assertEqual(api.call_args_list[0].args, ())
                            self.assertEqual(api.call_args_list[1].args[0]["resultados"][0]["id"], PARTIDO["id"])
                        ficha.assert_called_once_with(FICHA, "ADESA 80")
                        navegador.assert_not_awaited()
                    self.assertFalse(archivo.exists())

    @patch.object(club, "cargar_config", return_value={**CONFIG, "club_results_url": FICHA})
    async def test_sin_pendientes_no_deja_archivo_y_un_lote_perdido_no_repite_el_get(self, _config):
        with TemporaryDirectory() as directorio:
            salida = Path(directorio, "outputs")
            with patch.dict(os.environ, {"GITHUB_OUTPUT": str(salida), "RUNNER_TEMP": directorio,
                                         "FAB_PENDIENTES_ARCHIVO": ""}), patch.object(club, "api_club", return_value={"partidos": []}) as api:
                await club.main(comprobar=True)
                self.assertEqual(salida.read_text(), "temporada=2026-2027\npendientes=false\n")
                self.assertEqual(list(Path(directorio).iterdir()), [salida])
                os.environ["FAB_PENDIENTES_ARCHIVO"] = "fab-pendientes-perdido"
                with self.assertRaises(FileNotFoundError):
                    await club.main()
                api.assert_called_once_with(temporada="2026-2027")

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
            navegador = await club.abrir_navegador(pw)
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

    async def test_una_denegacion_vacia_en_la_entrada_o_el_postback_detiene_el_grupo(self):
        from playwright.async_api import async_playwright

        async with async_playwright() as pw:
            navegador = await club.abrir_navegador(pw)
            try:
                for metodo in ("GET", "POST"):
                    with self.subTest(metodo=metodo):
                        pagina = await navegador.new_page()
                        peticiones = []
                        async def respuesta(ruta):
                            self.assertEqual(ruta.request.url, URL)
                            peticiones.append(ruta.request.method)
                            if ruta.request.method == metodo:
                                await ruta.fulfill(status=429, headers={"Retry-After": "7200"}, body="")
                            else:
                                await ruta.fulfill(content_type="text/html", body="""
                                    <form method="post"><select name="form$DDLCategorias" onchange="this.form.submit()">
                                    <option value="1">Otro</option><option value="2">Junior</option></select></form>""")
                        await pagina.route("**/*", respuesta)
                        with self.assertRaises(club.FuenteRestringida) as error:
                            await club.leer_grupo(pagina, URL, "Junior", "Regular", "A")
                        self.assertEqual(error.exception.retry_after, "7200")
                        self.assertEqual(peticiones, ["GET"] if metodo == "GET" else ["GET", "POST"])
                        await pagina.close()
            finally:
                await navegador.close()

    async def test_jornada_sin_cabecera_no_se_confunde_con_el_titulo(self):
        from playwright.async_api import Error, async_playwright
        from scraper_common import extraer_partidos_pagina

        async with async_playwright() as pw:
            navegador = await club.abrir_navegador(pw)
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

    async def test_estados_del_partido_se_leen_solo_de_su_fila(self):
        from playwright.async_api import async_playwright
        from scraper_common import extraer_partidos_pagina

        casos = [
            ('data-estado="Estado:En juego"', '', 22, 18, False),
            ('', '<td><i aria-label="Encuentro suspendido"></i></td>', 52, 48, False),
            ('class="estado-en-directo"', '', 19, 7, False),
            ('', '<td><i class="estado-partido">Marcador parcial</i></td>', 33, 25, False),
            ('', '<td>Marcador provisional</td>', 13, 11, False),
            ('', '<td class="estado">Partido aplazado</td>', 23, 55, False),
            ('data-estado="Finalizado"', '<td><i title="Cancelado"></i></td>', 0, 0, False),
            ('', '', 0, 0, False),
            ('', '<td class="estado">Resultado final</td>', 0, 0, True),
            ('title="Estado: finalizado"', '', 0, 0, True),
            ('', '', 0, 20, True),
        ]
        filas = ''.join(f'<tr {atributo}><td>Local</td><td>{ml}</td><td>{mv}</td><td>Visitante</td>'
                        f'<td><strong>10/12/2026</strong></td><td>Municipal</td>{extra}</tr>'
                        for atributo, extra, ml, mv, _ in casos)
        async with async_playwright() as pw:
            navegador = await club.abrir_navegador(pw)
            try:
                pagina = await navegador.new_page()
                await pagina.set_content('<div id="calendario"><header class="nombre_tabla"><h5>Jornada 1</h5>'
                                         '</header><div class="table-responsive"><table>' + filas + '</table></div></div>')
                partidos = await extraer_partidos_pagina(pagina)
            finally:
                await navegador.close()
        self.assertEqual(len(partidos), len(casos))
        for partido, (atributo, extra, ml, mv, confirmado) in zip(partidos, casos):
            with self.subTest(atributo=atributo, extra=extra):
                self.assertEqual(partido["es_resultado"], confirmado)
                self.assertEqual((partido["marcador_local"], partido["marcador_visitante"]),
                                 (ml, mv) if confirmado else (None, None))
                self.assertEqual(partido.get("finalizado_explicito", False), confirmado and ml == mv == 0)
