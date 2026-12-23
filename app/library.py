"""Gedächtnis von teddybridge (SQLite neben der Konfiguration, Docker: /config/teddybridge.db).

Wiedererkennen: Jede übertragene TAF hat ein Kennzeichen (siehe worker.id8). Es steht – je nach Einstellung – im
Dateinamen. Zusätzlich merkt sich die Datenbank zu jedem Kennzeichen den Audio-Hash aus dem TAF-Kopf. Damit wird eine
TAF auch nach Umbenennen oder Verschieben erkannt, oder wenn ihr Name nie ein Kennzeichen hatte.

Pfade stehen bewusst *nicht* in der Datenbank: Wo eine TAF liegt, sagt immer TeddyCloud (scan). So kann nichts
auseinanderlaufen, und gelöschte TAFs verschwinden von selbst.

Ohne beschreibbaren Ort arbeitet alles im Speicher (persistent = False); Kennzeichen im Namen bleiben dann Pflicht.
"""
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time

log = logging.getLogger("teddybridge")

MARKER = re.compile(r"\[([^\[\]/]{8})(?:-(\d{1,2}))?\]\.taf$", re.IGNORECASE)
PARTS_OF = re.compile(r" (?:von|of) (\d{1,2}) \[[^\[\]/]{8}-\d{1,2}\]\.taf$", re.IGNORECASE)
MAX_COMPILATIONS = 500
MAX_RECIPES = 1000  # älteste fallen weg; die TAF selbst bleibt immer

SCHEMA = """
CREATE TABLE IF NOT EXISTS known(hash TEXT PRIMARY KEY, mark TEXT NOT NULL, part INTEGER NOT NULL, parts INTEGER NOT NULL,
    title TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS content(mark TEXT NOT NULL, item TEXT NOT NULL, track TEXT NOT NULL, total INTEGER,
    PRIMARY KEY(mark, item, track));
CREATE INDEX IF NOT EXISTS content_item ON content(item);
CREATE TABLE IF NOT EXISTS compilations(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, tracks TEXT NOT NULL,
    updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(sid TEXT PRIMARY KEY, expires REAL NOT NULL, login TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS files(fp TEXT NOT NULL, mark TEXT NOT NULL, PRIMARY KEY(fp, mark));
CREATE TABLE IF NOT EXISTS links(item TEXT PRIMARY KEY, mark TEXT NOT NULL, how TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS recipes(mark TEXT PRIMARY KEY, title TEXT NOT NULL, data TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS fpcache(path TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime REAL NOT NULL, fp TEXT NOT NULL);
"""
FP_HEAD = 256 * 1024


def fingerprint(path):
    """Prüfsumme einer Audiodatei: Grösse + SHA-1 der ersten 256 KB. Gleiche Datei aus zwei Quellen
    (Plex und Dateifreigabe zeigen oft auf dieselbe Datei) -> gleicher Wert, ohne die ganze Datei zu lesen."""
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        return f"{size}:{hashlib.sha1(fh.read(FP_HEAD)).hexdigest()[:20]}"


def join_rel(*parts):
    """Pfad relativ zur Bibliothek; leere Teile (Basis = oberste Ebene) entfallen, nie ein führendes „/“."""
    return "/".join(p for p in parts if p)


def item_key(source, lib, item_id, kind="album", mark=None):
    """Schlüssel eines Hörspiels/Albums/einer Playlist. Dateiquelle: über das Kennzeichen (hängt am Namen der Freigabe)."""
    if source == "fs":
        return f"fs:{mark}"
    return f"{source}:{'pl' if kind == 'playlist' else ''}:{item_id}"


class Taf:
    """Eine TAF in der Bibliothek. mark = None: nicht von teddybridge bzw. nicht zuzuordnen."""
    __slots__ = ("folder", "name", "hash", "mark", "part", "parts", "base")

    def __init__(self, folder, name, hash_, base):
        self.folder, self.name, self.hash, self.base = folder, name, hash_, base
        self.mark, self.part, self.parts = None, 0, 0

    @property
    def path(self):
        return join_rel(self.folder, self.name)


