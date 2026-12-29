"""El programa entero, desde la línea de comandos."""

import asyncio
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from falsos import CVU, DIR_BINANCE, DIR_RIPIO, Mundo, RipioPublico
from rich.console import Console

import main as programa
from src.api.binance import MercadoBinance
from src.utils.config import Config
from src.utils.state import Almacen

RAIZ = Path(__file__).resolve().parents[1]
CLAVES = {"BINANCE_API_KEY": "k", "BINANCE_API_SECRET": "s", "BINANCE_CVU": "2850590940090418135201", "RIPIO_API_KEY": "k", "RIPIO_SECRET_KEY": "s"}


@pytest.fixture
def mundo(monkeypatch, tmp_path):
    """Configuración en una carpeta temporal y exchanges de mentira, con los envíos inmediatos."""
    m = Mundo()
    m.ajustes = {"NOTICIAS": "no", "MINUTOS_ENVIO_USDT": "0", "MINUTOS_ENVIO_PESOS": "0", "INITIAL_CAPITAL_USDT": "100"}
    original = Config.cargar.__func__

    def cargar(cls, archivo, entorno=None):
        c = original(cls, "no-existe.env", entorno=m.ajustes)
        c.datos, c.log_archivo, c.intervalo = tmp_path, tmp_path / "logs" / "bot.log", 0.01
        return c

    monkeypatch.setattr(Config, "cargar", classmethod(cargar))
    monkeypatch.setattr(programa, "cuentas_reales", lambda cfg: [m.casa, m.ripio])
    monkeypatch.setattr(programa, "mercados_publicos", lambda cfg: [MercadoBinance(m.binance, cfg.comision), RipioPublico(m.ripio, cfg.ripio_maker, cfg.ripio_taker)])
    monkeypatch.setattr(programa, "consola", Console(width=200, record=True, file=open(os.devnull, "w")))
    return m


def en_cada_vuelta(mundo, accion):
    """`accion(n)` corre cada vez que el bot mira el libro de Binance."""
    veces = []

    def mirar(exchange, metodo, ruta):
        if ruta == "depth":
            mundo.t = time.time()
            veces.append(1)
            accion(len(veces))

    mundo.fallas[:] = [mirar]


def parar():
    os.kill(os.getpid(), signal.SIGTERM)


def premio(mundo, precio=1720.0):
    mundo.ripio.libro_ajeno = {"bids": [[precio - 15, 1000.0]], "asks": [[precio, 1000.0]]}
    for _ in range(3):
        mundo.ripio.publicar(precio, 50)


def calma(mundo):
    premio(mundo, 1700.0)


def texto():
    return programa.consola.export_text()


def test_simulado_de_punta_a_punta(mundo, tmp_path):
    def accion(n):
        if n == 2:
            premio(mundo)
        elif n > 2 and Almacen(tmp_path, "simulado").leer().ciclos:
            parar()
        elif n > 6:
            mundo.ripio.publicar(1725.0, 1000)
            if n > 8:
                calma(mundo)
        assert n < 200, "el ciclo no terminó"

    en_cada_vuelta(mundo, accion)
    assert programa.main(["--sin-panel"]) == 0, texto()
    e = Almacen(tmp_path, "simulado").leer()
    assert e.ciclos == 1 and e.ganancia > 0.5
    assert not mundo.ripio.ordenes and not mundo.binance.ordenes and not mundo.envios, "simulando no se manda nada"
    assert programa.main(["--resumen"]) == 0
    assert "1 ciclos, 1 con ganancia" in texto()
    assert programa.main(["--reiniciar"]) == 0
    assert Almacen(tmp_path, "simulado").leer() is None and list(tmp_path.glob("estado_simulado_*.json"))


def test_real_se_apaga_a_mitad_y_liquidar_trae_todo(mundo, tmp_path, monkeypatch):
    mundo.ajustes |= CLAVES
    monkeypatch.setenv("CONFIRMAR_REAL", "SI")

    def accion(n):
        mundo.entregar()
        if n == 2:
            premio(mundo)
        if mundo.ripio.abiertas():
            parar()
        assert n < 200, "nunca puso la venta"

    en_cada_vuelta(mundo, accion)
    assert programa.main(["--real", "--sin-panel"]) == 0, texto()
    e = Almacen(tmp_path, "real").leer()
    assert e.ciclo and not mundo.ripio.abiertas(), "al apagarse no deja ventas puestas"
    assert e.saldos["ripio"]["USDT"] == pytest.approx(mundo.ripio.cuenta["USDT"])
    assert programa.main(["--real", "--reiniciar"]) == 1, "no deja olvidar dinero que está en Ripio"
    en_cada_vuelta(mundo, lambda n: mundo.entregar())
    assert programa.main(["--real", "--liquidar", "--sin-panel"]) == 0, texto()
    assert mundo.binance.cuenta["USDT"] == pytest.approx(99.97)
    assert "Todo está en Binance" in texto()


