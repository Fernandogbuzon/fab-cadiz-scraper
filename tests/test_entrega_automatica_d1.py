"""Publicación de filas acreditadas por la ficha ya leída, con recuperación de fallos de D1."""
from email.message import Message
from io import BytesIO
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import textwrap
import unittest
from unittest.mock import AsyncMock, Mock, patch

import marcadores_club as club
from copia_ficha_club import preparar_lote
from tests.test_marcadores_club import CONFIG, FICHA, FILA, HTML_FICHA, PARTIDO, URL

FLUJO = Path(__file__).resolve().parents[1] / ".github/workflows/3-marcadores-club.yml"
CONFIG_FICHA = {**CONFIG, "club_results_url": FICHA}


class EntregaAutomaticaD1(unittest.IsolatedAsyncioTestCase):
    async def ejecutar(self, directorio, pagina, candidatos, guardar, fallback, *, habilitar=True):
        contenido = BytesIO(pagina.encode())
        contenido.status, contenido.url, contenido.headers = 200, FICHA, Message()
        transporte = Mock()
        transporte.open.return_value = contenido
        salida = directorio / "salida"
        with patch.object(club, "build_opener", return_value=transporte), patch.dict(os.environ, {"GITHUB_OUTPUT": str(salida)}):
            errores = await club.recuperar(candidatos, CONFIG_FICHA, fallback, guardar,
                                           carpeta_d1=directorio / "recortes" if habilitar else None)
        transporte.open.assert_called_once_with(FICHA, timeout=30)
        return errores, salida.read_text() if salida.exists() else ""

    async def test_recorta_solo_el_partido_confirmado_y_mantiene_el_fallback_en_club(self):
        pagina = HTML_FICHA.replace("</tbody>", HTML_FICHA.split("<tbody>")[1].split("</tbody>")[0]
                                    .replace("UBJerez BLANCO", "Otro ese mismo día") + "</tbody>")
        pagina = pagina.replace(">Local</td>", '><a href="mailto:test@example.org">test@example.org</a></td>')
        otro = {**PARTIDO, "id": "p2", "visitante": "Rival del calendario"}
        for habilitar in (False, True):
            with self.subTest(habilitar=habilitar), TemporaryDirectory() as tmp:
                carpeta = Path(tmp)
                guardar = Mock(return_value={"guardados": 1})
                consultar = AsyncMock(return_value=[{**FILA, "visitante": otro["visitante"]}])
                errores, salida = await self.ejecutar(carpeta, pagina, [PARTIDO, otro], guardar, consultar, habilitar=habilitar)
                self.assertFalse(errores)
                consultar.assert_awaited_once()
                recibos = [llamada.args[0]["resultados"][0] for llamada in guardar.call_args_list]
                self.assertEqual([r["fuente"] for r in recibos], [FICHA, URL])
                if not habilitar:
                    self.assertFalse((carpeta / "recortes").exists())
                    self.assertEqual(salida, "")
                    continue
                self.assertEqual(salida, "d1=listo\n")
                archivo, = (carpeta / "recortes").glob("*.html")
                html = archivo.read_text()
                self.assertNotRegex(html, "mailto:|test@example|Otro ese mismo día|Rival del calendario")
                self.assertEqual(preparar_lote(html, [PARTIDO, otro], CONFIG_FICHA), ([recibos[0]], 0))

    async def test_no_crea_fichero_para_un_club_que_rechaza_la_identidad(self):
        with TemporaryDirectory() as tmp:
            carpeta = Path(tmp)
            leer = AsyncMock()
            errores, salida = await self.ejecutar(carpeta, HTML_FICHA, [PARTIDO], Mock(return_value={"guardados": 0}), leer)
            self.assertTrue(errores)
            leer.assert_not_awaited()
            self.assertFalse((carpeta / "recortes").exists())
            self.assertEqual(salida, "")

    async def test_conserva_solo_lo_acreditado_antes_de_una_pausa_en_el_calendario(self):
        with TemporaryDirectory() as tmp:
            carpeta = Path(tmp)
            rechazo = club.FuenteRestringida("Acceso restringido en la FAB (HTTP 403)")
            leer = AsyncMock(side_effect=rechazo)
            otro = {**PARTIDO, "id": "p2", "visitante": "Rival del calendario"}
            guardar = Mock(return_value={"guardados": 1})
            errores, salida = await self.ejecutar(carpeta, HTML_FICHA, [PARTIDO, otro], guardar, leer)
            self.assertEqual(errores, [rechazo])
            leer.assert_awaited_once()
            guardar.assert_called_once()
            self.assertEqual(salida, "d1=listo\n")
            archivo, = (carpeta / "recortes").glob("*.html")
            self.assertEqual(preparar_lote(archivo.read_text(), [PARTIDO, otro], CONFIG_FICHA),
                             (guardar.call_args.args[0]["resultados"], 0))

    async def test_un_error_de_recorte_no_impide_la_entrega_al_club(self):
        with TemporaryDirectory() as tmp:
            carpeta = Path(tmp)
            pagina = HTML_FICHA.replace("UBJerez BLANCO", "Rival test@example.org")
            candidato = {**PARTIDO, "visitante": "Rival test@example.org"}
            guardar = Mock(return_value={"guardados": 1})
            errores, salida = await self.ejecutar(carpeta, pagina, [candidato], guardar, AsyncMock())
            self.assertFalse(errores)
            guardar.assert_called_once()
            self.assertEqual(salida, "d1=incompleto\n")
            self.assertFalse(list((carpeta / "recortes").glob("*.html")))


class RecuperacionWorkflowD1(unittest.TestCase):
    def test_el_paso_real_conserva_solo_lo_fallido_y_lo_reintenta(self):
        workflow = FLUJO.read_text()
        antes, paso = workflow.split("id: publicar_d1", 1)
        paso, recuperacion = paso.split("      - name: Conservar fragmentos", 1)
        self.assertNotIn("secrets.FAB_D1_API_TOKEN", antes + recuperacion)
        self.assertIn("steps.pausa.outputs.permitido == 'true'", paso)
        self.assertIn("vars.FAB_D1_MARCADORES == '1'", paso)
        self.assertIn("steps.publicar_d1.outcome == 'failure'", recuperacion)
        self.assertIn("fab-d1-confirmados/*.html", recuperacion)
        shell = textwrap.dedent(paso.split("run: |\n", 1)[1])
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "scripts").mkdir()
            (base / "scripts/aplicar_ficha_d1.py").write_text(
                "from pathlib import Path\nimport sys\n"
                "assert sys.argv[2:] == ['--exigir-coincidencias']\n"
                "sys.exit(1 if Path(sys.argv[1]).stem == 'b' and Path('fallar').exists() else 0)\n"
            )
            archivos = base / "fab-d1-confirmados"
            archivos.mkdir()
            for nombre in ("a.html", "b.html", "c.html"):
                (archivos / nombre).write_text(nombre)
            fallo = base / "fallar"
            fallo.touch()
            env = {**os.environ, "RUNNER_TEMP": tmp, "PREPARACION": "listo"}
            def ejecutar():
                return subprocess.run(["bash", "-eu", "-o", "pipefail", "-c", shell], cwd=tmp, env=env).returncode
            self.assertNotEqual(ejecutar(), 0)
            self.assertEqual([p.name for p in archivos.iterdir()], ["b.html"])
            self.assertEqual((archivos / "b.html").read_text(), "b.html")
            fallo.unlink()
            self.assertEqual(ejecutar(), 0)
            self.assertFalse(list(archivos.iterdir()))
