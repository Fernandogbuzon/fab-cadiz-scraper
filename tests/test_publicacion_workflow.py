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


from scripts.aplicar_ficha_provincial import preparar_edicion as incorporar_ficha
from scripts.aplicar_recibos_provinciales import IDENTIDAD, preparar_edicion
from scripts.publicar_temporada_web import publicar as empaquetar, restaurar
from scripts.temporada_provincial import AlmacenTemporada


FLUJO = Path(__file__).resolve().parents[1] / '.github/workflows/1-calendario.yml'
ESCRITOR = FLUJO.with_name('publicar-edicion-provincial.yml')
RAPIDO = FLUJO.with_name('3-marcadores-club.yml')
MANUAL = FLUJO.with_name('4-ficha-guardada.yml')
PREPARADOR = FLUJO.with_name('preparar-edicion-provincial.yml')


def git(carpeta, *args):
    return subprocess.run(['git', '-C', carpeta, *args], check=True, capture_output=True, text=True).stdout.strip()


class PublicacionWorkflow(unittest.TestCase):
    def test_el_lote_de_ficha_requiere_lectura_correcta_y_no_es_un_recibo_de_club(self):
        flujo = RAPIDO.read_text()
        lector, resto = flujo.split('  preparar-web:\n', 1)
        llamada, publicador = resto.split('  publicar-web:\n', 1)
        preparador = PREPARADOR.read_text()
        subida = lector.split('id: subir_ficha\n', 1)[1]
        self.assertIn("steps.pausa.outputs.permitido == 'true'", subida)
        self.assertIn("env.FAB_PAUSA_NUEVA != 'true'", subida)
        self.assertIn("steps.confirmar.outcome == 'success'", subida)
        self.assertIn("steps.confirmar.outputs.ficha_provincial == 'true'", subida)
        self.assertIn("needs.recuperar.outputs.recibos != '' || needs.recuperar.outputs.ficha != ''", llamada)
        configuracion, descarga = preparador.split('ref: datos-cadiz', 1)
        self.assertIn('json.load(open("team_config.json"))["season"]', configuracion)
        self.assertIn('sparse-checkout: temporadas/${{ steps.configuracion.outputs.temporada }}', descarga)
        self.assertIn('rev-parse "HEAD:temporadas/$TEMPORADA"', descarga)
        for salida in ('recibos', 'ficha'):
            self.assertIn(salida + ': ${{ needs.recuperar.outputs.' + salida + ' }}', llamada)
            self.assertIn('artifact-ids: ${{ inputs.' + salida + ' }}', preparador)
        self.assertIn('aplicar_recibos_provinciales.py --datos datos-publicados --archivo "$RUNNER_TEMP/recibos/', preparador)
        self.assertIn('aplicar_ficha_provincial.py --datos datos-publicados --archivo "$RUNNER_TEMP/ficha/', preparador)
        self.assertIn('uses: ./.github/workflows/' + PREPARADOR.name, llamada)
        self.assertNotIn('contents: write', lector + llamada + preparador)
        self.assertIn('uses: ./.github/workflows/publicar-edicion-provincial.yml', publicador)

    def test_no_hay_consulta_programada_de_calendario_ni_recuento_inutil_en_modo_ficha(self):
        for workflow in (FLUJO, FLUJO.with_name("2-disparador.yml")):
            condicion = workflow.read_text().split("jobs:", 1)[1].split("runs-on:", 1)[0]
            self.assertIn("github.event_name == 'workflow_dispatch'", condicion)
            self.assertIn("vars.FAB_FORMULARIOS_AUTORIZADOS == '1'", condicion)
        self.assertIn("vars.FAB_CALENDARIO_AUTOMATICO == '1'", FLUJO.read_text())
        self.assertIn("schedule:", RAPIDO.read_text())
        self.assertIn("steps.pausa.outputs.permitido == 'true'", RAPIDO.read_text())

    def test_cache_de_la_ficha_solo_admite_otro_turno_y_respeta_la_temporada(self):
        codigo = PREPARADOR.read_text()
        self.assertIn("steps.previa.outputs.cache-hit == 'false'", codigo)
        self.assertEqual(codigo.count("key: ficha-cadiz-v1-${{ steps.configuracion.outputs.temporada }}-${{ github.run_id }}"), 2)
        self.assertIn("steps.aplicar_ficha.outcome == 'success' && steps.previa.outputs.cache-hit != 'true'", codigo)
        paso = codigo.split("id: aplicar_ficha", 1)[1].split("      - name:", 1)[0]
        shell = textwrap.dedent(paso.split("run: |", 1)[1])
        with tempfile.TemporaryDirectory() as carpeta:
            for otra, existe, esperado in (("false", True, False), ("true", False, False), ("true", True, True)):
                ruta = Path(carpeta) / ".ficha-anterior.json"
                if existe:
                    ruta.write_text("test")
                else:
                    ruta.unlink(missing_ok=True)
                salida = subprocess.run(["bash", "-eu", "-c", 'python3() { echo "$@"; }\n' + shell],
                                        cwd=carpeta, env=dict(os.environ, OTRA_LECTURA=otra, RUNNER_TEMP=carpeta),
                                        text=True, capture_output=True, check=True)
                self.assertEqual("--anterior .ficha-anterior.json" in salida.stdout, esperado)

    def test_la_ficha_guardada_solo_publica_los_recibos_confirmados_por_club(self):
        lectura, resto = MANUAL.read_text().split('  preparar-web:\n', 1)
        llamada, publicador = resto.split('  publicar-web:\n', 1)
        antes, despues = lectura.split('id: club\n', 1)
        club, otros = despues.split('      - name:', 1)
        self.assertIn("if: inputs.destino == 'club' || inputs.destino == ''", club)
        self.assertIn('FAB_RECIBOS_PROVINCIA: ${{ runner.temp }}/recibos-club.json', club)
        self.assertNotIn('FAB_RECIBOS_PROVINCIA', otros)
        self.assertIn("if: steps.club.outputs.recibos_web == 'true'", otros)
        self.assertIn('path: ${{ runner.temp }}/recibos-club.json', otros)
        self.assertIn('recibos: ${{ steps.subir_recibos.outputs.artifact-id }}', antes)
        self.assertIn("needs.confirmar.outputs.recibos != ''", llamada)
        self.assertIn('recibos: ${{ needs.confirmar.outputs.recibos }}', llamada)
        self.assertNotIn('ficha:', llamada)
        self.assertNotIn('contents: write', lectura + llamada)
        self.assertIn('uses: ./.github/workflows/' + PREPARADOR.name, llamada)
        self.assertIn('uses: ./.github/workflows/' + ESCRITOR.name, publicador)
        self.assertNotIn('secrets:', llamada + publicador)
        for salida in ('paquete', 'temporada', 'arbol_anterior'):
            self.assertIn('value: ${{ jobs.preparar.outputs.' + salida + ' }}', PREPARADOR.read_text())
            self.assertIn(salida + ': ${{ needs.preparar-web.outputs.' + salida + ' }}', publicador)

    def test_un_lote_de_ficha_invalido_no_impide_publicar_un_recibo_de_club(self):
        seleccion = PREPARADOR.read_text().split('id: cambios\n', 1)[1].split('      - name:', 1)[0]
        shell = textwrap.dedent(seleccion.split('run: |\n', 1)[1])
        with tempfile.TemporaryDirectory() as directorio:
            tmp = Path(directorio)
            datos = tmp / 'datos-publicados'
            temporada = '2024-2025'
            carpeta = datos / 'temporadas' / temporada
            carpeta.mkdir(parents=True)
            archivo = carpeta / 'resultados.json'
            git(datos, 'init', '--initial-branch=datos-cadiz')
            git(datos, 'config', 'user.email', 'pruebas@example.invalid')
            git(datos, 'config', 'user.name', 'Prueba')
            archivo.write_text('última edición')
            git(datos, 'add', '.')
            git(datos, 'commit', '-m', 'Edición anterior')
            archivo.write_text('recibo de CLUB aceptado')
            git(datos, 'add', '--', 'temporadas/' + temporada)
            archivo.write_text('lote rechazado')
            salida = tmp / 'salida'
            subprocess.run(['bash', '-eu', '-o', 'pipefail', '-c', shell], cwd=tmp, check=True,
                           env=dict(os.environ, TEMPORADA=temporada, ESTADO_FICHA='failure', GITHUB_OUTPUT=str(salida)))
            self.assertEqual(archivo.read_text(), 'recibo de CLUB aceptado')
            self.assertEqual(salida.read_text().strip(), 'nuevos=true')

    def test_publicacion_unicamente_con_captura_provincial_verificada_en_main(self):
        flujo = FLUJO.read_text()
        lectura, publicacion = flujo.split('  publicar-web:\n', 1)
        self.assertNotIn('contents: write', lectura)
        paso = lectura.split("id: preparar_web\n", 1)[1].split("run: |", 1)[0]
        self.assertIn("github.ref == 'refs/heads/main' && steps.pausa.outputs.permitido == 'true'", paso)
        self.assertIn("steps.semilla.outcome == 'success' && steps.exportar.outputs.con_partidos == 'true'", paso)
        self.assertIn("(env.FAB_PAUSA_NUEVA != 'true' || steps.guardar_pausa.outcome == 'success')", paso)
        self.assertIn("steps.exportar.outputs.estado == 'success' ||", paso)
        self.assertIn("steps.semilla.outputs.arbol != '' && steps.semilla.outputs.arbol != 'nuevo'", paso)
        self.assertIn("steps.provincial.outputs.provincial_recorrida == 'true' || steps.scraping.outputs.provincial_recorrida == 'true'", paso)
        for lector in ("provincial", "scraping"):
            self.assertIn(f"steps.{lector}.outcome == 'failure' && steps.{lector}.outputs.provincial_interrumpida == 'true'", paso)
        self.assertIn("steps.provincial.outputs.provincial_completa == 'true' || steps.scraping.outputs.provincial_completa == 'true'", lectura)
        self.assertIn("github.ref == 'refs/heads/main'", publicacion)
        self.assertIn('uses: ./.github/workflows/publicar-edicion-provincial.yml', publicacion)
        self.assertIn('paquete: ${{ needs.actualizar-calendario.outputs.paquete }}', publicacion)
        self.assertIn('artifact-ids: ${{ inputs.paquete }}', ESCRITOR.read_text())
        self.assertNotIn('--force', ESCRITOR.read_text())

    def test_la_pausa_solo_admite_cotejar_grupos_verificados_antes_de_la_interrupcion(self):
        paso = FLUJO.read_text().split("id: preparar_web\n", 1)[1].split("      - name:", 1)[0]
        # Ejecutar la decisión del paso real sin invocar el publicador.
        seleccion = paso.split("run: |\n", 1)[1].split('python scripts/publicar_temporada_web.py "$modalidad"', 1)[0]
        shell = textwrap.dedent(seleccion) + '\necho "$modalidad"'
        casos = [
            ("visible", False, False, False, "publicar-verificados"),
            ("visible", True, False, False, ""),
            ("success", False, False, True, "publicar"),
            ("failure", False, False, True, "publicar-confirmados"),
            ("failure", True, True, False, "publicar-verificados"),
            ("failure", True, False, False, ""),
            ("failure", False, True, False, ""),
            ("failure", True, True, True, ""),
            ("failure", True, False, True, ""),
            ("success", True, True, False, ""),
            ("success", True, False, True, ""),
            ("failure", False, False, False, ""),
        ]
        for estado, pausa, interrumpida, recorrida, esperado in casos:
            with self.subTest(estado=estado, pausa=pausa, interrumpida=interrumpida, recorrida=recorrida):
                env = dict(os.environ, ESTADO=estado, FAB_PAUSA_NUEVA="true" if pausa else "",
                           FAB_SOLO_VISIBLES="1" if estado == "visible" else "0",
                           INTERRUMPIDA=str(interrumpida).lower(), RECORRIDA=str(recorrida).lower(),
                           GITHUB_STEP_SUMMARY=os.devnull)
                salida = subprocess.run(["bash", "-eu", "-c", shell], env=env, check=True,
                                        text=True, capture_output=True)
                self.assertEqual(salida.stdout.strip(), esperado)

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
            partidos.append(dict(partidos[1], local='CB C', visitante='CB D', jornada='Jornada 3'))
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
            # CLUB y la ficha permiten completar en una misma publicación dos encuentros distintos.
            with closing(sqlite3.connect(tmp / 'restaurada.sqlite')) as db:
                db.row_factory = sqlite3.Row
                pendiente = db.execute("SELECT * FROM partidos WHERE local='ADESA 80'").fetchone()
            config = {'team_name': 'ADESA 80', 'season': temporada, 'competitions': [grupo[-1]],
                      'club_results_url': 'https://www.andaluzabaloncesto.org/cadiz/resultados-club-196/adesa-80'}
            recibo = {k: pendiente[k] for k in IDENTIDAD}
            recibo.update(jornada_fab=pendiente['jornada'], marcador_local=68, marcador_visitante=60,
                          finalizado_explicito=True, fuente=config['club_results_url'])
            recibos = tmp / 'recibos.json'
            recibos.write_text(json.dumps({'temporada': temporada, 'recibos': [recibo]}))
            self.assertEqual(preparar_edicion(muestra, recibos, config), 1)
            self.assertEqual(preparar_edicion(muestra, recibos, config), 0)
            ficha = tmp / 'ficha-provincial.json'
            otro = dict(categoria=grupo[0], grupo=grupo[1], fase=grupo[2], competicion=grupo[3],
                        url_competicion=grupo[4], fecha=partidos[2]['fecha'], jornada='Jornada 3',
                        local='CB C', visitante='CB D', marcador_local=52, marcador_visitante=58,
                        finalizado_explicito=True)
            ficha.write_text(json.dumps({'version': 1, 'temporada': temporada, 'fuente': config['club_results_url'],
                                         'partidos': [otro]}))
            self.assertEqual(incorporar_ficha(muestra, ficha, config), (1, 0, 0))
            recoger_artefacto(PREPARADOR, 'cadiz-web-')
            siguiente = publicar()
            self.assertEqual(siguiente.returncode, 0, siguiente.stderr)
            revision = git(origen, 'rev-parse', 'datos-cadiz')
            git(reconstruido, 'pull', '--ff-only')
            self.assertEqual(restaurar(reconstruido, tmp / 'restaurada2.sqlite', temporada), 3)
            # Una captura preparada sobre otra edición no reemplaza el resultado publicado.
            env['ARBOL_ANTERIOR'] = arbol
            colision = publicar()
            self.assertNotEqual(colision.returncode, 0)
            self.assertIn('cambió durante la captura', colision.stderr)
            self.assertEqual(git(origen, 'rev-parse', 'datos-cadiz'), revision)
