import sqlite3
import tempfile
import unittest
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path

from scripts.alias_ficha_provincial import resolver_alias
from scripts.aplicar_ficha_provincial import aplicar, validar_lote
from scripts.temporada_provincial import AlmacenTemporada, clave


TEMPORADA = "2026-2027"
FAB = "https://www.andaluzabaloncesto.org/cadiz"
URL = FAB + "/delegacion-competicion-2740/comp-copa-andalucia-a"
FICHA = FAB + "/resultados-club-196/adesa-80"
CONFIG = dict(season=TEMPORADA, club_results_url=FICHA, competitions=[URL], team_name="ADESA 80")
NOMBRE = "CB PUERTO REAL PENYA TALENT"
DAIKIN = "Daikin CB Puerto Real Penya Talent"
CAMAROTE = "El Camarote del Capitán CB Puerto Real Penya Talent"


class AliasFichaTest(unittest.TestCase):
    def setUp(self):
        self.almacen = self.enterContext(AlmacenTemporada(":memory:", TEMPORADA))
        self.db = self.almacen.db
        self.filas = self.grupo(DAIKIN, "Cadete Masculino")

    def grupo(self, nombre, categoria, fase="REGULAR", grupo="ÚNICO"):
        filas = [
            dict(competicion="Comp. Copa Andalucía A", categoria=categoria, fase=fase, grupo=grupo,
                 jornada=f"Jornada {i}", url_competicion=URL, fecha=f"0{i}/10/2026",
                 local=nombre if i == 1 else rival, visitante=rival if i == 1 else nombre,
                 marcador_local=60 + i, marcador_visitante=58, finalizado_explicito=False)
            for i, rival in enumerate(["CB Jerez", "CB Cádiz", "CB Rota"], 1)
        ]
        calendario = [dict(f, local=NOMBRE if f["local"] == nombre else f["local"],
                           visitante=NOMBRE if f["visitante"] == nombre else f["visitante"],
                           marcador_local=None, marcador_visitante=None, es_resultado=False) for f in filas]
        self.almacen.guardar_grupo(calendario, categoria, grupo, fase, filas[0]["competicion"], URL)
        with self.db:
            for f in filas[:2]:
                self.db.execute("""UPDATE encuentros SET marcador_local=?, marcador_visitante=?,
                                   origen_marcador='central', estado='finalizado' WHERE jornada=?
                                   AND group_id IN (SELECT id FROM grupos WHERE clave=?)""",
                                (f["marcador_local"], f["marcador_visitante"], f["jornada"],
                                 clave(f["competicion"], categoria, fase, grupo)))
        return filas

    def resolver(self, filas, temporada=TEMPORADA):
        lote = dict(version=1, temporada=TEMPORADA, fuente=FICHA, partidos=filas)
        return resolver_alias(self.db, temporada, validar_lote(lote, CONFIG))

    def test_solo_sustituye_el_nombre_sin_escribir_ni_mutar_la_ficha(self):
        copia = deepcopy(self.filas)
        cambios = self.db.total_changes
        alias = self.resolver(self.filas)
        self.assertEqual(alias, {0: dict(copia[0], local=NOMBRE),
                                 1: dict(copia[1], visitante=NOMBRE), 2: dict(copia[2], visitante=NOMBRE)})
        self.assertEqual(self.filas, copia)
        self.assertEqual(self.db.total_changes, cambios)

    def test_dos_rivales_y_contexto_exacto_sin_intercambios_ni_ambiguedades(self):
        a, b, c = self.filas
        self.assertFalse(self.resolver(self.filas, "2027-2028"))
        for observadas in (
            [a, c], [a, b, c, c], [a, b, c, dict(c, visitante=NOMBRE)],
            [a, b, c, dict(c, visitante="CB PUERTO REAL VERDE")],
            [a, dict(b, marcador_local=83), c], [a, b, dict(c, local=DAIKIN, visitante=c["local"])],
            [a, b, dict(c, local="CB Cádiz")], [a, b, dict(c, jornada="Jornada 3 - 25/10/2026")],
            [dict(f, fase="Final") for f in self.filas],
            [dict(f, categoria="Infantil Masculino") for f in self.filas],
        ):
            with self.subTest(observadas=observadas):
                self.assertFalse(self.resolver(observadas))

    def test_no_combina_cambio_de_nombre_y_fecha_ni_confirma_cancelados(self):
        a, b, c = self.filas
        self.assertEqual(set(self.resolver([a, b, dict(c, fecha="05/10/2026")])), {0, 1})
        self.db.execute("UPDATE encuentros SET estado='cancelado' WHERE jornada='Jornada 3'")
        self.assertEqual(set(self.resolver(self.filas)), {0, 1})

    def test_descarta_el_alias_si_el_rival_tiene_dos_partidos_en_la_jornada(self):
        rival = dict(self.filas[2], visitante="Otro equipo", marcador_local=None, marcador_visitante=None,
                     es_resultado=False)
        self.almacen.guardar_grupo([rival], rival["categoria"], rival["grupo"], rival["fase"],
                                   rival["competicion"], URL)
        self.assertFalse(self.resolver(self.filas))

    def test_dos_fases_de_la_misma_categoria_exigen_un_antecedente_por_grupo(self):
        liga = self.grupo(CAMAROTE, "Infantil Masculino")
        copa = self.grupo(CAMAROTE, "Infantil Masculino", "COPA DELEGACIÓN", "GRUPO B")
        self.assertFalse(self.resolver([liga[0], copa[0], liga[2]]))  # mismo rival
        self.assertEqual(set(self.resolver([liga[0], copa[1], liga[2]])), {0, 1, 2})
        self.assertEqual(set(self.resolver([*copa, liga[2]])), {0, 1, 2})
        # Una discrepancia en Infantil no invalida Cadete.
        conflicto = [dict(copa[1], marcador_visitante=20), *liga]
        self.assertEqual(set(self.resolver(self.filas + conflicto)), {0, 1, 2})

    def test_el_publicador_exige_dos_lecturas_y_no_duplica_el_marcador(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())) / "copia.sqlite"
        with closing(sqlite3.connect(base)) as copia:
            self.db.backup(copia)
        hoy = datetime(2026, 12, 17, tzinfo=timezone.utc)
        lote = dict(version=1, temporada=TEMPORADA, fuente=FICHA, partidos=self.filas)
        a, b, c = self.filas
        diferente = dict(lote, partidos=[a, b, dict(c, marcador_local=30)])
        ambigua = dict(lote, partidos=[a, b, c, dict(c, visitante=NOMBRE)])
        contradictoria = dict(lote, partidos=[dict(a, marcador_local=20), b, c])
        repetida = dict(lote, partidos=[c, b, a])
        self.assertEqual(aplicar(base, lote, CONFIG, ahora=hoy)[0], 0)
        for anterior in (diferente, ambigua, contradictoria):
            self.assertEqual(aplicar(base, lote, CONFIG, ahora=hoy, anterior=anterior)[0], 0)
        self.assertEqual(aplicar(base, lote, CONFIG, ahora=hoy, anterior=repetida), (1, 0, 0))
        self.assertEqual(aplicar(base, lote, CONFIG, ahora=hoy, anterior=repetida), (0, 0, 0))
        with closing(sqlite3.connect(base)) as copia:
            self.assertEqual(copia.execute("SELECT visitante, marcador_local, marcador_visitante FROM partidos "
                                           "WHERE jornada='Jornada 3'").fetchall(), [(NOMBRE, 63, 58)])


if __name__ == "__main__":
    unittest.main()
