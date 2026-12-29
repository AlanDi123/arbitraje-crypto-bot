"""Frenos del bot. Ninguno deja el dinero a mitad de camino: lo que salió, vuelve."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ..utils.state import Estado

OPERAR = "operar"
ESPERAR = "esperar"  # termina el ciclo en curso y no abre otro
VOLVER = "volver"  # cancela la venta y trae todo a Binance


@dataclass(frozen=True)
class Decision:
    accion: str
    motivo: str = ""


class Riesgo:
    def __init__(self, archivo_parar: Path, perdida_diaria: float, perdida_total: float, salto_maximo: float):
        self.archivo_parar = archivo_parar
        self.perdida_diaria, self.perdida_total = perdida_diaria, perdida_total
        self.salto_maximo = salto_maximo
        self._medio = self._visto = 0.0
        self._calma_hasta = 0.0

    def evaluar(self, e: Estado, capital: float, precio: float, ahora: float) -> Decision:
        hoy = datetime.fromtimestamp(ahora, timezone.utc).date().isoformat()
        if e.dia != hoy:
            e.dia, e.capital_dia = hoy, capital
        reciente = ahora - self._visto < 300
        previo, self._medio, self._visto = self._medio, precio, ahora
        if previo and reciente and abs(precio / previo - 1) > self.salto_maximo:
            self._calma_hasta = ahora + 600
        if not e.detenido and capital <= e.capital_inicial * (1 - self.perdida_total):
            e.detenido = f"Pérdida total de {1 - capital / e.capital_inicial:.1%} (límite {self.perdida_total:.0%})"
        if e.detenido:
            return Decision(VOLVER, e.detenido)
        if self.archivo_parar.exists():
            return Decision(VOLVER, f"Parada manual: existe el archivo {self.archivo_parar.name}")
        if capital <= e.capital_dia * (1 - self.perdida_diaria):
            return Decision(ESPERAR, f"Pérdida diaria mayor a {self.perdida_diaria:.1%}: sigue mañana (hora UTC)")
        if ahora < self._calma_hasta:
            return Decision(ESPERAR, "El dólar cripto saltó de golpe: espero 10 minutos")
        return Decision(OPERAR)
