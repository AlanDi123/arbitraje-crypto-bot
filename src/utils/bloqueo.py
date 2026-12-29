"""Impide que dos copias del bot administren el mismo dinero."""

from __future__ import annotations

from pathlib import Path

from .config import ErrorDeConfiguracion

try:
    import fcntl

    def _tomar(f) -> None:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)

except ImportError:  # Windows
    import msvcrt

    def _tomar(f) -> None:
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)


class UnaSolaInstancia:
    """El sistema libera el bloqueo solo si el proceso muere."""

    def __init__(self, ruta: Path):
        self.ruta = ruta

    def __enter__(self):
        self.ruta.parent.mkdir(parents=True, exist_ok=True)
        self._f = open(self.ruta, "a+")
        try:
            _tomar(self._f)
        except OSError:
            self._f.close()
            raise ErrorDeConfiguracion("Ya hay otra copia del bot corriendo en este modo") from None
        return self

    def __exit__(self, *_):
        self._f.close()
