import io
import json
import os
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import copia_ficha_club as copia
from scripts.aplicar_recibos_provinciales import preparar_edicion
from scripts.publicar_temporada_web import publicar
from scripts.temporada_provincial import AlmacenTemporada


CONFIG = {"team_name": "ADESA 80", "season": "2026-2027",
          "club_results_url": "https://www.andaluzabaloncesto.org/cadiz/resultados-club-196/adesa-80",
          "competitions": ["https://www.andaluzabaloncesto.org/cadiz/delegacion-competicion-2741/copa-b"]}
PARTIDO = {"id": "p1", "group_id": "g1", "fecha": "29/11/2026", "jornada": "Jornada 5",
           "local": "ADESA 80", "visitante": "Rival", "competicion": "Copa B", "categoria": "Mini",
           "fase": "Regular", "grupo": "Único", "temporada": "2026-2027"}


def fila(rival, ml="56", mv="54"):
    return (f'<tr><td>ADESA 80</td><td class="puntos_locales">{ml}</td><td class="puntos_visitantes">{mv}</td>'
            f'<td>{rival}</td><td><strong>29/11/2026<br>10:00</strong></td><td>Local</td></tr>')


def ficha(filas):
    return f"""<article class="tarjetas_equipos"><header><h5>ADESA 80</h5></header></article>
        <div id="calendarios"><header id="pestana_competicion_calendario_2741"><h4>Copa B</h4></header>
        <div id="capa_competicion_calendario_2741"><header id="pestana_calendario_1"><h4>Mini - Regular - Único</h4>
        </header><div id="capa_calendario_1"><header><h5>Jornada 5</h5></header>
        <table><tbody>{filas}</tbody></table></div></div></div>"""


