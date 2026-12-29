"""El modo real contra un Binance falso: lo que se contabiliza es lo que pasó."""

import json
import random

import pytest
from binance_falso import BinanceFalso

import main as programa
from src.api.live import BrokerReal, OrdenIncierta
from src.api.market import Mercado
from src.arbitrage.engine import CapitalInsuficiente, Motor
from src.utils.config import ErrorDeConfiguracion
from src.utils.state import Almacen, Estado

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("sin_esperas")]


async def armar(cfg, falso, estado=None):
    cfg.modo = "real"
    mercado = Mercado(falso, cfg.cotizaciones, cfg.comision)
    await mercado.iniciar()
    await mercado.leer_comisiones()
    almacen = Almacen(cfg.datos, "real")
    estado = estado or almacen.leer() or Estado("real", saldos={"USDT": cfg.capital})
    motor = Motor(cfg, mercado, BrokerReal(mercado, estado.ordenes), almacen, estado)
    return motor


def coincide(motor, falso, inicial):
    """Regla de oro: libro contable del bot == movimientos de la cuenta."""
    for moneda in set(motor.saldos) | set(falso.cuenta):
        esperado = falso.cuenta.get(moneda, 0) - inicial.get(moneda, 0) + (motor.cfg.capital if moneda == "USDT" else 0)
        assert motor.saldos.de(moneda) == pytest.approx(esperado, abs=1e-7), moneda


async def test_ciclo_completo_gana_y_cuadra(cfg):
    inicial = {"USDT": 1000.0}
    falso = BinanceFalso(dict(inicial))
    m = await armar(cfg, falso)
    await m.iniciar()
    await m.paso()  # compra los pesos y pone la orden
    orden = m.broker.vigente("ETH_COMPRA")
    justo = 2000 * 1700
    assert orden and orden.precio < justo * (1 - 0.003 - 0.011)
    assert m.saldos.de("USDT") < 5 and m.saldos.de("ARS") > 160_000

    falso.otro_vende("ETHARS", 0.02, 3_000_000)  # alguien vende ETH barato
    await m.paso()
    coincide(m, falso, inicial)
    assert m.e.ciclos == 1 and m.e.ganancia_ciclos > 0
    assert m.saldos.de("ETH") * 2000 < 5  # quedó cubierto, salvo restos
    # se vendió a 3.000.001 algo que vale 3.400.000: cerca de 11 % sobre 35 USDT
    assert m.e.ganancia_ciclos == pytest.approx(0.02 * (justo - orden.precio) / 1700, rel=0.05)
    fila = m.almacen.leer_ciclos()[0]
    assert float(fila["ganancia_usdt"]) == pytest.approx(m.e.ganancia_ciclos, abs=1e-6)
    await falso.close()


async def test_mejora_la_punta_y_vuelve_a_ponerse_primero(cfg):
    falso = BinanceFalso()
    m = await armar(cfg, falso)
    await m.iniciar()
    await m.paso()
    assert m.broker.vigente("ETH_COMPRA").precio == 3_000_001
    await m.paso()
    assert m.broker.vigente("ETH_COMPRA").precio == 3_000_001, "no debe competir contra su propia orden"
    falso.libros["ETHARS"]["bids"].insert(0, [3_100_000.0, 1])
    await m.paso()
    assert m.broker.vigente("ETH_COMPRA").precio == 3_100_001
    falso.libros["ETHARS"]["bids"].insert(0, [3_390_000.0, 1])  # ya no conviene seguirlo
    await m.paso()
    assert m.broker.vigente("ETH_COMPRA").precio < 3_360_000
    await falso.close()


async def test_nunca_queda_una_orden_que_pierde_cuando_cae_eth(cfg):
    falso = BinanceFalso()
    falso.libros["ETHARS"]["bids"] = [[3_340_000.0, 1]]
    m = await armar(cfg, falso)
    await m.iniciar()
    await m.paso()
    assert m.broker.vigente("ETH_COMPRA").precio > 3_300_000
    falso.libros["ETHUSDT"] = {"bids": [[1900.0, 500]], "asks": [[1900.1, 500]]}
    await m.paso()
    o = m.broker.vigente("ETH_COMPRA")
    assert o is None or o.precio < 1900 * 1700 * 0.99
    assert m.decision.accion == "no_cotizar"
    await falso.close()


