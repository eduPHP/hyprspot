"""Letras das músicas, do LRCLIB (lrclib.net): sincronizadas (LRC) quando houver, com cache em disco.

A Spotify não abre a API de letras dela; o LRCLIB é um acervo aberto e gratuito, sem chave.
Primeiro pede a faixa exata (nome, artista, álbum e duração); se não achar, busca pelo nome
limpo ("- Remastered 2011", "(feat. …)" saem) e escolhe a versão de duração mais próxima.
Uma letra sincronizada de outra versão sairia fora do tempo: nesse caso fica só o texto.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
import unicodedata
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from hyprspot import __version__
from hyprspot.model import Track

API = "https://lrclib.net/api"
USER_AGENT = f"hyprspot/{__version__} (https://github.com/eduPHP/hyprspot)"
SYNC_TOLERANCE_S = 4      # diferença de duração aceita para usar a sincronia
PLAIN_TOLERANCE_S = 45    # acima disso provavelmente é outra música com o mesmo nome
MISS_TTL_S = 3 * 86400    # "não achou" fica guardado 3 dias (o acervo cresce)
CACHE_MAX_FILES = 3000
ERR_OFFLINE = "Sem conexão com o LRCLIB"
ERR_GENERIC = "O LRCLIB não respondeu"


@dataclass(frozen=True)
class Lyrics:
    lines: tuple[tuple[int, str], ...] = ()  # sincronizadas: (ms, texto); texto "" = pausa
    plain: tuple[str, ...] = ()              # sem sincronia, uma linha por item
    instrumental: bool = False

    @property
    def synced(self) -> bool:
        return bool(self.lines)

    @property
    def found(self) -> bool:
        return bool(self.lines or self.plain or self.instrumental)


NONE = Lyrics()


# ---------------------------------------------------------------- funções puras
_TS = re.compile(r"\[(\d+):(\d{1,2})(?:[.:](\d{1,3}))?\]")
_OFFSET = re.compile(r"^\[offset:\s*([+-]?\d+)\]", re.I | re.M)


def parse_lrc(text: str | None) -> tuple[tuple[int, str], ...]:
    """LRC → [(ms, texto)] em ordem. Uma linha pode ter vários tempos; tags ([ar:], [by:]) somem."""
    if not text:
        return ()
    m = _OFFSET.search(text)
    offset = int(m.group(1)) if m else 0
    out: list[tuple[int, str]] = []
    for raw in text.splitlines():
        stamps, pos = [], 0
        while (t := _TS.match(raw, pos)) is not None:
            frac = t.group(3) or "0"
            ms = int(t.group(1)) * 60_000 + int(t.group(2)) * 1000 + int(frac.ljust(3, "0")[:3])
            stamps.append(max(0, ms - offset))  # offset positivo = letra adiantada
            pos = t.end()
        if not stamps:
            continue
        words = raw[pos:].strip()
        out.extend((ms, words) for ms in stamps)
    out.sort(key=lambda x: x[0])
    tidy: list[tuple[int, str]] = []
    for ms, words in out:
        if not words and tidy and not tidy[-1][1]:
            continue  # pausas em sequência viram uma só
        tidy.append((ms, words))
    return tuple(tidy)


def plain_lines(text: str | None) -> tuple[str, ...]:
    if not text:
        return ()
    lines = [ln.strip() for ln in text.strip().splitlines()]
    # no máximo uma linha vazia seguida (separa as estrofes)
    out: list[str] = []
    for ln in lines:
        if ln or (out and out[-1]):
            out.append(ln)
    return tuple(out)


def from_record(rec: dict | None, synced_ok: bool = True) -> Lyrics:
    """Um registro do LRCLIB → Lyrics. `synced_ok=False` fica só com o texto (versão de outra duração)."""
    if not isinstance(rec, dict):
        return NONE
    if rec.get("instrumental"):
        return Lyrics(instrumental=True)
    synced = parse_lrc(rec.get("syncedLyrics")) if synced_ok else ()
    if any(words for _ms, words in synced):
        return Lyrics(lines=synced)
    plain = plain_lines(rec.get("plainLyrics"))
    if not plain and rec.get("syncedLyrics"):
        plain = tuple(w for _ms, w in parse_lrc(rec.get("syncedLyrics")))
    return Lyrics(plain=plain) if any(plain) else NONE


_NOISE = re.compile(
    r"\s+-\s+.*\b(remaster(ed)?|live|ao vivo|mono|stereo|version|vers[aã]o|edit|mix|remix|demo|acoustic|"
    r"ac[uú]stic[ao]|single|radio|deluxe|bonus|instrumental|anniversary|from)\b.*$"
    r"|\s*[(\[](feat\.?|ft\.?|with|com|part\.?|participa[cç][aã]o)\b[^)\]]*[)\]]", re.I)


def clean_title(title: str) -> str:
    """'Song - Remastered 2011' / 'Song (feat. X)' → 'Song'."""
    t = _NOISE.sub("", title or "").strip()
    return t or (title or "").strip()


def primary_artist(artist: str) -> str:
    return (artist or "").split(", ")[0].strip()


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def get_url(t: Track) -> str | None:
    if not t.title or not t.artist or not t.duration_ms:
        return None
    q = {"track_name": t.title, "artist_name": primary_artist(t.artist),
         "duration": round(t.duration_ms / 1000)}
    if t.album:
        q["album_name"] = t.album
    return API + "/get?" + urllib.parse.urlencode(q)


def search_url(t: Track) -> str:
    return API + "/search?" + urllib.parse.urlencode(
        {"track_name": clean_title(t.title), "artist_name": primary_artist(t.artist)})


def pick(results: list | None, t: Track) -> Lyrics:
    """A melhor versão da busca: mesmo nome e artista, com letra; sincronia só se a duração bate."""
    want_title, want_artist = _norm(clean_title(t.title)), _norm(primary_artist(t.artist))
    dur = t.duration_ms / 1000 if t.duration_ms else None
    cands = []
    for rec in results or []:
        if not isinstance(rec, dict):
            continue
        if _norm(clean_title(rec.get("trackName") or "")) != want_title:
            continue
        if want_artist and want_artist not in _norm(rec.get("artistName") or ""):
            continue
        diff = abs(float(rec.get("duration") or 0) - dur) if dur else 0.0
        if dur and diff > PLAIN_TOLERANCE_S:
            continue
        has_text = bool(rec.get("syncedLyrics") or rec.get("plainLyrics"))
        if not has_text and not rec.get("instrumental"):
            continue
        synced = bool(rec.get("syncedLyrics")) and dur is not None and diff <= SYNC_TOLERANCE_S
        # preferência: sincronizada que bate > com texto (mais perto) > instrumental
        cands.append(((0 if synced else 1 if has_text else 2, diff), rec, synced))
    if not cands:
        return NONE
    _key, rec, synced = min(cands, key=lambda c: c[0])
    return from_record(rec, synced_ok=synced)


def current_index(lines: tuple[tuple[int, str], ...], pos_ms: int) -> int:
    """Índice da linha que está sendo cantada em `pos_ms` (-1 antes da primeira)."""
    lo, hi = 0, len(lines)
    while lo < hi:  # busca binária pela última linha com tempo <= pos
        mid = (lo + hi) // 2
        if lines[mid][0] <= pos_ms:
            lo = mid + 1
        else:
            hi = mid
    return lo - 1


# ---------------------------------------------------------------- cache
class LyricsCache:
    """Um JSON por faixa (URI do Spotify) em ~/.cache/hyprspot/lyrics."""

    def __init__(self, root: Path, max_files: int = CACHE_MAX_FILES):
        self.root = Path(root)
        self.max_files = max_files

    def path_for(self, uri: str) -> Path:
        return self.root / (hashlib.sha1(uri.encode()).hexdigest() + ".json")

    def get(self, uri: str, now: float | None = None) -> Lyrics | None:
        """Lyrics guardada (NONE = já sabemos que não tem), ou None se precisa buscar."""
        try:
            d = json.loads(self.path_for(uri).read_text())
        except (OSError, ValueError):
            return None
        if not isinstance(d, dict):
            return None
        lyr = Lyrics(lines=tuple((int(ms), str(w)) for ms, w in d.get("lines") or []),
                     plain=tuple(str(x) for x in d.get("plain") or []),
                     instrumental=bool(d.get("instrumental")))
        if not lyr.found and (now or time.time()) - float(d.get("ts") or 0) > MISS_TTL_S:
            return None
        return lyr

    def put(self, uri: str, lyr: Lyrics, now: float | None = None) -> None:
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            p = self.path_for(uri)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps({"uri": uri, "lines": [list(x) for x in lyr.lines], "plain": list(lyr.plain),
                                       "instrumental": lyr.instrumental, "ts": now or time.time()},
                                      ensure_ascii=False))
            tmp.replace(p)
        except OSError:
            return
        self.evict()

    def evict(self) -> int:
        try:
            files = sorted(self.root.glob("*.json"), key=lambda f: f.stat().st_mtime)
        except OSError:
            return 0
        extra = files[:max(0, len(files) - self.max_files)]
        for f in extra:
            f.unlink(missing_ok=True)
        return len(extra)


# ---------------------------------------------------------------- cliente
# o mesmo transporte da Web API: (method, url, headers, body, cb(status, headers, raw, error))
Transport = Callable[[str, str, dict, bytes | None, Callable[[int, dict, bytes, str | None], None]], None]
Done = Callable[[Lyrics | None, str | None], None]  # (letra, erro); NONE = não tem


def _json(raw: bytes):
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return None


class LyricsClient:
    def __init__(self, transport: Transport, cache: LyricsCache):
        self._transport = transport
        self.cache = cache

    def _get(self, url: str, cb: Callable[[int, object, str | None], None]) -> None:
        def done(status, _h, raw, error):
            if error:
                cb(0, None, ERR_OFFLINE)
            elif status in (200, 404):
                cb(status, _json(raw), None)
            else:
                cb(status, None, ERR_GENERIC)

        self._transport("GET", url, {"User-Agent": USER_AGENT, "Accept": "application/json"}, None, done)

    def fetch(self, t: Track, cb: Done) -> None:
        hit = self.cache.get(t.uri)
        if hit is not None:
            cb(hit, None)
            return

        def finish(lyr: Lyrics) -> None:
            self.cache.put(t.uri, lyr)
            cb(lyr, None)

        def searched(status, data, err):
            if err:
                cb(None, err)
                return
            finish(pick(data if isinstance(data, list) else [], t))

        def exact(status, data, err):
            if err:
                cb(None, err)
                return
            lyr = from_record(data) if status == 200 else NONE
            if lyr.found:
                finish(lyr)
            else:
                self._get(search_url(t), searched)

        url = get_url(t)
        if url:
            self._get(url, exact)
        else:
            self._get(search_url(t), searched)
