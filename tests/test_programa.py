"""El programa entero, desde la línea de comandos."""

import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest
from binance_falso import BinanceFalso
from rich.console import Console

import main as programa
from src.arbitrage.backtester import ESCENARIOS, Datos, simular
from src.arbitrage.pricing import Cotizacion
from src.utils.config import Config
from src.utils.state import Almacen

RAIZ = Path(__file__).resolve().parents[1]


@pytest.fixture
def entorno(monkeypatch, tmp_path):
    """Config aislada en una carpeta temporal y Binance falso."""
    falso = BinanceFalso()
    original = Config.cargar.__func__
    ajustes = {"NOTICIAS": "no", "INTERVALO_SEGUNDOS": "0.5", "LATENCIA_SIMULADA_SEGUNDOS": "0", "INITIAL_CAPITAL_USDT": "100"}

    def cargar(cls, archivo, entorno=None):
        c = original(cls, "no-existe.env", entorno=ajustes)
        c.datos, c.log_archivo = tmp_path, tmp_path / "logs" / "bot.log"
        return c

    monkeypatch.setattr(Config, "cargar", classmethod(cargar))
    monkeypatch.setattr("src.api.market.crear_binance", lambda *a: falso)
    monkeypatch.setattr(programa, "consola", Console(width=200, record=True, file=open(os.devnull, "w")))
    falso.ajustes = ajustes
    return falso


def al_llegar_a(falso, vuelta, accion):
    """Ejecuta `accion` cuando el bot consulta precios por enésima vez."""
    veces = []

    def mirar(metodo, ruta, p):
        if ruta == "ticker/bookTicker":
            veces.append(1)
            if len(veces) == vuelta:
                accion()

    falso.fallas.append(mirar)


def parar():
    os.kill(os.getpid(), signal.SIGTERM)


def test_simulado_de_punta_a_punta(entorno, tmp_path):
    al_llegar_a(entorno, 3, lambda: entorno.publicar("ETHARS", 2_900_000, 0.02))
    al_llegar_a(entorno, 5, parar)
    assert programa.main(["--sin-panel"]) == 0
    e = Almacen(tmp_path, "simulado").leer()
    assert e.ciclos == 1 and e.ganancia_ciclos > 0
    assert not entorno.ordenes, "simulando no se manda ninguna orden"
    assert programa.main(["--resumen"]) == 0
    assert "1 ciclos, 1 con ganancia" in programa.consola.export_text()


async def _nada():
    pass


def test_real_arranca_despues_de_una_ejecucion_con_el_bot_apagado(entorno, tmp_path, monkeypatch):
    entorno.ajustes |= {"BINANCE_API_KEY": "k", "BINANCE_API_SECRET": "s"}
    entorno.cuenta.clear()
    entorno.cuenta["USDT"] = 100.0
    monkeypatch.setenv("CONFIRMAR_REAL", "SI")
    with monkeypatch.context() as corte:
        corte.setattr("src.arbitrage.engine.Motor.cerrar", lambda self, liquidar=False: _nada())
        al_llegar_a(entorno, 4, parar)
        assert programa.main(["--real", "--sin-panel"]) == 0
    assert len(entorno._abiertas("ETHARS")) == 1
    entorno.otro_vende("ETHARS", 0.02, 3_000_000)
    al_llegar_a(entorno, 4, parar)
    assert programa.main(["--real", "--sin-panel"]) == 0, programa.consola.export_text()
    e = Almacen(tmp_path, "real").leer()
    assert not entorno._abiertas("ETHARS"), "al cerrar no quedan órdenes"
    for moneda, monto in entorno.cuenta.items():
        assert e.saldos.get(moneda, 0) == pytest.approx(monto, abs=1e-7)
    assert programa.main(["--real", "--liquidar", "--sin-panel"]) == 0
    assert entorno.cuenta["USDT"] > 95


def test_real_exige_claves_y_confirmacion(entorno, monkeypatch):
    monkeypatch.delenv("CONFIRMAR_REAL", raising=False)
    assert programa.main(["--real"]) == 2
    entorno.ajustes |= {"BINANCE_API_KEY": "k", "BINANCE_API_SECRET": "s"}
    monkeypatch.setattr("sys.stdin", open(os.devnull))
    assert programa.main(["--real"]) == 2
    assert not entorno.pedidos