@pytest.mark.parametrize("momento", ["antes", "despues"])
async def test_corte_al_enviar_no_duplica_ordenes(cfg, momento):
    inicial = {"USDT": 1000.0}
    falso = BinanceFalso(dict(inicial))
    m = await armar(cfg, falso)
    await m.iniciar()
    cortes = [momento]
    falso.fallas.append(lambda met, ruta, p: cortes.pop() if met == "POST" and cortes else None)
    try:
        await m.paso()
    except Exception as e:
        assert momento == "antes", e
    await m.paso()
    coincide(m, falso, inicial)
    ventas = [o for o in falso.ordenes.values() if o["symbol"] == "USDTARS"]
    assert len(ventas) == 1, "la compra de pesos se mandó una sola vez"
    await falso.close()


@pytest.mark.parametrize("consultas", [1, 3, 10])
async def test_no_pierde_una_orden_que_binance_tarda_en_mostrar(cfg, consultas):
    inicial = {"USDT": 1000.0}
    falso = BinanceFalso(dict(inicial))
    m = await armar(cfg, falso)
    await m.iniciar()
    await m.paso()
    falso.otro_vende("ETHARS", 0.01, 3_000_000)
    falso.demora_en_mostrar = consultas
    while True:
        try:
            await m.paso()
            break
        except OrdenIncierta:
            assert m.broker.vigente("ETH_COMPRA"), "la sigue teniendo en cuenta"
    coincide(m, falso, inicial)
    assert m.e.ciclos == 1
    assert len(falso._abiertas("ETHARS")) == 1, "no quedan órdenes huérfanas"
    await falso.close()


async def test_recupera_lo_que_paso_con_el_bot_apagado(cfg):
    inicial = {"USDT": 1000.0}
    falso = BinanceFalso(dict(inicial))
    m = await armar(cfg, falso)
    await m.iniciar()
    await m.paso()
    # el proceso muere acá, sin cerrar; mientras tanto le ejecutan parte de la orden
    falso.otro_vende("ETHARS", 0.01, 3_000_000)
    m2 = await armar(cfg, falso)
    await m2.iniciar()
    coincide(m2, falso, inicial)
    assert m2.saldos.de("ETH") == pytest.approx(0.01 * 0.999)
    assert not falso._abiertas("ETHARS"), "la orden vieja se retiró"
    await m2.paso()
    assert m2.saldos.de("ETH") * 2000 < 5
    coincide(m2, falso, inicial)
    await falso.close()


async def test_corte_entre_ejecutar_y_contabilizar(cfg):
    """Binance informó la ejecución, se guardó como pendiente y se cortó la luz."""
    inicial = {"USDT": 1000.0}
    falso = BinanceFalso(dict(inicial))
    m = await armar(cfg, falso)
    await m.iniciar()
    await m.paso()
    falso.otro_vende("ETHARS", 0.01, 3_000_000)
    for nombre in list(m.broker._abiertas):
        await m.broker._actualizar(nombre, await m.broker._consultar(m.broker._abiertas[nombre]))
    guardado = json.loads(m.almacen.ruta.read_text())
    assert guardado["ordenes"]["pendientes"], "la ejecución pendiente debe quedar en disco"
    m2 = await armar(cfg, falso)
    await m2.iniciar()
    coincide(m2, falso, inicial)
    await falso.close()


async def test_comisiones_en_bnb_se_descuentan(cfg):
    inicial = {"USDT": 1000.0, "BNB": 1.0}
    falso = BinanceFalso(dict(inicial), comision=0.00075, con_bnb=True)
    m = await armar(cfg, falso)
    assert m.m.reglas["ETH/ARS"].comision_maker == pytest.approx(0.00075)
    await m.iniciar()
    await m.paso()
    falso.otro_vende("ETHARS", 0.02, 3_000_000)
    await m.paso()
    await m.paso()
    coincide(m, falso, inicial)
    assert m.saldos.de("BNB") < 0
    assert m.capital < m._valor(m.puntas, type(m.saldos)({k: v for k, v in m.saldos.items() if k != "BNB"}))
    await falso.close()


