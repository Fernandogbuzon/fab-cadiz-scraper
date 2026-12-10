import unittest
from unittest.mock import patch

from scripts import preparar_ficha_club as herramienta
from tests.test_marcadores_club import HTML_FICHA


class PrepararFicha(unittest.TestCase):
    def test_entrega_filas_del_club_y_fecha_sin_contenido_accesorio(self):
        pagina = HTML_FICHA.replace("ADESA 80", "CB Puerto")
        extra = '<tr><td>CB Puerto</td><td class="puntos_locales">58</td><td class="puntos_visitantes">46</td><td>Otro</td><td><strong>28/11/2026</strong></td><td></td></tr>'
        pagina = pagina.replace("</tr></tbody>", "</tr>" + extra + extra.replace("CB Puerto", "CB Jerez").replace("28/11", "29/11") + "</tbody>")
        pagina = pagina.replace(">Local</td>", '><a href="mailto:test@example.org">test@example.org</a><script>alert(1)</script></td>')
        pagina = pagina.replace('class="fila_color_tabla"', 'onclick="alert(2)" title="test@example.org"')
        salida = herramienta.preparar_ficha(pagina, ["29/11/2026"], "CB Puerto").decode("utf-8")
        grupos = herramienta.extraer_ficha_club(salida, "CB Puerto")
        self.assertEqual(len(grupos), 1)
        filas = next(iter(grupos.values()))
        self.assertEqual([(f["local"], f["visitante"], f["marcador_local"], f["marcador_visitante"]) for f in filas],
                         [("CB Puerto", "UBJerez BLANCO", 56, 54)])
        self.assertNotRegex(salida, r"script|onclick|test@example|mailto:|alert|28/11/2026")

    def test_exige_fecha_valida_tamano_y_cierre_para_el_cero_cero(self):
        for fechas in ([], ["31/02/2026"], ["1/11/2026"], ["30/11/2026"]):
            with self.subTest(fechas=fechas), self.assertRaises(ValueError):
                herramienta.preparar_ficha(HTML_FICHA, fechas, "ADESA 80")
        with patch.object(herramienta, "MAX_BYTES_COPIA", 100), self.assertRaisesRegex(ValueError, "100 bytes"):
            herramienta.preparar_ficha(HTML_FICHA, ["29/11/2026"], "ADESA 80")
        cero = HTML_FICHA.replace(">56<", ">0<").replace(">54<", ">0<")
        with self.assertRaisesRegex(ValueError, "No hay resultados confirmados"):
            herramienta.preparar_ficha(cero, ["29/11/2026"], "ADESA 80")
        cero = cero.replace('class="fila_color_tabla"', 'data-estado="Finalizado"')
        salida = herramienta.preparar_ficha(cero, ["29/11/2026"], "ADESA 80")
        self.assertIn(b'data-estado="Finalizado"', salida)
