import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.utils.config import Config  # noqa: E402

_dormir = asyncio.sleep


@pytest.fixture
def sin_esperas(monkeypatch):
    """Las esperas no demoran las pruebas."""

    async def rapido(segundos=0, *a, **k):
        await _dormir(0)

    monkeypatch.setattr(asyncio, "sleep", rapido)


@pytest.fixture
def cfg(tmp_path):
    c = Config.cargar("no-existe.env", entorno={})
    c.datos, c.log_archivo = tmp_path, tmp_path / "bot.log"
    c.latencia, c.api_key, c.api_secret = 0.0, "clave-de-prueba", "secreto-de-prueba"
    return c
