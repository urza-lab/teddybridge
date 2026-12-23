"""Einzelne Titel eines Hörspiels/Albums/einer Playlist auflisten und für Zusammenstellungen wiederfinden.

Ein Titel ist eine Audiodatei oder – bei *einer* Datei mit Kapitelmarken (m4b) – ein Kapitel daraus.
Verweis auf einen Titel: {source, lib, id, track}
  abs  id = Item-ID,       track = „f<ino>“ (Datei) bzw. „c<n>-<ino>“ (n-tes Kapitel der einzigen Datei)
  fs   id = Ordner-ID,     track = „f<hash>“ bzw. „c<n>-<hash>“ (hash über den Pfad in der Freigabe), lib = Freigabe
  nd   id = Titel-ID,      track leer (unabhängig davon, aus welchem Album oder welcher Playlist er kam)
  plex id = ratingKey des Titels, track leer bzw. „c<n>“ (n-tes Kapitel einer einzelnen m4b)

Jeder aufgelistete Titel bringt schon das Stück für den Worker mit ('piece'). Titel derselben Datei teilen sich
dasselbe Datei-Objekt, damit sie nur einmal heruntergeladen wird.
"""
import concurrent.futures
import hashlib
import os

from . import chapters
from .clients import ApiError
from .fs import shown
from .i18n import t
from .library import item_key
from .plex import part, track_artist, track_chapters


def stem(name):
    return os.path.splitext(os.path.basename(name or ""))[0]


def nd_order(album):
    """Titel eines Navidrome-Albums in Abspielreihenfolge (CD, Titelnummer, sonst Reihenfolge der API)."""
    songs = [(i, s) for i, s in enumerate(album.get("song") or []) if not s.get("isDir")]
    songs.sort(key=lambda x: (x[1].get("discNumber") or 1, x[1].get("track") or 0, x[0]))
    return [s for _, s in songs]


def nd_ref(s):
    """(Schlüssel des Albums, Titel) eines Navidrome-Titels"""
    return item_key("nd", None, s.get("albumId") or "?"), s["id"]


def plex_ref(s):
    return item_key("plex", None, s.get("parentRatingKey") or "?"), str(s["ratingKey"])


def public(tr):
    """Titel ohne die internen Teile, für den Browser."""
    return {k: v for k, v in tr.items() if k not in ("piece", "ref", "total")}


