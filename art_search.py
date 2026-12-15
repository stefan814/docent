"""Find art: search open-access museum collections and send a work to the Frame.

server.py mounts it with one
call to ``build_router``; everything else lives here and in find.html.

Most answers come from a local catalogue of museum paintings (art_catalogue.py),
so browsing is instant and doesn't lean on anyone's servers. The Art Institute of
Chicago and Cleveland Museum of Art are searched live as well, which adds prints
and lesser-known works; Wikidata is asked only about artists the catalogue lacks.
None of them needs a key, and each can fail without taking the others down.
"""

from __future__ import annotations

import asyncio
import html
import io
import logging
import re
import time
import unicodedata
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import APIRouter, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from PIL import Image, ImageCms, ImageOps

import art_catalogue

log = logging.getLogger("docent.find")

UA = {"User-Agent": "DocentArtSearch/1.0 (self-hosted Docent art manager) httpx"}
WD = "https://www.wikidata.org/w/api.php"
COMMONS = "https://commons.wikimedia.org/w/api.php"
AIC = "https://api.artic.edu/api/v1/artworks"
CMA = "https://openaccess-api.clevelandart.org/api/artworks/"

FRAME = (3840, 2160)
MIN_WIDTH = 1600            # narrower than this looks soft on a 4K screen
MAX_DOWNLOAD = 80 * 1024 * 1024
CACHE_SECONDS = 6 * 3600
MAT = (232, 228, 218)       # warm off-white around a work shown whole

ARTISTS = {
    "Claude Monet": "Q296", "Vincent van Gogh": "Q5582", "Pierre-Auguste Renoir": "Q39931",
    "Paul Cézanne": "Q35548", "J. M. W. Turner": "Q159758", "Johannes Vermeer": "Q41264",
    "Rembrandt": "Q5598", "Caspar David Friedrich": "Q104884", "Gustav Klimt": "Q34661",
    "Camille Pissarro": "Q134741", "Alfred Sisley": "Q175130", "Georges Seurat": "Q34013",
    "Paul Gauguin": "Q37693", "Edgar Degas": "Q46373", "Mary Cassatt": "Q173223",
    "Berthe Morisot": "Q105320", "John Singer Sargent": "Q155626", "Winslow Homer": "Q344838",
    "Albert Bierstadt": "Q77132", "Frederic Edwin Church": "Q366212", "Thomas Cole": "Q334001",
    "Katsushika Hokusai": "Q5586", "Utagawa Hiroshige": "Q200798", "Canaletto": "Q182664",
    "Sandro Botticelli": "Q5669", "Raphael": "Q5597", "Titian": "Q47551", "Caravaggio": "Q42207",
    "Jacob van Ruisdael": "Q213612", "Pieter Bruegel the Elder": "Q43270", "Jan Steen": "Q205863",
    "John Constable": "Q159297", "Eugène Delacroix": "Q33477", "Francisco Goya": "Q5432",
    "Édouard Manet": "Q40599", "Gustave Caillebotte": "Q295144", "Wassily Kandinsky": "Q61064",
    "Paul Klee": "Q44007", "Piet Mondrian": "Q151803", "Henri Rousseau": "Q156386",
    "Edvard Munch": "Q41406", "Vilhelm Hammershøi": "Q380706", "Ivan Aivazovsky": "Q181568",
    "Paul Signac": "Q151573", "Franz Marc": "Q44054", "Camille Corot": "Q148475",
    "Egon Schiele": "Q44032", "Artemisia Gentileschi": "Q212657", "Rachel Ruysch": "Q234385",
    "Kazimir Malevich": "Q130777", "Ivan Shishkin": "Q193064", "Jean-François Millet": "Q148458",
    "Odilon Redon": "Q154349", "Peter Paul Rubens": "Q5599", "Leonardo da Vinci": "Q762",
    "Hilma af Klint": "Q436267", "Claude Lorrain": "Q214074", "August Macke": "Q33981",
    "George Inness": "Q704868", "Childe Hassam": "Q737635",
}

