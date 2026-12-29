"""El modo simulado: mismos cálculos que el real, supuestos pesimistas y cero órdenes."""

import time

import pytest
from binance_falso import BinanceFalso

from src.api.market import Mercado
from src.api.paper import BrokerSimulado
from src.arbitrage.engine import Motor
from src.utils.state import Almacen, Estado

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("sin_esperas")]


async def armar(cfg, falso, latencia=0.0):
    mercado = Mercado(falso, cfg.cotizaciones, cfg.comision)
    await mercado.iniciar()
    almacen = Almacen(cfg.datos, "simulado")
    estado = almacen.leer() or Estado("simulado", saldos={"USDT": cfg.capital})
    m = Motor(cfg, mercado, BrokerSimulado(mercado, latencia), almacen, estado)
    await m.iniciar()
    return m


async def test_gana_con_una_venta_barata_y_nunca_manda_ordenes(cfg):
    falso = BinanceFalso()
    m = await armar(cfg, falso)
    await m.paso()
    precio = m.broker.vigente("ETH_COMPRA").precio
    falso.publicar("ETHARS", precio - 1000, 0.01)
    await m.paso()
    assert m.e.ciclos == 1 and m.e.ganancia_ciclos > 0
    assert m.e.volumen == pytest.approx(0.01 * precio / 1700.25, rel=1e-3), "sólo se llena lo que el otro vendió"
    assert m.ultimos, "el ciclo tiene que llegar al panel"
    assert m.saldos.de("ETH") * 2000 < 5
    assert not [p for p in falso.pedidos if p[0] != "GET" or p[1] in ("order", "account", "myTrades")]
    # lo guardado sobrevive a un reinicio
    otro = await armar(cfg, falso)
    assert otro.saldos == m.saldos and otro.e.ciclos == 1
    await falso.close()


async def test_supuestos_pesimistas(cfg):
    falso = BinanceFalso()
    m = await armar(cfg, falso)
    falso.publicar("ETHARS", 2_000_000, 0.01, ts=time.time() - 60)  # antes de poner la orden
    await m.paso()
    precio = m.broker.vigente("ETH_COMPRA").precio
    falso.publicar("ETHARS", precio, 0.01)  # al mismo precio: había otros antes en la fila
    await m.paso()
    assert m.e.ciclos == 0
    await falso.close()


async def test_ve_operaciones_despues_de_horas_de_silencio(cfg):
    """Con fecha de inicio, ccxt sólo pide una hora: el simulador quedaba ciego."""
    falso = BinanceFalso()
    m = await armar(cfg, falso)
    await m.paso()
    m.broker._desde["ETH/ARS"] -= 3 * 3600  # la última operación vista fue hace tres horas
    falso.publicar("ETHARS", 2_900_000, 0.01)
    await m.paso()
    assert m.e.ciclos == 1
    await falso.close()


async def test_la_demora_simulada_impide_llenados_instantaneos(cfg):
    falso = BinanceFalso()
    m = await armar(cfg, falso, latencia=5)
    await m.paso()
    falso.publicar("ETHARS", 2_900_000, 0.01)
    await m.paso()
    assert m.e.ciclos == 0
    await falso.close()


async def test_la_simulacion_tambien_puede_perder(cfg):
    """El bot viejo no perdía nunca. Si el precio cae antes de cubrirse, hay pérdida."""
    falso = BinanceFalso()
    falso.libros["ETHARS"]["bids"] = [[3_340_000.0, 1]]
    m = await armar(cfg, falso)
    await m.paso()
    falso.publicar("ETHARS", 3_300_000, 0.02)
    falso.libros["ETHUSDT"] = {"bids": [[1900.0, 500]], "asks": [[1900.1, 500]]}
    await m.paso()
    assert m.e.ciclos == 1 and m.e.ganancia_ciclos < 0 and m.e.ganadores == 0
    await falso.close()


async def test_no_usa_dos_veces_la_misma_liquidez(cfg):
    falso = BinanceFalso()
    falso.libros["ETHARS"]["asks"] = [[3_000_000.0, 0.005]]  # una venta barata y quieta
    m = await armar(cfg, falso)
    for _ in range(5):
        await m.paso()
    assert m.e.volumen == pytest.approx(0.005 * 3_000_000 / 1700.25, rel=1e-3)
    await falso.close()


async def test_un_error_de_red_no_corta_el_bot(cfg):
    falso = BinanceFalso()
    m = await armar(cfg, falso)
    cfg.intervalo = 0.01
    vueltas = []
    original = m.paso

    async def paso():
        vueltas.append(1)
        if len(vueltas) == 4:
            m.pedir_parada()
        await original()

    m.paso = paso
    falso.fallas.append(lambda *_: "antes" if len(vueltas) == 2 else None)
    await m.correr()
    assert len(vueltas) == 4 and m.errores == 0
    await falso.close()
