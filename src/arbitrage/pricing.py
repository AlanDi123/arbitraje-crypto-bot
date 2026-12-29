"""La cuenta de cada ciclo, con todas sus comisiones. Son funciones puras: las usan
igual el modo real, el simulado y el backtest.

El ciclo empieza y termina con USDT en Binance:

    1. se envían USDT de Binance al exchange donde valen más      (comisión de retiro)
    2. se venden ahí por pesos                                    (comisión de venta)
    3. los pesos vuelven por CVU a Binance                        (comisión de pesos)
    4. con esos pesos se recompran USDT en Binance                (comisión de compra)

Sólo conviene si al final hay más USDT que al principio.
"""

from __future__ import annotations

from dataclasses import dataclass

from .model import Libro, Niveles, Tarifa, redondear


@dataclass(frozen=True)
class Costos:
    envio: Tarifa  # retiro de USDT desde Binance
    venta: float  # proporción sobre los pesos de la venta
    pesos: Tarifa  # retiro de pesos hacia Binance
    compra: float  # proporción sobre los USDT comprados


def usdt_final(monto: float, precio_venta: float, precio_compra: float, c: Costos) -> float:
    """USDT que quedan en Binance después de dar la vuelta con `monto`."""
    pesos = c.pesos.neto(c.envio.neto(monto) * precio_venta * (1 - c.venta))
    return pesos / precio_compra * (1 - c.compra)


def ganancia(monto: float, precio_venta: float, precio_compra: float, c: Costos) -> float:
    """Ganancia neta como proporción del monto. Negativa si el ciclo pierde."""
    return usdt_final(monto, precio_venta, precio_compra, c) / monto - 1 if monto > 0 else -1.0


def precio_minimo(monto: float, precio_compra: float, c: Costos, margen: float) -> float:
    """Menor precio de venta con el que el ciclo deja `margen` limpio."""
    enviado = c.envio.neto(monto)
    if enviado <= 0:
        return float("inf")
    pesos = monto * (1 + margen) * precio_compra / (1 - c.compra)
    return (pesos + c.pesos.fijo) / (1 - c.pesos.proporcion) / (1 - c.venta) / enviado


def precio_medio(niveles: Niveles, cantidad: float) -> float:
    """Precio promedio de tomar `cantidad` del libro. Infinito si no alcanza."""
    falta = cantidad
    costo = 0.0
    for precio, disponible in niveles:
        q = min(falta, disponible)
        costo, falta = costo + q * precio, falta - q
        if falta <= 1e-9:
            return costo / cantidad
    return float("inf")


def precio_pasivo(piso: float, libro: Libro, cantidad: float, paso: float) -> float:
    """Dónde poner la venta: apenas mejor que la competencia, nunca por debajo de `piso`.

    `libro` no incluye la orden propia. Las órdenes ajenas diminutas no cuentan:
    seguirlas regalaría precio por unos centavos.
    """
    acumulado, mejor = 0.0, None
    for precio, q in libro.asks:
        acumulado += q
        if acumulado >= cantidad * 0.1:
            mejor = precio
            break
    precio = redondear(piso, paso, arriba=True)
    if mejor is not None:
        precio = max(precio, redondear(mejor - paso, paso))
    if libro.bids:  # más abajo sería tomar la punta y pagar la comisión más cara
        precio = max(precio, redondear(libro.bids[0][0] + paso, paso))
    return precio
