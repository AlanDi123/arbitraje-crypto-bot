"""Configuración: se lee de .env y de las variables de entorno."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values

RAIZ = Path(__file__).resolve().parents[2]
VERDADERO = {"1", "true", "si", "sí", "yes", "on"}
FALSO = {"0", "false", "no", "off"}


# nombre de cada red en Binance y en Ripio
REDES = {"BSC": "bsc", "MATIC": "polygon", "TRX": "tron", "CELO": "celo", "AVAXC": "avalanche"}


class ErrorDeConfiguracion(ValueError):
    """La configuración no permite arrancar; el mensaje dice cómo corregirla."""


def cvu_valido(cvu: str) -> bool:
    """Comprueba los dos dígitos verificadores: un número mal copiado no pasa."""
    if not re.fullmatch(r"\d{22}", cvu):
        return False
    verificador = lambda n, pesos: (10 - sum(int(d) * p for d, p in zip(n, pesos)) % 10) % 10  # noqa: E731
    return verificador(cvu[:7], (7, 1, 3, 9, 7, 1, 3)) == int(cvu[7]) and verificador(cvu[8:21], (3, 9, 7, 1) * 3 + (3,)) == int(cvu[21])


@dataclass
class Config:
    modo: str = "simulado"
    capital: float = 100.0
    margen: float = 0.002
    tope_ciclo: float = 500.0
    paciencia: float = 360.0  # minutos que espera un comprador en Ripio
    espera_parcial: float = 120.0  # minutos desde la primera venta hasta mover lo ya vendido
    intervalo: float = 5.0
    tolerancia: float = 0.002  # cuánto más que la mejor punta acepta pagar al recomprar
    red: str = "BSC"
    # sólo para simular: en modo real las comisiones y los límites se leen de las cuentas
    comision: float = 0.001
    ripio_maker: float = 0.0025
    ripio_taker: float = 0.005
    retiro_usdt: float = 0.01
    retiro_pesos: float = 0.0
    minutos_usdt: float = 6.0
    minutos_pesos: float = 5.0
    retiros_por_dia: int = 5
    retiros_por_mes: int = 30
    pesos_por_ano: float = 3_000_000.0
    participacion: float = 0.3
    perdida_diaria: float = 0.03
    perdida_total: float = 0.10
    api_key: str = ""
    api_secret: str = ""
    cvu: str = ""
    ripio_key: str = ""
    ripio_secret: str = ""
    telegram_token: str = ""
    telegram_chat: str = ""
    noticias: bool = True
    noticias_pausan: bool = True
    noticias_intervalo: float = 300.0
    noticias_fuentes: list[str] = field(default_factory=lambda: ["infobae", "clarin", "pagina12"])
    log_nivel: str = "INFO"
    log_archivo: Path = RAIZ / "data" / "logs" / "arbitrage_bot.log"
    datos: Path = RAIZ / "data"

    @classmethod
    def cargar(cls, archivo: str | Path = ".env", entorno: dict[str, str] | None = None) -> "Config":
        """Las variables de entorno tienen prioridad sobre el archivo."""
        ruta = Path(archivo)
        if not ruta.is_absolute():
            ruta = RAIZ / ruta
        valores = {k: v for k, v in dotenv_values(ruta).items() if v is not None} if ruta.exists() else {}
        valores.update(os.environ if entorno is None else entorno)

        def texto(clave: str, defecto: str = "") -> str:
            v = (valores.get(clave) or "").strip()
            # los ejemplos de .env.example ("tu_api_key…") no son credenciales
            return defecto if not v or v.lower().startswith("tu_") else v

        def numero(clave: str, defecto: float, minimo: float, maximo: float) -> float:
            v = texto(clave)
            if not v:
                return defecto
            try:
                n = float(v.replace(",", "."))
            except ValueError:
                raise ErrorDeConfiguracion(f"{clave}={v!r} no es un número") from None
            if not minimo <= n <= maximo:
                raise ErrorDeConfiguracion(f"{clave}={v} está fuera de rango ({minimo:g} a {maximo:g})")
            return n

        def logico(clave: str, defecto: bool) -> bool:
            v = texto(clave).lower()
            if not v:
                return defecto
            if v not in VERDADERO | FALSO:
                raise ErrorDeConfiguracion(f"{clave}={v!r} debe ser si o no")
            return v in VERDADERO

        modo = texto("MODO", "simulado").lower()
        if modo not in ("simulado", "real"):
            raise ErrorDeConfiguracion(f"MODO={modo!r} debe ser simulado o real")
        red = texto("RED", "BSC").upper()
        if red not in REDES:
            raise ErrorDeConfiguracion(f"RED={red!r} debe ser una de: {', '.join(REDES)}")
        cvu = re.sub(r"[\s-]", "", texto("BINANCE_CVU"))
        if cvu and not cvu_valido(cvu):
            raise ErrorDeConfiguracion("BINANCE_CVU no es un CVU válido: deben ser los 22 números que muestra Binance al depositar pesos")
        log_archivo = Path(texto("LOG_FILE", "data/logs/arbitrage_bot.log"))
        return cls(
            modo=modo,
            capital=numero("INITIAL_CAPITAL_USDT", 100, 0.01, 1e9),
            margen=numero("MIN_PROFIT_PERCENT", 0.2, 0.01, 20) / 100,
            tope_ciclo=numero("MAX_POR_CICLO_USDT", 500, 1, 1e9),
            retiros_por_dia=int(numero("RETIROS_POR_DIA", 5, 1, 1000)),
            retiros_por_mes=int(numero("RETIROS_POR_MES", 30, 1, 30000)),
            pesos_por_ano=numero("RETIRO_ANUAL_PESOS", 3_000_000, 0, 1e12) or float("inf"),
            paciencia=numero("PACIENCIA_MINUTOS", 360, 5, 10080),
            espera_parcial=numero("ESPERA_PARCIAL_MINUTOS", 120, 0, 10080),
            intervalo=numero("INTERVALO_SEGUNDOS", 5, 3, 300),
            tolerancia=numero("TOLERANCIA_COMPRA_PERCENT", 0.2, 0.01, 5) / 100,
            red=red,
            comision=numero("COMISION_PERCENT", 0.1, 0, 2) / 100,
            ripio_maker=numero("RIPIO_MAKER_PERCENT", 0.25, 0, 5) / 100,
            ripio_taker=numero("RIPIO_TAKER_PERCENT", 0.5, 0, 5) / 100,
            retiro_usdt=numero("RETIRO_USDT", 0.01, 0, 100),
            retiro_pesos=numero("RETIRO_PESOS_PERCENT", 0, 0, 10) / 100,
            minutos_usdt=numero("MINUTOS_ENVIO_USDT", 6, 0, 1440),
            minutos_pesos=numero("MINUTOS_ENVIO_PESOS", 5, 0, 1440),
            participacion=numero("PARTICIPACION_PERCENT", 30, 1, 100) / 100,
            perdida_diaria=numero("PERDIDA_MAX_DIARIA_PERCENT", 3, 0.1, 100) / 100,
            perdida_total=numero("STOP_LOSS_PERCENT", 10, 0.1, 100) / 100,
            api_key=texto("BINANCE_API_KEY"),
            api_secret=texto("BINANCE_API_SECRET"),
            cvu=cvu,
            ripio_key=texto("RIPIO_API_KEY"),
            ripio_secret=texto("RIPIO_SECRET_KEY"),
            telegram_token=texto("TELEGRAM_BOT_TOKEN"),
            telegram_chat=texto("TELEGRAM_CHAT_ID"),
            noticias=logico("NOTICIAS", True),
            noticias_pausan=logico("NOTICIAS_PAUSAN", True),
            noticias_intervalo=numero("NEWS_CHECK_INTERVAL_SECONDS", 300, 30, 86400),
            noticias_fuentes=[f.strip().lower() for f in texto("NEWS_SOURCES", "infobae,clarin,pagina12").split(",") if f.strip()],
            log_nivel=texto("LOG_LEVEL", "INFO").upper(),
            log_archivo=log_archivo if log_archivo.is_absolute() else RAIZ / log_archivo,
        )

    def exigir_credenciales(self) -> None:
        """Sólo hacen falta para operar con dinero real o verificar las cuentas."""
        datos = {"BINANCE_API_KEY": self.api_key, "BINANCE_API_SECRET": self.api_secret, "BINANCE_CVU": self.cvu,
                 "RIPIO_API_KEY": self.ripio_key, "RIPIO_SECRET_KEY": self.ripio_secret}  # fmt: skip
        faltan = [k for k, v in datos.items() if not v]
        if faltan:
            raise ErrorDeConfiguracion(f"Faltan en el archivo .env: {', '.join(faltan)}")

    @property
    def archivo_parar(self) -> Path:
        return self.datos / "PARAR"
