"""Piezas básicas: reglas de mercado, libros, órdenes y retiros."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

COMPRA, VENTA = "buy", "sell"
PAR = "USDT/ARS"


def redondear(valor: float, paso: float, arriba: bool = False) -> float:
    """Ajusta `valor` a un múltiplo de `paso`, sin errores de coma flotante."""
    if paso <= 0:
        return valor
    # str() con 12 cifras elimina ruido tipo 0.30000000000000004 antes de truncar
    v, p = Decimal(f"{valor:.12g}"), Decimal(str(paso))
    return float((v / p).to_integral_value(ROUND_CEILING if arriba else ROUND_FLOOR) * p)


@dataclass(frozen=True)
class Reglas:
    """Límites y comisiones de USDT/ARS en un exchange."""

    paso_precio: float
    paso_cantidad: float
    minimo_cantidad: float
    minimo_nocional: float  # en pesos
    comision_maker: float
    comision_taker: float

    def operable(self, cantidad: float, precio: float) -> bool:
        return cantidad > 0 and cantidad >= self.minimo_cantidad and cantidad * precio >= self.minimo_nocional


Niveles = tuple[tuple[float, float], ...]


@dataclass(frozen=True)
class Libro:
    """Libro de órdenes: niveles (precio, cantidad), el mejor primero."""

    bids: Niveles = ()
    asks: Niveles = ()


@dataclass(frozen=True)
class Operacion:
    """Una operación pública de otros participantes."""

    id: str
    ts: float
    precio: float
    cantidad: float
    compra: bool  # quien tomó la punta estaba comprando


@dataclass(frozen=True)
class Ejecucion:
    """Lo que se sabe de una orden propia: acumulado desde que se envió."""

    abierta: bool
    cantidad: float = 0.0  # USDT ejecutados
    costo: float = 0.0  # pesos = cantidad × precio
    comision_usdt: float = 0.0  # descontada del USDT recibido
    comision_ars: float = 0.0  # descontada de los pesos recibidos
    comision_aparte: float = 0.0  # pagada con otra moneda (BNB), valuada en USDT


@dataclass(frozen=True)
class Tarifa:
    """Lo que cuesta sacar una moneda de un exchange."""

    fijo: float = 0.0
    proporcion: float = 0.0
    minimo: float = 0.0
    maximo: float = float("inf")
    paso: float = 0.01

    def neto(self, monto: float) -> float:
        """Lo que llega si se descuentan `monto`."""
        return max(0.0, monto * (1 - self.proporcion) - self.fijo)
