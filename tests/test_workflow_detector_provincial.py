"""Comprueba sin servicios externos la selección y el resumen del detector de resultados."""
from pathlib import Path
import os
import subprocess
import tempfile
import textwrap
import unittest


WORKFLOW = (Path(__file__).resolve().parents[1] / '.github/workflows/2-disparador.yml').read_text()


def paso(id_paso):
    return WORKFLOW.split(f'        id: {id_paso}\n', 1)[1].split('\n      - name:', 1)[0]


class DetectorProvincialWorkflowTests(unittest.TestCase):
    def test_sin_formularios_el_detector_usa_sqlite_sin_conectar_a_central(self):
        shell = textwrap.dedent(paso('check').split('run: |\n')[1])
        with tempfile.TemporaryDirectory() as carpeta:
            salida = Path(carpeta) / 'salida'
            (Path(carpeta) / 'team_config.json').write_text('{"season":"2026-2027"}')
            entorno = dict(os.environ, GITHUB_OUTPUT=str(salida), FAB_SOLO_VISIBLES='1')
            subprocess.run(['bash', '-eu', '-c', shell], cwd=carpeta, env=entorno, check=True)
            self.assertEqual(salida.read_text().splitlines(), ['destino=temporada-provincial-sqlite', 'temporada=2026-2027'])
        for lector in ('scraping', 'consultar_provincia'):
            self.assertIn("env.FAB_SOLO_VISIBLES == '0'", paso(lector))

    def test_solo_prepara_el_respaldo_con_402_y_solo_publica_cambios_verificados(self):
        self.assertIn("steps.pausa.outputs.permitido == 'true'", paso('check'))
        self.assertIn('scraper_precheck.py --respaldo-provincial', paso('check'))
        comprobar = paso('comprobar_provincia')
        self.assertIn("steps.check.outputs.destino == 'temporada-provincial-sqlite'", comprobar)
        self.assertIn('sparse-checkout: temporadas/${{ steps.check.outputs.temporada }}', WORKFLOW)
        self.assertIn('scripts/turno_provincial.py comprobar', comprobar)
        self.assertNotIn('xvfb-run', comprobar)
        consultar = paso('consultar_provincia')
        self.assertIn("steps.pausa.outputs.permitido == 'true'", consultar)
        self.assertIn("steps.comprobar_provincia.outputs.pendientes == 'true'", consultar)
        self.assertNotIn('SUPABASE', consultar)
        self.assertIn('--agenda .fab-agenda-club.json --intentos .fab-intentos-provinciales.json', consultar)
        self.assertIn('fab-intentos-provinciales-v1-${{ steps.check.outputs.temporada }}-', WORKFLOW)
        self.assertNotIn('key: fab-agenda-club-v1-', WORKFLOW)
        paquete = paso('paquete')
        self.assertIn("env.FAB_PAUSA_NUEVA != 'true'", paquete)
        self.assertIn("steps.consultar_provincia.outputs.fuente_restringida == 'false'", paquete)
        self.assertIn("steps.consultar_provincia.outputs.datos_cambiados == 'true'", paquete)
        lector, escritor = WORKFLOW.split('  publicar-web:\n')
        self.assertNotIn('contents: write', lector)
        self.assertIn('uses: ./.github/workflows/publicar-edicion-provincial.yml', escritor)
        self.assertIn("outputs.destino == 'central'", WORKFLOW.split('  avisar-al-club:\n')[1])

    def test_resumen_distingue_pausa_402_sin_acceso_denegacion_y_marcadores(self):
        resumen = WORKFLOW.split('      - name: Resumen\n')[1].split('\n  publicar-web:\n')[0]
        shell = textwrap.dedent(resumen.split('        run: |\n')[1]).replace('${{ job.status }}', 'success')
        turnos = [
            ({'PERMITIDO': 'false'}, 'Consulta omitida.', 'HTTP 402'),
            ({'MOTIVO': 'sin_acceso_acreditado'}, 'Recuento local.', 'Marcadores nuevos'),
            ({'FAB_SOLO_VISIBLES':'1'}, 'Recuento SQLite sin consultar CENTRAL', 'HTTP 402'),
            ({'MOTIVO': 'sin_pendientes', 'NUM_PROVINCIA': '0'}, 'Ningún candidato', 'Marcadores nuevos'),
            ({'RESTRINGIDA': 'true', 'NUEVOS': '0'}, 'No se publicó el lote.', 'Marcadores nuevos'),
            ({'NUEVOS': '2'}, 'Marcadores nuevos confirmados en SQLite: 2', 'restringió el acceso'),
        ]
        with tempfile.TemporaryDirectory() as carpeta:
            salida = Path(carpeta) / 'resumen'
            for variables, esperado, ausente in turnos:
                with self.subTest(variables=variables):
                    salida.write_text('')
                    entorno = dict(os.environ, GITHUB_STEP_SUMMARY=str(salida), PERMITIDO='true',
                                   DESTINO='temporada-provincial-sqlite', NUM_PROVINCIA='3', MOTIVO='',
                                   NUEVOS='', RESTRINGIDA='', FAB_PAUSA_NUEVA='', NUM_CENTRAL='')
                    entorno.update(variables)
                    subprocess.run(['bash', '-eu', '-o', 'pipefail', '-c', shell], cwd=carpeta, env=entorno, check=True)
                    self.assertIn(esperado, salida.read_text())
                    self.assertNotIn(ausente, salida.read_text())