class CopiaManual(unittest.TestCase):
    def ejecutar(self, html, candidatos, **config):
        with patch.object(copia, "leer_entrada", return_value=html), \
             patch.object(copia.Path, "read_text", return_value=json.dumps({**CONFIG, **config})), \
             patch.object(copia, "api_club") as api, redirect_stdout(io.StringIO()) as salida:
            api.side_effect = lambda datos=None: ({"partidos": candidatos} if datos is None
                                                   else {"guardados": len(datos["resultados"])})
            try:
                copia.main()
            except Exception:
                api.assert_called_once_with()  # ningún marcador antes de validar el lote completo
                raise
            return api.call_args_list, salida.getvalue()

    def test_subconjunto_atomico_y_reenvio_sin_escrituras(self):
        segundo = {**PARTIDO, "id": "p2", "visitante": "Segundo"}
        otro_pendiente = {**PARTIDO, "id": "p3", "visitante": "Otro"}
        html = ficha(fila("Rival") + fila("Segundo") + fila("Ya confirmado"))
        llamadas, log = self.ejecutar(html, [PARTIDO, segundo, otro_pendiente])
        self.assertEqual(len(llamadas), 2)
        lote = llamadas[1].args[0]["resultados"]
        self.assertEqual([(r["id"], r["marcador_local"], r["marcador_visitante"], r["fuente"]) for r in lote],
                         [("p1", 56, 54, CONFIG["club_results_url"]), ("p2", 56, 54, CONFIG["club_results_url"])])
        self.assertIn("Copia manual", log)
        self.assertIn("1 sin pendiente coincidente", log)
        self.assertNotIn("Rival", log)
        self.assertNotIn("56", log)
        llamadas, log = self.ejecutar(html, [otro_pendiente])
        self.assertEqual(len(llamadas), 1)
        self.assertIn("3 sin pendiente coincidente", log)

    def test_temporada_automatica_fecha_y_configuracion(self):
        html = ficha(fila("Rival"))
        self.assertEqual(len(self.ejecutar(html, [PARTIDO], season="auto")[0]), 2)
        self.assertEqual(len(self.ejecutar(html, [{**PARTIDO, "temporada": "2025-2026"}], season="auto")[0]), 1)
        self.assertEqual(len(self.ejecutar(html, [{**PARTIDO, "categoria": "Cadete"}])[0]), 1)

    def test_errores_invalidan_todo_el_lote_sin_reflejar_el_html(self):
        valido = fila("Rival")
        segundo = {**PARTIDO, "id": "p2", "visitante": "INYECCION-DE-PRUEBA"}
        for html, candidatos in [
            (ficha(valido + fila(segundo["visitante"], "0", "0")), [PARTIDO, segundo]),
            (ficha(valido + fila(segundo["visitante"], "34", "")), [PARTIDO, segundo]),
            (ficha(valido + fila(segundo["visitante"])), [PARTIDO, {**segundo, "jornada": "Jornada 6"}]),
            (ficha(valido), [PARTIDO, {**PARTIDO, "id": "p2"}]),
            (ficha(valido), [PARTIDO, {**segundo, "group_id": "g2"}]),
            (ficha(valido + valido), [PARTIDO]),
            (ficha(valido).replace("2741", "2841"), [PARTIDO]),
            (ficha(valido) + '<div id="calendarios"></div>', [PARTIDO]),
            (ficha(valido).replace("Mini - Regular - Único", "INYECCION-DE-PRUEBA"), [PARTIDO]),
            (ficha(valido * 2) * 1000, [PARTIDO]),
            ("", [PARTIDO]),
        ]:
            with self.subTest(longitud=len(html)), self.assertRaises(copia.CopiaInvalida) as error:
                self.ejecutar(html, candidatos)
            self.assertNotIn("INYECCION", str(error.exception))

    def test_lee_solo_el_evento_manual_de_main(self):
        with TemporaryDirectory() as ruta:
            evento = Path(ruta, "event.json")
            html = ficha(fila("Rival"))
            evento.write_text(json.dumps({"inputs": {"ficha_html": html}}), encoding="utf-8")
            env = {"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/main", "GITHUB_EVENT_PATH": str(evento)}
            with patch.dict(os.environ, env, clear=True):
                self.assertEqual(copia.leer_entrada(), html)
                for nombre, valor in [("GITHUB_REF", "refs/heads/otra"), ("GITHUB_EVENT_NAME", "pull_request")]:
                    with patch.dict(os.environ, {nombre: valor}), self.assertRaises(copia.CopiaInvalida):
                        copia.leer_entrada()

    def test_recibo_confirmado_aplicable_a_la_edicion_provincial(self):
        with TemporaryDirectory() as ruta:
            base = Path(ruta, "temporada.sqlite")
            datos = Path(ruta, "datos")
            recibos = Path(ruta, "recibos-club.json")
            salida = Path(ruta, "output")
            programado = dict(PARTIDO, hora="10:00", pabellon="", marcador_local=None, marcador_visitante=None,
                              es_resultado=False)
            acta = dict(programado, visitante="Otro", marcador_local=45, marcador_visitante=50, es_resultado=True)
            with AlmacenTemporada(base, CONFIG["season"]) as almacen:
                almacen.guardar_grupo([programado, acta], PARTIDO["categoria"], PARTIDO["grupo"], PARTIDO["fase"],
                                      PARTIDO["competicion"], CONFIG["competitions"][0])
                pendiente = dict(almacen.db.execute("SELECT * FROM partidos WHERE es_resultado=0").fetchone())
            publicar(datos, base, CONFIG["season"])
            html = ficha(fila("Rival")).replace("Jornada 5", "Jornada 5 - 29/11/2026")
            with patch.dict(os.environ, {"FAB_RECIBOS_PROVINCIA": str(recibos), "GITHUB_OUTPUT": str(salida)}):
                llamadas, _ = self.ejecutar(html, [pendiente])
            self.assertEqual(salida.read_text(), "recibos_web=true\n")
            enviado, = llamadas[1].args[0]["resultados"]
            self.assertEqual(set(enviado), {"id", "group_id", "fecha", "local", "visitante", "fuente",
                                            "marcador_local", "marcador_visitante"})
            self.assertEqual(json.loads(recibos.read_text()), {
                "temporada": CONFIG["season"], "recibos": [dict(enviado, jornada="Jornada 5",
                    jornada_fab="Jornada 5 - 29/11/2026", finalizado_explicito=False)]})
            self.assertEqual(preparar_edicion(datos, recibos, CONFIG), 1)
            self.assertEqual(preparar_edicion(datos, recibos, CONFIG), 0)
            resultados = json.loads((datos / "temporadas" / CONFIG["season"] / "resultados.json").read_text())
            partido = next(p for p in resultados["partidos"] if p["id"] == pendiente["id"])
            self.assertEqual((partido["marcador_local"], partido["marcador_visitante"]), (56, 54))

    def test_recibos_solo_despues_de_confirmacion_del_lote_completo(self):
        with TemporaryDirectory() as ruta:
            recibos = Path(ruta, "recibos-club.json")
            salida = Path(ruta, "output")
            html = ficha(fila("Rival") + fila("Segundo"))
            partidos = [PARTIDO, dict(PARTIDO, visitante="Segundo", id="p2")]
            env = {"FAB_RECIBOS_PROVINCIA": str(recibos), "GITHUB_OUTPUT": str(salida)}
            with patch.dict(os.environ, env), patch.object(copia, "leer_entrada", return_value=html), \
                    patch.object(copia.Path, "read_text", return_value=json.dumps(CONFIG)):
                for respuesta in ({"guardados": 1}, {"guardados": True}, OSError("entrega interrumpida")):
                    with self.subTest(respuesta=respuesta), \
                            patch.object(copia, "api_club", side_effect=[{"partidos": partidos}, respuesta]), \
                            self.assertRaises((RuntimeError, OSError)):
                        copia.main()
                    self.assertFalse(any(Path(ruta).iterdir()))
                with patch.object(copia, "api_club", return_value={"partidos": []}) as api:
                    copia.main()
                    api.assert_called_once_with()
                self.assertFalse(recibos.exists())
                self.assertFalse(salida.exists())
            with patch.dict(os.environ, env), self.assertRaises(copia.CopiaInvalida):
                self.ejecutar(html.replace("29/11/2026", "29/11/2025"), [dict(PARTIDO, fecha="29/11/2025")])
            self.assertFalse(recibos.exists())


if __name__ == "__main__":
    unittest.main()