def test_capital_insuficiente_y_error_de_conexion(entorno):
    assert programa.main(["--sin-panel", "--capital", "3"]) == 2
    assert "mínimo técnico" in programa.consola.export_text(clear=False)
    entorno.fallas.append(lambda *_: "antes")
    assert programa.main(["--sin-panel", "--config", "x"]) == 3


def test_verificar_avisa_si_la_clave_permite_retiros(entorno):
    entorno.ajustes |= {"BINANCE_API_KEY": "k", "BINANCE_API_SECRET": "s"}
    entorno.permisos["enableWithdrawals"] = True
    assert programa.main(["--verificar"]) == 0
    texto = programa.consola.export_text()
    assert "RETIROS" in texto and texto.count("aceptaría una orden") == 3
    assert not entorno.ordenes
    entorno.rechazo = {"code": -2010, "msg": "This symbol is not permitted for this account."}
    assert programa.main(["--verificar"]) == 1
    assert "not permitted" in programa.consola.export_text()


def test_panel_se_dibuja(entorno, cfg):
    import asyncio

    from src.api.market import Mercado
    from src.api.paper import BrokerSimulado
    from src.arbitrage.engine import Motor
    from src.tui.dashboard import panel
    from src.utils.state import Estado

    async def armar():
        mercado = Mercado(entorno, cfg.cotizaciones, cfg.comision)
        await mercado.iniciar()
        m = Motor(cfg, mercado, BrokerSimulado(mercado, 0), Almacen(cfg.datos, "simulado"), Estado("simulado", saldos={"USDT": 100.0}))
        await m.iniciar()
        await m.paso()
        entorno.publicar("ETHARS", 2_900_000, 0.02)
        await m.paso()
        await entorno.close()
        return m

    c = Console(width=110, record=True, file=open(os.devnull, "w"))
    c.print(panel(asyncio.run(armar())))
    texto = c.export_text()
    assert "SIMULADO" in texto and "ETH_COMPRA" in texto and "1 (1 con ganancia)" in texto


# -- backtest -----------------------------------------------------------------------


def correr(capital, escenario=1, **k):
    return simular(Datos.leer(), capital, ESCENARIOS[escenario], [Cotizacion.desde("ETH_COMPRA")], {"ETH_COMPRA": 1.0}, **k)


def test_backtest_cuadra_y_respeta_el_orden_de_los_escenarios():
    pesimista, central, optimista = (correr(100, i) for i in range(3))
    assert pesimista.capital_final < central.capital_final < optimista.capital_final
    assert central.capital_final == pytest.approx(100 + central.por_ciclos + central.inventario)
    assert central.inventario < 0, "la devaluación se descuenta"
    assert correr(100).capital_final == central.capital_final, "es repetible"


def test_backtest_puede_perder():
    assert correr(100, 0, margen=0.002, comision=0.004).neto < 0


def test_backtest_capital_minimo_y_tope():
    assert correr(5).sin_capital and not correr(5).ciclos
    assert correr(5000).en_uso == 250


# -- lanzador -------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="run_bot.sh es para Linux y macOS")
def test_lanzador_reinicia_si_falla_y_se_detiene(tmp_path):
    import shutil
    import time

    shutil.copy(RAIZ / "run_bot.sh", tmp_path / "run_bot.sh")
    # un bot de mentira: falla dos veces, después corre hasta que le pidan parar
    (tmp_path / "main.py").write_text(
        "import pathlib, signal, sys, time\n"
        "p = pathlib.Path('veces'); n = int(p.read_text()) + 1 if p.exists() else 1; p.write_text(str(n))\n"
        "if n < 3: sys.exit(3)\n"
        "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
        "time.sleep(60)\n"
    )
    bot = lambda *a: subprocess.run([tmp_path / "run_bot.sh", *a], capture_output=True, text=True, timeout=40, env={**os.environ, "ESPERA_INICIAL": "0"})  # noqa: E731
    assert "segundo plano" in bot("--daemon").stdout
    assert "CORRIENDO" in bot("--status").stdout
    assert "ya está corriendo" in bot("--daemon").stdout
    for _ in range(50):
        if (tmp_path / "veces").read_text() == "3":
            break
        time.sleep(0.1)
    time.sleep(0.3)
    assert "Detenido" in bot("--stop").stdout
    assert "DETENIDO" in bot("--status").stdout
    assert (tmp_path / "veces").read_text() == "3"
