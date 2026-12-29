"""Cuentas puras: precios, tamaños, reparto y cobertura."""

import random

import pytest

from src.arbitrage.model import COMPRA, VENTA, Libro, Llenado, Punta, Reglas, Saldos, redondear
from src.arbitrage.pricing import (
    USDT_ARS,
    Cotizacion,
    asignar_capital,
    limitar_a_saldo,
    objetivos,
    ordenes_de_cobertura,
    precio_cotizacion,
    precio_limite,
    tamano,
)

REGLAS = {
    USDT_ARS: Reglas(USDT_ARS, "USDT", "ARS", 0.1, 1, 1, 5000),
    "ETH/ARS": Reglas("ETH/ARS", "ETH", "ARS", 1, 0.00001, 0.00001, 5000),
    "ETH/USDT": Reglas("ETH/USDT", "ETH", "USDT", 0.01, 0.0001, 0.0001, 5),
}
COMPRA_ETH, VENTA_ETH = Cotizacion.desde("ETH_COMPRA"), Cotizacion.desde("eth_venta")


@pytest.mark.parametrize(
    "valor, paso, arriba, esperado",
    [(0.3, 0.1, False, 0.3), (0.1 + 0.2, 0.1, False, 0.3), (1.29, 0.1, False, 1.2), (1.21, 0.1, True, 1.3), (0.00001234, 0.00001, False, 0.00001), (5, 0, False, 5)],
)
def test_redondear(valor, paso, arriba, esperado):
    assert redondear(valor, paso, arriba) == esperado


@pytest.mark.parametrize("c", [COMPRA_ETH, VENTA_ETH])
def test_en_el_precio_limite_se_gana_justo_el_margen(c):
    """Rehace el ciclo completo, comisión por comisión, y mide lo que queda."""
    azar = random.Random(7)
    for _ in range(300):
        x_medio, u_medio, margen = azar.uniform(500, 9000), azar.uniform(800, 3000), azar.uniform(0.001, 0.05)
        x, u = Punta(x_medio * 0.9995, x_medio * 1.0005), Punta(u_medio * 0.999, u_medio * 1.001)
        p, f = precio_limite(c, x, u, REGLAS, margen), 0.999
        if c.lado == COMPRA:
            ars = 1_000_000 / p * f * x.bid * f * u.bid * f  # ARS → ETH → USDT → ARS
            ganancia = ars / 1_000_000 - 1
        else:
            eth = p * f / u.ask * f / x.ask * f  # 1 ETH → ARS → USDT → ETH
            ganancia = eth - 1
        assert margen - 1e-9 <= ganancia <= margen + 5e-6


def test_precio_mejora_la_punta_sin_pasar_el_limite():
    libro = Libro(bids=((100, 1),), asks=((200, 1),))
    assert precio_cotizacion(COMPRA_ETH, 150, libro, 1) == 101
    assert precio_cotizacion(COMPRA_ETH, 90, libro, 1) == 90
    assert precio_cotizacion(COMPRA_ETH, 210, libro, 1) == 210  # hay una venta que ya conviene: se toma
    assert precio_cotizacion(COMPRA_ETH, 150, Libro(), 1) == 150
    assert precio_cotizacion(VENTA_ETH, 150, libro, 1) == 199
    assert precio_cotizacion(VENTA_ETH, 250, libro, 1) == 250
    assert precio_cotizacion(VENTA_ETH, 90, libro, 1) == 90


def test_reparto_sirve_para_cualquier_capital():
    cs, pesos = [COMPRA_ETH, VENTA_ETH], {"ETH_COMPRA": 3, "ETH_VENTA": 1}
    assert asignar_capital(5, cs, pesos, 7, 250) == {}
    assert asignar_capital(10, cs, pesos, 7, 250) == {"ETH_COMPRA": pytest.approx(9.8)}
    assert asignar_capital(100, cs, pesos, 7, 250) == {"ETH_COMPRA": pytest.approx(73.5), "ETH_VENTA": pytest.approx(24.5)}
    assert asignar_capital(1e6, cs, pesos, 7, 250) == {"ETH_COMPRA": 250, "ETH_VENTA": 250}


def test_tamano_nunca_supera_lo_que_hay():
    u = Punta(1700, 1701)
    assert tamano(COMPRA_ETH, 100, 3e6, u, Saldos(ARS=60_000), REGLAS["ETH/ARS"]) == 0.02
    assert tamano(COMPRA_ETH, 100, 3e6, u, Saldos(ARS=4_000), REGLAS["ETH/ARS"]) == 0  # bajo el mínimo
    assert tamano(VENTA_ETH, 100, 3e6, u, Saldos(ETH=0.01), REGLAS["ETH/ARS"]) == 0.01


def test_cobertura_vuelve_al_objetivo_y_despues_no_hace_nada():
    puntas = {USDT_ARS: Punta(1700, 1700.5), "ETH/USDT": Punta(2000, 2000.1)}
    meta = objetivos({"ETH_COMPRA": 98}, [COMPRA_ETH])
    saldos = Saldos(USDT=100)
    for paso in ("inventario inicial", "después de comprar ETH"):
        for o in ordenes_de_cobertura(saldos, meta, puntas, REGLAS, 0.003):
            o = limitar_a_saldo(o, saldos, REGLAS[o.par])
            r = REGLAS[o.par]
            costo = o.cantidad * o.precio
            saldos.aplicar(Llenado(o.par, r.base, r.cotizada, o.lado, o.cantidad, costo, {r.cotizada if o.lado == VENTA else r.base: 0.0}))
        assert ordenes_de_cobertura(saldos, meta, puntas, REGLAS, 0.003) == [], paso
        assert all(v >= 0 for v in saldos.values())
        saldos.sumar("ARS", -60_000)
        saldos.sumar("ETH", 0.02)


@pytest.mark.parametrize("texto", ["", "ETH", "ETH_HOLD", "ARS_COMPRA", "USDT_VENTA"])
def test_cotizacion_invalida(texto):
    with pytest.raises(ValueError):
        Cotizacion.desde(texto)
