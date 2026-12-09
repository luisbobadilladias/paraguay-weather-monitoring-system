"""DMH Paraguay (meteorologia.gov.py) avisos and special bulletins. Best-effort HTML scrape.

As of Dec 2026 the WordPress pages render the current bulletin as labelled text, e.g.

    Detalle de Aviso Meteorologico
    Fenómeno esperado: Lluvias intensas con tormentas ...
    Fecha: 09/12/2026
    Hora de emisión: 06:44:27 H.O.P
    Zona de cobertura: ...
    Departamentos afectados: Concepción, Pte. Hayes, ...

and /boletin-especial/ uses "Evento meteorológico previsto:" / "Comentario:". If the markup
changes, `parse_page` raises and the runner counts it as a source failure.
"""

from __future__ import annotations

import hashlib
import html
import re
from dataclasses import dataclass

import httpx

from weatheralert.config import Config
from weatheralert.sources import http_get

# Heading that starts the bulletin block, per page type.
_HEADINGS = ("Detalle de Aviso Meteorologico", "Boletines Meteorológicos Especiales")
_FOOTER = "Inicio"
_LABELS = (
    "Fenómeno esperado",
    "Evento meteorológico previsto",
    "Fecha",
    "Hora de emisión",
    "Zona de cobertura",
    "Departamentos afectados",
    "Comentario",
)


@dataclass(frozen=True)
class Bulletin:
    url: str
    kind: str  # "aviso" | "boletin"
    phenomenon: str
    date: str
    issued: str
    text: str  # whole bulletin block, normalised whitespace
    mentions_home: bool

    @property
    def id(self) -> str:
        return hashlib.sha1(f"{self.url}|{self.text}".encode()).hexdigest()[:12]


@dataclass
class DmhReading:
    bulletins: list[Bulletin]

    @property
    def relevant(self) -> list[Bulletin]:
        return [b for b in self.bulletins if b.mentions_home]

    def summary(self) -> str:
        if not self.bulletins:
            return "no bulletins on page"
        return " | ".join(
            f"{b.kind} {b.date} {b.issued}: {b.phenomenon[:60]}"
            f"{' [AFECTA ZONA]' if b.mentions_home else ''}"
            for b in self.bulletins
        )


def _visible_lines(page: str) -> list[str]:
    page = re.sub(r"(?is)<!--.*?-->", " ", page)
    page = re.sub(r"(?is)<(script|style|noscript|head)[^>]*>.*?</\1>", " ", page)
    text = html.unescape(re.sub(r"<[^>]+>", "\n", page))
    return [ln.strip() for ln in text.splitlines() if ln.strip()]


def _field(block: str, label: str) -> str:
    others = "|".join(re.escape(lb) for lb in _LABELS if lb != label)
    m = re.search(rf"{re.escape(label)}:\s*(.+?)(?=\s(?:{others}):|$)", block)
    return m.group(1).strip() if m else ""


def _time_only(value: str) -> str:
    m = re.search(r"\d{1,2}:\d{2}(?::\d{2})?", value)
    return m.group(0) if m else value[:20]


def parse_page(page: str, url: str, keywords: list[str]) -> list[Bulletin]:
    lines = _visible_lines(page)
    starts = [i for i, ln in enumerate(lines) if ln in _HEADINGS]
    if not starts:
        raise ValueError(f"DMH page layout not recognised (no bulletin heading) at {url}")
    start = starts[-1]  # the <title> may repeat the heading; the content one is last
    end = next((i for i in range(start + 1, len(lines)) if lines[i] == _FOOTER), len(lines))
    block_lines = lines[start + 1 : end]
    if not block_lines:
        return []
    block = re.sub(r"\s+", " ", " ".join(block_lines))
    if not any(f"{lb}:" in block for lb in _LABELS):
        return []  # heading present but no bulletin (e.g. "sin avisos vigentes")

    phenomenon = _field(block, "Fenómeno esperado") or _field(block, "Evento meteorológico previsto")
    kind = "aviso" if "Aviso" in lines[start] else "boletin"
    low = block.lower()
    mentions = any(re.search(rf"\b{re.escape(k.lower())}\b", low) for k in keywords)
    return [
        Bulletin(
            url=url,
            kind=kind,
            phenomenon=phenomenon,
            date=_field(block, "Fecha"),
            issued=_time_only(_field(block, "Hora de emisión")),
            text=block[:2000],
            mentions_home=mentions,
        )
    ]


def fetch(cfg: Config, client: httpx.Client) -> DmhReading:
    bulletins: list[Bulletin] = []
    errors: list[str] = []
    for url in cfg.dmh.urls:
        try:
            resp = http_get(client, url, follow_redirects=True)
            bulletins.extend(parse_page(resp.text, url, cfg.dmh.keywords))
        except Exception as exc:  # noqa: BLE001 - scrape is best-effort per page
            errors.append(f"{url}: {exc}")
    if errors and not bulletins:
        raise RuntimeError("; ".join(errors))
    return DmhReading(bulletins=bulletins)
