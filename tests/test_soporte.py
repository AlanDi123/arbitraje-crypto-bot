"""Frenos, configuración, estado en disco, noticias, comparador y registro."""

import json
import logging
import time
from email.utils import formatdate

import pytest

from src.api.comparador import interpretar, rutas
from src.arbitrage.model import Punta
from src.arbitrage.risk import A_USDT, NO_COTIZAR, OPERAR, Riesgo
from src.news.analyzer import VIGENCIA, Noticias, es_alarma
from src.utils import logger
from src.utils.bloqueo import UnaSolaInstancia
from src.utils.config import Config, ErrorDeConfiguracion
from src.utils.state import Almacen, Estado

DIA = 86_400


def puntas(eth=2000.0, usdt=1700.0):
    return {"ETH/USDT": Punta(eth, eth), "USDT/ARS": Punta(usdt, usdt)}


# -- frenos --------------------------------------------------------------------


def test_perdida_diaria_se_levanta_al_dia_siguiente(tmp_path):
    r, e = Riesgo(tmp_path / "PARAR", 0.03, 0.10, 0.006), Estado("simulado", capital_inicial=100)
    assert r.evaluar(e, 100, puntas(), DIA).accion == OPERAR
    assert r.evaluar(e, 96.9, puntas(), DIA + 60).accion == A_USDT
    assert r.evaluar(e, 96.9, puntas(), 2 * DIA + 60).accion == OPERAR


def test_perdida_total_es_definitiva(tmp_path):
    r, e = Riesgo(tmp_path / "PARAR", 1, 0.10, 0.006), Estado("simulado", capital_inicial=100)
    assert r.evaluar(e, 89.9, puntas(), DIA).accion == A_USDT
    assert r.evaluar(e, 120, puntas(), 9 * DIA).accion == A_USDT


def test_salto_de_precio_frena_unos_segundos(tmp_path):
    r, e = Riesgo(tmp_path / "PARAR", 0.03, 0.10, 0.006), Estado("simulado", capital_inicial=100)
    r.evaluar(e, 100, puntas(), DIA)
    assert r.evaluar(e, 100, puntas(eth=1980), DIA + 2).accion == NO_COTIZAR
    assert r.evaluar(e, 100, puntas(eth=1980), DIA + 6).accion == NO_COTIZAR
    assert r.evaluar(e, 100, puntas(eth=1980), DIA + 13).accion == OPERAR


# -- configuración ---------------------------------------------------------------


def test_por_defecto_simula_y_no_pide_claves():
    c = Config.cargar("no-existe.env", entorno={})
    assert c.modo == "simulado" and [x.nombre for x in c.cotizaciones] == ["ETH_COMPRA"]
    with pytest.raises(ErrorDeConfiguracion, match="BINANCE_API_KEY"):
        c.exigir_credenciales()


def test_el_ejemplo_coincide_con_los_valores_por_defecto():
    ejemplo, defecto = Config.cargar(".env.example", entorno={}), Config.cargar("no-existe.env", entorno={})
    assert ejemplo == defecto


def test_las_claves_de_ejemplo_no_cuentan():
    c = Config.cargar("no-existe.env", entorno={"BINANCE_API_KEY": "tu_api_key_de_binance", "BINANCE_API_SECRET": "x"})
    with pytest.raises(ErrorDeConfiguracion):
        c.exigir_credenciales()


@pytest.mark.parametrize(
    "clave, valor",
    [("INITIAL_CAPITAL_USDT", "-5"), ("INITIAL_CAPITAL_USDT", "mucho"), ("INITIAL_CAPITAL_USDT", "nan"), ("MIN_PROFIT_PERCENT", "0"),
     ("COTIZACIONES", "ETH"), ("COTIZACIONES", "ETH_COMPRA,ETH_COMPRA"), ("MODO", "verdadero"), ("NOTICIAS", "quizas")],
)  # fmt: skip
def test_configuracion_invalida_se_explica(clave, valor):
    with pytest.raises(ErrorDeConfiguracion, match=clave):
        Config.cargar("no-existe.env", entorno={clave: valor})


