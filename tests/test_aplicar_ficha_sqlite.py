from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from copia_ficha_club import CopiaInvalida
from scripts.aplicar_ficha_sqlite import aplicar
from scripts.copia_publica import ESQUEMA
from scripts.preparar_ficha_club import preparar_ficha
from tests.test_copia_ficha_club import CONFIG, ficha, fila


class FichaSQLite(unittest.TestCase):
    def setUp(self):
        temporal = TemporaryDirectory()
        self.addCleanup(temporal.cleanup)
        self.base = Path(temporal.name, "fab.sqlite")
        self.db = sqlite3.connect(self.base)
        self.addCleanup(self.db.close)
        self.db.executescript(ESQUEMA + """
            INSERT INTO clubs VALUES ('c', 'adesa-80');
            INSERT INTO club_team_aliases VALUES ('a', 'c', 'ADESA 80', 1, 0);
            INSERT INTO competitions VALUES ('co', 'Copa B', '2026-2027');
            INSERT INTO comp_categories VALUES ('ca', 'co', 'Mini');
            INSERT INTO comp_groups VALUES ('g', 'ca', 'Único', 'Regular');
            INSERT INTO matches (id,group_id,fecha,hora,jornada,local,visitante,es_resultado,estado,match_key)
            VALUES ('p','g','29/11/2026','10:00','Jornada 5','ADESA 80','Rival',0,'proximo','clave-estable'),
                   ('p2','g','29/11/2026','10:00','Jornada 5','ADESA 80','Otro',0,'esperando_resultado',NULL);
        """)
        self.config = dict(CONFIG, team_slug="adesa-80")

    def aplicar(self, html, **opciones):
        ahora = opciones.pop("ahora", datetime(2026, 12, 1, tzinfo=timezone.utc))
        with patch("socket.socket.connect", side_effect=AssertionError("acceso a la red")):
            return aplicar(self.base, html, {**self.config, **opciones}, ahora=ahora)

    def test_fragmento_preparado_dos_resultados_y_reenvio_sin_escritura(self):
        pagina = "<html><body>" + ficha(fila("Rival") + fila("Otro", "0", "0").replace(
            "<tr>", '<tr title="Partido finalizado">') + fila("Ausente")) + "</body></html>"
        fragmento = preparar_ficha(pagina, ["29/11/2026"], "ADESA 80").decode()
        self.assertEqual(self.aplicar(fragmento), (2, 1))
        self.assertEqual(self.db.execute("SELECT id,match_key,marcador_local,marcador_visitante,es_resultado,estado "
                                         "FROM matches ORDER BY id").fetchall(),
                         [("p", "clave-estable", 56, 54, 1, "finalizado"), ("p2", None, 0, 0, 1, "finalizado")])
        contenido = self.base.read_bytes()
        self.assertEqual(self.aplicar(fragmento), (0, 3))
        self.assertEqual(self.base.read_bytes(), contenido)
        with self.assertRaises(CopiaInvalida):
            self.aplicar(ficha(fila("Rival", "57", "54")))
        self.assertEqual(self.base.read_bytes(), contenido)

    def test_invalidar_lote_por_estado_horario_marcador_o_identidad_ambigua(self):
        casos = [
            ("UPDATE matches SET estado='cancelado' WHERE id='p2'", fila("Otro")),
            ("UPDATE matches SET estado='aplazado' WHERE id='p2'", fila("Otro")),
            ("UPDATE matches SET marcador_local=30 WHERE id='p2'", fila("Otro")),
            ("UPDATE matches SET local='adesa  80',visitante='Rival' WHERE id='p2'", ""),
            ("UPDATE matches SET jornada='Jornada 6' WHERE id='p2'", fila("Otro")),
            ("UPDATE matches SET estado='finalizado',es_resultado=1,marcador_local=50,marcador_visitante=60 "
             "WHERE id='p2'", fila("Otro")),
            ("UPDATE matches SET hora='11:00' WHERE id='p2'", fila("Otro")),
            ("UPDATE matches SET hora=NULL WHERE id='p2'", fila("Otro")),
            ("SELECT 1", fila("Otro", "0", "0")),
        ]
        for cambio, adicional in casos:
            with self.subTest(cambio=cambio), self.db:
                anterior = list(self.db.execute("SELECT * FROM matches ORDER BY id"))
                self.db.execute(cambio)
                self.db.commit()
                estado = self.base.read_bytes()
                with self.assertRaises(CopiaInvalida):
                    self.aplicar(ficha(fila("Rival") + adicional), ahora=datetime(2026, 11, 29, 11, 30, tzinfo=timezone.utc))
                self.assertEqual(self.base.read_bytes(), estado)
                self.db.execute("DELETE FROM matches")
                self.db.executemany("INSERT INTO matches VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", anterior)

    def test_marca_no_definitiva_en_la_fuente_se_descarta_antes_de_recortar(self):
        for marca in ("Partido cancelado", "Aplazado", "En juego"):
            with self.subTest(marca=marca):
                html = ficha(fila("Rival") + fila("Otro").replace("<tr>", f'<tr data-estado="{marca}">'))
                with self.assertRaises(CopiaInvalida):
                    self.aplicar(html)
                fragmento = preparar_ficha("<html><body>" + html + "</body></html>", ["29/11/2026"], "ADESA 80")
                self.assertNotIn(b"Otro", fragmento)

    def test_cierre_explicito_tras_el_inicio_se_acepta_el_mismo_dia(self):
        self.db.execute("UPDATE matches SET hora='18:00' WHERE id='p'")
        self.db.execute("UPDATE matches SET hora=NULL WHERE id='p2'")
        self.db.commit()
        # 19:10 en Madrid, 70 minutos tras el inicio publicado.
        ahora = datetime(2026, 11, 29, 18, 10, tzinfo=timezone.utc)
        html = ficha(fila("Rival") + fila("Otro"))
        with self.assertRaises(CopiaInvalida):
            self.aplicar(html, ahora=ahora)
        final = html.replace("<tr>", '<tr aria-label="Resultado final">')
        with self.assertRaises(CopiaInvalida):
            self.aplicar(final, ahora=ahora.replace(hour=16))
        with self.assertRaises(CopiaInvalida):
            self.aplicar(ficha(fila("Otro")).replace("<tr>", '<tr title="Finalizado">'), ahora=ahora.replace(day=28))
        self.assertEqual(self.aplicar(final, ahora=ahora), (2, 0))

    def test_transaccion_revierte_incluso_si_falla_el_segundo_update(self):
        self.db.execute("""CREATE TRIGGER simular_error BEFORE UPDATE ON matches
                           WHEN old.id='p2' BEGIN SELECT RAISE(ABORT, 'fallo de almacenamiento'); END""")
        antes = self.base.read_bytes()
        with self.assertRaises(sqlite3.IntegrityError):
            self.aplicar(ficha(fila("Rival") + fila("Otro")))
        self.assertEqual(self.base.read_bytes(), antes)

    def test_historico_y_alias_del_club(self):
        self.db.executescript("""
            INSERT INTO competitions VALUES ('co2', 'Copa B', '2025-2026');
            INSERT INTO comp_categories VALUES ('ca2','co2','Mini');
            INSERT INTO comp_groups VALUES ('g2','ca2','Único','Regular');
            INSERT INTO matches (id,group_id,fecha,jornada,local,visitante,es_resultado,estado)
            VALUES ('hist','g2','29/11/2025','Jornada 5','ADESA 80','Rival',0,'proximo');
        """)
        self.assertEqual(self.aplicar(ficha(fila("Rival")), season="auto"), (1, 0))
        self.assertEqual(self.db.execute("SELECT marcador_local FROM matches WHERE id='hist'").fetchone(), (None,))
        self.db.execute("UPDATE club_team_aliases SET team_name='Otro nombre'")
        self.db.commit()
        with self.assertRaises(CopiaInvalida):
            self.aplicar(ficha(fila("Otro")))
