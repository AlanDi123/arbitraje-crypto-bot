"""Noticias argentinas: avisa y, si varias fuentes coinciden, frena un rato.

Para operar hay que tener pesos, así que lo que importa es una noticia fuerte
contra el peso. Se exige que la den al menos dos medios distintos, y la pausa
vence sola.
"""

from __future__ import annotations

import asyncio
import calendar
import re
import time
import unicodedata
from dataclasses import dataclass

import aiohttp
import feedparser

from ..utils.logger import obtener

FUENTES = {
    "infobae": "https://www.infobae.com/arc/outboundfeeds/rss/category/economia/",
    "clarin": "https://www.clarin.com/rss/economia/",
    "pagina12": "https://www.pagina12.com.ar/arc/outboundfeeds/rss/",
}
CONTRA_EL_PESO = (
    "devaluacion", "devalua", "devaluar", "corralito", "default", "cesacion de pagos", "salto del dolar", "salta el dolar",
    "se dispara el dolar", "dolar se dispara", "corrida cambiaria", "feriado cambiario", "suspension de pagos",
)  # fmt: skip
NEGACIONES = ("descarta", "descarto", "niega", "nego", "no habra", "evitar", "evito", "aleja")
VIGENCIA = 30 * 60


def normalizar(texto: str) -> str:
    """Minúsculas y sin tildes: «Devaluación» y «DEVALUACION» son lo mismo."""
    sin = unicodedata.normalize("NFD", texto.lower())
    return " ".join("".join(ch for ch in sin if unicodedata.category(ch) != "Mn").split())


def es_alarma(titulo: str) -> bool:
    t = normalizar(titulo)
    if any(n in t for n in NEGACIONES):
        return False
    return any(re.search(rf"\b{re.escape(k)}\b", t) for k in CONTRA_EL_PESO)


@dataclass(frozen=True)
class Noticia:
    fuente: str
    titulo: str
    url: str
    ts: float
    alarma: bool


class Noticias:
    def __init__(self, fuentes: list[str], pausan: bool, intervalo: float, reloj=time.time, avisar=lambda t: None):
        self.fuentes = {f: FUENTES[f] for f in fuentes if f in FUENTES}
        self.pausan, self.intervalo, self.reloj, self.avisar = pausan, intervalo, reloj, avisar
        self.ultimas: list[Noticia] = []
        self._vistas: set[str] = set()

    def incorporar(self, fuente: str, contenido: bytes | str) -> int:
        """Agrega las noticias nuevas de un RSS; devuelve cuántas eran nuevas."""
        nuevas, ahora = 0, self.reloj()
        for e in feedparser.parse(contenido).entries:
            clave = e.get("link") or e.get("title", "")
            fecha = e.get("published_parsed") or e.get("updated_parsed")
            if not clave or clave in self._vistas or not fecha:
                continue
            self._vistas.add(clave)
            titulo = e.get("title", "").strip()
            # feedparser entrega la fecha en UTC; una fecha futura se toma como «recién»
            self.ultimas.append(Noticia(fuente, titulo, e.get("link", ""), min(calendar.timegm(fecha), ahora), es_alarma(titulo)))
            nuevas += 1
        self.ultimas = sorted(self.ultimas, key=lambda n: -n.ts)[:200]
        return nuevas

    def pausa(self) -> str:
        """Motivo de la pausa, o cadena vacía si se puede operar."""
        if not self.pausan:
            return ""
        recientes = [n for n in self.ultimas if n.alarma and self.reloj() - n.ts < VIGENCIA]
        if len({n.fuente for n in recientes}) < 2:
            return ""
        return f"Noticia fuerte contra el peso: {recientes[0].titulo[:90]}"

    async def actualizar(self) -> None:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15), trust_env=True) as s:
            for fuente, url in self.fuentes.items():
                try:
                    async with s.get(url) as r:
                        r.raise_for_status()
                        self.incorporar(fuente, await r.read())
                except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                    obtener().warning("No pude leer noticias de %s: %s", fuente, type(e).__name__)

    async def correr(self) -> None:
        previa = ""
        while True:
            await self.actualizar()
            motivo = self.pausa()
            if motivo and motivo != previa:
                self.avisar(f"📰 {motivo}. Dejo de cotizar 30 minutos.")
            previa = motivo
            await asyncio.sleep(self.intervalo)
