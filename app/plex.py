"""Plex Media Server: Musikbibliotheken (nur lesend, ausschliesslich GET).

Das Token geht nur als Kopfzeile X-Plex-Token an PLEX_URL, nie in eine Adresse. Antworten als JSON.
Ein m4b-Hörbuch liegt in Plex als Album mit einem Titel; dessen Kapitel liefert Plex mit includeChapters=1.
"""
import logging
import re
import time
import unicodedata

import httpx

from .clients import UA, ApiError
from .i18n import t

log = logging.getLogger("teddybridge")

KEY = re.compile(r"^[0-9]{1,19}$")
PART = re.compile(r"^/library/parts/[0-9]+/[^?#]*$")
THUMB = re.compile(r"^/library/metadata/([0-9]+)/thumb/([0-9]+)$")
COMPOSITE = re.compile(r"^/playlists/([0-9]+)/composite/([0-9]+)$")
COVER_ID = re.compile(r"^([mp])-([0-9]{1,19})-([0-9]{1,19})$")
ARTIST, ALBUM, TRACK = 8, 9, 10
BATCH = 500
# Sortierung der Oberfläche -> Plex. Bei type=9 (Alben) in einer Musikbibliothek mit Typ davor: ohne „album.“
# bezieht Plex ein Feld wie addedAt oder titleSort sonst auf den Künstler (#12)
SORT = {"addedAt:1": "album.addedAt:desc", "media.metadata.title:0": "album.titleSort:asc",
        "media.metadata.authorName:0": "artist.titleSort:asc,album.titleSort:asc"}
UNPREFIXED = re.compile(r"\balbum\.")
# Manche Plex-Server nehmen die Sortierung an und liefern trotzdem immer dieselbe Reihenfolge (#12). Die erste Seite wird
# deshalb geprüft; je Bibliothek und Sortierung gilt dann eine Art für alle Seiten: "album", "plain" (ohne Präfix) oder
# "local" (alle Alben holen und hier sortieren, damit die Reihenfolge über Seiten hinweg stimmt)
MODES = {}   # (Server, Bibliothek, Sortierung) -> (Zeit, Art)
LOCAL = {}   # (Server, Bibliothek, Sortierung) -> (Zeit, sortierte Alben)
MODE_TTL, LOCAL_TTL = 3600, 120


def fold(s):
    s = unicodedata.normalize("NFKD", str(s or ""))
    return "".join(c for c in s if not unicodedata.combining(c)).casefold()


def _title(a):
    return fold(a.get("titleSort") or a.get("title"))


# Sortierung -> (Schlüssel eines Albums, absteigend)
ORDER = {"addedAt:1": (lambda a: num(a.get("addedAt")), True),
         "media.metadata.title:0": (_title, False),
         "media.metadata.authorName:0": (lambda a: (fold(a.get("parentTitleSort") or a.get("parentTitle")), _title(a)), False)}


