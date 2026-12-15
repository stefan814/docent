"""A local catalogue of museum paintings, so Find art answers instantly.

Build or refresh it (slow on purpose, safe to stop and restart):

    .venv/bin/python art_catalogue.py build

Titles, artists, dates, museums, subjects and styles come from Wikidata (CC0);
picture sizes from Wikimedia Commons. It lives in catalogue.sqlite in Docent's
data folder. Searching works while it is still being built.
"""

from __future__ import annotations

import os
import re
import sqlite3
import sys
import time
from pathlib import Path
from urllib.parse import unquote

UA = {"User-Agent": "DocentArtSearch/1.0 (self-hosted Docent art manager) httpx"}
SPARQL = "https://query.wikidata.org/sparql"
COMMONS = "https://commons.wikimedia.org/w/api.php"
BIGGEST = 400_000_000   # bytes; above this Wikimedia may refuse to make smaller copies

SCHEMA = """
CREATE TABLE IF NOT EXISTS work(
  qid TEXT PRIMARY KEY, title TEXT, image TEXT, fame INTEGER DEFAULT 0,
  artist_id TEXT, artist TEXT, museum_ids TEXT DEFAULT '', museum TEXT,
  year INTEGER, year_text TEXT DEFAULT '', tags TEXT DEFAULT '', styles TEXT DEFAULT '',
  width INTEGER, height INTEGER, thumb TEXT);
CREATE INDEX IF NOT EXISTS work_artist ON work(artist_id);
CREATE INDEX IF NOT EXISTS work_fame ON work(fame DESC);
CREATE TABLE IF NOT EXISTS done(step TEXT PRIMARY KEY);
CREATE VIRTUAL TABLE IF NOT EXISTS words USING fts5(qid UNINDEXED, title, artist, museum, tags, styles,
  tokenize="unicode61 remove_diacritics 2");
"""


def path() -> Path:
    return Path(os.environ.get("DOCENT_DATA_DIR", "") or Path(__file__).parent) / "catalogue.sqlite"


