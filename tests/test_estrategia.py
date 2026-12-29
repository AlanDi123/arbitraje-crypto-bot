"""La cuenta de cada ciclo, el modo simulado y el backtest."""

import random
from dataclasses import replace

import numpy as np
import pytest

from src.api.plaza import EN_CURSO, HECHO, Cupo, Plaza, Rechazo
from src.api.simulado import simular_cuentas
from src.arbitrage.backtester import ESCENARIOS, REGLAS, simular
from src.arbitrage.historical import Datos, _operaciones, armar
from src.arbitrage.model import COMPRA, VENTA, Libro, Operacion, Reglas, Tarifa, redondear
from src.arbitrage.pricing import Costos, ganancia, precio_medio, precio_minimo, precio_pasivo, usdt_final

GRATIS = Costos(Tarifa(), 0.0, Tarifa(), 0.0)
REALES = Costos(Tarifa(fijo=0.01), 0.0025, Tarifa(), 0.001)


# -- la cuenta -------------------------------------------------------------------


def test_ciclo_hecho_a_mano():
    # 100 − 0,01 de envío = 99,99 USDT × 1720 = 171.982,80 pesos − 0,25 % = 171.552,843
    # ÷ 1700 = 100,9134… USDT − 0,1 % = 100,8125…
    assert usdt_final(100, 1720, 1700, REALES) == pytest.approx(100.81253, abs=1e-5)
    assert ganancia(100, 1720, 1700, REALES) == pytest.approx(0.0081253, abs=1e-7)
    assert ganancia(100, 1700, 1700, GRATIS) == pytest.approx(0)
    assert ganancia(0, 1720, 1700, REALES) == -1


def test_precio_minimo_deja_justo_el_margen_pedido():
    azar = random.Random(1)
    for _ in range(500):
        c = Costos(Tarifa(fijo=azar.uniform(0, 1)), azar.uniform(0, 0.01), Tarifa(azar.uniform(0, 100), azar.uniform(0, 0.02)), azar.uniform(0, 0.005))
        monto, compra, margen = azar.uniform(6, 5000), azar.uniform(900, 3000), azar.uniform(0, 0.02)
        assert ganancia(monto, precio_minimo(monto, compra, c, margen), compra, c) == pytest.approx(margen, abs=1e-9)
    assert precio_minimo(0.005, 1700, REALES, 0) == float("inf"), "el envío se come todo"


def test_redondeo_sin_ruido():
    assert redondear(0.30000000000000004, 0.1) == 0.3
    assert redondear(1719.95, 0.1) == 1719.9 and redondear(1719.91, 0.1, arriba=True) == 1720.0


def test_precio_medio_recorre_el_libro():
    niveles = ((1700.0, 10.0), (1701.0, 30.0))
    assert precio_medio(niveles, 20) == pytest.approx(1700.5)
    assert precio_medio(niveles, 41) == float("inf")


def test_precio_pasivo():
    libro = Libro(((1700.0, 5.0),), ((1719.0, 0.5), (1720.0, 100.0)))
    assert precio_pasivo(1705, libro, 100, 0.1) == 1719.9, "ignora la orden diminuta y mejora a la siguiente"
    assert precio_pasivo(1725.03, libro, 100, 0.1) == 1725.1, "nunca por debajo del piso"
    assert precio_pasivo(1705, Libro(((1719.95, 5.0),), ((1720.0, 100.0),)), 100, 0.1) > 1719.95, "no toma la punta"
    assert precio_pasivo(1705, Libro(), 100, 0.1) == 1705


# -- cuentas simuladas --------------------------------------------------------------


class Mercado(Plaza):
    def __init__(self, nombre, libro):
        self.nombre, self.lib, self.ops = nombre, libro, []
        self.reglas = Reglas(**REGLAS[nombre], comision_maker=0.0025, comision_taker=0.005)

    async def libro(self):
        return self.lib

    async def operaciones(self, desde):
        return [o for o in self.ops if o.ts >= desde]


@pytest.fixture
def cuentas(cfg):
    libro = Libro(((1690.0, 10.0), (1689.0, 100.0)), ((1700.0, 100.0),))
    mercados = [Mercado("binance", libro), Mercado("ripio", libro)]
    banco = {"cuentas": {"binance": {"USDT": 100.0}, "ripio": {"USDT": 50.0}}}
    casa, alla = simular_cuentas(cfg, mercados, banco)
    casa.reglas, alla.reglas = (m.reglas for m in mercados)
    casa.reloj = 1000.0
    casa.ahora = alla.ahora = lambda: casa.reloj
    return casa, alla, mercados[1]


