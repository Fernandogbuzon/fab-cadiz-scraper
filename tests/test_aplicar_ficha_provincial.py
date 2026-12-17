import json
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from contextlib import closing

from scripts.aplicar_ficha_provincial import MAX_LOTE, aplicar, preparar_edicion
from scripts.publicar_temporada_web import publicar
from scripts.temporada_provincial import AlmacenTemporada


URL = "https://www.andaluzabaloncesto.org/cadiz/delegacion-competicion-11/copa-cadiz"
FICHA = "https://www.andaluzabaloncesto.org/cadiz/resultados-club-196/adesa-80"
TEMPORADA = "2024-2025"
CONFIG = dict(season=TEMPORADA, club_results_url=FICHA, competitions=[URL], team_name="ADESA 80")
GRUPO = ("Cadete", "Único", "Regular", "Copa Cádiz", URL)
AHORA = datetime(2024, 10, 7, 16, 0, tzinfo=timezone.utc)


def fila(local="CB Jerez", **cambios):
    p = dict(
        competicion="Copa Cádiz",
        categoria="Cadete",
        grupo="Único",
        fase="Regular",
        jornada="Jornada 1",
        url_competicion=URL,
        fecha="06/10/2024",
        local=local,
        visitante="CB Puerto Real",
        marcador_local=60,
        marcador_visitante=58,
        finalizado_explicito=False,
    )
    return dict(p, **cambios)


def lote(*filas):
    return dict(version=1, temporada=TEMPORADA, fuente=FICHA, partidos=list(filas))


