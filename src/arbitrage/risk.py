"""Frenos del bot: pérdidas, precios raros, errores seguidos y parada manual."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ..utils.state import Estado
from .model import Punta

OPERAR = "operar"
NO_COTIZAR = "no_cotizar"  # retira las órdenes y conserva el inventario
A_USDT = "a_usdt"  # retira las órdenes y convierte todo a USDT


@dataclass(frozen=True)
class Decision:
    accion: str
    motivo: str = ""


class Riesgo:
    def __init__(self, archivo_parar: Path, perdida_diaria: float, perdida_total: float, salto_maximo: float):
        self.archivo_parar = archivo_parar
        self.perdida_diaria, self.perdida_total = perdida_diaria, perdida_total
        self.salto_maximo = salto_maximo
        self._medios: dict[str, float] = {}
        self._calma_hasta = 0.0

    def evaluar(self, e: Estado, capital: float, puntas: dict[str, Punta], ahora: float) -> Decision:
        hoy = datetime.fromtimestamp(ahora, timezone.utc).date().isoformat()
        if e.dia != hoy:
            e.dia, e.capital_dia = hoy, capital
        salto = self._salto(puntas, ahora)
        if e.detenido:
            return Decision(A_USDT, e.detenido)
        if capital <= e.capital_inicial * (1 - self.perdida_total):
            e.detenido = f"Pérdida total de {1 - capital / e.capital_inicial:.1%} (límite {self.perdida_total:.0%})"
            return Decision(A_USDT, e.detenido)
        if self.archivo_parar.exists():
            return Decision(A_USDT, f"Parada manual: existe el archivo {self.archivo_parar.name}")
        if capital <= e.capital_dia * (1 - self.perdida_diaria):
            return Decision(A_USDT, f"Pérdida diaria mayor a {self.perdida_diaria:.0%}: sigue mañana (hora UTC)")
        if salto:
            return Decision(NO_COTIZAR, salto)
        return Decision(OPERAR)

    def _salto(self, puntas: dict[str, Punta], ahora: float) -> str:
        """Si un precio de referencia salta de golpe, espera a que se calme."""
        motivo = ""
        for par, p in puntas.items():
            if par.endswith("/ARS") and par != "USDT/ARS" or not p.valida():
                continue
            previo, self._medios[par] = self._medios.get(par), p.medio
            if previo and abs(p.medio / previo - 1) > self.salto_maximo:
                self._calma_hasta = ahora + 10
                motivo = f"{par} saltó {p.medio / previo - 1:+.2%} de una vuelta a otra"
        return motivo or ("Esperando que se calme el precio" if ahora < self._calma_hasta else "")
