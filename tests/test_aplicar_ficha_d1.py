"""Ejerce el SQL enviado a D1 con la misma base SQLite que se exporta a Cloudflare."""
from datetime import datetime, timezone
import json
import re
import sqlite3
import unittest

from copia_ficha_club import CopiaInvalida
from scripts.aplicar_ficha_d1 import aplicar
from scripts.copia_publica import ESQUEMA
from tests.test_copia_ficha_club import CONFIG, ficha, fila


AHORA = datetime(2026, 12, 1, tzinfo=timezone.utc)
CONFIG_D1 = {**CONFIG, "team_slug": "adesa-80"}
ACTUALIZA = re.compile(r"\bUPDATE\s+matches\b", re.I)
PARTIDO = """
    INSERT INTO matches (id,group_id,fecha,hora,jornada,local,visitante,es_resultado,estado)
    VALUES (?, ?, ?, '10:00', 'Jornada 5', 'ADESA 80', ?, 0, 'proximo')
"""


class ConsultaD1:
    def __init__(self):
        # D1 ejecuta cada solicitud por separado. Sin una transacción implícita
        # en el doble, una segunda escritura fallida no oculta la primera.
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(ESQUEMA + """
            PRAGMA foreign_keys=ON;
            INSERT INTO clubs VALUES ('c','adesa-80');
            INSERT INTO club_team_aliases VALUES ('a','c','ADESA 80',1,0);
            INSERT INTO competitions VALUES ('co','Copa B','2026-2027');
            INSERT INTO comp_categories VALUES ('ca','co','Mini');
            INSERT INTO comp_groups VALUES ('g','ca','Único','Regular'),('g2','ca','Grupo 2','Regular');
        """)
        self.db.executemany(PARTIDO, [
            ("p", "g", "29/11/2026", "Rival"),
            ("p2", "g", "29/11/2026", "Otro"),
        ])
        self.db.execute("UPDATE matches SET match_key='clave-estable' WHERE id='p'")
        self.db.execute("UPDATE matches SET estado='esperando_resultado' WHERE id='p2'")
        self.antes_de_escribir = None
        self.escrituras = 0
        self.lecturas = []

    def __call__(self, sql, params):
        if len(params) > 100 or len(sql.encode()) >= 100_000:
            raise AssertionError("La sentencia supera los límites de D1")
        escritura = ACTUALIZA.search(sql)
        if escritura:
            self.escrituras += 1
            if self.antes_de_escribir:
                self.db.executescript(self.antes_de_escribir)
                self.antes_de_escribir = None
        registros = [dict(fila) for fila in self.db.execute(sql, params)]
        if not escritura:
            self.lecturas.extend(registros)
        return registros

    def marcadores(self):
        return [tuple(fila) for fila in self.db.execute("""
            SELECT id, marcador_local, marcador_visitante, es_resultado, estado, match_key
            FROM matches ORDER BY id
        """)]