class Index:
    """Stand der Bibliothek nach einem Durchlauf"""

    def __init__(self, tafs, hashes):
        self.tafs, self.hashes, self.t = tafs, hashes, time.time()
        self.by_mark = {}
        for x in tafs:
            if x.mark:
                self.by_mark.setdefault(x.mark, []).append(x)
        for v in self.by_mark.values():
            v.sort(key=lambda x: (x.base, x.part, x.path))

    def paths(self, mark):
        """Pfade mit diesem Kennzeichen, ganze TAF zuerst, Teile nach Nummer."""
        return [x.path for x in self.by_mark.get(mark, [])]

    def whole(self, mark):
        return [x for x in self.by_mark.get(mark, []) if not x.part]

    def have_parts(self, mark):
        return {x.part for x in self.by_mark.get(mark, []) if x.part}

    def part_counts(self, mark):
        return {x.parts for x in self.by_mark.get(mark, []) if x.part and x.parts}

    def at(self, folder, name):
        """TAF an genau diesem Ort (Gross-/Kleinschreibung egal, wie auf manchen Dateisystemen) oder None."""
        return next((x for x in self.tafs if x.folder == folder and x.name.lower() == name.lower()), None)


class Library:
    def __init__(self, path=None):
        self.lock = threading.RLock()
        self.scan_lock = threading.Lock()
        self.index = None
        self.valid = False
        self.persistent = False
        self.db = None
        if path:
            try:
                self.db = self._open(path)
                os.chmod(path, 0o600)
                self.persistent = True
            except (sqlite3.Error, OSError) as e:  # nie löschen oder überschreiben: evtl. noch zu retten
                log.error("Datenbank %s nicht nutzbar (%s) – merke mir nichts über einen Neustart hinaus", path, e)
        if not self.db:
            self.db = self._open(":memory:")

    @staticmethod
    def _open(path):
        db = sqlite3.connect(path, check_same_thread=False, timeout=10)
        try:
            db.executescript(SCHEMA)
            db.execute("PRAGMA user_version=1")
            db.commit()
        except sqlite3.Error:
            db.close()
            raise
        return db

    def _all(self, sql, args=()):
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    def _write(self, *stmts):
        """Mehrere Anweisungen (sql, args oder Liste von args) in einer Transaktion."""
        with self.lock, self.db:
            cur = None
            for sql, args in stmts:
                cur = self.db.executemany(sql, args) if isinstance(args, list) else self.db.execute(sql, args)
            return cur

    # ---------- Bibliothek einlesen

    def invalidate(self):
        self.valid = False

    def scan(self, tc, bases, since=0.0, max_depth=6):
        """Index der Bibliothek; neu eingelesen, wenn der letzte Stand ungültig oder älter als `since` ist."""
        with self.scan_lock:
            if self.valid and self.index and self.index.t >= since:
                return self.index
            self.valid = True  # vor dem Lesen: eine Änderung währenddessen macht es wieder ungültig
            start = time.time()
            try:
                tafs, hashes = self._read(tc, bases, max_depth)
            except Exception:
                self.valid = False
                raise
            self._identify(tafs)
            idx = Index(tafs, hashes)
            idx.t = start
            self.index = idx
            return idx

    @staticmethod
    def _read(tc, bases, max_depth):
        out, hashes = [], None  # hashes: liefert TeddyCloud Audio-Hashes? None = noch keine TAF gesehen
        for k, base in enumerate(bases):
            todo = [(base, 0)]
            while todo:
                rel, depth = todo.pop()
                for f in tc.list_tafs(rel) or []:
                    n = f["name"]
                    if f["dir"]:
                        if depth < max_depth and not n.startswith("_src_"):
                            todo.append((join_rel(rel, n), depth + 1))
                    elif n.lower().endswith(".taf"):
                        out.append(Taf(rel, n, f["hash"], k))
                        hashes = bool(hashes or f["hash"])
        return out, hashes

    def _identify(self, tafs):
        known = {h: (m, p, n) for h, m, p, n in self._all("SELECT hash, mark, part, parts FROM known")}
        new = []
        for x in tafs:
            m = MARKER.search(x.name)
            if m:
                x.mark, x.part = m.group(1), int(m.group(2) or 0)
                of = PARTS_OF.search(x.name)
                x.parts = int(of.group(1)) if of else 0
                if x.hash and x.hash not in known:  # Bestand übernehmen: ab jetzt auch ohne Kennzeichen erkennbar
                    known[x.hash] = (x.mark, x.part, x.parts)
                    new.append((x.hash, x.mark, x.part, x.parts, x.name, time.time()))
            elif x.hash in known:
                x.mark, x.part, x.parts = known[x.hash]
        if new:
            self._write(("INSERT OR IGNORE INTO known VALUES(?,?,?,?,?,?)", new))
            log.info("Datenbank: %d vorhandene TAFs übernommen", len(new))

    # ---------- Übertragenes merken

    def remember(self, mark, tafs, content):
        """tafs: [(hash, teil, teile, name)]; content: {(item, titel): anzahl Titel des items oder None}"""
        rows = [(h, mark, p, n, name, time.time()) for h, p, n, name in tafs if h]
        stmts = [("INSERT OR REPLACE INTO known VALUES(?,?,?,?,?,?)", rows)] if rows else []
        if content:
            stmts += [("DELETE FROM content WHERE mark=?", (mark,)),
                      ("INSERT OR REPLACE INTO content VALUES(?,?,?,?)", [(mark, i, tr, n) for (i, tr), n in content.items()])]
        if stmts:
            self._write(*stmts)

    def remember_files(self, mark, fps):
        """Prüfsummen der Quelldateien einer neuen TAF (für das Wiedererkennen aus anderen Quellen)."""
        fps = sorted({f for f in fps if f})
        if fps:
            self._write(("INSERT OR IGNORE INTO files VALUES(?,?)", [(f, mark) for f in fps]))

    def match(self, idx, fps):
        """Kennzeichen einer vorhandenen TAF, die alle diese Quelldateien enthält, sonst None."""
        fps = sorted(set(fps))
        if not fps:
            return None
        marks = None
        for f in fps:
            m = {r[0] for r in self._all("SELECT mark FROM files WHERE fp=?", (f,)) if r[0] in idx.by_mark}
            marks = m if marks is None else marks & m
            if not marks:
                return None
        return sorted(marks)[0]

    def link(self, item, mark, how):
        """item gilt als in TeddyCloud: mark = TAF dazu ("" = vom Nutzer so markiert, ohne bestimmte TAF)."""
        self._write(("INSERT OR REPLACE INTO links VALUES(?,?,?,?)", (item, mark, how, time.time())))

    def unlink(self, item):
        self._write(("DELETE FROM links WHERE item=?", (item,)))

    def cached_fp(self, path):
        """Prüfsumme einer lokalen Datei, zwischengespeichert nach Pfad, Grösse und Änderungszeit."""
        st = os.stat(path)
        row = self._all("SELECT fp FROM fpcache WHERE path=? AND size=? AND mtime=?", (path, st.st_size, st.st_mtime))
        if row:
            return row[0][0]
        fp = fingerprint(path)
        self._write(("INSERT OR REPLACE INTO fpcache VALUES(?,?,?,?)", (path, st.st_size, st.st_mtime, fp)))
        return fp

    def contained(self, idx):
        """Was steckt in vorhandenen Sammel-TAFs, Playlists und Zusammenstellungen?
        -> {item: {"n": Titel (-1 = alles), "total": Anzahl oder None, "tafs": [Pfad, …]}}"""
        acc = {}
        for mark, item, track, total in self._all("SELECT mark, item, track, total FROM content"):
            if mark not in idx.by_mark:
                continue
            a = acc.setdefault(item, {"tracks": set(), "total": None, "marks": set()})
            a["tracks"].add(track)
            a["total"] = a["total"] or total
            a["marks"].add(mark)
        out = {item: {"n": -1 if "*" in a["tracks"] else len(a["tracks"]), "total": a["total"],
                      "tafs": [p for m in sorted(a["marks"]) for p in idx.paths(m)[:1]][:5]} for item, a in acc.items()}
        # verknüpft: gleiche Dateien aus einer anderen Quelle, oder vom Nutzer als vorhanden markiert
        for item, mark, how in self._all("SELECT item, mark, how FROM links"):
            if how == "manual" or mark in idx.by_mark:
                out[item] = {"n": -1, "total": None, "tafs": idx.paths(mark)[:1] if mark else [], "link": how}
        return out

    def links(self):
        return {item: {"mark": mark, "how": how} for item, mark, how in self._all("SELECT item, mark, how FROM links")}

    def where(self, idx, refs):
        """Für einzelne Titel: {(item, titel): [Pfad, …]} der vorhandenen TAFs, die ihn enthalten."""
        out, cache = {}, {}
        for item, track in refs:
            if item not in cache:
                cache[item] = [(m, tr) for m, tr in self._all("SELECT mark, track FROM content WHERE item=?", (item,)) if m in idx.by_mark]
            out[(item, track)] = [idx.paths(m)[0] for m, tr in cache[item] if tr in ("*", track)]
        return out

    # ---------- Zusammenstellungen

    def compilations(self):
        return [{"id": i, "name": n, "tracks": json.loads(tr), "updated": u}
                for i, n, tr, u in self._all("SELECT id, name, tracks, updated FROM compilations ORDER BY updated DESC")]

    def save_compilation(self, name, tracks, cid=None):
        """-> ID. Unbekannte oder fehlende cid: neu anlegen. None, wenn die Obergrenze erreicht ist."""
        data = json.dumps(tracks, ensure_ascii=False)
        with self.lock:
            if cid and self._write(("UPDATE compilations SET name=?, tracks=?, updated=? WHERE id=?",
                                    (name, data, time.time(), cid))).rowcount:
                return cid
            same = self._all("SELECT id FROM compilations WHERE name=? AND tracks=?", (name, data))
            if same:
                return same[0][0]
            if self._all("SELECT COUNT(*) FROM compilations")[0][0] >= MAX_COMPILATIONS:
                return None
            return self._write(("INSERT INTO compilations(name, tracks, updated) VALUES(?,?,?)", (name, data, time.time()))).lastrowid

    def delete_compilation(self, cid):
        return bool(self._write(("DELETE FROM compilations WHERE id=?", (cid,))).rowcount)

    # ---------- Rezepte: woraus eine TAF gebaut wurde (nur Kennungen, keine Audiodateien, Adressen oder Zugangsdaten)

    def save_recipe(self, mark, title, data):
        with self.lock:
            self._write(("INSERT OR REPLACE INTO recipes VALUES(?,?,?,?)", (mark, title, json.dumps(data, ensure_ascii=False), time.time())),
                        ("DELETE FROM recipes WHERE mark NOT IN (SELECT mark FROM recipes ORDER BY at DESC LIMIT ?)", (MAX_RECIPES,)))

    def recipes(self, limit=MAX_RECIPES):
        return [{"mark": m, "title": t, **json.loads(d), "at": a}
                for m, t, d, a in self._all("SELECT mark, title, data, at FROM recipes ORDER BY at DESC LIMIT ?", (limit,))]

    def recipe(self, mark):
        r = self._all("SELECT mark, title, data, at FROM recipes WHERE mark=?", (mark,))
        return {"mark": r[0][0], "title": r[0][1], **json.loads(r[0][2]), "at": r[0][3]} if r else None

    # ---------- Anmeldungen (nur Hash des Tokens). login = Prüfwert der Zugangsdaten: neues Passwort = alle abgemeldet

    def sessions(self, login):
        self._write(("DELETE FROM sessions WHERE expires<=? OR login<>?", (time.time(), login)))
        return dict(self._all("SELECT sid, expires FROM sessions"))

    def add_session(self, sid, expires, login):
        self._write(("INSERT OR REPLACE INTO sessions VALUES(?,?,?)", (sid, expires, login)))

    def drop_sessions(self, sids):
        self._write(("DELETE FROM sessions WHERE sid=?", [(s,) for s in sids]))