def connect() -> sqlite3.Connection:
    db = sqlite3.connect(path(), timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    return db


# --- Search ---

def ready() -> bool:
    if not path().exists():
        return False
    db = connect()
    try:
        return db.execute("SELECT 1 FROM words LIMIT 1").fetchone() is not None
    except sqlite3.OperationalError:
        return False
    finally:
        db.close()


def search(*, text="", artist_id="", museum_id="", style_words=(), style_artists=(), era=None, wide=True,
           min_width=1600, limit=60, offset=0) -> list[sqlite3.Row]:
    where, args = ["w.width >= ?"], [min_width]
    join, order = "", "w.fame DESC, w.width DESC"
    if wide:
        where.append("w.width >= 1.2 * w.height AND w.width <= 3.0 * w.height")
    tokens = re.findall(r"\w+", text)
    if tokens:
        join = "JOIN words ON words.qid = w.qid"
        where.append("words MATCH ?")
        args.append(" ".join(f'"{t}"*' if len(t) > 2 else f'"{t}"' for t in tokens))
        # A word in the title counts most, then fame breaks near-ties.
        order = "bm25(words, 0, 6, 5, 1, 4, 1) - min(w.fame, 40) * 0.15"
    if artist_id:
        where.append("w.artist_id = ?")
        args.append(artist_id)
    if museum_id:
        where.append("(' ' || w.museum_ids || ' ') LIKE ?")
        args.append(f"% {museum_id} %")
    if style_words or style_artists:
        parts = ["w.styles LIKE ?"] * len(style_words)
        args += [f"%{s}%" for s in style_words]
        if style_artists:
            parts.append(f"w.artist_id IN ({','.join('?' * len(style_artists))})")
            args += list(style_artists)
        where.append("(" + " OR ".join(parts) + ")")
    if era:
        where.append("w.year BETWEEN ? AND ?")
        args += list(era)
    db = connect()
    try:
        return db.execute(f"SELECT w.* FROM work w {join} WHERE {' AND '.join(where)} ORDER BY {order} LIMIT ? OFFSET ?",
                          [*args, limit, offset]).fetchall()
    finally:
        db.close()


def get(qid: str) -> sqlite3.Row | None:
    if not path().exists():
        return None
    db = connect()
    try:
        return db.execute("SELECT * FROM work WHERE qid = ? AND width IS NOT NULL", [qid]).fetchone()
    finally:
        db.close()


def find_artist(name: str) -> tuple[str, str] | None:
    """The best-known artist whose name has every word of ``name``."""
    tokens = re.findall(r"\w+", name)
    if not tokens:
        return None
    db = connect()
    try:
        r = db.execute("""SELECT w.artist, w.artist_id FROM words JOIN work w ON w.qid = words.qid
          WHERE words MATCH ? AND w.artist_id != '' GROUP BY w.artist_id ORDER BY SUM(w.fame) + COUNT(*) DESC LIMIT 1""",
                       ["artist : (" + " AND ".join(f'"{t}"' for t in tokens) + ")"]).fetchone()
        return (r[0], r[1]) if r else None
    finally:
        db.close()


def artists(min_works: int = 8) -> list[str]:
    """Names for the search box's suggestions, most-collected first."""
    db = connect()
    try:
        return [r[0] for r in db.execute(
            "SELECT artist FROM work WHERE width >= 1600 AND artist != '' GROUP BY artist_id HAVING COUNT(*) >= ? "
            "ORDER BY SUM(fame) DESC LIMIT 600", [min_works])]
    finally:
        db.close()


# --- Build ---

def _build() -> None:
    import httpx

    import art_search as A

    client = httpx.Client(headers=UA, timeout=90, follow_redirects=True)
    path().parent.mkdir(parents=True, exist_ok=True)
    db = connect()
    db.executescript(SCHEMA)

    def ask(url, pause, tries=8, **kw):
        for attempt in range(tries):
            try:
                r = client.post(url, **kw) if "data" in kw else client.get(url, **kw)
                if r.status_code == 200:
                    time.sleep(pause)
                    return r.json()
                wait = r.headers.get("retry-after", "")
                wait = float(wait) if wait.isdigit() else 15 * (attempt + 1)
                print(f"  {r.status_code}, waiting {wait:.0f}s", flush=True)
            except (httpx.HTTPError, ValueError) as e:
                wait = 15 * (attempt + 1)
                print(f"  {e!r}, waiting {wait:.0f}s", flush=True)
            time.sleep(min(wait, 180) + 1)
        raise RuntimeError("gave up")

    def sparql(q, tries=8):
        rows = ask(SPARQL, 2, tries, params={"query": q, "format": "json"})["results"]["bindings"]
        return [{k: v["value"] for k, v in r.items()} for r in rows]

    def qid(uri):
        m = re.search(r"/entity/(Q\d+)$", uri or "")
        return m[1] if m else ""

    def step(name, fn):
        if db.execute("SELECT 1 FROM done WHERE step = ?", [name]).fetchone():
            return
        n = fn()
        db.execute("INSERT OR REPLACE INTO done VALUES(?)", [name])
        db.commit()
        print(f"{time.strftime('%T')} {name}: {n}", flush=True)

    def works(which):
        rows = sparql(f"""SELECT ?p ?img ?n ?c ?cl ?m ?ml ?d ?pr ?l WHERE {{ {which}
          ?p wdt:P31 wd:Q3305213; wdt:P18 ?img; wikibase:sitelinks ?n.
          OPTIONAL{{?p wdt:P170 ?c. OPTIONAL{{?c rdfs:label ?cl FILTER(LANG(?cl)="en")}}}}
          OPTIONAL{{?p wdt:P195 ?m. OPTIONAL{{?m rdfs:label ?ml FILTER(LANG(?ml)="en")}}}}
          OPTIONAL{{?p p:P571/psv:P571 [wikibase:timeValue ?d; wikibase:timePrecision ?pr]}}
          OPTIONAL{{?p rdfs:label ?l FILTER(LANG(?l)="en")}} }}""")
        found: dict = {}
        for r in rows:
            q = qid(r.get("p"))
            if not q:
                continue
            w = found.setdefault(q, {"title": r.get("l", ""), "image": unquote(r["img"].rsplit("/", 1)[-1]),
                                     "fame": int(r["n"]), "aid": qid(r.get("c")), "artist": r.get("cl", ""),
                                     "m": {}, "year": None, "text": ""})
            if qid(r.get("m")):
                w["m"][qid(r["m"])] = r.get("ml", "")
            m = re.match(r"(-?\d+)-", r.get("d", ""))
            if m and w["year"] is None:
                y, pr = int(m[1]), int(r.get("pr", 9))
                w["year"] = y
                w["text"] = str(y) if pr >= 9 else f"{y // 10 * 10}s" if pr == 8 else \
                    f"{(y - 1) // 100 + 1}th century" if pr == 7 else ""
        known = {v[1]: v[0] for v in A.MUSEUMS.values()}
        for q, w in found.items():
            museum = next((known[i] for i in w["m"] if i in known), next(iter(w["m"].values()), ""))
            db.execute("""INSERT INTO work(qid,title,image,fame,artist_id,artist,museum_ids,museum,year,year_text)
              VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(qid) DO UPDATE SET title=excluded.title, image=excluded.image,
              fame=excluded.fame, museum_ids=excluded.museum_ids, museum=excluded.museum""",
                       [q, w["title"], w["image"], w["fame"], w["aid"], w["artist"], " ".join(w["m"]), museum,
                        w["year"], w["text"]])
        return len(found)

    def subjects():
        """What each painting shows, a few hundred at a time: whole museums are too much for one query."""
        ids = [r[0] for r in db.execute("SELECT qid FROM work WHERE tags = '' AND width >= 1600 ORDER BY fame DESC")]
        todo = [ids[i:i + 400] for i in range(0, len(ids), 400)]
        n = 0
        while todo:
            batch = todo.pop(0)
            tags: dict = {}
            try:
                for r in sparql("SELECT DISTINCT ?p ?x WHERE { VALUES ?p {" + " ".join("wd:" + x for x in batch)
                                + '} ?p wdt:P180|wdt:P136 ?t. ?t rdfs:label ?x FILTER(LANG(?x)="en") }', tries=2):
                    tags.setdefault(qid(r["p"]), set()).add(r["x"])
            except RuntimeError:
                if len(batch) > 20:     # cut off or timed out: try smaller pieces
                    size = len(batch) // 4
                    todo[:0] = [batch[i:i + size] for i in range(0, len(batch), size)]
                continue
            for q, x in tags.items():
                db.execute("UPDATE work SET tags = ? WHERE qid = ?", [", ".join(sorted(x))[:600], q])
            db.commit()
            n += len(tags)
        return n

    def styles():
        ids = [r[0] for r in db.execute("SELECT DISTINCT artist_id FROM work WHERE artist_id != ''")]
        n = 0
        for i in range(0, len(ids), 250):
            got: dict = {}
            for r in sparql("SELECT ?c ?x WHERE { VALUES ?c {" + " ".join("wd:" + x for x in ids[i:i + 250])
                            + '} ?c wdt:P135 ?t. ?t rdfs:label ?x FILTER(LANG(?x)="en") }'):
                got.setdefault(qid(r["c"]), set()).add(r["x"])
            for c, s in got.items():
                db.execute("UPDATE work SET styles = ? WHERE artist_id = ?", [", ".join(sorted(s)), c])
            n += len(got)
        return n

    def names():
        """Fill gaps: some names carry only a language-neutral label, not an English one."""
        n = 0
        for col, ids in (("artist", "artist_id"), ("title", "qid")):
            missing = [r[0] for r in db.execute(f"SELECT DISTINCT {ids} FROM work WHERE coalesce({col},'')='' AND {ids}!=''")]
            for i in range(0, len(missing), 300):
                best: dict = {}
                for r in sparql("SELECT ?i ?x (LANG(?x) AS ?g) WHERE { VALUES ?i {" + " ".join("wd:" + x for x in missing[i:i + 300])
                                + '} ?i rdfs:label ?x FILTER(LANG(?x) IN ("mul","fr","de","nl","es","it")) }'):
                    if r["g"] == "mul" or qid(r["i"]) not in best:
                        best[qid(r["i"])] = r["x"]
                for q, x in best.items():
                    db.execute(f"UPDATE work SET {col} = ? WHERE {ids} = ?", [x, q])
                n += len(best)
        db.execute("UPDATE work SET title = 'Untitled' WHERE coalesce(title,'') = ''")
        return n

    def index():
        db.execute("DELETE FROM words")
        db.execute("INSERT INTO words SELECT qid, title, artist, museum, tags, styles FROM work")
        return db.execute("SELECT COUNT(*) FROM words").fetchone()[0]

    def another_scan(q, ratio):
        """Wikimedia can't resize its few biggest files, so use another scan of the same painting."""
        d = ask(COMMONS, 1.5, params={
            "action": "query", "generator": "search", "gsrnamespace": 6, "gsrlimit": 50,
            "gsrsearch": f"haswbstatement:P6243={q}", "prop": "imageinfo", "iiprop": "url|size|mime", "iiurlwidth": 500,
            "format": "json", "formatversion": 2})
        fits = [(p["title"], f) for p in d.get("query", {}).get("pages", []) for f in p.get("imageinfo", [])
                if f.get("mime") == "image/jpeg" and f["size"] < BIGGEST and f["height"]
                and abs(f["width"] / f["height"] / ratio - 1) < 0.04]      # the whole painting, not a detail
        return max(fits, key=lambda x: x[1]["width"], default=(None, {}))

    def sizes():
        n = 0
        while True:
            rows = db.execute("SELECT qid, image FROM work WHERE width IS NULL ORDER BY fame DESC LIMIT 50").fetchall()
            if not rows:
                return n
            # Sent as a form: 50 long file names don't fit in a web address.
            d = ask(COMMONS, 1.5, data={
                "action": "query", "titles": "|".join("File:" + r["image"] for r in rows), "prop": "imageinfo",
                "iiprop": "url|size|mime", "iiurlwidth": 500, "format": "json", "formatversion": 2, "redirects": 1})
            q = d.get("query", {})
            moved = {x["from"]: x["to"] for k in ("normalized", "redirects") for x in q.get(k, [])}
            info = {p["title"]: p["imageinfo"][0] for p in q.get("pages", []) if p.get("imageinfo")}
            for r in rows:
                t = "File:" + r["image"]
                for _ in range(3):
                    t = moved.get(t, t)
                f = info.get(t) or {}
                if f.get("size", 0) > BIGGEST:
                    title, f = another_scan(r["qid"], f["width"] / f["height"])
                    if title:
                        db.execute("UPDATE work SET image=? WHERE qid=?", [title.removeprefix("File:"), r["qid"]])
                good = str(f.get("mime", "")).startswith("image/") and "svg" not in f.get("mime", "")
                db.execute("UPDATE work SET width=?, height=?, thumb=? WHERE qid=?",
                           [f["width"], f["height"], f.get("thumburl") or f["url"], r["qid"]] if good
                           else [0, 0, "", r["qid"]])
            db.commit()
            n += len(rows)
            if n % 2500 == 0:
                print(f"{time.strftime('%T')} sizes: {n}", flush=True)

    sets = {f"artist {n}": f"?p wdt:P170 wd:{q}." for n, q in A.ARTISTS.items()}
    sets |= {f"museum {v[0]}": f"?p wdt:P195 wd:{v[1]}." for v in A.MUSEUMS.values()}
    for name, which in sets.items():
        step(name, lambda: works(which))
    step("styles", styles)
    step("names", names)
    step("index", index)
    step("sizes", sizes)
    step("subjects", subjects)
    step("index with subjects", index)
    print("Done:", db.execute("SELECT COUNT(*), SUM(width >= 1600) FROM work").fetchone()[:], flush=True)


if __name__ == "__main__":
    if sys.argv[1:] != ["build"]:
        sys.exit(__doc__)
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent / ".env")
    _build()
