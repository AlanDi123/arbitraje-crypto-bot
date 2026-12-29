"""Configuración: se lee de .env y de las variables de entorno."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values

from ..arbitrage.pricing import Cotizacion

RAIZ = Path(__file__).resolve().parents[2]
VERDADERO = {"1", "true", "si", "sí", "yes", "on"}
FALSO = {"0", "false", "no", "off"}


class ErrorDeConfiguracion(ValueError):
    """La configuración no permite arrancar; el mensaje dice cómo corregirla."""


@dataclass
class Config:
    modo: str = "simulado"
    capital: float = 100.0
    margen: float = 0.012
    cotizaciones: list[Cotizacion] = field(default_factory=list)
    pesos: dict[str, float] = field(default_factory=dict)
    tope_cotizacion: float = 250.0
    comision: float = 0.001
    intervalo: float = 1.5
    latencia: float = 0.5
    tolerancia_cobertura: float = 0.003
    perdida_diaria: float = 0.03
    perdida_total: float = 0.10
    api_key: str = ""
    api_secret: str = ""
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

        cotizaciones, pesos = [], {}
        for parte in texto("COTIZACIONES", "ETH_COMPRA").split(","):
            nombre, _, peso = parte.partition(":")
            try:
                c, p = Cotizacion.desde(nombre), float(peso or 1)
            except ValueError as e:
                raise ErrorDeConfiguracion(f"COTIZACIONES: {e}") from None
            if p <= 0 or c.nombre in pesos:
                raise ErrorDeConfiguracion(f"COTIZACIONES: {parte!r} repetida o con peso inválido")
            cotizaciones.append(c)
            pesos[c.nombre] = p

        modo = texto("MODO", "simulado").lower()
        if modo not in ("simulado", "real"):
            raise ErrorDeConfiguracion(f"MODO={modo!r} debe ser simulado o real")
        log_archivo = Path(texto("LOG_FILE", "data/logs/arbitrage_bot.log"))
        return cls(
            modo=modo,
            capital=numero("INITIAL_CAPITAL_USDT", 100, 0.01, 1e9),
            margen=numero("MIN_PROFIT_PERCENT", 1.2, 0.05, 20) / 100,
            cotizaciones=cotizaciones,
            pesos=pesos,
            tope_cotizacion=numero("MAX_POR_COTIZACION_USDT", 250, 1, 1e9),
            comision=numero("COMISION_PERCENT", 0.1, 0, 2) / 100,
            intervalo=numero("INTERVALO_SEGUNDOS", 1.5, 0.5, 60),
            latencia=numero("LATENCIA_SIMULADA_SEGUNDOS", 0.5, 0, 30),
            tolerancia_cobertura=numero("TOLERANCIA_COBERTURA_PERCENT", 0.3, 0.01, 5) / 100,
            perdida_diaria=numero("PERDIDA_MAX_DIARIA_PERCENT", 3, 0.1, 100) / 100,
            perdida_total=numero("STOP_LOSS_PERCENT", 10, 0.1, 100) / 100,
            api_key=texto("BINANCE_API_KEY"),
            api_secret=texto("BINANCE_API_SECRET"),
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
        """Sólo hacen falta para operar con dinero real o verificar la cuenta."""
        if not (self.api_key and self.api_secret):
            raise ErrorDeConfiguracion("Faltan BINANCE_API_KEY y BINANCE_API_SECRET en el archivo .env")

    @property
    def archivo_parar(self) -> Path:
        return self.datos / "PARAR"