# A painting's own "movement" is rarely filled in on Wikidata, so a style is
# mostly its leading painters. "word" is what the museums' own search is given.
STYLES = {
    "impressionism": ("Impressionism", "Impressionism", ["Claude Monet", "Pierre-Auguste Renoir", "Camille Pissarro",
        "Alfred Sisley", "Berthe Morisot", "Mary Cassatt", "Edgar Degas", "Gustave Caillebotte", "Childe Hassam"]),
    "post-impressionism": ("Post-Impressionism", "Post-Impressionism", ["Vincent van Gogh", "Paul Cézanne",
        "Paul Gauguin", "Georges Seurat", "Paul Signac", "Henri Rousseau"]),
    "romanticism": ("Romanticism", "Romanticism", ["Caspar David Friedrich", "J. M. W. Turner", "Eugène Delacroix",
        "John Constable", "Ivan Aivazovsky", "Francisco Goya"]),
    "hudson-river": ("Hudson River School", "Hudson River School", ["Thomas Cole", "Frederic Edwin Church",
        "Albert Bierstadt", "George Inness"]),
    "dutch-golden-age": ("Dutch Golden Age", "Dutch", ["Johannes Vermeer", "Rembrandt", "Jacob van Ruisdael",
        "Jan Steen", "Rachel Ruysch"]),
    "renaissance": ("Renaissance", "Renaissance", ["Leonardo da Vinci", "Raphael", "Sandro Botticelli", "Titian",
        "Pieter Bruegel the Elder"]),
    "baroque": ("Baroque", "Baroque", ["Caravaggio", "Peter Paul Rubens", "Artemisia Gentileschi", "Claude Lorrain",
        "Rembrandt"]),
    "realism": ("Realism", "Realism", ["Jean-François Millet", "Camille Corot", "Winslow Homer", "Ivan Shishkin",
        "Édouard Manet", "John Singer Sargent"]),
    "symbolism": ("Symbolism & Art Nouveau", "Symbolism", ["Gustav Klimt", "Odilon Redon", "Edvard Munch",
        "Vilhelm Hammershøi"]),
    "expressionism": ("Expressionism", "Expressionism", ["Edvard Munch", "Franz Marc", "August Macke", "Egon Schiele"]),
    "abstract": ("Abstract", "Abstract", ["Wassily Kandinsky", "Piet Mondrian", "Paul Klee", "Hilma af Klint",
        "Kazimir Malevich"]),
    "ukiyo-e": ("Japanese prints", "ukiyo-e", ["Katsushika Hokusai", "Utagawa Hiroshige"]),
}

MUSEUMS = {  # id: (name, Wikidata id, own search)
    "aic": ("Art Institute of Chicago", "Q239303", "aic"),
    "cma": ("Cleveland Museum of Art", "Q657415", "cma"),
    "met": ("The Met, New York", "Q160236", None),
    "orsay": ("Musée d'Orsay, Paris", "Q23402", None),
    "louvre": ("Louvre, Paris", "Q3044768", None),
    "rijks": ("Rijksmuseum, Amsterdam", "Q190804", None),
    "vangogh": ("Van Gogh Museum, Amsterdam", "Q224124", None),
    "mauritshuis": ("Mauritshuis, The Hague", "Q221092", None),
    "ng-london": ("National Gallery, London", "Q180788", None),
    "tate": ("Tate, London", "Q430682", None),
    "nga": ("National Gallery of Art, Washington", "Q214867", None),
    "boston": ("Museum of Fine Arts, Boston", "Q49133", None),
    "philadelphia": ("Philadelphia Museum of Art", "Q510324", None),
    "getty": ("Getty, Los Angeles", "Q731126", None),
    "prado": ("Prado, Madrid", "Q160112", None),
    "uffizi": ("Uffizi, Florence", "Q51252", None),
    "khm": ("Kunsthistorisches Museum, Vienna", "Q95569", None),
    "belvedere": ("Belvedere, Vienna", "Q303139", None),
    "pinakothek": ("Alte Pinakothek, Munich", "Q154568", None),
    "smk": ("National Gallery of Denmark", "Q671384", None),
    "nationalmuseum": ("Nationalmuseum, Stockholm", "Q842858", None),
    "hermitage": ("Hermitage, Saint Petersburg", "Q132783", None),
    "tretyakov": ("Tretyakov Gallery, Moscow", "Q183334", None),
}