def in_order(items, sort):
    """Stimmt die Reihenfolge ungefähr? Plex sortiert Titel etwas anders (Artikel, Sonderzeichen), daher ein paar Ausreisser erlaubt."""
    k, desc = ORDER[sort]
    v = [k(a) for a in items]
    bad = sum(1 for x, y in zip(v, v[1:]) if (x < y if desc else x > y))
    return len(v) < 3 or bad <= max(1, (len(v) - 1) // 10)


def num(v):
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def key(v):
    """ratingKey bzw. Abschnittsnummer prüfen (nur Ziffern, kommt in den Pfad)."""
    if not KEY.match(str(v or "")):
        raise ApiError(t("ungültige ID"))
    return str(v)


def cover_id(d):
    """Cover eines Eintrags als ID für /api/plex/cover/<id>; nur bekannte Pfadformen, sonst None."""
    for field in ("thumb", "composite", "parentThumb", "grandparentThumb"):
        v = str(d.get(field) or "")
        m = THUMB.match(v)
        if m:
            return f"m-{m.group(1)}-{m.group(2)}"
        m = COMPOSITE.match(v)
        if m:
            return f"p-{m.group(1)}-{m.group(2)}"
    return None


def part(track):
    """Erste vorhandene Audiodatei eines Titels: {key, ext, size} oder None."""
    for m in track.get("Media") or []:
        for p in m.get("Part") or []:
            if PART.match(str(p.get("key") or "")):
                name = str(p.get("file") or p["key"]).replace("\\", "/").rsplit("/", 1)[-1]
                ext = name.rsplit(".", 1)[-1].lower() if "." in name else str(p.get("container") or m.get("container") or "")
                return {"key": p["key"], "ext": ext, "size": num(p.get("size"))}
    return None


def track_chapters(track):
    """[(start, ende, name)] in Sekunden"""
    return [(num(c.get("startTimeOffset")) / 1000, num(c.get("endTimeOffset")) / 1000, str(c.get("tag") or "").strip())
            for c in track.get("Chapter") or []]


def track_artist(track):
    return track.get("originalTitle") or track.get("grandparentTitle") or ""


class Plex:
    def __init__(self, cfg):
        self.c = httpx.Client(
            base_url=cfg.plex_url,
            headers={"X-Plex-Token": cfg.plex_token, "Accept": "application/json", "User-Agent": UA,
                     "X-Plex-Client-Identifier": "teddybridge", "X-Plex-Product": "teddybridge"},
            timeout=httpx.Timeout(30.0, read=300.0),
            transport=httpx.HTTPTransport(retries=2),
        )

    def _get(self, path, what, start=None, size=None, **params):
        head = {} if start is None else {"X-Plex-Container-Start": str(start), "X-Plex-Container-Size": str(size)}
        params = {k: v for k, v in params.items() if v is not None}
        self.fell_back = False
        try:
            r = self.c.get(path, params=params, headers=head)
            if r.status_code == 400 and UNPREFIXED.search(params.get("sort") or ""):
                # ältere Plex-Versionen ohne „album.“-Felder: wie früher ohne Präfix fragen
                log.info("Plex: Sortierung %s abgelehnt, ohne album.-Präfix", params["sort"])
                r = self.c.get(path, params={**params, "sort": UNPREFIXED.sub("", params["sort"])}, headers=head)
                self.fell_back = True
        except httpx.HTTPError as e:
            raise ApiError(t("Plex {what}: Verbindungsfehler ({name})", what=t(what), name=type(e).__name__)) from None
        if r.status_code in (401, 403):
            raise ApiError(t("Plex: Zugriff verweigert (HTTP {status}, PLEX_TOKEN prüfen)", status=r.status_code))
        if r.status_code != 200:
            raise ApiError(f"Plex {t(what)}: HTTP {r.status_code}")
        try:
            return r.json()["MediaContainer"]
        except (ValueError, KeyError, TypeError):
            raise ApiError(t("Plex {what}: unerwartete Antwort", what=t(what))) from None

    def _all(self, path, what, **params):
        """Alle Einträge einer Liste, seitenweise geholt."""
        out, total = [], None
        while total is None or len(out) < total:
            d = self._get(path, what, len(out), BATCH, **params)
            got = d.get("Metadata") or []
            out += got
            total = num(d.get("totalSize") or d.get("size"))
            if not got:
                break
        return out

    def libraries(self):
        """Nur Musikbibliotheken"""
        return [{"id": str(d["key"]), "name": d.get("title") or ""}
                for d in self._get("/library/sections", "Bibliotheken").get("Directory") or [] if d.get("type") == "artist"]

    def albums(self, lib, sort, start, size):
        """-> (Alben, Gesamtzahl)"""
        sort = sort if sort in SORT else "media.metadata.title:0"
        path, ck = f"/library/sections/{key(lib)}/all", (str(self.c.base_url), str(lib), sort)
        mode, first = MODES.get(ck, (0, None)), None
        mode = mode[1] if time.time() - mode[0] < MODE_TTL else None
        tried = []
        if mode is None:
            fell = False
            for mode in ("album", "plain"):
                if fell:
                    continue  # schon ohne Präfix gefragt (HTTP 400)
                first = self._page(path, mode, sort, 0, max(size, 24))
                fell = self.fell_back
                tried.append("plain" if fell else mode)
                if in_order(first[0], sort):
                    mode = "plain" if fell else mode
                    break
            else:
                mode = "local"
            MODES[ck] = (time.time(), mode)
            first = first if mode != "local" else None
        if mode == "local":
            got, total = self._local(path, ck, sort)
            al = got[start:start + size]
        elif first is not None and start == 0:
            al, total = first[0][:size], first[1]
        else:
            al, total = self._page(path, mode, sort, start, size)
        # vorläufiges Protokoll zu #12: keine Adressen, kein Token
        log.info("Plex-Alben: Sortierung %s, ab %d, Art %s%s, erste IDs %s", sort, start, mode,
                 f" (geprüft: {', '.join(tried)})" if tried else "", ",".join(str(a.get("ratingKey")) for a in al[:5]))
        return al, total

    def _page(self, path, mode, sort, start, size):
        so = SORT[sort] if mode == "album" else UNPREFIXED.sub("", SORT[sort])
        d = self._get(path, "Alben", start, size, type=ALBUM, sort=so)
        return d.get("Metadata") or [], num(d.get("totalSize") or d.get("size"))

    def _local(self, path, ck, sort):
        hit = LOCAL.get(ck)
        if hit and time.time() - hit[0] < LOCAL_TTL:
            return hit[1], len(hit[1])
        k, desc = ORDER[sort]
        al = sorted(self._all(path, "Alben", type=ALBUM), key=k, reverse=desc)
        for old in [c for c, (t0, _) in LOCAL.items() if time.time() - t0 >= LOCAL_TTL]:
            LOCAL.pop(old, None)
        LOCAL[ck] = (time.time(), al)
        return al, len(al)

    def artists(self, lib):
        return self._all(f"/library/sections/{key(lib)}/all", "Künstler", type=ARTIST, sort="titleSort:asc")

    def artist_albums(self, lib, artist):
        return self._all(f"/library/sections/{key(lib)}/all", "Alben", **{"type": ALBUM, "artist.id": key(artist),
                                                                         "sort": "album.year:asc,album.titleSort:asc"})

    def search(self, lib, q, limit=100, songs=50):
        """-> (Alben nach Titel oder Künstler, Titel)"""
        path = f"/library/sections/{key(lib)}/all"
        albums = self._get(path, "Suche", 0, limit, type=ALBUM, title=q).get("Metadata") or []
        for a in self._get(path, "Suche", 0, 5, type=ARTIST, title=q).get("Metadata") or []:
            albums += self.artist_albums(lib, a["ratingKey"])
        tracks = self._get(path, "Suche", 0, songs, type=TRACK, title=q).get("Metadata") or []
        return list({a["ratingKey"]: a for a in albums}.values())[:limit], tracks

    def playlists(self):
        return [p for p in self._all("/playlists", "Playlists", playlistType="audio") if p.get("playlistType") in (None, "audio")]

    def meta(self, rk, what="Titel"):
        d = self._get(f"/library/metadata/{key(rk)}", what, includeChapters=1).get("Metadata") or []
        if not d:
            raise ApiError(t("Plex {what}: nicht gefunden", what=t(what)))
        return d[0]

    def album(self, rk):
        """-> (Album, Titel in Abspielreihenfolge)"""
        songs = self._all(f"/library/metadata/{key(rk)}/children", "Album")
        songs = [s for s in songs if s.get("type") in (None, "track")]
        songs.sort(key=lambda s: (num(s.get("parentIndex")) or 1, num(s.get("index"))))  # stabil: sonst Reihenfolge von Plex
        return self.meta(rk, "Album"), songs

    def playlist(self, rk):
        """-> (Playlist, Titel in der Reihenfolge der Playlist)"""
        d = self._get(f"/playlists/{key(rk)}", "Playlist").get("Metadata") or []
        if not d:
            raise ApiError(t("Plex {what}: nicht gefunden", what="Playlist"))
        return d[0], [s for s in self._all(f"/playlists/{key(rk)}/items", "Playlist") if s.get("type") in (None, "track")]

    def cover(self, cid, size=300):
        m = COVER_ID.match(cid or "")
        if not m:
            return None
        path = f"/library/metadata/{m.group(2)}/thumb/{m.group(3)}" if m.group(1) == "m" else \
            f"/playlists/{m.group(2)}/composite/{m.group(3)}"
        for url, params in (("/photo/:/transcode", {"url": path, "width": size, "height": size, "minSize": 1}), (path, {})):
            try:  # verkleinert; falls der Server das nicht kann: Original
                r = self.c.get(url, params=params, headers={"Accept": "image/*"})
            except httpx.HTTPError:
                return None
            ctype = r.headers.get("content-type", "").split(";")[0].strip()
            if r.status_code == 200 and ctype.startswith("image/") and ctype != "image/svg+xml":
                return r.content, ctype
        return None

    def download(self, p, dest, tries=4):
        """Originaldatei gestreamt laden (keine Umwandlung durch Plex).
        Ob sie vollständig ist, zeigt die Länge der Antwort (Content-Length, prüft httpx). Die Grösse aus der
        Plex-Datenbank taugt dafür nicht: Sie stimmt nicht mehr, sobald die Datei nach dem Scan geändert wurde (Tags)."""
        if not p or not PART.match(p["key"]):
            raise ApiError(t("Plex: zu diesem Titel gibt es keine Audiodatei"))
        for attempt in range(1, tries + 1):
            try:
                got = 0
                with self.c.stream("GET", p["key"], params={"download": 1}, headers={"Accept": "*/*", "Accept-Encoding": "identity"}) as r:
                    if r.status_code != 200:
                        raise ApiError(t("Plex Download: HTTP {status} (Datei auf dem Plex-Server erreichbar? Darf der Benutzer "
                                         "herunterladen?)", status=r.status_code))
                    with open(dest, "wb") as f:
                        for chunk in r.iter_bytes(1 << 16):
                            f.write(chunk)
                            got += len(chunk)
                if not got:
                    raise ApiError(t("Plex Download: leere Datei"))
                if p["size"] and got != p["size"]:
                    log.info("Plex Download: %d Bytes, in der Plex-Datenbank stehen %d (Datei seit dem Scan geändert?)", got, p["size"])
                return
            except httpx.HTTPError as e:
                if attempt == tries:
                    raise ApiError(t("Plex {what}: Verbindungsfehler ({name})", what="Download", name=type(e).__name__)
                                   + f" ({tries}×)") from None
                log.warning("Plex Download: %s, Versuch %d/%d", type(e).__name__, attempt, tries)
                time.sleep(2 * attempt)
