"""Ejercita el paso de publicación del workflow con un remoto Git en disco."""
import json
import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
import subprocess
import tempfile
import textwrap
import unittest


from scripts.aplicar_recibos_provinciales import IDENTIDAD, preparar_edicion
from scripts.publicar_temporada_web import publicar as empaquetar, restaurar
from scripts.temporada_provincial import AlmacenTemporada


FLUJO = Path(__file__).resolve().parents[1] / '.github/workflows/1-calendario.yml'
ESCRITOR = FLUJO.with_name('publicar-edicion-provincial.yml')


def git(carpeta, *args):
    return subprocess.run(['git', '-C', carpeta, *args], check=True, capture_output=True, text=True).stdout.strip()


class PublicacionWorkflow(unittest.TestCase):
    def test_publicacion_unicamente_con_captura_provincial_verificada_en_main(self):
        flujo = FLUJO.read_text()
        lectura, publicacion = flujo.split('  publicar-web:\n', 1)
        self.assertNotIn('contents: write', lectura)
        self.assertIn("steps.exportar.outputs.estado == 'success'", lectura)
        self.assertIn("env.FAB_PAUSA_NUEVA != 'true'", lectura)
        self.assertIn("steps.semilla.outputs.arbol != 'nuevo'", lectura)
        self.assertIn("steps.provincial.outputs.provincial_recorrida == 'true' || steps.scraping.outputs.provincial_recorrida == 'true'", lectura)
        self.assertIn("steps.provincial.outputs.provincial_completa == 'true' || steps.scraping.outputs.provincial_completa == 'true'", lectura)
        self.assertIn("github.ref == 'refs/heads/main'", publicacion)
        self.assertIn('uses: ./.github/workflows/publicar-edicion-provincial.yml', publicacion)
        self.assertIn('paquete: ${{ needs.actualizar-calendario.outputs.paquete }}', publicacion)
        self.assertIn('artifact-ids: ${{ inputs.paquete }}', ESCRITOR.read_text())
        self.assertNotIn('--force', ESCRITOR.read_text())

    def test_el_paso_publica_una_temporada_y_respeta_cambios_concurrentes(self):
        codigo = ESCRITOR.read_text().split('- name: Publicar la edición completa en datos-cadiz\n', 1)[1]
        shell = textwrap.dedent(codigo.split('run: |\n', 1)[1])
        with tempfile.TemporaryDirectory() as directorio:
            tmp = Path(directorio)
            origen, datos = tmp / 'origen.git', tmp / 'checkout'
            git(tmp, 'init', '--bare', '--initial-branch=main', str(origen))
            git(tmp, 'clone', str(origen), str(datos))
            git(datos, 'config', 'user.email', 'pruebas@example.invalid')
            git(datos, 'config', 'user.name', 'Prueba')
            git(datos, 'commit', '--allow-empty', '-m', 'Código')
            git(datos, 'push', 'origin', 'main')
            revision_main = git(origen, 'rev-parse', 'main')
            git(datos, 'switch', '-c', 'datos-cadiz')
            otra = datos / 'temporadas/2025-2026'
            otra.mkdir(parents=True)
            (otra / 'resultados.json').write_text('temporada anterior')
            git(datos, 'add', 'temporadas')
            git(datos, 'commit', '-m', 'Archivo anterior')
            git(datos, 'push', '-u', 'origin', 'datos-cadiz')
            git(datos, 'sparse-checkout', 'set', 'temporadas/2024-2025')
            paquete = tmp / 'paquete'
            paquete.mkdir()
            temporada = '2024-2025'
            base = tmp / 'provincial.sqlite'
            muestra = tmp / 'captura'
            grupo = ('Cadete', 'Único', 'Regular', 'Copa Cádiz', 'https://www.andaluzabaloncesto.org/cadiz/delegacion-competicion-11/copa-cadiz')
            partidos = [dict(local='CB A', visitante='CB B', fecha='2/11/2024', hora='12:30', jornada='Jornada 1',
                             pabellon='Municipal', es_resultado=True, marcador_local=50, marcador_visitante=60)]
            partidos.append(dict(partidos[0], local='ADESA 80', jornada='Jornada 2', es_resultado=False,
                                 marcador_local=None, marcador_visitante=None))
            with AlmacenTemporada(base, temporada) as almacen:
                almacen.guardar_grupo(partidos, *grupo)
            env = dict(os.environ, RUNNER_TEMP=directorio, TEMPORADA=temporada, ARBOL_ANTERIOR='nuevo')

            def recoger_artefacto(workflow, nombre_artefacto):
                materiales = workflow.read_text().split('name: ' + nombre_artefacto, 1)[1].split('if-no-files-found:', 1)[0]
                for nombre in materiales.splitlines():
                    if nombre.strip().startswith('datos-publicados/temporadas/'):
                        archivo = nombre.rsplit('/', 1)[1]
                        shutil.copyfile(muestra / 'temporadas' / temporada / archivo, paquete / archivo)

            empaquetar(muestra, base, temporada)
            recoger_artefacto(FLUJO, 'cadiz-web-')

            def publicar():
                return subprocess.run(['bash', '-eu', '-o', 'pipefail', '-c', shell], cwd=datos, env=env,
                                      capture_output=True, text=True)

            primera = publicar()
            self.assertEqual(primera.returncode, 0, primera.stderr)
            revision = git(origen, 'rev-parse', 'datos-cadiz')
            ruta = 'datos-cadiz:temporadas/' + temporada
            self.assertEqual(json.loads(git(origen, 'show', ruta + '/resultados.json'))['partidos'][0]['marcador_local'], 50)
            reconstruido = tmp / 'reconstruido'
            git(tmp, 'clone', '--branch', 'datos-cadiz', str(origen), str(reconstruido))
            self.assertEqual(restaurar(reconstruido, tmp / 'restaurada.sqlite', temporada), 1)
            self.assertEqual(git(origen, 'show', 'datos-cadiz:temporadas/2025-2026/resultados.json'), 'temporada anterior')
            self.assertEqual(git(origen, 'rev-parse', 'main'), revision_main)

            # El mismo paquete con el árbol vigente produce cero commits.
            arbol = git(origen, 'rev-parse', ruta)
            env['ARBOL_ANTERIOR'] = arbol
            repeticion = publicar()
            self.assertEqual(repeticion.returncode, 0, repeticion.stderr)
            self.assertEqual(git(origen, 'rev-parse', 'datos-cadiz'), revision)
            # La siguiente edición añade un resultado conservando el anterior y se puede restaurar.
            with closing(sqlite3.connect(tmp / 'restaurada.sqlite')) as db:
                db.row_factory = sqlite3.Row
                pendiente = db.execute("SELECT * FROM partidos WHERE es_resultado=0").fetchone()
            config = {'team_name': 'ADESA 80', 'season': temporada, 'competitions': [],
                      'club_results_url': 'https://www.andaluzabaloncesto.org/cadiz/resultados-club-196/adesa-80'}
            recibo = {k: pendiente[k] for k in IDENTIDAD}
            recibo.update(jornada_fab=pendiente['jornada'], marcador_local=68, marcador_visitante=60,
                          finalizado_explicito=True, fuente=config['club_results_url'])
            recibos = tmp / 'recibos.json'
            recibos.write_text(json.dumps({'temporada': temporada, 'recibos': [recibo]}))
            self.assertEqual(preparar_edicion(muestra, recibos, config), 1)
            self.assertEqual(preparar_edicion(muestra, recibos, config), 0)
            recoger_artefacto(FLUJO.with_name('3-marcadores-club.yml'), 'cadiz-web-')
            siguiente = publicar()
            self.assertEqual(siguiente.returncode, 0, siguiente.stderr)
            revision = git(origen, 'rev-parse', 'datos-cadiz')
            git(reconstruido, 'pull', '--ff-only')
            self.assertEqual(restaurar(reconstruido, tmp / 'restaurada2.sqlite', temporada), 2)
            # Una captura preparada sobre otra edición no reemplaza el resultado publicado.
            env['ARBOL_ANTERIOR'] = arbol
            colision = publicar()
            self.assertNotEqual(colision.returncode, 0)
            self.assertIn('cambió durante la captura', colision.stderr)
            self.assertEqual(git(origen, 'rev-parse', 'datos-cadiz'), revision)