class FichaProvincialTest(unittest.TestCase):
    def setUp(self):
        carpeta = tempfile.TemporaryDirectory()
        self.addCleanup(carpeta.cleanup)
        self.raiz = Path(carpeta.name)
        self.base = self.raiz / "temporada.sqlite"
        self.filas = [
            fila(),
            fila("Club Dos"),
            fila("Club Tres", fecha="07/10/2024"),
            fila("Club Mañana", fecha="08/10/2024"),
            fila("Parado"),
        ]
        with AlmacenTemporada(self.base, TEMPORADA) as a:
            a.guardar_grupo(
                [
                    dict(f, es_resultado=False, marcador_local=None, marcador_visitante=None, hora="17:30")
                    for f in self.filas
                ],
                *GRUPO,
            )
        with closing(sqlite3.connect(self.base)) as db, db:
            db.execute("UPDATE encuentros SET estado='cancelado' WHERE local='Parado'")

    def leer(self):
        with closing(sqlite3.connect(self.base)) as db:
            return list(
                db.execute(
                    "SELECT local,fecha,hora,marcador_local,marcador_visitante,url_marcador FROM partidos ORDER BY id"
                )
            )

    def test_solo_marcadores_de_partidos_verificados_y_conflicto_aislado(self):
        antes = self.leer()
        self.assertEqual(aplicar(self.base, lote(self.filas[0]), CONFIG, ahora=AHORA), (1, 0, 0))
        # Un tanteo contradictorio nunca impide confirmar un tercero independiente.
        datos = lote(fila(marcador_local=99), self.filas[1], self.filas[2], self.filas[3], self.filas[4])
        self.assertEqual(aplicar(self.base, datos, CONFIG, ahora=AHORA), (1, 1, 3))
        self.assertEqual(aplicar(self.base, datos, CONFIG, ahora=AHORA), (0, 1, 3))
        finales = self.leer()
        self.assertEqual([p[:3] for p in antes], [p[:3] for p in finales])
        self.assertEqual(sorted(p[0] for p in finales if p[3:] == (60, 58, FICHA)), ["CB Jerez", "Club Dos"])

    def test_identidad_completa_e_inequivoca_sin_altas(self):
        antes = self.leer()
        for observadas in [
            [fila(fecha="05/10/2024")],
            [fila("CB Jérez")],
            [fila(grupo="B")],
            [fila(jornada="Jornada 1 - 06/10/2024")],
            [fila(), fila(local="CB Puerto Real", visitante="CB Jerez")],
            [fila(), fila(marcador_local=70)],
        ]:
            with self.subTest(observadas=observadas):
                self.assertEqual(
                    aplicar(self.base, lote(*observadas), CONFIG, ahora=AHORA), (0, 0, len(observadas))
                )
                self.assertEqual(antes, self.leer())

    def _sembrar_fecha_provisional(self):
        with closing(sqlite3.connect(self.base)) as db, db:
            db.execute("DELETE FROM encuentros WHERE local != 'CB Jerez'")
            db.execute("UPDATE encuentros SET hora='', origen_horario='central'")

    def test_reprogramacion_solo_con_dos_fichas_identicas_sin_borrar_un_cierre(self):
        self._sembrar_fecha_provisional()
        observada = fila(fecha="04/10/2024")
        nueva = lote(observada)
        for previa in (None, lote(fila()), lote(dict(observada, marcador_visitante=13)),
                       lote(observada, observada), lote(observada, dict(observada, local="Otro"))):
            self.assertEqual(aplicar(self.base, nueva, CONFIG, ahora=AHORA, anterior=previa), (0, 0, 1))
        self.assertEqual(self.leer()[0][1:5], ("06/10/2024", "", None, None))
        self.assertEqual(aplicar(self.base, nueva, CONFIG, ahora=AHORA, anterior=lote(observada)), (1, 0, 0))
        guardado = self.leer()
        self.assertEqual(guardado[0][1:5], ("04/10/2024", "", 60, 58))
        self.assertEqual(aplicar(self.base, nueva, CONFIG, ahora=AHORA, anterior=nueva), (0, 0, 0))
        conflicto = lote(fila(marcador_local=65))
        self.assertEqual(aplicar(self.base, conflicto, CONFIG, ahora=AHORA, anterior=conflicto), (0, 1, 0))
        self.assertEqual(self.leer(), guardado)

    def test_rechaza_reprogramaciones_ambiguas_o_sin_margen_de_cierre(self):
        self._sembrar_fecha_provisional()
        for observada in (fila(fecha="07/10/2024"), fila(fecha="08/10/2024"), fila(fecha="26/09/2024"),
                          fila(fecha="05/10/2024", jornada="Jornada 2"),
                          fila(fecha="05/10/2024", local="CB Puerto Real", visitante="CB Jerez")):
            datos = lote(observada)
            self.assertEqual(aplicar(self.base, datos, CONFIG, ahora=AHORA, anterior=datos), (0, 0, 1))
        datos = lote(fila(fecha="05/10/2024"))
        for cambio in ("hora='11:00'", "hora='', origen_horario='fab'", "estado='suspendido', origen_horario='central'"):
            with closing(sqlite3.connect(self.base)) as db, db:
                db.execute("UPDATE encuentros SET " + cambio)
            self.assertEqual(aplicar(self.base, datos, CONFIG, ahora=AHORA, anterior=datos), (0, 0, 1))

    def test_no_rectifica_si_ya_hay_otro_partido_de_un_equipo_ese_dia(self):
        with closing(sqlite3.connect(self.base)) as db, db:
            db.execute("UPDATE encuentros SET hora='', origen_horario='central' WHERE local='Club Tres'")
        datos = lote(fila("Club Tres", fecha="06/10/2024"))
        self.assertEqual(aplicar(self.base, datos, CONFIG, ahora=AHORA, anterior=datos), (0, 0, 1))

    def test_cache_ausente_invalida_o_misma_ruta_no_avala_cambiar_fecha(self):
        with closing(sqlite3.connect(self.base)) as db, db:
            db.execute("UPDATE encuentros SET hora='', origen_horario='central' WHERE local='CB Jerez'")
        aplicar(self.base, lote(fila("Club Dos")), CONFIG, ahora=AHORA)
        datos = self.raiz / "datos"
        publicar(datos, self.base, TEMPORADA)
        actual = self.raiz / "ficha.json"
        previa = self.raiz / "previa.json"
        actual.write_text(json.dumps(lote(fila(fecha="05/10/2024"))))
        for ruta in (None, previa, actual):
            self.assertEqual(preparar_edicion(datos, actual, CONFIG, anterior=ruta), (0, 0, 1))
        previa.write_text("{}")
        self.assertEqual(preparar_edicion(datos, actual, CONFIG, anterior=previa), (0, 0, 1))
        actual.write_text(json.dumps(lote(fila())))
        self.assertEqual(preparar_edicion(datos, actual, CONFIG, anterior=previa), (1, 0, 0))

    def test_cierre_explicito_y_marcadores_del_club_aislados(self):
        cero = fila(marcador_local=0, marcador_visitante=0)
        antes = self.leer()
        for invalido in [cero, fila("ADESA 80"), fila(marcador_local=1001), fila(fuente="texto")]:
            with self.subTest(invalido=invalido), self.assertRaises(ValueError):
                aplicar(self.base, lote(self.filas[1], invalido), CONFIG, ahora=AHORA)
            self.assertEqual(antes, self.leer())
        self.assertEqual(
            aplicar(self.base, lote(dict(cero, finalizado_explicito=True)), CONFIG, ahora=AHORA), (1, 0, 0)
        )

    def test_edicion_limite_y_rechazo_de_urls_o_campos_extra(self):
        datos = self.raiz / "datos"
        archivo = self.raiz / "ficha-provincial.json"
        aplicar(self.base, lote(self.filas[0]), CONFIG, ahora=AHORA)
        publicar(datos, self.base, TEMPORADA)
        for invalido in [
            dict(lote(self.filas[1]), version=True),
            dict(lote(self.filas[1]), fuente=URL),
            lote(fila(local="<script>"), self.filas[1]),
            lote(fila(url_competicion=FICHA)),
            dict(lote(self.filas[1]), html="privado"),
        ]:
            archivo.write_text(json.dumps(invalido))
            with self.assertRaises(ValueError):
                preparar_edicion(datos, archivo, CONFIG)
        archivo.write_bytes(b" " * (MAX_LOTE + 1))
        with self.assertRaisesRegex(ValueError, "tamaño"):
            preparar_edicion(datos, archivo, CONFIG)
        archivo.write_text(json.dumps(lote(self.filas[1])))
        self.assertEqual(preparar_edicion(datos, archivo, CONFIG), (1, 0, 0))
        self.assertEqual(preparar_edicion(datos, archivo, CONFIG), (0, 0, 0))
