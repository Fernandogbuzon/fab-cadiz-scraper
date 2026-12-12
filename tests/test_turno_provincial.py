from argparse import Namespace
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from agenda_club import AgendaClub
from fab_navegacion import FuenteRestringida
from scripts.publicar_temporada_web import publicar
from scripts.temporada_provincial import AlmacenTemporada
from scripts import turno_provincial as tp

T = "2024-2025"
AHORA = datetime(2024, 10, 7, 11, 0, tzinfo=timezone.utc)  # 13:00 de Madrid
URL = "https://www.andaluzabaloncesto.org/cadiz/delegacion-competicion-1/copa-cadiz"
CONFIG = {"season": T, "competitions": [URL], "retry_window_hours": 24, "match_duration_hours": 1,
          "max_retry_attempts": 11, "retry_intervals_minutes": [15, 20], "retry_poll_grace_seconds": 0}


def partido(local, fecha="07/10/2024", hora="10:00", puntos=None):
    ml, mv = puntos or (None, None)
    return dict(local=local, visitante="Rival", fecha=fecha, hora=hora, jornada="Jornada 2 - 07/10/2024",
                pabellon="Pista", es_resultado=bool(puntos), marcador_local=ml, marcador_visitante=mv)


class TurnoProvincial(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.raiz = Path(tmp.name)
        self.base = self.raiz / "base.sqlite"
        self.args = Namespace(datos=self.raiz / "datos", temporada=T, base=None, operacion="consultar",
                              intentos=self.raiz / "intentos.json", agenda=self.raiz / "agenda.json",
                              pausa=self.raiz / "pausa.json")
        self.entorno = patch.dict(os.environ, {"GITHUB_OUTPUT": str(self.raiz / "salida"),
                                              "GITHUB_ENV": str(self.raiz / "entorno"),
                                              "GITHUB_STEP_SUMMARY": str(self.raiz / "resumen")})
        self.entorno.start()
        self.addCleanup(self.entorno.stop)

    def cargar(self, nombre, *partidos):
        with AlmacenTemporada(self.base, T) as almacen:
            almacen.guardar_grupo(partidos, "Cadete", nombre, "Regular", "Copa Cádiz", URL)

    def lista(self, ahora=AHORA, intentos=None, cfg=CONFIG):
        with closing(sqlite3.connect(self.base)) as db:
            db.row_factory = sqlite3.Row
            return tp.programar(db, cfg, intentos or {}, ahora)

    def preparar(self, con_acceso=True):
        publicar(self.args.datos, self.base, T)
        if con_acceso:
            agenda = AgendaClub(self.args.agenda)
            agenda.actualizar({"inicios": []}, AHORA)
            agenda.ficha_disponible(AHORA)

    def ejecutar(self, leer):
        async def lector(db, grupos, intentos, ruta, reloj, duracion):
            return await tp.consultar_grupos(db, grupos, leer, intentos, ruta, reloj, duracion)

        with redirect_stdout(StringIO()):
            return tp.turno(self.args, reloj=lambda: AHORA, lector=lector, config=CONFIG)

    def test_sin_agenda_cuenta_candidatos_sin_navegador_ni_escritura(self):
        self.cargar("A", partido("Cádiz"), partido("Chiclana", puntos=(50, 60)))
        self.preparar(False)
        carpeta = self.args.datos / "temporadas" / T
        edicion = {p.name: p.read_bytes() for p in carpeta.iterdir()}
        self.assertEqual(self.ejecutar(None), 0)
        self.assertIn("num=1\npendientes=false\nmotivo=sin_acceso_acreditado", (self.raiz / "salida").read_text())
        self.assertEqual(edicion, {p.name: p.read_bytes() for p in carpeta.iterdir()})
        self.assertFalse(self.args.intentos.exists())

    def test_acceso_exige_horas_reales_y_ficha_posterior_a_ultima_pausa(self):
        a = AgendaClub(self.args.agenda)
        a.actualizar({"inicios": []}, AHORA)
        for edad in [timedelta(days=8), timedelta(seconds=-1), timedelta(minutes=5)]:
            a.ficha_disponible(AHORA - edad)
            for desplazamiento in [timedelta(), timedelta(minutes=1)]:
                self.args.pausa.write_text(json.dumps({"hasta": (AHORA - edad + desplazamiento).isoformat()}))
                self.assertNotEqual(tp.acceso(self.args.agenda, self.args.pausa, AHORA), "preparado")
        a.ficha_disponible(AHORA)
        anterior = AHORA - timedelta(seconds=1)
        self.args.pausa.write_text(json.dumps({"hasta": anterior.isoformat()}))
        self.assertEqual(tp.acceso(self.args.agenda, self.args.pausa, AHORA), "preparado")
        self.args.pausa.unlink()
        a.pausa_atendida = AHORA
        a.guardar()
        self.assertEqual(tp.acceso(self.args.agenda, self.args.pausa, AHORA), "sin_acceso_acreditado")

    def test_rotacion_dos_grupos_reintentos_y_sin_hora_solo_ayer_de_dia(self):
        for grupo in "ABC":
            self.cargar(grupo, partido(grupo))
        self.cargar("D", partido("Ayer", "06/10/2024", ""), partido("Hoy", hora=""), partido("Futuro", "08/10/2024", ""))
        self.cargar("E", partido("Antiguo", "05/10/2024", ""), partido("Mañana", "08/10/2024", "09:00"))
        num, grupos = self.lista()
        self.assertEqual((num, len(grupos)), (4, 2))
        vistos = {p["id"]: {"intentos": 1, "ultimo": AHORA.isoformat()} for g in grupos for p in g}
        self.assertEqual(self.lista(intentos=vistos)[0], 2)
        _, siguientes = self.lista(AHORA + timedelta(minutes=25), vistos)
        self.assertNotIn(siguientes[0][0]["id"], vistos)
        self.assertTrue(all(g[0]["hora"] for g in siguientes))
        _, siguientes = self.lista(intentos=vistos)
        self.assertEqual(siguientes[1][0]["local"], "Ayer")
        vistos[siguientes[1][0]["id"]] = {"intentos": 1, "ultimo": AHORA.isoformat()}
        self.assertEqual(self.lista(intentos=vistos)[0], 1)
        self.assertFalse(any(g[0]["local"] == "Ayer" for g in self.lista(AHORA.replace(hour=6))[1]))
        self.assertFalse(any(g[0]["local"] == "Ayer" for g in self.lista(AHORA.replace(hour=19))[1]))

    def test_url_configurada_debe_ser_inequivoca_con_grupo_sin_url(self):
        self.cargar("A", partido("Rota"))
        with closing(sqlite3.connect(self.base)) as db, db:
            db.execute("UPDATE grupos SET url=NULL")
        self.assertEqual(self.lista()[0], 1)
        self.assertEqual(self.lista(cfg=dict(CONFIG, competitions=[URL, URL.replace("-1/", "-2/")]))[0], 0)
        self.assertEqual(self.lista(cfg=dict(CONFIG, competitions=[]))[0], 0)

    def test_identidad_y_tanteos_conservan_horario_y_descartan_ambiguos(self):
        nombres = "Publicada Nueva Cero Cierre Provisional Fecha Jornada Distinto Hora Ninguna Duplicada Cancelada".split()
        self.cargar("A", *(partido(n, puntos=(30, 40) if n == "Publicada" else None) for n in nombres))
        with closing(sqlite3.connect(self.base)) as db, db:
            db.execute("UPDATE encuentros SET estado='cancelado' WHERE local='Cancelada'")
        self.preparar()
        args = self.args
        args.base = self.raiz / "captura.sqlite"
        llamadas = []

        async def leer(*grupo):
            llamadas.append(grupo)
            puntuado = lambda n: partido(n, puntos=(50, 40))
            return [puntuado("Publicada"), dict(puntuado("Nueva"), pabellon="Otra pista", hora="09:40"),
                    partido("Cero", puntos=(0, 0)), dict(partido("Cierre", puntos=(0, 0)), finalizado_explicito=True),
                    dict(puntuado("Provisional"), estado="provisional"), dict(puntuado("Fecha"), fecha="08/10/2024"),
                    dict(puntuado("Jornada"), jornada="Jornada 3"), dict(puntuado("Distinto"), visitante="Otro"),
                    dict(puntuado("Hora"), hora="17:00"), dict(puntuado("Ninguna"), hora=""),
                    puntuado("Duplicada"), puntuado("Duplicada"), puntuado("Cancelada"), puntuado("Ajena")]

        self.assertEqual(self.ejecutar(leer), 0)
        self.assertEqual(llamadas, [(URL, "Cadete", "Regular", "A")])
        self.assertIn("nuevos=2\ndatos_cambiados=true", (self.raiz / "salida").read_text())
        with closing(sqlite3.connect(args.base)) as db:
            resultados = db.execute("SELECT local,marcador_local,hora,pabellon FROM partidos WHERE es_resultado ORDER BY local")
            self.assertEqual(resultados.fetchall(), [("Cierre", 0, "10:00", "Pista"), ("Nueva", 50, "10:00", "Pista"),
                                                    ("Publicada", 30, "10:00", "Pista")])
        self.assertTrue(all(set(r) == {"intentos", "ultimo"} for r in json.loads(args.intentos.read_text()).values()))

    def test_grupo_vacio_aplica_espera_tecnica_sin_consumir_intento(self):
        self.cargar("A", partido("Rota"), partido("Sanlúcar", puntos=(50, 42)))
        self.preparar()

        async def leer(*_):
            return []

        with self.assertRaisesRegex(ValueError, "no contiene encuentros"):
            self.ejecutar(leer)
        intentos = tp.leer_intentos(self.args.intentos, AHORA)
        self.assertEqual([r["intentos"] for r in intentos.values()], [0])
        self.assertEqual(self.lista(intentos=intentos)[0], 0)
        self.assertEqual(self.lista(AHORA + timedelta(minutes=15), intentos)[0], 1)
        self.assertFalse(self.args.pausa.exists())

    def test_segundo_grupo_403_revierte_la_primera_acta_y_respeta_retry_after(self):
        self.cargar("A", partido("Rota"), partido("Chiclana", puntos=(40, 50)))
        self.cargar("B", partido("Sanlúcar"))
        self.cargar("C", partido("Jerez"))
        self.preparar()
        carpeta = self.args.datos / "temporadas" / T
        inicial = {p.name: p.read_bytes() for p in carpeta.iterdir()}
        llamadas = []

        async def leer(*grupo):
            llamadas.append(grupo)
            if len(llamadas) == 2:
                raise FuenteRestringida("Acceso restringido en la FAB (HTTP 403)", "7200")
            return [partido(n, puntos=(52, 50)) for n in ("Rota", "Jerez", "Sanlúcar")]

        self.args.base = self.raiz / "captura.sqlite"
        self.assertEqual(self.ejecutar(leer), 1)
        self.assertEqual(len(llamadas), 2)
        self.assertEqual(inicial, {p.name: p.read_bytes() for p in carpeta.iterdir()})
        with closing(sqlite3.connect(self.args.base)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM partidos WHERE es_resultado").fetchone()[0], 1)
        self.assertIn("fuente_restringida=true", (self.raiz / "salida").read_text())
        self.assertTrue(self.args.pausa.exists())
        self.assertEqual(sorted(r["intentos"] for r in json.loads(self.args.intentos.read_text()).values()), [0, 1])


if __name__ == "__main__":
    unittest.main()