async def test_cobertura_parcial_se_completa_despues(cfg):
    inicial = {"USDT": 1000.0}
    falso = BinanceFalso(dict(inicial))
    m = await armar(cfg, falso)
    await m.iniciar()
    await m.paso()
    falso.libros["ETHUSDT"]["bids"] = [[2000.0, 0.005], [1500.0, 500]]  # sin profundidad cerca
    falso.otro_vende("ETHARS", 0.02, 3_000_000)
    await m.paso()
    assert m.saldos.de("ETH") > 0.01, "no vende a 1.500 lo que vale 2.000"
    falso.libros["ETHUSDT"] = {"bids": [[2000.0, 500]], "asks": [[2000.1, 500]]}
    await m.paso()
    assert m.saldos.de("ETH") * 2000 < 5
    coincide(m, falso, inicial)
    await falso.close()


async def test_parada_manual_pasa_todo_a_usdt(cfg):
    inicial = {"USDT": 1000.0}
    falso = BinanceFalso(dict(inicial))
    m = await armar(cfg, falso)
    await m.iniciar()
    await m.paso()
    cfg.archivo_parar.touch()
    await m.paso()
    assert not falso._abiertas("ETHARS")
    assert m.saldos.de("ARS") < 1700 * 5 and m.saldos.de("USDT") > 94
    cfg.archivo_parar.unlink()
    await m.paso()
    assert m.broker.vigente("ETH_COMPRA"), "al borrar el archivo vuelve a operar"
    coincide(m, falso, inicial)
    await falso.close()


async def test_devaluacion_dispara_el_limite_de_perdida(cfg):
    falso = BinanceFalso()
    m = await armar(cfg, falso)
    await m.iniciar()
    await m.paso()
    falso.libros["USDTARS"] = {"bids": [[2100.0, 50000]], "asks": [[2101.0, 50000]]}  # el dólar sube 23 %
    await m.paso()
    assert "Pérdida total" in m.e.detenido
    assert m.saldos.de("ARS") < 2100 * 6
    await m.paso()
    assert not falso._abiertas("ETHARS"), "sigue detenido"
    await falso.close()


async def test_capital_insuficiente_se_explica(cfg):
    cfg.capital = 3.0
    falso = BinanceFalso()
    m = await armar(cfg, falso)
    with pytest.raises(CapitalInsuficiente, match="mínimo técnico"):
        await m.iniciar()
    assert not falso.ordenes
    await falso.close()


async def test_no_arranca_si_faltan_fondos_o_permisos(cfg):
    falso = BinanceFalso({"USDT": 20.0})
    m = await armar(cfg, falso)
    with pytest.raises(ErrorDeConfiguracion, match="administra"):
        await programa.exigir_fondos(m.m, m.e)
    falso.permisos["enableSpotAndMarginTrading"] = False
    assert await programa.revisar_clave(m.m) == 1
    await falso.close()


@pytest.mark.parametrize("semilla", range(40))
async def test_azar_con_cortes_de_red_siempre_cuadra(cfg, semilla):
    """Ventas al azar, precios que se mueven, cortes y reinicios: nunca se descuadra."""
    azar = random.Random(semilla)
    inicial = {"USDT": 1000.0}
    falso = BinanceFalso(dict(inicial))
    m = await armar(cfg, falso)
    await m.iniciar()
    falso.fallas.append(lambda *_: azar.choice(["antes", "despues"]) if azar.random() < 0.06 else None)
    eth = 2000.0
    for _ in range(60):
        eth *= 1 + azar.uniform(-0.004, 0.004)
        falso.libros["ETHUSDT"] = {"bids": [[round(eth, 2), 500]], "asks": [[round(eth + 0.1, 2), 500]]}
        falso.libros["ETHARS"]["bids"] = [[float(round(eth * 1700 * azar.uniform(0.9, 0.995))), 0.05]]
        if azar.random() < 0.4:
            falso.otro_vende("ETHARS", round(azar.uniform(0.001, 0.08), 5), round(eth * 1700 * 0.85))
        try:
            if azar.random() < 0.05:
                m = await armar(cfg, falso)  # corte de luz y reinicio
                await m.iniciar()
            else:
                await m.paso()
        except Exception as e:
            assert type(e).__name__ in ("RequestTimeout", "OrdenIncierta", "InvalidOrder", "InsufficientFunds"), repr(e)
    falso.fallas.clear()
    if not m.puntas:
        m = await armar(cfg, falso)
        await m.iniciar()
    await m.paso()
    await m.paso()
    coincide(m, falso, inicial)
    assert m.e.ganancia_ciclos > 0
    await m.cerrar(liquidar=True)
    coincide(m, falso, inicial)
    assert not falso._abiertas("ETHARS")
    await falso.close()