class Tracks:
    """Liest nur. abs/nd/fs: die vorhandenen Clients oder None."""

    def __init__(self, abs_=None, nd=None, fs=None, plex=None):
        self.abs, self.nd, self.fs, self.plex = abs_, nd, fs, plex

    def listing(self, source, lib, item_id, kind="album"):
        """-> (Name, [Titel])"""
        client = {"abs": self.abs, "nd": self.nd, "fs": self.fs, "plex": self.plex}.get(source)
        if not client:
            raise ApiError(t("Quelle ist nicht konfiguriert"))
        return getattr(self, "_" + source)(lib, item_id, kind)

    def resolve(self, refs):
        """Verweise -> Titel in genau dieser Reihenfolge; Fehler, wenn es einen Titel nicht mehr gibt."""
        cache, out = {}, []
        for r in refs:
            key = (r["source"], r.get("lib"), r["id"])
            if key not in cache:
                cache[key] = self._single(r) or {x["track"]: x for x in self.listing(*key)[1]}
            tr = cache[key].get(r.get("track") or "")
            if not tr:
                raise ApiError(t("Titel „{title}“ nicht mehr gefunden – bitte aus der Zusammenstellung entfernen "
                                 "und neu hinzufügen", title=r.get("title") or r["id"]))
            if not tr.get("total") and r["source"] in ("abs", "fs"):
                tr["total"] = len(cache[key])
            out.append(tr)
        return out

    def check(self, refs):
        """Wie resolve, aber ohne abzubrechen: je Verweis ("ok"|"missing"|"error", Meldung). „missing“ heisst, die
        Quelle hat geantwortet und kennt den Titel nicht mehr; „error“, sie war nicht zu fragen (z. B. offline)."""
        cache, out = {}, []
        for r in refs:
            key = (r["source"], r.get("lib"), r["id"])
            if key not in cache:
                try:
                    cache[key] = self._single(r) or {x["track"]: x for x in self.listing(*key)[1]}
                except ApiError as e:
                    cache[key] = e
            got = cache[key]
            if isinstance(got, ApiError):
                gone = "HTTP 404" in str(got)  # Titel/Album gibt es in der Quelle nicht mehr
                out.append(("missing", "") if gone else ("error", str(got)))
            else:
                out.append(("ok", "") if got.get(r.get("track") or "") else ("missing", ""))
        return out

    def _single(self, ref):
        """Quellen, bei denen ein Titel eine eigene ID hat: direkt holen statt das ganze Album."""
        if ref["source"] == "nd":
            if not self.nd:
                raise ApiError(t("Navidrome ist nicht konfiguriert"))
            return {"": self._nd_track(self.nd.song(ref["id"]))}
        if ref["source"] == "plex":
            if not self.plex:
                raise ApiError(t("Plex ist nicht konfiguriert"))
            s = self.plex.meta(ref["id"])
            f = self.plex_file(s)
            return {x["track"]: x for x in [self._plex_track(s, f)] + (self._plex_chapters(s, f) or [])}
        return None

    # ---------- gemeinsam

    def _entry(self, source, lib, item_id, track, title, artist, album, f, start=None, end=None, dur=0, ref=None):
        """ref: (Schlüssel des Albums, Titel darin) für „teilweise in TC“"""
        if not ref:
            ref = (item_key(source, lib, item_id, mark=self.fs.mark(lib, item_id) if source == "fs" else None), track)
        return {"source": source, "lib": lib, "id": item_id, "track": track, "title": title, "artist": artist,
                "album": album, "duration": round(dur or 0, 3), "ref": ref, "total": None,
                "piece": {"f": f, "start": start, "end": end, "dur": dur or 0, "book": 0}}

    def _chapters(self, chs, f, total, make):
        """Kapitel [(start, ende, name)] der einzigen Datei als Titel; None, wenn nicht schneidbar."""
        chs = sorted(c for c in chs if c[1] - c[0] >= chapters.MIN_CHAPTER)
        ext = (f.get("ext") or "").lower().lstrip(".")
        if len(chs) < 2 or not chapters.available() or not chapters.OUT_EXT.get(ext):
            return None
        out = []
        for i, (s, e) in enumerate(chapters.ranges(chs)):
            stop = e if e is not None else (total or chs[-1][1])
            out.append(make(i + 1, chs[i][2] or t("Kapitel {n}", n=i + 1), s, e, max(stop - s, 0.1)))
        return out

    # ---------- Audiobookshelf

    def _abs(self, lib, item_id, kind):
        item = self.abs.item(item_id)
        media = item.get("media") or {}
        md = media.get("metadata") or {}
        name = md.get("title") or ""
        author = md.get("authorName") or ", ".join(a.get("name", "") for a in md.get("authors") or [])
        files = sorted((a for a in media.get("audioFiles") or [] if not a.get("exclude")), key=lambda a: a.get("index", 0))
        out = []
        for a in files:
            meta, tags, ino = a.get("metadata") or {}, a.get("metaTags") or {}, str(a["ino"])
            f = {"ext": meta.get("ext") or "", "dur": a.get("duration") or 0, "name": meta.get("filename") or "",
                 "size": meta.get("size") or 0, "fetch": lambda path, ino=ino: self.abs.download(item_id, ino, path)}
            if len(files) == 1:
                chs = [(float(c.get("start") or 0), float(c.get("end") or 0), str(c.get("title") or "").strip())
                       for c in media.get("chapters") or []]
                cut = self._chapters(chs, f, f["dur"], lambda n, title, s, e, d: self._entry(
                    "abs", None, item_id, f"c{n}-{ino}", title, author, name, f, s, e, d))
                if cut:
                    return name, cut
            title = str(tags.get("tagTitle") or "").strip() or stem(f["name"]) or name
            out.append(self._entry("abs", None, item_id, f"f{ino}", title, str(tags.get("tagArtist") or "").strip() or author,
                                   name, f, dur=f["dur"]))
        return name, out

    # ---------- Navidrome

    def _nd_track(self, s):
        sid, size = s["id"], s.get("size")
        f = {"ext": s.get("suffix") or "", "dur": s.get("duration") or 0, "size": size or 0, "name": s.get("title") or "",
             "fetch": lambda path: self.nd.download(sid, path, size)}
        return self._entry("nd", None, sid, "", s.get("title") or "", s.get("artist") or "", s.get("album") or "", f, dur=f["dur"],
                           ref=nd_ref(s))

    def _nd(self, lib, item_id, kind):
        if kind == "playlist":
            pl = self.nd.playlist(item_id)
            return pl.get("name") or "", [self._nd_track(s) for s in pl.get("entry") or [] if not s.get("isDir")]
        al = self.nd.album(item_id)
        return al.get("name") or "", [self._nd_track(s) for s in nd_order(al)]

    # ---------- Plex

    def plex_file(self, s):
        p = part(s)
        return {"ext": (p or {}).get("ext") or "", "dur": (s.get("duration") or 0) / 1000, "size": (p or {}).get("size") or 0,
                "name": s.get("title") or "", "fetch": lambda path: self.plex.download(p, path)}

    def _plex_track(self, s, f):
        return self._entry("plex", None, str(s["ratingKey"]), "", s.get("title") or "", track_artist(s), s.get("parentTitle") or "",
                           f, dur=f["dur"], ref=plex_ref(s))

    def _plex_chapters(self, s, f):
        out = self._chapters(track_chapters(s), f, f["dur"], lambda n, title, a, e, d: self._entry(
            "plex", None, str(s["ratingKey"]), f"c{n}", title, track_artist(s), s.get("parentTitle") or s.get("title") or "", f, a, e, d,
            ref=(plex_ref(s)[0], f"c{n}")))
        for x in out or []:
            x["total"] = len(out)
        return out

    def _plex(self, lib, item_id, kind):
        if kind == "playlist":
            pl, songs = self.plex.playlist(item_id)
            return pl.get("title") or "", [self._plex_track(s, self.plex_file(s)) for s in songs]
        al, songs = self.plex.album(item_id)
        if len(songs) == 1:  # ein m4b-Hörbuch: Kapitel stehen nur beim Titel selbst
            s = self.plex.meta(songs[0]["ratingKey"])
            cut = self._plex_chapters(s, self.plex_file(s))
            if cut:
                return al.get("title") or "", cut
        return al.get("title") or "", [self._plex_track(s, self.plex_file(s)) for s in songs]

    # ---------- Dateiquelle

    def _fs(self, lib, item_id, kind):
        name, _, files, root_real = self.fs.item(lib, item_id)
        with concurrent.futures.ThreadPoolExecutor(8) as ex:  # Dauer und Tags stehen nur in den Dateien selbst
            infos = list(ex.map(chapters.info, files))
        out = []
        for p, info in zip(files, infos):
            rel = os.path.relpath(p, root_real)
            h = hashlib.sha1(rel.encode("utf-8", "surrogateescape")).hexdigest()[:16]
            try:
                size = os.path.getsize(p)
            except OSError:
                size = 0
            f = {"ext": os.path.splitext(p)[1].lstrip("."), "dur": info["dur"], "size": size, "name": shown(os.path.basename(p)),
                 "fetch": lambda path, src=p: self.fs.copy(root_real, src, path)}
            if len(files) == 1:
                cut = self._chapters(info["chapters"], f, info["dur"], lambda n, title, s, e, d: self._entry(
                    "fs", lib, item_id, f"c{n}-{h}", title, info["artist"], name, f, s, e, d))
                if cut:
                    return name, cut
            out.append(self._entry("fs", lib, item_id, f"f{h}", info["title"] or stem(f["name"]), info["artist"], name, f,
                                   dur=info["dur"]))
        return name, out
