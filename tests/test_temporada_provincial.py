import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from scripts.copia_publica import ESQUEMA
from scripts.temporada_provincial import AlmacenTemporada


TEMPORADA = "2024-2025"
GRUPO = ("Infantil Femenino", "Único", "Regular", "Copa Cádiz",
         "https://www.andaluzabaloncesto.org/cadiz/delegacion-competicion-11/copa-cadiz")


def partido(**cambios):
    return dict(dict(jornada="Jornada 1 - 06/10/2024", fecha="6/10/2024", hora="10:00",
                     local="CB Cádiz", visitante="Puerto A", es_resultado=False,
                     marcador_local=None, marcador_visitante=None, pabellon="Municipal"), **cambios)


def resultado(ml=65, mv=57, **cambios):
    return partido(es_resultado=True, marcador_local=ml, marcador_visitante=mv, **cambios)


class TemporadaProvincialTest(unittest.TestCase):
    def setUp(self):
        carpeta = tempfile.TemporaryDirectory()
        self.addCleanup(carpeta.cleanup)
        self.ruta = Path(carpeta.name) / "provincia.sqlite"
        self.semilla = Path(carpeta.name) / "central.sqlite"

    def sembrar(self, partidos):
        with closing(sqlite3.connect(self.semilla)) as db, db:
            db.executescript(ESQUEMA)
            db.execute("INSERT INTO competitions VALUES ('c','Copa Cádiz',?)", (TEMPORADA,))
            db.execute("INSERT INTO comp_categories VALUES ('ca','c','Infantil Femenino')")
            db.execute("INSERT INTO comp_groups VALUES ('g','ca','ÚNICO','REGULAR')")
            for i, p in enumerate(partidos):
                db.execute("INSERT INTO matches VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                    f"publico-{i}", "g", p["jornada"], p["fecha"], p["hora"], p["local"], p["visitante"],
                    p["marcador_local"], p["marcador_visitante"], p["pabellon"], int(p["es_resultado"]),
                    "finalizado" if p["es_resultado"] else "proximo", f"clave-{i}"))

    def test_inserta_clubes_de_toda_la_provincia_y_repetir_es_idempotente(self):
        with AlmacenTemporada(self.ruta, TEMPORADA) as a:
            self.assertTrue(a.guardar_grupo([resultado()], *GRUPO))
            inicial = tuple(a.db.execute("SELECT id,match_key,marcador_local,origen_marcador,url_marcador FROM partidos").fetchone())
            self.assertEqual(inicial[2:], (65, "fab", GRUPO[-1]))
            self.assertFalse(a.guardar_grupo([resultado()], *GRUPO))
            self.assertFalse(a.guardar_grupo([partido()], *GRUPO, archivo=True))
            self.assertFalse(a.guardar_grupo([resultado(63, 57)], *GRUPO))
            self.assertIn("acta", a.incidencias[0])
            self.assertEqual(tuple(a.db.execute("SELECT id,match_key,marcador_local,origen_marcador,url_marcador FROM partidos").fetchone()), inicial)

    def test_archivada_con_semilla_solo_confirma_pendientes_identicos_y_conserva_ids(self):
        self.sembrar([partido(), resultado(0, 0, local="CB Sanlúcar")])
        original = self.semilla.read_bytes()
        with AlmacenTemporada(self.ruta, TEMPORADA, semilla=self.semilla) as a:
            archivada = [resultado(), partido(local="CB Sanlúcar"),
                         resultado(local="Nuevo CB", visitante="Otro CB")]
            self.assertTrue(a.guardar_grupo(archivada, *GRUPO, archivo=True))
            self.assertEqual(len(a.incidencias), 1)
            filas = list(map(tuple, a.db.execute("""SELECT id,match_key,marcador_local,origen_horario,origen_marcador
                FROM partidos ORDER BY id""")))
            self.assertEqual(filas, [("publico-0", "clave-0", 65, "central", "fab"),
                                     ("publico-1", "clave-1", 0, "central", "central")])
            self.assertFalse(a.guardar_grupo(archivada, *GRUPO, archivo=True))
        self.assertEqual(self.semilla.read_bytes(), original)
        with AlmacenTemporada(self.ruta, TEMPORADA, semilla=self.semilla) as a:
            self.assertEqual(a.db.execute("SELECT COUNT(*) FROM partidos").fetchone()[0], 2)

    def test_archivo_con_otra_fecha_jornada_nombre_o_ubicacion_no_escribe(self):
        self.sembrar([partido()])
        with AlmacenTemporada(self.ruta, TEMPORADA, semilla=self.semilla) as a:
            for cambios in [dict(fecha="07/10/2024"), dict(jornada="Jornada 1 - 07/10/2024"),
                            dict(local="CB Cadiz"), dict(local="Puerto A", visitante="CB Cádiz")]:
                with self.subTest(cambios=cambios):
                    self.assertFalse(a.guardar_grupo([resultado(**cambios)], *GRUPO, archivo=True))
                    self.assertEqual(len(a.incidencias), 1)
            distinto = (GRUPO[0], "Grupo Norte", *GRUPO[2:])
            self.assertFalse(a.guardar_grupo([resultado()], *distinto, archivo=True))
            self.assertIn("Grupo", a.incidencias[0])
            self.assertIsNone(a.db.execute("SELECT marcador_local FROM partidos").fetchone()[0])

    def test_en_vivo_cambia_fecha_sin_duplicar_mientras_archivo_preserva_horario(self):
        self.sembrar([partido()])
        with AlmacenTemporada(self.ruta, TEMPORADA, semilla=self.semilla) as a:
            self.assertFalse(a.guardar_grupo([partido(hora="12:30")], *GRUPO, archivo=True))
            self.assertTrue(a.guardar_grupo([partido(fecha="8/10/2024", hora="12:30")], *GRUPO))
            fila = a.db.execute("SELECT id,match_key,fecha_iso,hora,origen_horario FROM partidos").fetchone()
            self.assertEqual(tuple(fila), ("publico-0", "clave-0", "2024-10-08", "12:30", "fab"))

    def test_0_0_no_cuenta_sin_cierre_explicito_ni_si_es_provisional(self):
        with AlmacenTemporada(self.ruta, TEMPORADA) as a:
            a.guardar_grupo([resultado(0, 0), resultado(45, 37, local="Otro", estado="provisional")], *GRUPO)
            self.assertEqual(a.db.execute("SELECT SUM(es_resultado) FROM partidos").fetchone()[0], 0)
            a.guardar_grupo([resultado(0, 0, finalizado_explicito=True)], *GRUPO)
            self.assertEqual(a.db.execute("SELECT SUM(es_resultado) FROM partidos").fetchone()[0], 1)

    def test_grupo_invalido_no_persiste_ninguna_fila(self):
        with AlmacenTemporada(self.ruta, TEMPORADA) as a:
            for filas in [[resultado(), partido(jornada="Jornada 2 - 13/10/2024")],
                          [resultado(), resultado(mv=None, local="Otro")],
                          [resultado(), partido(local="Otro", fecha="08/10/2023")],
                          [partido(fecha="", jornada="Jornada 1")]]:
                with self.subTest(filas=filas), self.assertRaises(ValueError):
                    a.guardar_grupo(filas, *GRUPO)
            with self.assertRaises(ValueError):
                a.guardar_grupo([partido()], *GRUPO[:-1], GRUPO[-1].replace("/cadiz/", "/malaga/"))
            self.assertEqual(a.db.execute("SELECT COUNT(*) FROM grupos").fetchone()[0], 0)

    def test_modo_visible_revierte_el_grupo_incompleto_incluso_si_trae_un_resultado(self):
        with AlmacenTemporada(self.ruta, TEMPORADA) as a:
            a.guardar_grupo([partido(), partido(local="Otro CB")], *GRUPO)
            with self.assertRaisesRegex(ValueError, "omite 1"):
                a.guardar_grupo([resultado()], *GRUPO, exigir_completo=True)
            with self.assertRaisesRegex(ValueError, "cruces"):
                a.guardar_grupo([resultado(), partido(local="Otro CB"), partido(local="Nuevo CB")],
                                *GRUPO, exigir_completo=True)
            self.assertEqual(a.db.execute("SELECT COUNT(*), SUM(es_resultado) FROM partidos").fetchone()[:], (2, 0))
            a.guardar_grupo([resultado(), partido(local="Otro CB")], *GRUPO, exigir_completo=True)
            self.assertEqual(a.db.execute("SELECT SUM(es_resultado) FROM partidos").fetchone()[0], 1)

    def test_fuente_real_y_cobertura_del_grupo_sin_borrar_ausentes(self):
        fuente = "https://www.andaluzabaloncesto.org/cadiz/resultados-club-10/cadiz"
        with AlmacenTemporada(self.ruta, TEMPORADA) as a:
            a.guardar_grupo([resultado(), partido(local="Otro CB")], *GRUPO, archivo=True, url_documento=fuente)
            self.assertEqual(a.db.execute("SELECT url_marcador FROM partidos WHERE es_resultado=1").fetchone()[0], fuente)
            with self.assertRaises(ValueError):
                a.guardar_grupo([partido()], *GRUPO, url_documento=fuente.replace("cadiz/", "malaga/"))
            a.guardar_grupo([resultado()], *GRUPO, archivo=True)
            self.assertFalse(a.incidencias)
            a.guardar_grupo([resultado()], *GRUPO)
            self.assertIn("omite 1 de los partidos guardados", a.incidencias[0])
            self.assertEqual(a.db.execute("SELECT COUNT(*) FROM partidos").fetchone()[0], 2)

    def test_protege_otra_temporada_el_origen_y_archivos_existentes(self):
        self.sembrar([partido()])
        with self.assertRaises(ValueError):
            AlmacenTemporada(self.semilla, TEMPORADA, semilla=self.semilla)
        with self.assertRaises(ValueError):
            AlmacenTemporada(self.semilla, TEMPORADA)
        with AlmacenTemporada(self.ruta, TEMPORADA):
            pass
        with self.assertRaises(ValueError):
            AlmacenTemporada(self.ruta, "2023-2024")
        with self.assertRaises(ValueError):
            AlmacenTemporada(self.ruta, TEMPORADA, semilla=self.semilla)