def test_real_exige_claves_confirmacion_permisos_y_fondos(mundo, monkeypatch):
    monkeypatch.delenv("CONFIRMAR_REAL", raising=False)
    assert programa.main(["--real"]) == 2
    assert "BINANCE_CVU" in texto()
    mundo.ajustes |= CLAVES
    monkeypatch.setattr("sys.stdin", open(os.devnull))
    assert programa.main(["--real"]) == 2
    assert not mundo.binance.pedidos
    monkeypatch.setenv("CONFIRMAR_REAL", "SI")
    assert programa.main(["--real", "--capital", "500", "--sin-panel"]) == 2
    assert "hay 100.00 libres" in texto()
    mundo.binance.permisos["ipRestrict"] = False
    assert programa.main(["--real", "--sin-panel"]) == 2
    assert "limítela a su IP" in texto()
    mundo.binance.permisos["ipRestrict"], mundo.binance.pais = True, "AE"
    assert programa.main(["--real", "--sin-panel"]) == 2
    assert "formulario en cada retiro" in texto()
    assert not mundo.envios


def test_capital_insuficiente_y_error_de_conexion(mundo):
    assert programa.main(["--sin-panel", "--capital", "3"]) == 2
    assert "mínimo técnico" in texto()
    mundo.fallas.append(lambda *_: "antes")
    assert programa.main(["--sin-panel"]) == 3


def test_verificar(mundo):
    assert programa.main(["--verificar"]) == 0
    assert "Sin claves" in texto()
    mundo.ajustes |= CLAVES
    assert programa.main(["--verificar"]) == 0
    t = texto()
    assert DIR_BINANCE in t and DIR_RIPIO in t and "0.250%" in t and "quedan 5 retiros por hasta 9,000,000 pesos" in t
    assert not mundo.envios and not mundo.ripio.ordenes
    mundo.binance.permisos["enableWithdrawals"] = False
    mundo.ripio.secreto = "otro"
    assert programa.main(["--verificar"]) == 1
    t = texto()
    assert "no permite retirar" in t and "Not authorized" in t


def test_reanudar_despues_de_una_parada(mundo, tmp_path):
    from src.utils.state import Estado

    a = Almacen(tmp_path, "simulado")
    a.guardar(Estado("simulado", saldos={"binance": {"USDT": 80.0}}, capital_inicial=100.0, detenido="Pérdida total"))
    assert programa.main(["--reanudar"]) == 0
    assert not a.leer().detenido and a.leer().capital_inicial == 0
    a.ruta.write_text('{"modo": "simulado"}')
    assert programa.main(["--reanudar"]) == 3
    assert programa.main(["--reiniciar"]) == 0 and a.leer() is None


def test_panel_se_dibuja(mundo, cfg):
    from src.tui.dashboard import panel

    async def armar():
        cfg.modo, cfg.minutos_usdt, cfg.minutos_pesos = "simulado", 0, 0
        motor = await programa.preparar(cfg, programa.mercados_publicos(cfg), lambda t: None)
        await motor.iniciar()
        premio(mundo)
        for n in range(12):
            mundo.t = time.time()
            if n > 4:
                mundo.ripio.publicar(1725.0, 1000)
            await motor.paso()
        await motor.casa.cerrar()
        return motor

    c = Console(width=120, record=True, file=open(os.devnull, "w"))
    c.print(panel(asyncio.run(armar())))
    t = c.export_text()
    assert "SIMULADO" in t and "En camino" in t and "con ganancia" in t and "Últimos ciclos" in t


def test_backtest_desde_la_linea_de_comandos(mundo, tmp_path):
    assert programa.main(["--backtest", "--capital", "100"]) == 0
    t = texto()
    assert "Pesimista" in t and "no garantizan" in t and "se agota el tope anual" in t
    assert (tmp_path / "logs" / "backtest_100.csv").read_text().startswith("numero,")


# -- lanzador -------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="run_bot.sh es para Linux y macOS")
def test_lanzador_reinicia_si_falla_y_se_detiene(tmp_path):
    import shutil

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