ERAS = {
    "1400s": ("1400s", 1400, 1499), "1500s": ("1500s", 1500, 1599), "1600s": ("1600s", 1600, 1699),
    "1700s": ("1700s", 1700, 1799), "1800-1849": ("Early 1800s", 1800, 1849),
    "1850-1899": ("Late 1800s", 1850, 1899), "1900-1949": ("Early 1900s", 1900, 1949),
}

_QID = re.compile(r"^Q\d{1,12}$")
_TAG = re.compile(r"<[^>]+>")
_PAINTER = re.compile(r"painter|artist|printmaker|draughts|draftsman|illustrator|engraver", re.I)
_cache: dict[str, tuple[float, object]] = {}
_names: dict[str, str] = {v: k for k, v in ARTISTS.items()}
_wiki_gate = asyncio.Semaphore(2)   # Wikimedia asks clients not to burst
_client: httpx.AsyncClient | None = None


def _http() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(headers=UA, timeout=20, follow_redirects=True)
    return _client


async def _json(url: str, params: dict | None = None, *, wiki: bool = False) -> dict:
    async def once():
        return await _http().get(url, params=params)
    for attempt in range(3):
        if wiki:
            async with _wiki_gate:
                r = await once()
        else:
            r = await once()
        if r.status_code in (429, 503) and attempt < 2:
            try:
                wait = float(r.headers.get("retry-after", "2"))
            except ValueError:
                wait = 2.0
            if wait > 10:
                break
            await asyncio.sleep(max(1.0, wait))
            continue
        break
    r.raise_for_status()
    return r.json()


def _cached(key: str):
    hit = _cache.get(key)
    return hit[1] if hit and time.time() - hit[0] < CACHE_SECONDS else None


def _remember(key: str, value) -> None:
    if len(_cache) > 800:
        for k in sorted(_cache, key=lambda k: _cache[k][0])[:300]:
            _cache.pop(k, None)
    _cache[key] = (time.time(), value)


def _clean(s, limit: int = 200) -> str:
    s = html.unescape(_TAG.sub("", str(s or "")))
    return re.sub(r"[\x00-\x1f\x7f\s]+", " ", s).strip()[:limit]


def _fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    return re.sub(r"[^a-z0-9 ]+", "", "".join(c for c in s if not unicodedata.combining(c)).lower()).strip()


def _work(key, title, artist, year, museum, w, h, thumb, preview, page) -> dict:
    return {"key": key, "title": _clean(title) or "Untitled", "artist": _clean(artist), "year": _clean(year, 60),
            "museum": _clean(museum), "width": int(w or 0), "height": int(h or 0),
            "thumb": thumb, "preview": preview, "page": page}


# --- Wikidata + Commons ---

def _claims(entity: dict, prop: str) -> list:
    # An item can carry several values; "preferred" ones come first.
    out = []
    for c in entity.get("claims", {}).get(prop, []):
        if c.get("rank") == "deprecated":
            continue
        v = c.get("mainsnak", {}).get("datavalue", {}).get("value")
        if v is not None:
            out.append((c.get("rank") != "preferred", v))
    return [v for _, v in sorted(out, key=lambda x: x[0])]


def _label(entity: dict) -> str:
    labels = entity.get("labels", {})
    for lang in ("en", "mul", "fr", "nl", "de", "it", "es", "da", "sv"):
        if lang in labels:
            return labels[lang]["value"]
    return next((x["value"] for x in labels.values()), "")


def _year_of(entity: dict) -> tuple[int | None, str]:
    for v in _claims(entity, "P571"):
        m = re.match(r"([+-]\d+)-", v.get("time", ""))
        if not m:
            continue
        y, precision = int(m[1]), v.get("precision", 9)
        if precision >= 9:
            return y, str(y)
        if precision == 8:
            return y, f"{y // 10 * 10}s"
        if precision == 7:
            return y, f"{(y - 1) // 100 + 1}th century"
    return None, ""


async def _entities(ids: list[str], props: str) -> dict:
    ids = [i for i in ids if _QID.match(i)]
    out: dict = {}
    for i in range(0, len(ids), 50):
        d = await _json(WD, {"action": "wbgetentities", "ids": "|".join(ids[i:i + 50]), "props": props,
                             "format": "json"}, wiki=True)
        out.update(d.get("entities", {}))
    return out


