import gzip
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from contextlib import closing

from scripts.publicar_temporada_web import (HUELLAS, RESULTADOS, SQLITE, publicar,
                                           publicar_confirmados, publicar_verificados, restaurar)
from scripts.temporada_provincial import AlmacenTemporada


T = '2024-2025'
GRUPO = ('Cadete', 'Único', 'Regular', 'Copa Cádiz', 'https://www.andaluzabaloncesto.org/cadiz/delegacion-competicion-11/copa-cadiz')


def partido(local, marcador=None, fecha='6/10/2024'):
    ml, mv = marcador or (None, None)
    return dict(local=local, visitante='CB Puerto Real', fecha=fecha, hora='12:30', jornada='Jornada 1',
                pabellon='Municipal', es_resultado=marcador is not None, marcador_local=ml, marcador_visitante=mv)


class EdicionWebTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.raiz = Path(tmp.name)
        self.base = self.raiz/'base.sqlite'
        self.datos = self.raiz/'datos'
        self.edicion = self.datos/'temporadas'/T
        self.actas = [partido('Jerez', (58, 60)), partido('CB Cádiz', (65, 50), '07/10/2024'), partido('Sanlúcar')]
        with AlmacenTemporada(self.base, T) as a:
            a.guardar_grupo(self.actas, *GRUPO)
        self.assertEqual(publicar(self.datos, self.base, T), 2)

    def huellas(self):
        return {p.name: sha256(p.read_bytes()).hexdigest() for p in self.edicion.iterdir()}

    def test_edicion_ordenada_solo_finales_e_idempotencia_tras_restaurar(self):
        documento = json.loads((self.edicion/RESULTADOS).read_text())
        self.assertEqual((documento['version'], documento['temporada']), (1, T))
        self.assertTrue(documento['actualizado'].endswith('Z'))
        self.assertEqual([p['local'] for p in documento['partidos']], ['CB Cádiz','Jerez'])
        self.assertTrue(all(p['origen_marcador'] == 'fab' for p in documento['partidos']))
        antes = self.huellas()
        destino = self.raiz/'restaurada.sqlite'
        self.assertEqual(restaurar(self.datos, destino, T), 2)
        with closing(sqlite3.connect(destino)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM partidos').fetchone()[0], 3)
        self.assertEqual(publicar(self.datos, destino, T), 2)
        self.assertEqual(antes, self.huellas())
        with self.assertRaises(FileExistsError):
            restaurar(self.datos, destino, T)

    def test_cambio_de_horario_preserva_feed_y_admite_resultados_nuevos(self):
        iniciales = self.huellas()
        self.actas[-1]['hora'] = '17:00'
        with AlmacenTemporada(self.base, T) as a:
            a.guardar_grupo(self.actas, *GRUPO)
        self.assertEqual(publicar(self.datos, self.base, T), 2)
        self.assertEqual(iniciales[RESULTADOS], self.huellas()[RESULTADOS])
        self.assertNotEqual(iniciales[SQLITE], self.huellas()[SQLITE])
        self.actas[-1] = partido('Sanlúcar', (70, 50))
        with AlmacenTemporada(self.base, T) as a:
            a.guardar_grupo(self.actas, *GRUPO)
        self.assertEqual(publicar(self.datos, self.base, T), 3)

    def test_parcial_solo_entrega_actas_de_partidos_pendientes_existentes(self):
        equivocado = partido('Otro grupo')
        self.actas.append(equivocado)
        with AlmacenTemporada(self.base, T) as a:
            a.guardar_grupo(self.actas, *GRUPO)
        publicar(self.datos, self.base, T)
        self.actas[2] = dict(partido('Sanlúcar', (70, 50)), hora='19:30', pabellon='Otra pista')
        self.actas[3] = partido('Otro grupo', (40, 35), '8/10/2024')
        self.actas.append(partido('Club nuevo', (36, 38)))
        with AlmacenTemporada(self.base, T) as a:
            a.guardar_grupo(self.actas, *GRUPO)
        with closing(sqlite3.connect(self.base)) as db, db:
            # Un grupo omitido y un acta discordante en otra parte de la captura.
            db.execute("DELETE FROM encuentros WHERE local='Jerez'")
            db.execute("UPDATE encuentros SET marcador_local=30 WHERE local='CB Cádiz'")
        self.assertEqual(publicar_confirmados(self.datos, self.base, T), 3)
        destino = self.raiz/'verificada.sqlite'
        restaurar(self.datos, destino, T)
        with closing(sqlite3.connect(destino)) as db:
            por_equipo = dict(db.execute('SELECT local,marcador_local FROM partidos'))
            self.assertEqual(por_equipo, {'CB Cádiz':65,'Jerez':58,'Sanlúcar':70,'Otro grupo':None})
            self.assertEqual(db.execute("SELECT hora,pabellon FROM partidos WHERE local='Sanlúcar'").fetchone(),
                             ('12:30','Municipal'))
        antes = self.huellas()
        publicar_confirmados(self.datos, self.base, T)
        self.assertEqual(antes, self.huellas())

    def test_el_parcial_exige_fuente_fab_y_cierre_de_un_cero_cero(self):
        self.actas[-1] = partido('Sanlúcar', (0, 0))
        with AlmacenTemporada(self.base, T) as a:
            a.guardar_grupo(self.actas, *GRUPO)
        self.assertEqual(publicar_confirmados(self.datos, self.base, T), 2)
        self.actas[-1]['finalizado_explicito'] = True
        with AlmacenTemporada(self.base, T) as a:
            a.guardar_grupo(self.actas, *GRUPO)
        copia = self.raiz / 'central.sqlite'
        copia.write_bytes(self.base.read_bytes())
        with closing(sqlite3.connect(copia)) as db, db:
            db.execute("UPDATE encuentros SET origen_marcador='central',url_marcador=NULL WHERE local='Sanlúcar'")
        self.assertEqual(publicar_confirmados(self.datos, copia, T), 2)
        self.assertEqual(publicar_confirmados(self.datos, self.base, T), 3)

    def test_pausa_solo_rescata_finales_del_grupo_completo_incluso_si_cambio_la_fecha(self):
        self.actas.append(partido('CB Aplazado'))
        with AlmacenTemporada(self.base, T) as a:
            a.guardar_grupo(self.actas, *GRUPO)
        publicar(self.datos, self.base, T)
        self.actas[2] = dict(partido('Sanlúcar', (70, 50), '08/10/2024'), hora='17:30', pabellon='Otra pista')
        self.actas[3]['hora'] = '09:15'
        with AlmacenTemporada(self.base, T) as a:
            a.guardar_grupo(self.actas, *GRUPO)
        self.assertEqual(publicar_verificados(self.datos, self.base, T), 3)
        destino = self.raiz/'rescate.sqlite'
        restaurar(self.datos, destino, T)
        with closing(sqlite3.connect(destino)) as db:
            self.assertEqual(db.execute("""SELECT fecha,hora,pabellon,marcador_local,marcador_visitante
                FROM partidos WHERE local='Sanlúcar'""").fetchone(), ('08/10/2024','17:30','Otra pista',70,50))
            self.assertEqual(db.execute("SELECT hora FROM partidos WHERE local='CB Aplazado'").fetchone(), ('12:30',))
        antes = self.huellas()
        self.assertEqual(publicar_verificados(self.datos, self.base, T), 3)
        self.assertEqual(antes, self.huellas())

    def test_pausa_descarta_capturas_incompletas_conflictivas_o_de_otra_competicion(self):
        self.actas[2] = partido('Sanlúcar', (70, 50))
        with AlmacenTemporada(self.base, T) as a:
            a.guardar_grupo(self.actas, *GRUPO)
        antes = self.huellas()
        for sql in ("DELETE FROM encuentros WHERE local='Jerez'",
                    "UPDATE encuentros SET jornada='Otra jornada' WHERE local='Jerez'",
                    "UPDATE encuentros SET marcador_visitante=19 WHERE local='Jerez'",
                    "UPDATE encuentros SET match_key='otra' WHERE local='Sanlúcar'",
                    "UPDATE encuentros SET url_marcador='https://otra.test/' WHERE local='Sanlúcar'",
                    "UPDATE encuentros SET fecha_iso='2099-12-01' WHERE local='Sanlúcar'",
                    "UPDATE grupos SET url=replace(url, '-11/', '-12/')"):
            with self.subTest(sql=sql):
                propuesta = self.raiz/'propuesta.sqlite'
                propuesta.write_bytes(self.base.read_bytes())
                with closing(sqlite3.connect(propuesta)) as db, db:
                    db.execute(sql)
                with self.assertRaises(ValueError):
                    publicar_verificados(self.datos, propuesta, T)
                self.assertEqual(antes, self.huellas())

    def test_fuente_de_una_semilla_sin_url_de_grupo(self):
        datos = self.raiz/'sembrada'
        with closing(sqlite3.connect(self.base)) as db, db:
            db.execute('UPDATE grupos SET url=NULL')
        publicar(datos, self.base, T)
        self.actas[-1] = partido('Sanlúcar', (70, 50))
        with AlmacenTemporada(self.base, T) as a:
            a.guardar_grupo(self.actas, *GRUPO)
        with closing(sqlite3.connect(self.base)) as db, db:
            db.execute('UPDATE grupos SET url=NULL')
        self.assertEqual(publicar_confirmados(datos, self.base, T), 3)

    def test_una_regresion_no_toca_la_edicion_vigente(self):
        antes = self.huellas()
        for sql in ("DELETE FROM encuentros WHERE local='Sanlúcar'", "UPDATE encuentros SET marcador_local=0 WHERE local='Jerez'",
                    "UPDATE encuentros SET estado='cancelado' WHERE local='Jerez'", 'CREATE TABLE privado (dato TEXT)'):
            with self.subTest(sql=sql):
                propuesta = self.raiz/'otra.sqlite'
                propuesta.write_bytes(self.base.read_bytes())
                with closing(sqlite3.connect(propuesta)) as db, db:
                    db.execute(sql)
                with self.assertRaises(ValueError):
                    publicar(self.datos, propuesta, T)
                self.assertEqual(self.huellas(), antes)

    def test_no_restaura_un_archivo_corrupto_o_un_resumen_con_tanteo_distinto(self):
        destino = self.raiz/'otra.sqlite'
        archivo = self.edicion/SQLITE
        original = archivo.read_bytes()
        archivo.write_bytes(original[:len(original)//2])
        with self.assertRaisesRegex(ValueError, 'huellas'):
            restaurar(self.datos, destino, T)
        self.assertFalse(destino.exists())
        archivo.write_bytes(original)
        ruta = self.edicion/RESULTADOS
        feed = json.loads(ruta.read_text())
        feed['partidos'][0]['marcador_visitante'] = 1
        ruta.write_text(json.dumps(feed))
        ruta_huellas = self.edicion/HUELLAS
        huellas = json.loads(ruta_huellas.read_text())
        huellas['sha256'][RESULTADOS] = sha256(ruta.read_bytes()).hexdigest()
        ruta_huellas.write_text(json.dumps(huellas))
        with self.assertRaisesRegex(ValueError, 'no coinciden'):
            restaurar(self.datos, destino, T)
        self.assertFalse(destino.exists())

    def test_no_publica_datos_ajenos_eliminados_ni_temporada_ajena(self):
        cadena_privada = 'dato privado del usuario ' * 200
        with closing(sqlite3.connect(self.base)) as db, db:
            db.execute('PRAGMA secure_delete=OFF')
            db.execute('CREATE TABLE privado (dato TEXT)')
            db.execute('INSERT INTO privado VALUES (?)', (cadena_privada,))
            db.execute('DROP TABLE privado')
        publicar(self.datos, self.base, T)
        self.assertNotIn(cadena_privada.encode(), gzip.decompress((self.edicion/SQLITE).read_bytes()))
        with self.assertRaisesRegex(ValueError, 'otra temporada'):
            publicar(self.datos, self.base, '2025-2026')
        with self.assertRaisesRegex(ValueError, 'Temporada'):
            restaurar(self.datos, self.raiz/'destino.sqlite', '../../un-archivo')
