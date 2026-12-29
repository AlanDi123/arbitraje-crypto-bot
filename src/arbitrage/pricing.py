"""Estrategia: dónde cotizar, cuánto poner en cada orden y cómo cubrirse.

Idea en una frase: el par X/ARS de Binance tiene pocos participantes, así que a
veces alguien vende (o compra) lejos del valor justo. El bot deja ahí una orden
límite y, cuando se la ejecutan, deshace la posición enseguida en los dos pares
muy líquidos (X/USDT y USDT/ARS). Todo ocurre dentro de Binance.

Son funciones puras: las usan igual el modo real, el simulado y el backtest.
"""

from __future__ import annotations

from dataclasses import dataclass

from .model import COMPRA, VENTA, Libro, Orden, Punta, Reglas, Saldos, redondear

USDT_ARS = "USDT/ARS"


@dataclass(frozen=True)
class Cotizacion:
    """Una orden límite que el bot mantiene en X/ARS. Ejemplo: ETH_COMPRA."""

    moneda: str
    lado: str

    @property
    def nombre(self) -> str:
        return f"{self.moneda}_{'COMPRA' if self.lado == COMPRA else 'VENTA'}"

    @property
    def par(self) -> str:
        return f"{self.moneda}/ARS"

    @property
    def par_usdt(self) -> str:
        return f"{self.moneda}/USDT"

    @property
    def inventario(self) -> str:
        """Moneda que hay que tener de antemano para poder cotizar."""
        return "ARS" if self.lado == COMPRA else self.moneda

    @classmethod
    def desde(cls, texto: str) -> "Cotizacion":
        moneda, _, lado = texto.strip().upper().partition("_")
        if not moneda or moneda in ("ARS", "USDT") or lado not in ("COMPRA", "VENTA"):
            raise ValueError(f"Cotización inválida: {texto!r}. Use por ejemplo ETH_COMPRA o USDC_VENTA")
        return cls(moneda, COMPRA if lado == "COMPRA" else VENTA)


def precio_limite(c: Cotizacion, x: Punta, usdt: Punta, reglas: dict[str, Reglas], margen: float) -> float:
    """Peor precio aceptable en X/ARS para ganar `margen` después de las 3 comisiones."""
    queda = (
        (1 - reglas[c.par].comision_maker)
        * (1 - reglas[c.par_usdt].comision_taker)
        * (1 - reglas[USDT_ARS].comision_taker)
    )
    paso = reglas[c.par].paso_precio
    if c.lado == COMPRA:  # compro X con ARS → vendo X por USDT → vendo USDT por ARS
        return redondear(x.bid * usdt.bid * queda / (1 + margen), paso)
    return redondear(x.ask * usdt.ask / queda * (1 + margen), paso, arriba=True)


def precio_cotizacion(c: Cotizacion, limite: float, libro: Libro, paso: float) -> float:
    """Mejora apenas la mejor punta ajena, sin pasar nunca el precio límite.

    `libro` no debe incluir las órdenes propias. Si ya hay alguien del otro lado a
    un precio que conviene, se cotiza en el límite para tomarlo.
    """
    if c.lado == COMPRA:
        if libro.asks and libro.asks[0][0] <= limite:
            return limite
        return min(limite, redondear(libro.bids[0][0] + paso, paso)) if libro.bids else limite
    if libro.bids and libro.bids[0][0] >= limite:
        return limite
    return max(limite, redondear(libro.asks[0][0] - paso, paso, arriba=True)) if libro.asks else limite


def asignar_capital(
    capital: float,
    cotizaciones: list[Cotizacion],
    pesos: dict[str, float],
    minimo_orden: float,
    tope: float,
    reserva: float = 0.02,
) -> dict[str, float]:
    """Reparte el capital (USDT) entre las cotizaciones; sirve para cualquier monto.

    - Si no alcanza para todas, descarta primero las últimas de la lista.
    - Ninguna recibe más que `tope`: más allá de la liquidez del par, el dinero
      extra no gana más y queda sin arriesgar en USDT.
    """
    disponible = capital * (1 - reserva)
    activas = list(cotizaciones)
    while activas:
        suma = sum(pesos[c.nombre] for c in activas)
        reparto = {c.nombre: min(tope, disponible * pesos[c.nombre] / suma) for c in activas}
        if min(reparto.values()) >= minimo_orden:
            return reparto
        activas.pop()
    return {}


