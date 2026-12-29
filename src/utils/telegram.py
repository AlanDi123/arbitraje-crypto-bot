"""Avisos por Telegram. Si falla, el bot sigue operando."""

from __future__ import annotations

import asyncio

import aiohttp

from .logger import obtener


class Telegram:
    API = "https://api.telegram.org"

    def __init__(self, token: str = "", chat: str = ""):
        self.token, self.chat = token, chat
        self._tareas: set[asyncio.Task] = set()

    @property
    def activo(self) -> bool:
        return bool(self.token and self.chat)

    def avisar(self, texto: str) -> None:
        """Envía sin hacer esperar al motor."""
        if not self.activo:
            return
        t = asyncio.get_running_loop().create_task(self.enviar(texto))
        self._tareas.add(t)
        t.add_done_callback(self._tareas.discard)

    async def enviar(self, texto: str) -> bool:
        if not self.activo:
            return False
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10), trust_env=True) as s:
                async with s.post(
                    f"{self.API}/bot{self.token}/sendMessage", json={"chat_id": self.chat, "text": texto[:4000]}
                ) as r:
                    if r.status != 200:
                        obtener().warning("Telegram respondió %s: %s", r.status, (await r.text())[:200])
                    return r.status == 200
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            obtener().warning("No se pudo avisar por Telegram: %s", type(e).__name__)
            return False

    async def cerrar(self) -> None:
        if self._tareas:
            await asyncio.wait(self._tareas, timeout=10)