async def _wikidata_works(ids: list[str], *, era=None) -> list[dict]:
    ents = await _entities(ids, "labels|claims")
    picked = []
    for qid in ids:
        e = ents.get(qid) or {}
        images = [v for v in _claims(e, "P18") if isinstance(v, str)]
        year, year_text = _year_of(e)
        if not images or (era and (year is None or not era[0] <= year <= era[1])):
            continue
        ref = lambda p: next((v["id"] for v in _claims(e, p) if isinstance(v, dict) and "id" in v), "")
        picked.append((qid, _label(e), images[0], year_text, ref("P170"), ref("P195")))
    if not picked:
        return []
    need = {q for p in picked for q in p[4:6] if q and q not in _names}
    if need:
        for q, e in (await _entities(sorted(need), "labels")).items():
            _names[q] = _label(e)
    files: dict = {}
    titles = [f"File:{p[2]}" for p in picked]
    for i in range(0, len(titles), 50):
        d = await _json(COMMONS, {"action": "query", "titles": "|".join(titles[i:i + 50]), "prop": "imageinfo",
                                  "iiprop": "url|size|mime", "iiurlwidth": 500, "format": "json",
                                  "formatversion": 2}, wiki=True)
        back = {n["to"]: n["from"] for n in d.get("query", {}).get("normalized", [])}
        for page in d.get("query", {}).get("pages", []):
            if page.get("imageinfo"):
                files[back.get(page["title"], page["title"])] = page["imageinfo"][0]
                files[page["title"]] = page["imageinfo"][0]
    out = []
    for qid, title, image, year_text, creator, museum in picked:
        f = files.get(f"File:{image}")
        if not f or not str(f.get("mime", "")).startswith("image/") or "svg" in f["mime"] \
                or f.get("size", 0) > art_catalogue.BIGGEST:
            continue
        path = "https://commons.wikimedia.org/wiki/Special:FilePath/" + quote(image.replace(" ", "_"))
        out.append(_work(f"wd:{qid}", title, _names.get(creator, ""), year_text, _names.get(museum, ""),
                         f["width"], f["height"], f.get("thumburl") or f["url"], path + "?width=1280",
                         f"https://www.wikidata.org/wiki/{qid}") | {"_image": path, "_wide": f["width"]})
    return out


async def _search_wikidata(s: dict) -> list[dict]:
    kind = "P31=Q11060274" if s["prints"] else "P31=Q3305213"
    terms = [f"haswbstatement:{kind}", "haswbstatement:P18"]
    if s["artist_id"]:
        terms.append(f"haswbstatement:P170={s['artist_id']}")
    elif s["style"]:
        terms.append("haswbstatement:" + "|".join(f"P170={ARTISTS[a]}" for a in STYLES[s["style"]][2]))
    if s["museum"]:
        terms.append(f"haswbstatement:P195={MUSEUMS[s['museum']][1]}")
    if s["text"]:
        terms.append(s["text"])
    # Dates can't be searched on Wikidata, so an era reads further down the list.
    pages = 4 if s["era"] else 1
    start = s["page"] * 50 * pages
    d = await _json(WD, {"action": "query", "list": "search", "srsearch": " ".join(terms), "srlimit": 50 * pages,
                         "sroffset": start, "srinfo": "", "srprop": "", "format": "json"}, wiki=True)
    ids = [x["title"] for x in d.get("query", {}).get("search", [])]
    return await _wikidata_works(ids, era=s["era"])


async def _find_artist(q: str) -> tuple[str, str] | None:
    """The painter someone means by ``q`` ("van gogh"), or None for other text."""
    words = set(_fold(q).split())
    if not words:
        return None
    for name, qid in ARTISTS.items():
        if words <= set(_fold(name).split()) and any(len(w) > 3 for w in words):
            return name, qid
    if len(words) < 2:      # one other word is more likely a subject ("winter")
        return None
    if art_catalogue.ready():
        known = await asyncio.to_thread(art_catalogue.find_artist, q)
        if known:
            return known
    key = "artist:" + _fold(q)
    hit = _cached(key)
    if hit is None:
        d = await _json(WD, {"action": "wbsearchentities", "search": q, "language": "en", "type": "item", "limit": 7,
                             "format": "json"}, wiki=True)
        hit = ()
        for x in d.get("search", []):
            label = x.get("label", "")
            described = x.get("description", "")
            if _PAINTER.search(described) and not re.search(r"\bby\b", described) and words <= set(_fold(label).split()):
                hit = (label, x["id"])
                break
        _remember(key, hit)
    return hit or None