def objetivos(reparto: dict[str, float], cotizaciones: list[Cotizacion]) -> dict[str, float]:
    """Inventario deseado de cada moneda, medido en USDT."""
    meta: dict[str, float] = {"ARS": 0.0}
    for c in cotizaciones:
        meta.setdefault(c.moneda, 0.0)
        meta[c.inventario] = meta.get(c.inventario, 0.0) + reparto.get(c.nombre, 0.0)
    return meta


def tamano(c: Cotizacion, monto_usdt: float, precio: float, usdt: Punta, saldos: Saldos, reglas: Reglas) -> float:
    """Cantidad de X para la orden, limitada por el inventario que hay de verdad."""
    if precio <= 0:
        return 0.0
    if c.lado == COMPRA:
        cantidad = min(monto_usdt * usdt.bid, saldos.de("ARS")) / precio
    else:
        cantidad = min(monto_usdt * usdt.bid / precio, saldos.de(c.moneda))
    cantidad = redondear(cantidad, reglas.paso_cantidad)
    return cantidad if reglas.operable(cantidad, precio) else 0.0


def ordenes_de_cobertura(
    saldos: Saldos,
    meta: dict[str, float],
    puntas: dict[str, Punta],
    reglas: dict[str, Reglas],
    tolerancia: float,
) -> list[Orden]:
    """Órdenes inmediatas para volver al inventario deseado.

    Primero la moneda volátil, después los pesos. Lo que no llega al mínimo del
    exchange espera a la próxima vuelta. La misma función compra el inventario
    inicial, cubre cada operación, reintenta si algo falló y, con metas en cero,
    devuelve todo a USDT.
    """
    ventas, compras = [], []
    for moneda in [m for m in meta if m != "ARS"]:
        par = f"{moneda}/USDT"
        p, r = puntas[par], reglas[par]
        diferencia = meta[moneda] / p.medio - saldos.de(moneda)
        orden = _orden(par, diferencia, p, r, tolerancia)
        if orden:
            (compras if orden.lado == COMPRA else ventas).append(orden)
    p, r = puntas[USDT_ARS], reglas[USDT_ARS]
    diferencia_ars = meta["ARS"] * p.medio - saldos.de("ARS")
    # faltan pesos → vender USDT; sobran pesos → comprar USDT
    base = -diferencia_ars / p.medio
    orden_ars = _orden(USDT_ARS, base, p, r, tolerancia)
    # orden: 1) lo que trae USDT, 2) los pesos, 3) lo que gasta USDT
    pesos = [orden_ars] if orden_ars else []
    return ventas + pesos + compras


def _orden(par: str, diferencia: float, p: Punta, r: Reglas, tolerancia: float) -> Orden | None:
    if diferencia > 0:
        limite = redondear(p.ask * (1 + tolerancia), r.paso_precio, arriba=True)
        cantidad, lado = redondear(diferencia, r.paso_cantidad), COMPRA
    else:
        limite = redondear(p.bid * (1 - tolerancia), r.paso_precio)
        cantidad, lado = redondear(-diferencia, r.paso_cantidad), VENTA
    return Orden(par, lado, cantidad, limite) if r.operable(cantidad, limite) else None


def limitar_a_saldo(o: Orden, saldos: Saldos, r: Reglas) -> Orden | None:
    """Recorta la orden a lo que el bot realmente tiene."""
    maximo = saldos.de(r.cotizada) / o.precio if o.lado == COMPRA else saldos.de(r.base)
    cantidad = redondear(min(o.cantidad, maximo), r.paso_cantidad)
    return Orden(o.par, o.lado, cantidad, o.precio) if r.operable(cantidad, o.precio) else None