@pytest.mark.asyncio
async def test_simulado_solo_vende_si_alguien_paga_mas(cuentas):
    casa, alla, mercado = cuentas
    await alla.ordenar("a", VENTA, 20, 1699.0, pasiva=True)
    casa.reloj = 1100.0
    mercado.ops = [
        Operacion("1", 999.0, 1705.0, 100, True),  # antes de poner la orden
        Operacion("2", 1001.0, 1699.0, 100, True),  # al mismo precio: había otros antes
        Operacion("3", 1002.0, 1705.0, 100, False),  # alguien vendía, no compraba
        Operacion("4", 1003.0, 1699.1, 10, True),
    ]
    r = await alla.orden("a")
    assert r.abierta and r.cantidad == pytest.approx(3.0), "sólo el 30 % de la compra que sí sirve"
    assert (await alla.orden("a")).cantidad == pytest.approx(3.0), "no cuenta dos veces la misma operación"
    assert await alla.saldo("ARS") == pytest.approx(3 * 1699 * 0.9975) and await alla.saldo("USDT") == pytest.approx(47)
    mercado.ops.append(Operacion("5", 1050.0, 1800.0, 1000, True))
    r = await alla.orden("a")
    assert not r.abierta and r.costo == pytest.approx(20 * 1699.0)
    assert await alla.orden("otra") is None


@pytest.mark.asyncio
async def test_simulado_inmediata_paga_la_profundidad(cuentas):
    _, alla, _ = cuentas
    await alla.ordenar("a", VENTA, 20, 1689.0, pasiva=False)
    r = await alla.orden("a")
    assert not r.abierta and r.costo == pytest.approx(10 * 1690 + 10 * 1689) and r.comision_ars == pytest.approx(r.costo * 0.005)
    await alla.ordenar("b", COMPRA, 5, 1650.0, pasiva=False)
    assert (await alla.orden("b")).cantidad == 0
    for args in ((VENTA, 500, 1700.0, True), (VENTA, 0.5, 1700.0, True), (VENTA, 5, 1690.0, True)):
        with pytest.raises(Rechazo):
            await alla.ordenar("c", *args)


@pytest.mark.asyncio
async def test_simulado_los_envios_tardan_y_pagan(cuentas):
    casa, alla, _ = cuentas
    await casa.retirar("v", "USDT", 60, await alla.destino("USDT"))
    assert await casa.saldo("USDT") == 40 and await alla.saldo("USDT") == 50
    assert await casa.retiro("v", "USDT", 60, 0) == EN_CURSO
    casa.reloj += 6 * 60
    assert await casa.retiro("v", "USDT", 60, 0) == HECHO
    assert await alla.saldo("USDT") == pytest.approx(50 + 59.99) == await alla.saldo("USDT"), "se acredita una sola vez"
    for monto in (4, 1000):
        with pytest.raises(Rechazo):
            await casa.retirar("x", "USDT", monto, "ripio")
    casa.olvidar_lo_terminado()
    assert not casa.viajes


@pytest.mark.asyncio
async def test_simulado_limita_los_retiros_de_pesos(cuentas):
    casa, alla, _ = cuentas
    alla.cuenta["ARS"] = 1e6
    for n in range(5):
        assert (await alla.cupo()).envios == 5 - n
        await alla.retirar(f"v{n}", "ARS", 1000, "binance")
    with pytest.raises(Rechazo, match="límite"):
        await alla.retirar("de más", "ARS", 1000, "binance")
    casa.reloj += 86_401
    assert (await alla.cupo()) == Cupo(5, 3_000_000 - 5_000)
    alla.cuenta["ARS"] = 4e6
    with pytest.raises(Rechazo, match="límite"):
        await alla.retirar("de más", "ARS", 2_996_000, "binance")
    casa.reloj += 365 * 86_400
    assert (await alla.cupo()).pesos == 3_000_000


def test_backtest_respeta_el_tope_anual_de_pesos(cfg):
    datos = inventado(range(10, 20), dias=6)
    r = simular(datos, replace(cfg, pesos_por_ano=1_000_000), 100, ESCENARIOS[1])
    vendido = sum(c["vendido_usdt"] * c["precio_venta"] for c in r.ciclos)
    assert 0.8e6 < vendido <= 1e6 and r.final > 100, "se detiene con todo de vuelta en Binance"


# -- backtest --------------------------------------------------------------------------