# --- The local catalogue ---

# How Wikidata words each style, matched against the movements of the painter.
STYLE_WORDS = {
    "impressionism": ["Impressionism"], "post-impressionism": ["Post-Impressionism", "Pointillism", "Neo-Impressionism", "Nabis"],
    "romanticism": ["Romanticism"], "hudson-river": ["Hudson River", "Luminism"],
    "dutch-golden-age": ["Dutch Golden Age", "Dutch School"], "renaissance": ["Renaissance"], "baroque": ["Baroque"],
    "realism": ["Realism", "Barbizon", "Peredvizhniki"], "symbolism": ["Symbolism", "Art Nouveau", "Vienna Secession"],
    "expressionism": ["Expressionism", "Der Blaue Reiter", "Die Br\u00fccke"],
    "abstract": ["Abstract", "De Stijl", "Suprematism", "Cubism"], "ukiyo-e": ["ukiyo-e"],
}


def _catalogue_work(r) -> dict:
    path = "https://commons.wikimedia.org/wiki/Special:FilePath/" + quote(r["image"].replace(" ", "_"))
    return _work(f"wd:{r['qid']}", r["title"], r["artist"], r["year_text"], r["museum"], r["width"], r["height"],
                 r["thumb"], path + "?width=1280", f"https://www.wikidata.org/wiki/{r['qid']}"
                 ) | {"_image": path, "_wide": r["width"]}


PER_PAGE = 40


async def _search_catalogue(s: dict) -> list[dict]:
    if s["prints"] or not art_catalogue.ready():
        return []
    style = s["style"]
    rows = await asyncio.to_thread(
        art_catalogue.search, text=s["text"], artist_id=s["artist_id"],
        museum_id=MUSEUMS[s["museum"]][1] if s["museum"] else "",
        style_words=[w for w in STYLE_WORDS[style] if w] if style else (),
        style_artists=[ARTISTS[a] for a in STYLES[style][2]] if style else (),
        era=s["era"], wide=s["wide"], min_width=MIN_WIDTH, limit=PER_PAGE, offset=s["page"] * PER_PAGE)
    return [_catalogue_work(r) for r in rows]


# --- Museums with their own search ---

_AIC_FIELDS = "id,title,artist_title,date_display,date_start,image_id,thumbnail,is_public_domain"


def _aic_work(a: dict) -> dict | None:
    t = a.get("thumbnail") or {}
    if not a.get("image_id") or not a.get("is_public_domain"):
        return None
    base = f"https://www.artic.edu/iiif/2/{a['image_id']}/full/"
    return _work(f"aic:{a['id']}", a.get("title"), a.get("artist_title"), a.get("date_display"),
                 MUSEUMS["aic"][0], t.get("width"), t.get("height"), f"/api/find/image/{a['image_id']}/400",
                 f"/api/find/image/{a['image_id']}/843", f"https://www.artic.edu/artworks/{a['id']}"
                 ) | {"_image": base, "_wide": int(t.get("width") or 0)}


async def _search_aic(s: dict) -> list[dict]:
    must = [{"term": {"is_public_domain": True}}, {"exists": {"field": "image_id"}},
            {"terms": {"artwork_type_id": [18] if s["prints"] else [1]}}]
    if s["artist"]:
        must.append({"match": {"artist_title": {"query": s["artist"], "operator": "and"}}})
    if s["style"]:
        names = STYLES[s["style"]][2]
        must.append({"bool": {"should": [{"match_phrase": {"style_titles": STYLES[s["style"]][1]}}]
                              + [{"match_phrase": {"artist_title": n}} for n in names], "minimum_should_match": 1}})
    if s["era"]:
        must.append({"range": {"date_start": {"gte": s["era"][0], "lte": s["era"][1]}}})
    if s["text"]:
        must.append({"multi_match": {"query": s["text"], "type": "cross_fields", "operator": "and", "fields": [
            "title^3", "artist_title^3", "style_titles", "term_titles", "subject_titles"]}})
    body = {"query": {"bool": {"must": must}}, "fields": _AIC_FIELDS.split(","), "limit": 30, "page": s["page"] + 1}
    r = await _http().post(AIC + "/search", json=body)
    r.raise_for_status()
    return [w for w in map(_aic_work, r.json().get("data", [])) if w]


