"""Mantiene un único disparo por cuarto de hora y las cuatro pasadas generales."""
from collections import Counter
from pathlib import Path
import re
import unittest


WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/3-marcadores-club.yml"


def valores(campo):
    resultado = []
    for tramo in campo.split(","):
        inicio, separador, fin = tramo.partition("-")
        resultado.extend(range(int(inicio), int(fin if separador else inicio) + 1))
    return resultado


class HorarioRecuperador(unittest.TestCase):
    def test_una_pasada_por_turno_en_madrid_y_las_cuatro_generales(self):
        workflow = WORKFLOW.read_text(encoding="utf-8")
        crons = re.findall(r"^    - cron: '([^']+)'\n      timezone: Europe/Madrid$", workflow, re.M)
        self.assertEqual(len(crons), 3)
        general = "37 9,13,17,21 * * *"
        self.assertIn(general, crons)
        self.assertIn(f"github.event_name == 'workflow_dispatch' || github.event.schedule == '{general}'", workflow)
        turnos = Counter()
        for cron in crons:
            minutos, horas, *dias = cron.split()
            self.assertEqual(dias, ["*", "*", "*"])
            turnos.update((hora, minuto) for hora in valores(horas) for minuto in valores(minutos))
        esperados = {(h, m): 1 for h in range(24) if h < 2 or h >= 8 for m in (7, 22, 37, 52)}
        self.assertEqual(turnos, esperados)