class FichaD1(unittest.TestCase):
    def nueva_base(self):
        cliente = ConsultaD1()
        self.addCleanup(cliente.db.close)
        return cliente

    def aplicar(self, cliente, filas, **opciones):
        return aplicar(cliente, ficha(filas), CONFIG_D1, ahora=AHORA, **opciones)

    def test_comprueba_confirma_y_reenvia_incluido_empate_cerrado(self):
        cliente = self.nueva_base()
        filas = fila("Rival") + fila("Otro", "0", "0").replace("<tr>", '<tr title="Partido finalizado">') + fila("Ausente")
        antes = cliente.marcadores()
        self.assertEqual(self.aplicar(cliente, filas, solo_comprobar=True), (2, 1))
        self.assertEqual(cliente.marcadores(), antes)
        self.assertEqual(cliente.escrituras, 0)
        self.assertEqual(self.aplicar(cliente, filas), (2, 1))
        self.assertEqual(cliente.marcadores(), [
            ("p", 56, 54, 1, "finalizado", "clave-estable"), ("p2", 0, 0, 1, "finalizado", None),
        ])
        cambios = cliente.db.total_changes
        self.assertEqual(self.aplicar(cliente, filas), (0, 3))
        self.assertEqual(cliente.db.total_changes, cambios)
        with self.assertRaises(CopiaInvalida):
            self.aplicar(cliente, fila("Rival", "57", "54"))
        self.assertEqual(cliente.db.total_changes, cambios)

    def test_modo_automatico_exige_identificar_todo_e_incluye_confirmados(self):
        cliente = self.nueva_base()
        antes = cliente.marcadores()
        with self.assertRaises(CopiaInvalida):
            self.aplicar(cliente, fila("Rival") + fila("Ausente"), exigir_coincidencias=True)
        self.assertEqual(cliente.marcadores(), antes)
        self.assertEqual(cliente.escrituras, 0)
        self.assertEqual(self.aplicar(cliente, fila("Rival"), exigir_coincidencias=True), (1, 0))
        self.assertEqual(self.aplicar(cliente, fila("Rival") + fila("Otro"), exigir_coincidencias=True), (1, 1))

    def test_cero_sin_cierre_explicito_invalida_el_lote(self):
        cliente = self.nueva_base()
        with self.assertRaises(CopiaInvalida):
            self.aplicar(cliente, fila("Rival") + fila("Otro", "0", "0"))
        self.assertEqual(cliente.escrituras, 0)

    def test_consulta_solo_las_fechas_y_grupos_de_la_ficha(self):
        cliente = self.nueva_base()
        cliente.db.executemany(PARTIDO, [
            ("x1", "g", "28/11/2026", "RIVAL-AJENO-FECHA"),
            ("x2", "g2", "29/11/2026", "RIVAL-AJENO-GRUPO"),
        ])
        self.assertEqual(self.aplicar(cliente, fila("Rival")), (1, 0))
        respuesta = json.dumps(cliente.lecturas)
        self.assertNotIn("RIVAL-AJENO-FECHA", respuesta)
        self.assertNotIn("RIVAL-AJENO-GRUPO", respuesta)
        self.assertEqual(cliente.marcadores()[-2:], [
            ("x1", None, None, 0, "proximo", None), ("x2", None, None, 0, "proximo", None),
        ])

    def test_varias_fechas_incluyen_visitante_y_fecha_sin_relleno_en_d1(self):
        cliente = self.nueva_base()
        cliente.db.execute("UPDATE matches SET fecha='3/9/2026', local='Otro', visitante='ADESA 80' WHERE id='p2'")
        visitante = (fila("Otro", "36", "49").replace("<td>ADESA 80</td>", "<td>Otro</td>", 1)
                     .replace("<td>Otro</td><td><strong>", "<td>ADESA 80</td><td><strong>")
                     .replace("29/11/2026", "03/09/2026"))
        self.assertEqual(self.aplicar(cliente, fila("Rival") + visitante), (2, 0))
        self.assertEqual(cliente.marcadores()[1], ("p2", 36, 49, 1, "finalizado", None))

    def test_publicacion_concurrente_identica_exige_verificar_todo_el_lote(self):
        for resultado, esperado in [("54", (0, 2)), ("55", None)]:
            with self.subTest(resultado=resultado):
                cliente = self.nueva_base()
                cliente.antes_de_escribir = f"""
                    UPDATE matches SET marcador_local=56, marcador_visitante=54, es_resultado=1, estado='finalizado';
                    UPDATE matches SET marcador_visitante={resultado} WHERE id='p2';
                """
                filas = fila("Rival") + fila("Otro")
                if esperado:
                    self.assertEqual(self.aplicar(cliente, filas), esperado)
                else:
                    with self.assertRaises(CopiaInvalida):
                        self.aplicar(cliente, filas)
                self.assertIsNone(cliente.antes_de_escribir)
                self.assertEqual([p[1:3] for p in cliente.marcadores()], [(56, 54), (56, int(resultado))])

    def test_fila_catalogo_o_alias_modificados_impiden_toda_la_escritura(self):
        cambios = [
            "UPDATE matches SET visitante='Otro club' WHERE id='p2'",
            "UPDATE matches SET local='ADESA 80 A' WHERE id='p2'",
            "UPDATE matches SET group_id='g2' WHERE id='p2'",
            "UPDATE matches SET match_key='otra' WHERE id='p2'",
            "UPDATE matches SET fecha='28/11/2026' WHERE id='p2'",
            "UPDATE matches SET hora='11:00' WHERE id='p2'",
            "UPDATE matches SET estado='proximo' WHERE id='p2'",
            "UPDATE matches SET es_resultado=1 WHERE id='p2'",
            "UPDATE matches SET jornada='Jornada 6' WHERE id='p2'",
            "UPDATE matches SET marcador_local=30 WHERE id='p2'",
            "UPDATE matches SET marcador_visitante=31 WHERE id='p2'",
            "UPDATE comp_groups SET name='A' WHERE id='g'",
            "UPDATE comp_groups SET phase='Segunda' WHERE id='g'",
            "UPDATE comp_categories SET name='Cadete' WHERE id='ca'",
            "UPDATE competitions SET season='2025-2026' WHERE id='co'",
            "UPDATE competitions SET name='Copa A' WHERE id='co'",
            "UPDATE clubs SET slug='otro' WHERE id='c'",
            "UPDATE club_team_aliases SET team_name='Otro nombre' WHERE id='a'",
            """INSERT INTO matches (id,group_id,fecha,hora,jornada,local,visitante,es_resultado,estado)
               VALUES ('p3','g','29/11/2026','10:00','Jornada 5','adesa  80','Otro',1,'finalizado')""",
            """UPDATE comp_groups SET name='Único' WHERE id='g2';
               INSERT INTO matches (id,group_id,fecha,hora,jornada,local,visitante,es_resultado,estado)
               VALUES ('p3','g2','29/11/2026','10:00','Jornada 5','ADESA 80','Otro',0,'proximo')""",
        ]
        for cambio in cambios:
            with self.subTest(cambio=cambio):
                cliente = self.nueva_base()
                cliente.antes_de_escribir = cambio
                with self.assertRaises(CopiaInvalida):
                    self.aplicar(cliente, fila("Rival") + fila("Otro"))
                self.assertIsNone(cliente.antes_de_escribir)
                self.assertEqual(cliente.marcadores()[0], ("p", None, None, 0, "proximo", "clave-estable"))
                self.assertNotIn((56, 54), [(p[1], p[2]) for p in cliente.marcadores()])

    def test_fallo_de_almacenamiento_revierte_el_lote(self):
        cliente = self.nueva_base()
        antes = cliente.marcadores()
        cliente.db.execute("""CREATE TRIGGER simular_error BEFORE UPDATE ON matches
            WHEN old.id='p2' BEGIN SELECT RAISE(ABORT, 'fallo de almacenamiento'); END""")
        with self.assertRaises((sqlite3.Error, CopiaInvalida)):
            self.aplicar(cliente, fila("Rival") + fila("Otro"))
        self.assertEqual(cliente.marcadores(), antes)

    def test_lote_de_64_con_una_sola_escritura_y_dentro_de_limites_d1(self):
        cliente = self.nueva_base()
        cliente.db.execute("DELETE FROM matches")
        equipos = [f"Contrincante {i}" for i in range(64)]
        cliente.db.executemany(PARTIDO, [(f"p{i}", "g", "29/11/2026", nombre) for i, nombre in enumerate(equipos)])
        self.assertEqual(self.aplicar(cliente, "".join(fila(nombre) for nombre in equipos)), (64, 0))
        self.assertEqual(cliente.escrituras, 1)
        self.assertEqual({registro[1:5] for registro in cliente.marcadores()}, {(56, 54, 1, "finalizado")})
        self.assertEqual(len(cliente.marcadores()), 64)
