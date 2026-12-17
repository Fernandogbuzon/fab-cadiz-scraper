from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch
import json
import os
import tempfile
import unittest

import marcadores_club as club
from scripts.horarios_ficha import observaciones
from tests.test_marcadores_club import CONFIG, HTML_FICHA, FICHA, PARTIDO
from tests.test_lector_ficha_provincial import respuesta


AHORA = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


def cotejo(html, ahora=AHORA):
    grupos = club.extraer_ficha_club(html, "ADESA 80", url_ficha=FICHA)
    return observaciones(grupos, CONFIG, ahora)


class HorariosFicha(unittest.IsolatedAsyncioTestCase):
    def test_huella_distingue_grupo_jornada_y_localia_y_permite_cotejar_la_fecha(self):
        cita, = cotejo(HTML_FICHA)
        self.assertEqual(set(cita), {"huella", "fecha", "hora", "marcador"})
        self.assertEqual((cita["fecha"], cita["hora"], cita["marcador"]), ("2026-11-29", "10:30", [56, 54]))
        movida, = cotejo(HTML_FICHA.replace("29/11/2026<br>10:30", "28/11/2026<br>17:30"))
        self.assertEqual(cita["huella"], movida["huella"])
        for original, cambio in (("GRUPO B", "GRUPO A"), ("Jornada 5", "Jornada 6"), ("UBJerez BLANCO", "UBJerez GRIS")):
            otra, = cotejo(HTML_FICHA.replace(original, cambio))
            self.assertNotEqual(cita["huella"], otra["huella"])
        invertida = HTML_FICHA.replace("UBJerez BLANCO", "ADESA 80").replace("<td>ADESA 80", "<td>UBJerez BLANCO", 1)
        self.assertNotEqual(cita["huella"], cotejo(invertida)[0]["huella"])

    def test_excluye_datos_ambiguos_y_no_infiere_horas_ni_tanteos(self):
        for documento in (HTML_FICHA.replace("2741", "2000"), HTML_FICHA.replace("UBJerez BLANCO", "equipo@example.org"),
                          HTML_FICHA.replace("29/11/2026<br>", "31/11/2026<br>"),
                          HTML_FICHA.replace("29/11/2026<br>", "29/12/2026<br>")):
            self.assertEqual(cotejo(documento), [])
        fila = HTML_FICHA.split("<tbody>")[1].split("</tbody>")[0]
        self.assertFalse(cotejo(HTML_FICHA.replace(fila, fila*2)))
        self.assertNotIn("hora", cotejo(HTML_FICHA.replace("10:30", "25:71"))[0])
        for documento in (HTML_FICHA.replace("fila_color_tabla", "estado-en-juego"),
                          HTML_FICHA.replace(">54<", "><"), HTML_FICHA.replace("29/11/2026<br>", "01/12/2026<br>")):
            self.assertNotIn("marcador", cotejo(documento)[0])

    async def test_unica_consulta_y_artefacto_sin_html_sin_nombres_ni_tokens(self):
        with tempfile.TemporaryDirectory() as tmp:
            ruta = Path(tmp)/"citas.json"
            lector = Mock()
            lector.open.return_value = respuesta(HTML_FICHA)
            with (patch.dict(os.environ, FAB_CITAS_FICHA=str(ruta), FAB_SOLO_VISIBLES="1", clear=True),
                  patch.object(club, "utc_now", return_value=AHORA),
                  patch.object(club, "build_opener", return_value=lector),
                  patch.object(club, "api_club", side_effect=[{"partidos": [PARTIDO]}, {"guardados": 1}]) as api):
                await club.main()
            lector.open.assert_called_once_with(FICHA, timeout=30)
            self.assertEqual(api.call_count, 2)
            self.assertEqual(json.loads(ruta.read_text()), {"temporada":"2026-2027", "citas":cotejo(HTML_FICHA)})
            self.assertNotRegex(ruta.read_text(), "UBJerez|ADESA|<|Bearer|@")