def inventado(premio_en_horas=(), dias=4, base=1700.0, premio=0.01):
    """Ripio vale lo mismo que Binance, salvo en las horas indicadas."""
    ini = 1_798_000_000 // 86400 * 86400
    ops = []
    for m in range(dias * 1440):
        t = ini + m * 60
        precio = base * (1 + (premio if m // 60 in premio_en_horas else 0))
        ops += [(t + 10, round(precio, 1), 200.0, True), (t + 40, round(precio * 0.995, 1), 200.0, False)]
    return armar(ops, [(ini + m * 60, base + 0.5, base - 0.5) for m in range(dias * 1440)], ini, ini + dias * 86400)


def test_backtest_sin_diferencias_no_opera(cfg):
    r = simular(inventado(), cfg, 100, ESCENARIOS[1])
    assert not r.ciclos and r.ganancia == 0 and r.dias == 4


def test_backtest_aprovecha_la_diferencia_y_respeta_el_cupo(cfg):
    datos = inventado(range(10, 20))
    r = simular(datos, cfg, 100, ESCENARIOS[1])
    assert len(r.ciclos) == cfg.retiros_por_dia
    assert all(0.2 < c["ganancia_pct"] < 0.7 for c in r.ciclos), "1 % de diferencia menos 0,35 % de comisiones"
    assert r.ganancia == pytest.approx(sum(c["ganancia_usdt"] for c in r.ciclos), abs=0.01)
    assert len(simular(datos, replace(cfg, retiros_por_dia=99, retiros_por_mes=99, pesos_por_ano=1e12), 100, ESCENARIOS[1]).ciclos) > 8


def test_backtest_si_binance_sube_en_el_viaje_se_pierde(cfg):
    """El riesgo real de esta estrategia aparece en el resultado."""
    d = inventado(range(10, 20))
    primero = simular(d, cfg, 100, ESCENARIOS[1]).ciclos[0]
    minuto = (np.datetime64(primero["fin"][:19]).astype("datetime64[s]").astype(int) - d.inicio) // 60
    d.alto[minuto - 4 :] *= 1.02
    r = simular(d, cfg, 100, ESCENARIOS[1])
    assert r.ciclos[0]["ganancia_usdt"] < -1


def test_backtest_no_opera_cuando_binance_no_dejaba_retirar(cfg, monkeypatch):
    d = inventado([*range(10, 20), *range(82, 92)])  # el primer día y el cuarto
    dia = lambda n: str(np.datetime64(d.inicio + n * 86400, "s"))[:10]  # noqa: E731
    monkeypatch.setattr("src.arbitrage.backtester.SIN_RETIROS", ((dia(0), dia(3)),))
    ciclos = simular(d, cfg, 100, ESCENARIOS[1]).ciclos
    assert ciclos and all(c["inicio"][:10] == dia(3) for c in ciclos)


def test_backtest_capital_minimo(cfg):
    d = inventado(range(10, 20))
    assert simular(d, cfg, 5, ESCENARIOS[1]).sin_capital
    assert simular(d, cfg, 6, ESCENARIOS[1]).ganancia > 0


def test_historial_ida_y_vuelta(tmp_path):
    d = inventado(range(3), dias=2)
    d.guardar(tmp_path / "d.npz")
    e = Datos.leer(tmp_path / "d.npz")
    for campo in ("t", "precio", "cantidad", "compra", "alto", "bajo"):
        np.testing.assert_allclose(getattr(e, campo), getattr(d, campo), atol=1e-6)
    r = e.recortar(e.inicio + 86400)
    assert r.dias == 1 and r.t.min() >= r.inicio and len(r.alto) == 1440


@pytest.mark.asyncio
async def test_descarga_saltea_operaciones_incompletas(monkeypatch):
    completa = {"id": "a", "date": "2026-05-13T14:00:00.000Z", "price": 1470, "amount": 5, "taker_side": "buy"}
    incompleta = {"id": "b", "date": "2026-05-13T13:59:00.000Z", "price": 1470, "amount": 5}

    async def _json(s, url, params):
        return {"data": {"trades": [completa, incompleta], "nc": None}}

    monkeypatch.setattr("src.arbitrage.historical._json", _json)
    desde = 1778680800 - 3600
    assert await _operaciones(None, desde, desde + 7200, print) == [(1778680800, 1470.0, 5.0, True)]


def test_minutos_sin_operaciones_conservan_el_precio():
    d = armar([], [(60, 11.0, 9.0), (240, 21.0, 19.0)], 0, 360)
    assert d.alto.tolist() == [11, 11, 11, 11, 21, 21]
