import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from uuid import UUID

from scripts import copia_publica as copia


def uid(numero):
    return str(UUID(int=numero))


def muestra():
    def fila(tabla, **valores):
        return {k: valores.get(k) for k in copia.COLUMNAS[tabla]}
    return {
        'clubs': [fila('clubs', id=uid(1), slug='adesa')],
        'club_team_aliases': [fila('club_team_aliases', id=uid(10), club_id=uid(1), team_name='ADESA 80', is_primary=True, priority=1)],
        'competitions': [fila('competitions', id=uid(i), name='Liga', season=s) for i, s in [(2, '2025-2026'), (3, '2026-2027')]],
        'comp_categories': [fila('comp_categories', id=uid(i+10), competition_id=uid(i), name='Cadete') for i in [2, 3]],
        'comp_groups': [fila('comp_groups', id=uid(i+20), category_id=uid(i+10), name='Único') for i in [2, 3]],
        'matches': [fila('matches', id=uid(31), group_id=uid(23), local="C.B. d'Oro; --", visitante='ADESA 80',
                         pabellon='Pista\n1', match_key="FAB|'Única'", marcador_local=0, marcador_visitante=28, es_resultado=True),
                    fila('matches', id=uid(30), group_id=uid(23), local='Otro', visitante='ADESA 80', es_resultado=False)],
        'standings': [fila('standings', id=uid(40), group_id=uid(23), equipo='Otro', puntos=0, posicion=1, diferencia=-28)],
    }


class CopiaPublica(unittest.TestCase):
    def setUp(self):
        temporales = tempfile.TemporaryDirectory()
        self.addCleanup(temporales.cleanup)
        self.ruta = Path(temporales.name)
        self.sqlite = self.ruta / 'edicion.sqlite'
        self.datos = muestra()
        del self.datos['matches'][1]['match_key']  # Exportaciones anteriores a la clave operativa.
        for tabla in self.datos:
            self.escribir(tabla)

    def escribir(self, tabla):
        (self.ruta / (tabla + '.json')).write_text(json.dumps(self.datos[tabla]), encoding='utf-8')

    def test_roundtrip_con_indices_inventarios_y_contenido_solo_publico(self):
        copia.crear(self.ruta, self.sqlite)
        with closing(sqlite3.connect(self.sqlite)) as original:
            original.execute('CREATE TABLE privado(valor TEXT)')
            original.execute("INSERT INTO privado VALUES ('no-exportar')")
            original.commit()
            self.assertEqual(original.execute('PRAGMA application_id').fetchone()[0], copia.APPLICATION_ID)
            sql = self.ruta / 'restaurar.sql'
            copia.exportar_sql(self.sqlite, sql)
            instrucciones = sql.read_text(encoding='utf-8')
            self.assertNotIn('no-exportar', instrucciones)
            with closing(sqlite3.connect(':memory:')) as restaurada:
                restaurada.execute('PRAGMA foreign_keys=ON')
                restaurada.executescript(instrucciones)
                self.assertEqual(restaurada.execute('PRAGMA foreign_key_check').fetchall(), [])
                self.assertEqual(restaurada.execute('PRAGMA integrity_check').fetchone(), ('ok',))
                for tabla in copia.COLUMNAS:
                    self.assertEqual(list(copia.filas(original, tabla)), list(copia.filas(restaurada, tabla)))
                self.assertEqual(copia.manifiesto_local(restaurada), copia.manifiesto_local(original))
                equipos = restaurada.execute('''SELECT season, m.id, m.match_key FROM competitions c JOIN comp_categories k ON k.competition_id=c.id
                    JOIN comp_groups g ON g.category_id=k.id JOIN matches m ON m.group_id=g.id WHERE season=? ORDER BY m.id''', ('2026-2027',)).fetchall()
                self.assertEqual(equipos, [('2026-2027', uid(30), None), ('2026-2027', uid(31), "FAB|'Única'")])
                for tabla, indice in [('matches', 'matches_group'), ('competitions', 'competitions_season')]:
                    self.assertIn(indice, {r[1] for r in restaurada.execute(f'PRAGMA index_list({tabla})')})

    def test_rechaza_json_incompleto_incluso_si_faltan_filas_sin_dependientes(self):
        copia.crear(self.ruta, self.sqlite)
        manifiesto = self.ruta / 'manifiesto.json'
        with closing(sqlite3.connect(self.sqlite)) as base:
            huellas = copia.manifiesto_local(base)
        self.assertEqual(huellas['grupos'][uid(22)], 'd41d8cd98f00b204e9800998ecf8427e')
        manifiesto.write_text(json.dumps(huellas), encoding='utf-8')
        copia.crear(self.ruta, self.ruta / 'confirmada.sqlite', manifiesto)
        self.datos['matches'].pop()
        self.escribir('matches')
        destino = self.ruta / 'incompleta.sqlite'
        with self.assertRaisesRegex(ValueError, 'manifiesto'):
            copia.crear(self.ruta, destino, manifiesto)
        self.assertFalse(destino.exists())
        (self.ruta / 'standings.json').unlink()
        with self.assertRaises(FileNotFoundError):
            copia.crear(self.ruta, destino)
        self.assertFalse(destino.exists())

    def test_conserva_edicion_anterior_y_rechaza_fila_huerfana_o_privada(self):
        copia.crear(self.ruta, self.sqlite)
        original = self.sqlite.read_bytes()
        with self.assertRaises(FileExistsError):
            copia.crear(self.ruta, self.sqlite)
        for cambio in [{'group_id': uid(400)}, {'id': uid(31)}, {'id': 'sin-uuid'}, {'correo': 'interno'},
                       {'es_resultado': 1}, {'marcador_local': '51'}]:
            with self.subTest(cambio=cambio):
                anterior = self.datos['matches'][1]
                self.datos['matches'][1] = {**anterior, **cambio}
                self.escribir('matches')
                nuevo = self.ruta / 'corrupta.sqlite'
                with self.assertRaises(ValueError):
                    copia.crear(self.ruta, nuevo)
                self.assertFalse(nuevo.exists())
                self.datos['matches'][1] = anterior
        self.assertEqual(self.sqlite.read_bytes(), original)

    def test_exportacion_detecta_referencias_rotas_y_preserva_salida(self):
        copia.crear(self.ruta, self.sqlite)
        with closing(sqlite3.connect(self.sqlite)) as original:
            original.execute('UPDATE standings SET group_id=?', (uid(999),))
            original.commit()
        destino = self.ruta / 'salida.sql'
        with self.assertRaisesRegex(ValueError, 'referencia'):
            copia.exportar_sql(self.sqlite, destino)
        self.assertFalse(destino.exists())


if __name__ == '__main__':
    unittest.main()