# -- disco --------------------------------------------------------------------------


def test_estado_ida_y_vuelta_y_archivo_danado(tmp_path):
    a = Almacen(tmp_path, "real")
    assert a.leer() is None
    e = Estado("real", 100.0, {"ARS": 1.5}, ciclos=3, ordenes={"abiertas": {}, "pendientes": []})
    a.guardar(e)
    assert a.leer() == e and not list(tmp_path.glob("*.tmp"))
    a.ruta.write_text('{"modo": "re')
    with pytest.raises(RuntimeError, match="dañado"):
        a.leer()


def test_una_sola_instancia(tmp_path):
    with UnaSolaInstancia(tmp_path / ".l"):
        with pytest.raises(ErrorDeConfiguracion, match="otra copia"):
            with UnaSolaInstancia(tmp_path / ".l"):
                pass
    with UnaSolaInstancia(tmp_path / ".l"):
        pass


def test_el_registro_oculta_las_claves(tmp_path):
    log = logger.configurar(tmp_path / "bot.log", "INFO", False, ["CLAVE-SECRETA-123", ""])
    log.error("falló con %s", "CLAVE-SECRETA-123")
    try:
        raise RuntimeError("url?signature=CLAVE-SECRETA-123")
    except RuntimeError:
        log.exception("traza")
    logging.shutdown()
    texto = (tmp_path / "bot.log").read_text()
    assert "falló con" in texto and "CLAVE-SECRETA-123" not in texto


# -- noticias ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "titulo, esperado",
    [("DEVALUACIÓN: el Gobierno mueve el dólar", True), ("Se dispara el dólar", True), ("Caputo descarta una devaluación", False),
     ("Fuerte suba de la soja", False), ("Predeterminado por default", True), ("Los defaulteados", False)],
)  # fmt: skip
def test_alarma(titulo, esperado):
    assert es_alarma(titulo) is esperado


def rss(*items):
    cuerpo = "".join(f"<item><title>{t}</title><link>{u}</link><pubDate>{formatdate(ts)}</pubDate></item>" for t, u, ts in items)
    return f'<?xml version="1.0"?><rss version="2.0"><channel><title>x</title>{cuerpo}</channel></rss>'.encode()


def test_pausa_con_dos_medios_y_vence_sola():
    ahora = [time.time()]
    n = Noticias(["infobae", "clarin"], True, 300, reloj=lambda: ahora[0])
    assert n.incorporar("infobae", rss(("Fuerte devaluación", "http://a/1", ahora[0]))) == 1
    assert n.incorporar("infobae", rss(("Fuerte devaluación", "http://a/1", ahora[0]))) == 0, "no repite"
    assert n.pausa() == "", "un solo medio no alcanza"
    n.incorporar("clarin", rss(("Devaluación del peso", "http://b/1", ahora[0])))
    assert "devaluación" in n.pausa().lower()
    ahora[0] += VIGENCIA + 5
    assert n.pausa() == ""


# -- comparador ------------------------------------------------------------------------


def test_comparador_mira_las_dos_direcciones_y_descarta_precios_viejos():
    ahora = 1_000_000.0
    fila = lambda ask, bid, edad=0: {"ask": ask, "totalAsk": ask, "bid": bid, "totalBid": bid, "time": ahora - edad}  # noqa: E731
    precios = interpretar({"a": fila(1000, 990), "b": fila(1060, 1050), "viejo": fila(1, 9999, 9999), "roto": None}, ahora)
    r = rutas(precios, monto=100, costo_fijo=1)
    assert [(x.comprar_en, x.vender_en) for x in r] == [("a", "b"), ("b", "a")]
    assert r[0].bruto == pytest.approx(0.05) and r[0].neto == pytest.approx(0.04) and r[1].neto < 0
    assert json.dumps([x.__dict__ for x in r])
