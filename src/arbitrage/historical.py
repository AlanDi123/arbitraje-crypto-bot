"""Datos históricos reales de Binance para el backtest.

Baja los archivos públicos oficiales (operaciones y velas de 1 segundo), verifica
su checksum y guarda sólo lo útil: las operaciones de X/ARS que se hicieron lejos
del valor justo, junto con los precios de referencia de antes y de después.

El «valor justo» de X en pesos es X/USDT × USDT/ARS.
"""

from __future__ import annotations

import hashlib
import io
import time
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import ProcessPoolExecutor
from datetime import date, timedelta
from pathlib import Path

import numpy as np

ARCHIVO_OFICIAL = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision/"
DATOS = Path(__file__).resolve().parents[2] / "data" / "historico" / "binance_ars.npz"
MONEDAS = ("ETH", "USDC", "BTC")
VELAS = {"ETH": "1s", "USDC": "1m", "BTC": "1s"}
RETRASOS = (1.0, 3.0)  # segundos entre mirar el precio, cotizar y cubrirse
DISTANCIA_MINIMA = 0.002  # por debajo de esto ni siquiera se pagan las comisiones

COLUMNAS = ["ts", "moneda", "lado", "precio", "cantidad"] + [
    f"{campo}_{int(r)}s" for r in RETRASOS for campo in ("x_ref", "u_ref", "edad_ref", "x_cob", "u_cob")
]


def _bajar(ruta: str) -> bytes | None:
    """Descarga un archivo verificando el checksum oficial. None si no existe."""
    ultimo: Exception | None = None
    for intento in range(4):
        try:
            with urllib.request.urlopen(ARCHIVO_OFICIAL + ruta, timeout=120) as r:
                cuerpo = r.read()
            with urllib.request.urlopen(ARCHIVO_OFICIAL + ruta + ".CHECKSUM", timeout=60) as r:
                esperado = r.read().decode().split()[0]
            if hashlib.sha256(cuerpo).hexdigest() != esperado:
                raise ValueError("checksum incorrecto")
            return cuerpo
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            ultimo = e
        except (OSError, ValueError) as e:
            ultimo = e
        time.sleep(2**intento)
    raise RuntimeError(f"No se pudo descargar {ruta}: {ultimo}")


def _csv(cuerpo: bytes) -> list[list[str]]:
    with zipfile.ZipFile(io.BytesIO(cuerpo)) as z:
        texto = z.read(z.namelist()[0]).decode()
    return [f.split(",") for f in texto.splitlines() if f and f[0].isdigit()]


def _segundos(marca: str) -> float:
    n = int(marca)
    return n / 1e6 if n > 10**14 else n / 1e3  # Binance pasó de milisegundos a microsegundos en 2025


def _operaciones(par: str, dia: str):
    cuerpo = _bajar(f"data/spot/daily/aggTrades/{par}/{par}-aggTrades-{dia}.zip")
    if cuerpo is None:
        return None
    f = _csv(cuerpo)
    return (
        np.array([_segundos(x[5]) for x in f]),
        np.array([float(x[1]) for x in f]),
        np.array([float(x[2]) for x in f]),
        np.array([x[6].strip().lower() == "true" for x in f]),  # True: alguien vendió contra la punta compradora
    )


def _cierres(par: str, intervalo: str, dia: str):
    cuerpo = _bajar(f"data/spot/daily/klines/{par}/{intervalo}/{par}-{intervalo}-{dia}.zip")
    if cuerpo is None:
        return None
    f = _csv(cuerpo)
    paso = 1.0 if intervalo == "1s" else 60.0
    return np.array([_segundos(x[0]) + paso for x in f]), np.array([float(x[4]) for x in f])


def _ultimo(serie, t):
    """Último valor conocido en el instante t (nunca mira el futuro)."""
    i = np.searchsorted(serie[0], t, side="right") - 1
    ok = i >= 0
    i = np.maximum(i, 0)
    return np.where(ok, serie[1][i], np.nan), np.where(ok, t - serie[0][i], np.inf)


def procesar_dia(dia: str):
    """Devuelve (candidatas, precios por hora) de un día, o None si faltan archivos."""
    usdt = _operaciones("USDTARS", dia)
    if usdt is None:
        return None
    ut, up, _, um = usdt
    compra, venta = (ut[um], up[um]), (ut[~um], up[~um])  # puntas compradora y vendedora
    if not len(compra[0]) or not len(venta[0]):
        return None
    filas, cierres = [], {}
    for n, moneda in enumerate(MONEDAS):
        ops, velas = _operaciones(f"{moneda}ARS", dia), _cierres(f"{moneda}USDT", VELAS[moneda], dia)
        if velas is not None:
            cierres[moneda] = velas
        if ops is None or velas is None:
            continue
        t, p, q, m = ops
        for lado, mascara in ((0, m), (1, ~m)):  # 0: el bot compra X; 1: el bot vende X
            tt, pp, qq = t[mascara], p[mascara], q[mascara]
            if not len(tt):
                continue
            punta = compra if lado == 0 else venta
            cols, cerca = [], np.zeros(len(tt), bool)
            for r in RETRASOS:
                x0, _ = _ultimo(velas, tt - r)
                u0, edad = _ultimo(punta, tt - r)
                x1, _ = _ultimo(velas, tt + r)
                u1, _ = _ultimo(punta, tt + 2 * r)
                cols += [x0, u0, edad, x1, u1]
                justo = x0 * u0
                with np.errstate(invalid="ignore"):
                    cerca |= (pp <= justo * (1 - DISTANCIA_MINIMA)) if lado == 0 else (pp >= justo * (1 + DISTANCIA_MINIMA))
            a = np.column_stack([tt, np.full(len(tt), n), np.full(len(tt), lado), pp, qq, *cols])
            filas.append(a[cerca])
    horas = np.arange(np.floor(ut[0] / 3600) * 3600 + 3600, ut[-1], 3600)
    nada = np.full(len(horas), np.nan)
    precios = np.column_stack(
        [horas, _ultimo((ut, up), horas)[0]] + [_ultimo(cierres[m], horas)[0] if m in cierres else nada for m in MONEDAS]
    )
    return (np.vstack(filas) if filas else np.zeros((0, len(COLUMNAS)))), precios


def actualizar(dias: int = 90, fin: date | None = None, destino: Path = DATOS, procesos: int = 8, aviso=print) -> Path:
    """Descarga y procesa los últimos `dias` días disponibles."""
    fin = fin or (date.today() - timedelta(days=2))
    lista = [(fin - timedelta(days=i)).isoformat() for i in range(dias)][::-1]
    with ProcessPoolExecutor(procesos) as ex:
        partes = list(ex.map(procesar_dia, lista))
    faltan = [d for d, r in zip(lista, partes) if r is None]
    partes = [r for r in partes if r is not None]
    if not partes:
        raise RuntimeError("Binance no tiene archivos para esas fechas")
    candidatas = np.vstack([p[0] for p in partes])
    candidatas = candidatas[np.argsort(candidatas[:, 0], kind="stable")]
    destino.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(
        destino,
        columnas=np.array(COLUMNAS),
        monedas=np.array(MONEDAS),
        candidatas=candidatas,
        precios=np.vstack([p[1] for p in partes]),
        dias=np.array([d for d in lista if d not in faltan]),
    )
    aviso(f"{len(partes)} días procesados, {len(faltan)} sin archivo, {len(candidatas)} operaciones candidatas → {destino}")
    return destino
