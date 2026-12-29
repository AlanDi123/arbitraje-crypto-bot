"""Registro del bot: siempre a archivo; a consola sólo si no hay panel."""

from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

NOMBRE = "arbitraje"


class OcultarSecretos(logging.Filter):
    """Evita que una credencial termine escrita en el registro."""

    def __init__(self, secretos: list[str]):
        super().__init__()
        self.secretos = [s for s in secretos if len(s) >= 6]

    def filter(self, record: logging.LogRecord) -> bool:
        texto = record.getMessage()
        if record.exc_info:
            texto += "\n" + logging.Formatter().formatException(record.exc_info)
        for s in self.secretos:
            texto = texto.replace(s, "***")
        record.msg, record.args, record.exc_info, record.exc_text = texto, (), None, None
        return True


def configurar(archivo: Path, nivel: str = "INFO", consola: bool = True, secretos: list[str] | None = None) -> logging.Logger:
    log = logging.getLogger(NOMBRE)
    for h in list(log.handlers):
        log.removeHandler(h)
        h.close()
    log.setLevel(getattr(logging, nivel, logging.INFO))
    log.propagate = False
    archivo.parent.mkdir(parents=True, exist_ok=True)
    salidas: list[logging.Handler] = [RotatingFileHandler(archivo, maxBytes=5_000_000, backupCount=3, encoding="utf-8")]
    if consola:
        salidas.append(logging.StreamHandler(sys.stdout))
    for h in salidas:
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S"))
        h.addFilter(OcultarSecretos(secretos or []))
        log.addHandler(h)
    return log


def obtener() -> logging.Logger:
    return logging.getLogger(NOMBRE)
