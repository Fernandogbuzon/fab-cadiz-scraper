import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from marcadores_club import entregar_coincidencias
from scripts.aplicar_recibos_provinciales import preparar_edicion
from scripts.publicar_temporada_web import publicar
from scripts.temporada_provincial import AlmacenTemporada
from tests.test_marcadores_club import CONFIG, FICHA, FILA, PARTIDO, URL


class PublicacionRapida(unittest.TestCase):
    def setUp(self):
        temporal = TemporaryDirectory()
        self.addCleanup(temporal.cleanup)
        tmp = Path(temporal.name)
        self.datos = tmp / "datos"
        self.archivo = tmp / "recibos.json"
        self.config = dict(CONFIG, club_results_url=FICHA)
        base = tmp / "temporada.sqlite"
        con_horario = dict(PARTIDO, es_resultado=False, marcador_local=None, marcador_visitante=None, pabellon="")
        acta = dict(con_horario, visitante="Otro rival", marcador_local=52, marcador_visitante=42, es_resultado=True)
        with AlmacenTemporada(base, CONFIG["season"]) as almacen:
            almacen.guardar_grupo([con_horario, acta], PARTIDO["categoria"], PARTIDO["grupo"], PARTIDO["fase"],
                                  PARTIDO["competicion"], URL)
            self.pendiente = dict(almacen.db.execute("SELECT * FROM partidos WHERE es_resultado=0").fetchone())
        publicar(self.datos, base, CONFIG["season"])
        self.carpeta = self.datos / "temporadas" / CONFIG["season"]

    def recibos(self, url=FICHA, respuesta=1, **cambios):
        recibos = []
        fila = dict(FILA, jornada=self.pendiente["jornada"], **cambios)
        entregar_coincidencias([self.pendiente], [fila], url, Mock(return_value={"guardados": respuesta}), [],
                               recibos_web=recibos)
        return recibos

    def aplicar(self, recibos):
        self.archivo.write_text(json.dumps({"temporada": CONFIG["season"], "recibos": recibos}))
        return preparar_edicion(self.datos, self.archivo, self.config)

    def test_solo_recibos_confirmados_reenvio_sin_escrituras(self):
        self.assertEqual(self.recibos(respuesta=0), [])
        self.assertEqual(self.recibos(marcador_local=0, marcador_visitante=0), [])
        lote = self.recibos(URL)
        self.assertEqual(self.aplicar(lote), 1)
        primero = {p.name: p.read_bytes() for p in self.carpeta.iterdir()}
        self.assertEqual(self.aplicar(lote), 0)
        self.assertEqual(primero, {p.name: p.read_bytes() for p in self.carpeta.iterdir()})
        actas = json.loads(primero["resultados.json"])["partidos"]
        resultado = next(p for p in actas if p["id"] == self.pendiente["id"])
        self.assertEqual((resultado["marcador_local"], resultado["marcador_visitante"]), (58, 29))

    def test_identidad_fuente_lote_o_acta_contradictoria_preservan_edicion(self):
        valido, = self.recibos()
        antes = (self.carpeta / "resultados.json").read_bytes()
        for campo, valor in [("jornada", "Jornada 6"), ("jornada_fab", None), ("fuente", "https://otro.test/"),
                             ("visitante", "Otro equipo"), ("group_id", "otro-grupo"), ("marcador_local", False)]:
            with self.subTest(campo=campo), self.assertRaises(ValueError):
                self.aplicar([dict(valido, **{campo: valor})])
        with self.assertRaises(ValueError):
            self.aplicar([valido, dict(valido, id="otro")])
        self.assertEqual((self.carpeta / "resultados.json").read_bytes(), antes)
        self.assertEqual(self.aplicar(self.recibos(marcador_local=0, marcador_visitante=0, finalizado_explicito=True)), 1)
        with self.assertRaises(ValueError):
            self.aplicar([valido])