def _cma_work(a: dict) -> dict | None:
    img = a.get("images") or {}
    best = img.get("print") or img.get("web")
    if not best or a.get("share_license_status") != "CC0":
        return None
    web = img.get("web") or best
    who = ((a.get("creators") or [{}])[0].get("description") or "").split(" (")[0]
    return _work(f"cma:{a['id']}", a.get("title"), who, a.get("creation_date"), MUSEUMS["cma"][0],
                 best.get("width"), best.get("height"), web["url"], web["url"], a.get("url")
                 ) | {"_image": best["url"], "_wide": int(best.get("width") or 0)}


async def _search_cma(s: dict) -> list[dict]:
    p = {"has_image": 1, "cc0": "", "type": "Print" if s["prints"] else "Painting", "limit": 30, "skip": s["page"] * 30,
         "fields": "id,title,creation_date,images,share_license_status,creators,url"}
    if s["artist"]:
        p["artists"] = s["artist"]
    if s["text"]:
        p["q"] = s["text"]
    if s["era"]:
        p |= {"created_after": s["era"][0] - 1, "created_before": s["era"][1] + 1}
    return [w for w in map(_cma_work, (await _json(CMA, p)).get("data", [])) if w]


SOURCES = {"catalogue": _search_catalogue, "wikidata": _search_wikidata, "aic": _search_aic, "cma": _search_cma}
SOURCE_NAMES = {"catalogue": "Catalogue", "wikidata": "Wikidata", "aic": MUSEUMS["aic"][0], "cma": MUSEUMS["cma"][0]}


async def _lookup(key: str) -> dict | None:
    """One work by its key, so a picture's address never comes from the browser."""
    source, _, ident = key.partition(":")
    if source == "wd" and _QID.match(ident):
        row = await asyncio.to_thread(art_catalogue.get, ident)
        if row and row["width"]:
            return _catalogue_work(row)
        works = await _wikidata_works([ident])
        return works[0] if works else None
    if not ident.isdigit():
        return None
    if source == "aic":
        return _aic_work((await _json(f"{AIC}/{ident}", {"fields": _AIC_FIELDS})).get("data") or {})
    if source == "cma":
        return _cma_work((await _json(f"{CMA}{ident}")).get("data") or {})
    return None


def _merge(found: dict[str, list[dict]], wide: bool) -> list[dict]:
    """Deal the sources out together: two from the catalogue for each one elsewhere."""
    seen, lists = set(), {}
    for source, works in found.items():
        keep = []
        for w in works:
            if w["_wide"] and w["_wide"] < MIN_WIDTH:
                continue
            if wide and w["width"] and w["height"] and not 1.2 <= w["width"] / w["height"] <= 3:
                continue
            same = (_fold(w["title"]), (_fold(w["artist"]).split() or [""])[-1], "".join(re.findall(r"\d{4}", w["year"])[:1]))
            if same in seen:
                continue
            seen.add(same)
            keep.append(w)
        lists[source] = keep
    out = []
    while any(lists.values()):
        for source in list(lists):
            take = 2 if source in ("catalogue", "wikidata") else 1
            out += lists[source][:take]
            lists[source] = lists[source][take:]
    return out


def _public(w: dict) -> dict:
    return {k: v for k, v in w.items() if not k.startswith("_")}


async def _download(w: dict) -> bytes:
    if w["key"].startswith("aic:"):
        wide = w["_wide"] or 843
        urls = [f"{w['_image']}{n},/0/default.jpg" for n in (3000, 1686, 843) if n <= wide] or [w["_image"] + "full/0/default.jpg"]
    elif w["key"].startswith("wd:"):
        urls = ([w["_image"] + "?width=3840"] if w["_wide"] > 3840 else [w["_image"]]) + [w["preview"]]
    else:
        urls = [w["_image"]]
    last: Exception | None = None
    for url in urls:
        try:
            async with _http().stream("GET", url, timeout=90) as r:
                r.raise_for_status()
                buf = bytearray()
                async for chunk in r.aiter_bytes():
                    buf += chunk
                    if len(buf) > MAX_DOWNLOAD:
                        raise ValueError("picture is too large")
                return bytes(buf)
        except (httpx.HTTPError, ValueError) as e:
            log.info("Download failed for %s: %r", w["key"], e)
            last = e
    raise last or ValueError("no picture")


