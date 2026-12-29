"""Piezas básicas: reglas de mercado, precios, órdenes y libro contable del bot."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

COMPRA, VENTA = "buy", "sell"


def redondear(valor: float, paso: float, arriba: bool = False) -> float:
    """Ajusta `valor` a un múltiplo de `paso`, sin errores de coma flotante."""
    if paso <= 0:
        return valor
    # str() con 12 cifras elimina ruido tipo 0.30000000000000004 antes de truncar
    v, p = Decimal(f"{valor:.12g}"), Decimal(str(paso))
    return float((v / p).to_integral_value(ROUND_CEILING if arriba else ROUND_FLOOR) * p)


@dataclass(frozen=True)
class Reglas:
    """Límites y comisiones de un par, leídos del exchange."""

    par: str
    base: str
    cotizada: str
    paso_precio: float
    paso_cantidad: float
    minimo_cantidad: float
    minimo_nocional: float  # en la moneda cotizada
    comision_maker: float = 0.001
    comision_taker: float = 0.001

    def operable(self, cantidad: float, precio: float) -> bool:
        return cantidad > 0 and cantidad >= self.minimo_cantidad and cantidad * precio >= self.minimo_nocional


@dataclass(frozen=True)
class Punta:
    """Mejor precio de compra y de venta de un par."""

    bid: float
    ask: float

    @property
    def medio(self) -> float:
        return (self.bid + self.ask) / 2

    def valida(self) -> bool:
        return 0 < self.bid <= self.ask


@dataclass(frozen=True)
class Libro:
    """Libro de órdenes: niveles (precio, cantidad), el mejor primero."""

    bids: tuple[tuple[float, float], ...] = ()
    asks: tuple[tuple[float, float], ...] = ()


@dataclass(frozen=True)
class Orden:
    par: str
    lado: str
    cantidad: float
    precio: float  # límite


@dataclass
class Llenado:
    """Ejecución (total o parcial) de una orden."""

    par: str
    base: str
    cotizada: str
    lado: str
    cantidad: float
    costo: float  # cantidad × precio, en la moneda cotizada
    comisiones: dict[str, float] = field(default_factory=dict)
    ts: float = 0.0
    id: str = ""

    @property
    def precio(self) -> float:
        return self.costo / self.cantidad if self.cantidad else 0.0


class Saldos(dict):
    """Libro contable del bot, separado del resto de la cuenta del usuario.

    BNB puede quedar negativo: representa las comisiones pagadas con el BNB del
    usuario, y así se descuentan de la ganancia.
    """

    def de(self, moneda: str) -> float:
        return self.get(moneda, 0.0)

    def sumar(self, moneda: str, monto: float) -> None:
        self[moneda] = self.de(moneda) + monto

    def aplicar(self, f: Llenado) -> None:
        signo = 1 if f.lado == COMPRA else -1
        self.sumar(f.base, signo * f.cantidad)
        self.sumar(f.cotizada, -signo * f.costo)
        for moneda, monto in f.comisiones.items():
            self.sumar(moneda, -monto)

    def valor(self, precios_usdt: dict[str, float]) -> float:
        """Valor total en USDT."""
        total = 0.0
        for moneda, monto in self.items():
            if moneda == "USDT":
                total += monto
            elif monto:
                if moneda not in precios_usdt:
                    raise KeyError(f"Falta el precio de {moneda} para valuar el saldo")
                total += monto * precios_usdt[moneda]
        return total
