"""Horarios de sondeo de CLUB. La caché sólo guarda instantes de reloj."""
import json
from pathlib import Path

from scraper_schedule import kickoff_at, parse_timestamp

HORA = 3600


class AgendaClub:
    def __init__(self, archivo):
        self.archivo = Path(archivo)
        self.inicios = set()
        self.leida = self.ficha_ok = 0
        self.pausa_atendida = None
        try:
            datos = json.loads(self.archivo.read_text(encoding="utf-8"))
            inicios = datos["inicios"]
            if (isinstance(inicios, list) and all(type(i) is int for i in inicios)
                    and type(datos["leida"]) is int and type(datos["ficha_ok"]) is int):
                self.inicios = set(inicios)
                self.leida, self.ficha_ok = datos["leida"], datos["ficha_ok"]
                self.pausa_atendida = parse_timestamp(datos.get("pausa_atendida"))
        except (FileNotFoundError, UnicodeError, ValueError, KeyError, TypeError):
            pass  # Sin estado verificable, sólo las pasadas generales acceden a la red.

    def guardar(self):
        temporal = self.archivo.with_suffix(".tmp")
        temporal.write_text(json.dumps({"inicios": sorted(self.inicios), "leida": self.leida,
                                        "ficha_ok": self.ficha_ok,
                                        "pausa_atendida": self.pausa_atendida.isoformat() if self.pausa_atendida else None}),
                            encoding="utf-8")
        temporal.replace(self.archivo)

    def atender_pausa(self, hasta, ahora):
        if hasta is None or hasta > ahora or (self.pausa_atendida and hasta <= self.pausa_atendida):
            return False
        # Consumir el vencimiento antes de contactar con CLUB, también si la
        # consulta falla o ya no quedan marcadores. Las pasadas generales siguen.
        self.pausa_atendida = hasta
        self.ficha_ok = 0  # La última lectura correcta precede a la restricción global.
        self.guardar()
        return True

    def actualizar(self, datos, ahora):
        if not isinstance(datos, dict) or not isinstance(datos.get("inicios"), list):
            raise ValueError("CLUB no ha devuelto su agenda de inicios.")
        inicios = set()
        for valor in datos["inicios"]:
            instante = parse_timestamp(valor)
            if instante is None:
                raise ValueError("La agenda contiene un inicio ilegible.")
            inicios.add(int(instante.timestamp()))
        self.inicios = inicios
        self.leida = int(ahora.timestamp())
        self.guardar()

    def ficha_disponible(self, ahora):
        self.ficha_ok = int(ahora.timestamp())
        self.guardar()

    def interrumpir_rapidos(self):
        if self.ficha_ok:
            self.ficha_ok = 0
            self.guardar()

    def activos(self, ahora):
        t = int(ahora.timestamp())
        if not (0 <= t - self.leida <= 16 * HORA and 0 <= t - self.ficha_ok <= 7 * 24 * HORA):
            return set()
        # La RPC permite confirmar desde inicio+2 h. Después de cuatro horas
        # adicionales la pasada general sigue recogiendo las actas tardías.
        return {i for i in self.inicios if 2 * HORA <= t - i <= 6 * HORA}

    def pendientes_rapidos(self, partidos, ahora, *, lista_completa):
        activos = self.activos(ahora)
        presentes, pendientes = set(), []
        for partido in partidos:
            inicio = kickoff_at(partido)
            if inicio and int(inicio.timestamp()) in activos:
                presentes.add(int(inicio.timestamp()))
                pendientes.append(partido)
        resueltos = activos - presentes
        if lista_completa and resueltos:
            self.inicios.difference_update(resueltos)
            self.guardar()
        return pendientes