def _compose(data: bytes, fit: str) -> bytes:
    """The 4K JPEG the Frame gets: filling the screen, or whole on a plain mat."""
    img = Image.open(io.BytesIO(data))
    img.draft("RGB", (FRAME[0] * 2, FRAME[1] * 2))
    img = ImageOps.exif_transpose(img)
    icc = img.info.get("icc_profile")
    if icc:
        try:
            img = ImageCms.profileToProfile(img, ImageCms.ImageCmsProfile(io.BytesIO(icc)),
                                            ImageCms.createProfile("sRGB"), outputMode="RGB")
        except (ImageCms.PyCMSError, OSError, ValueError):
            pass
    img = img.convert("RGB")
    if fit == "fill":
        out = ImageOps.fit(img, FRAME, Image.LANCZOS, centering=(0.5, 0.42))
    else:
        box = (round(FRAME[0] * 0.92), round(FRAME[1] * 0.88))
        pic = ImageOps.contain(img, box, Image.LANCZOS)
        out = Image.new("RGB", FRAME, MAT)
        out.paste(pic, ((FRAME[0] - pic.width) // 2, (FRAME[1] - pic.height) // 2))
    buf = io.BytesIO()
    out.save(buf, format="JPEG", quality=93)
    return buf.getvalue()


def build_router(*, cache_dir, upload, select, load_meta, save_meta, meta_lock, current_ids) -> APIRouter:
    router = APIRouter()
    sending = asyncio.Lock()
    pictures = asyncio.Semaphore(6)

    @router.get("/find")
    async def page():
        return FileResponse(Path(__file__).parent / "find.html", headers={"Cache-Control": "no-cache"})

    @router.get("/api/find/image/{image_id}/{width}")
    async def image(image_id: str, width: int):
        """Chicago's pictures, which can't be embedded straight from its site."""
        if not re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", image_id) or width not in (400, 843):
            raise HTTPException(404, "No such picture")
        file = cache_dir / f"{image_id}-{width}.jpg"
        if not file.exists():
            async with pictures:
                try:
                    r = await _http().get(f"https://www.artic.edu/iiif/2/{image_id}/full/{width},/0/default.jpg")
                    r.raise_for_status()
                except httpx.HTTPError:
                    raise HTTPException(502, "The museum didn't send the picture")
            if not r.headers.get("content-type", "").startswith("image/jpeg"):
                raise HTTPException(502, "The museum didn't send a picture")
            cache_dir.mkdir(parents=True, exist_ok=True)
            part = file.with_suffix(f".{time.monotonic_ns()}.part")
            part.write_bytes(r.content)
            part.replace(file)
        return FileResponse(file, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=2592000"})

    @router.get("/api/find/options")
    async def options():
        return {
            "artists": list(dict.fromkeys([*ARTISTS, *(art_catalogue.artists() if art_catalogue.ready() else [])])),
            "styles": [{"id": k, "name": v[0]} for k, v in STYLES.items()],
            "museums": [{"id": k, "name": v[0]} for k, v in sorted(MUSEUMS.items(), key=lambda x: x[1][0])],
            "eras": [{"id": k, "name": v[0]} for k, v in ERAS.items()],
        }

    @router.get("/api/find")
    async def find(q: str = Query("", max_length=120), museum: str = "", style: str = "", era: str = "",
                   kind: str = "paintings", wide: bool = True, page: int = Query(0, ge=0, le=40)):
        if (museum and museum not in MUSEUMS) or (style and style not in STYLES) or (era and era not in ERAS):
            raise HTTPException(400, "Unknown filter")
        if kind not in ("paintings", "prints"):
            raise HTTPException(400, "kind must be paintings or prints")
        # Search operators ("haswbstatement:", quotes, "-") aren't for people here.
        q = re.sub(r"[^\w\s'.,&-]", " ", q).strip(" -")
        q = re.sub(r"\s-+", " ", re.sub(r"\s+", " ", q))
        key = f"find:{_fold(q)}|{museum}|{style}|{era}|{kind}|{wide}|{page}"
        hit = _cached(key)
        if hit:
            return hit
        problems = []
        artist = None
        if q:
            try:
                artist = await _find_artist(q)
            except (httpx.HTTPError, ValueError) as e:
                log.info("Artist lookup failed: %r", e)
        s = {"text": "" if artist else q, "artist": artist[0] if artist else "", "artist_id": artist[1] if artist else "",
             "museum": museum, "style": style, "era": ERAS[era][1:] if era else None,
             "prints": kind == "prints" or style == "ukiyo-e", "page": page, "wide": wide}
        own = MUSEUMS[museum][2] if museum else None
        use = ["catalogue"]
        if own or not museum:
            # Cleveland has no field for style, so it would answer with anything.
            use += [n for n in ([own] if own else ["aic", "cma"]) if not (n == "cma" and style)]
        results = await asyncio.gather(*(asyncio.wait_for(SOURCES[n](s), 25) for n in use), return_exceptions=True)
        found = {}
        for name, r in zip(use, results):
            if isinstance(r, BaseException):
                log.warning("Art search: %s failed: %r", name, r)
                problems.append(SOURCE_NAMES[name])
            else:
                found[name] = r
        # An artist the catalogue doesn't cover: ask Wikidata directly, once.
        thin = len(found.get("catalogue", [])) < 6 and page == 0
        if thin and (s["artist_id"] not in ("", *ARTISTS.values()) or not art_catalogue.ready()):
            try:
                found["wikidata"] = await asyncio.wait_for(_search_wikidata(s), 20)
            except (httpx.HTTPError, ValueError, asyncio.TimeoutError) as e:
                log.info("Wikidata search failed: %r", e)
        if not found:
            raise HTTPException(502, "None of the museums answered. Try again in a minute.")
        works = _merge(found, wide)
        out = {"items": [_public(w) for w in works], "artist": s["artist"], "problems": problems,
               "more": any(len(r) >= (PER_PAGE if n == "catalogue" else 25) for n, r in found.items())}
        for w in works:
            _remember("work:" + w["key"], w)
        if not problems:
            _remember(key, out)
        return out

    @router.post("/api/find/send")
    async def send(body: dict):
        key, fit, show = body.get("key"), body.get("fit", "whole"), body.get("show", True)
        if not isinstance(key, str) or not re.fullmatch(r"(wd:Q|aic:|cma:)\d{1,12}", key):
            raise HTTPException(400, "Unknown artwork")
        if fit not in ("fill", "whole") or not isinstance(show, bool):
            raise HTTPException(400, "Invalid options")
        async with sending:     # one at a time: the Frame handles uploads singly
            have = current_ids()
            for cid, m in load_meta()["artwork"].items():
                if cid in have and (m.get("found") or {}) == {"key": key, "fit": fit}:
                    if show:
                        try:
                            await select({"content_id": cid})
                        except HTTPException as e:
                            if e.status_code == 422:    # gone from the TV: send it again
                                continue
                            raise
                    return {"ok": True, "content_id": cid, "shown": show, "already": True}
            try:
                work = _cached("work:" + key) or await _lookup(key)
                if not work:
                    raise HTTPException(404, "That work is no longer available")
                data = await _download(work)
                picture = await asyncio.to_thread(_compose, data, fit)
            except (httpx.HTTPError, ValueError, OSError, Image.DecompressionBombError) as e:
                log.warning("Could not fetch %s: %r", key, e)
                raise HTTPException(502, "The museum didn't send the picture. Try again, or pick another.")
            name = work["title"] + (f" - {work['artist']}" if work["artist"] else "")
            up = await upload(file=UploadFile(io.BytesIO(picture), filename="found.jpg"), matte="none",
                              filename=name[:200], crop_box="", analyze=False, defer_analyze=True)
            cid = up["content_id"]
            async with meta_lock:
                meta = load_meta()
                entry = meta["artwork"].setdefault(cid, {})
                entry["title"] = work["title"]
                entry["found"] = {"key": key, "fit": fit}
                about = {"title": work["title"], "artist": work["artist"], "year": work["year"],
                         "description": work["museum"]}
                entry["user_meta"] = {k: v for k, v in about.items() if v}
                save_meta(meta)
            if show:
                try:
                    await select({"content_id": cid})
                except HTTPException as e:
                    return {"ok": True, "content_id": cid, "shown": False, "problem": e.detail}
            return {"ok": True, "content_id": cid, "shown": show}

    return router
