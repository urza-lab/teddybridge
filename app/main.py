"""FastAPI-Backend: ABS und Navidrome stöbern, Status in TeddyCloud, Warteschlange."""
import asyncio
import base64
import binascii
import datetime
import hashlib
import hmac
import logging
import re
import secrets
import sqlite3
import os
import threading
import time
import urllib.parse

import httpx

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field, field_validator

from . import __version__, config, i18n, models, pwhash, setupcore
from .i18n import t
from .clients import Abs, ApiError, Nd, Tc, check_id
from .fs import Fs
from .plex import KEY as PLEX_KEY, Plex, cover_id, num, track_artist
from .library import Library, item_key
from .tracks import Tracks, public
from .worker import FINAL, MAX_FILES, Queue, Reserved, clean_folder, id8, series_list, series_seq, tracks_mark

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)  # loggt sonst volle URLs
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("teddybridge")

CFG = config.load()
log.info("teddybridge %s", __version__)
i18n.DEFAULT = CFG.ui_lang or "en"  # Rückfall ohne Cookie/Accept-Language, z. B. für Skripte
ABS = Abs(CFG) if CFG.abs_enabled else None
TC = Tc(CFG)
_libs = {"t": 0, "names": {}}


def lib_name(lib_id):
    if lib_id not in _libs["names"] or time.time() - _libs["t"] > 600:
        _libs["names"] = {l["id"]: l["name"] for l in abs_().libraries()}
        _libs["t"] = time.time()
    return _libs["names"].get(lib_id) or t("Bibliothek")


ND = Nd(CFG) if CFG.nd_enabled else None
_ndf = {"t": 0, "names": {}}


def nd_folder_name(fid):
    if fid is None:
        return None
    if str(fid) not in _ndf["names"] or time.time() - _ndf["t"] > 600:
        _ndf["names"] = {str(f["id"]): f["name"] for f in ND.folders()}
        _ndf["t"] = time.time()
    return _ndf["names"].get(str(fid))


PLEX = Plex(CFG) if CFG.plex_enabled else None
FS = Fs(list(CFG.fs_roots)) if CFG.fs_roots else None
for _n, _p in CFG.fs_roots:
    if not os.path.isdir(_p):
        log.warning("Dateiquelle „%s“: Ordner nicht vorhanden oder nicht lesbar (nicht eingehängt?)", _n)


def _db_path():
    """Datenbank: TB_DB_FILE, sonst neben der Konfigurationsdatei (Docker: /config); leer = nur im Speicher."""
    path = os.environ.get("TB_DB_FILE", "").strip()
    conf = os.environ.get("TB_CONFIG_FILE", "").strip()
    if not path and conf:
        path = os.path.join(os.path.dirname(os.path.abspath(conf)), "teddybridge.db")
    return path if path and os.access(os.path.dirname(os.path.abspath(path)), os.W_OK) else None


LIBRARY = Library(_db_path())
if not LIBRARY.persistent:
    log.warning("Keine dauerhafte Datenbank (Docker: Volume für /config einhängen): Zusammenstellungen und Anmeldungen "
                "gehen beim Neustart verloren")
    if not CFG.taf_id:
        log.warning("TAF_ID=0 braucht die Datenbank – Kennzeichen bleiben im Dateinamen")

QUEUE = Queue(CFG, Abs(CFG) if CFG.abs_enabled else None, Tc(CFG), lib_name,  # eigene Verbindungen für den Worker-Thread
              nd=Nd(CFG) if CFG.nd_enabled else None, nd_folder_name=nd_folder_name, fs=FS,
              plex=Plex(CFG) if CFG.plex_enabled else None, library=LIBRARY)
TRACKS = Tracks(ABS, ND, FS, PLEX)
READONLY = os.environ.get("TB_READONLY") == "1"
if READONLY:
    log.warning("Nur-Lese-Modus aktiv: Übertragungen sind deaktiviert")
STATIC = os.path.join(os.path.dirname(__file__), "static")

app = FastAPI(title="teddybridge", docs_url=None, redoc_url=None, openapi_url=None)

if CFG.trusted_proxies:
    log.info("Reverse Proxy vertraut: %s", ", ".join(CFG.trusted_proxies))
if CFG.ui_pass_hash:
    log.info("Login für die Oberfläche aktiv (Passwort-Hash)")
elif CFG.ui_auth:
    log.warning("Login aktiv, aber Passwort im Klartext (UI_PASS). Besser: UI_PASS_HASH, erzeugen mit "
                "venv/bin/python -m app.pwhash")
else:
    log.info("Kein Login konfiguriert (UI_USER/UI_PASS_HASH leer): Oberfläche ohne Login")


SESSION_COOKIE = "tb_session"
SESSION_TTL = 30 * 86400
SESSION_SHORT = 12 * 3600  # ohne „Angemeldet bleiben“ (das Cookie endet zusätzlich mit dem Browser)
# Prüfwert der Zugangsdaten: nach einem Passwortwechsel gelten gespeicherte Anmeldungen nicht mehr. Nur mit
# Passwort-Hash – aus einem Klartext-Passwort (UI_PASS) soll nichts Ableitbares in der Datenbank stehen.
LOGIN_ID = hashlib.sha256(f"{CFG.ui_user}:{CFG.ui_pass_hash}".encode()).hexdigest() if CFG.ui_auth and CFG.ui_pass_hash else None
SESSIONS = LIBRARY.sessions(LOGIN_ID) if LOGIN_ID else {}  # sha256(token) -> Ablaufzeit


def _creds_ok(user, pw):
    """Benutzer und Passwort prüfen. Das Passwort wird immer geprüft (auch bei falschem Benutzer),
    damit die Antwortzeit nichts verrät. Mit Hash dauert das ca. 0,1 s, darum im Thread aufrufen."""
    u_ok = hmac.compare_digest(user.encode(), CFG.ui_user.encode())
    if CFG.ui_pass_hash:
        p_ok = pwhash.verify(pw, CFG.ui_pass_hash)
    else:
        p_ok = hmac.compare_digest(pw.encode(), CFG.ui_pass.encode())
    return u_ok and p_ok


_BASIC_KEY = secrets.token_bytes(32)
_basic_cache = {}  # HMAC(Header) -> Ablaufzeit; erspart Skripten pro Aufruf einen scrypt-Durchlauf


def _basic_ok(header):
    """Basic-Auth-Header (für Skripte/Tests; der Browser nutzt das Formular)."""
    scheme, _, b64 = (header or "").partition(" ")
    if scheme.lower() != "basic" or not b64:
        return False
    key = hmac.new(_BASIC_KEY, header.encode(), "sha256").digest()
    if _basic_cache.get(key, 0) > time.time():
        return True
    try:
        user, sep, pw = base64.b64decode(b64.strip(), validate=True).decode("utf-8").partition(":")
    except (binascii.Error, UnicodeDecodeError):
        return False
    if not (sep and _creds_ok(user, pw)):
        return False
    if len(_basic_cache) > 50:
        _basic_cache.clear()
    _basic_cache[key] = time.time() + 300
    return True


def _sid(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _session_ok(token):
    exp = SESSIONS.get(_sid(token)) if token else None
    return bool(exp and exp > time.time())


def _new_session(ttl):
    now = time.time()
    gone = [k for k, exp in SESSIONS.items() if exp <= now]
    gone += sorted((k for k in SESSIONS if k not in gone), key=SESSIONS.get)[:max(0, len(SESSIONS) - len(gone) - 199)]
    for k in gone:  # abgelaufene; ab 200 Sitzungen auch die ältesten
        del SESSIONS[k]
    token = secrets.token_urlsafe(32)
    SESSIONS[_sid(token)] = now + ttl
    if LOGIN_ID:
        try:
            LIBRARY.drop_sessions(gone)
            LIBRARY.add_session(_sid(token), now + ttl, LOGIN_ID)
        except sqlite3.Error as e:  # Anmelden geht trotzdem, nur nicht über einen Neustart hinaus
            log.warning("Anmeldung nicht gespeichert (%s)", e)
    return token


def _client(request):
    return request.client.host if request.client else "?"


@app.middleware("http")
async def require_login(request: Request, call_next):
    if (not CFG.ui_auth or request.url.path in ("/login", "/logout")
            or _session_ok(request.cookies.get(SESSION_COOKIE))):
        return await call_next(request)
    if request.headers.get("authorization"):
        if await asyncio.to_thread(_basic_ok, request.headers["authorization"]):
            return await call_next(request)
        log.warning("Anmeldung: falsche Zugangsdaten (Basic) von %s", _client(request))
        await asyncio.sleep(1)
    if request.url.path.startswith("/api/"):
        return JSONResponse({"error": t("Anmeldung erforderlich")}, status_code=401)
    return RedirectResponse("/login", status_code=303)


# Einbetten in einen Rahmen nur, wenn FRAME_ANCESTORS gesetzt ist (z. B. TeddyCloud-Plugin), sonst nie (Clickjacking).
FRAMES = " ".join(CFG.frame_ancestors) or "'none'"
CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       f"connect-src 'self'; form-action 'self'; frame-ancestors {FRAMES}; base-uri 'none'; object-src 'none'")
if CFG.frame_ancestors:
    log.info("Einbetten erlaubt für: %s", ", ".join(CFG.frame_ancestors))


@app.middleware("http")  # nach require_login registriert = äussere Schicht, gilt also auch für 401/Weiterleitungen
async def security_headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers.setdefault("Content-Security-Policy", CSP)
    if not CFG.frame_ancestors:  # X-Frame-Options kennt keine Liste; mit FRAME_ANCESTORS gilt nur die CSP
        resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    return resp


LANG_COOKIE = "tb_lang"


def req_lang(request):
    """Sprache einer Anfrage: UI_LANG (fest) > ?lang= (vom TeddyCloud-Plugin: Sprache von TeddyCloud) > Cookie
    (Auswahl in der Oberfläche) > Accept-Language > Standard."""
    return (CFG.ui_lang or i18n.norm(request.query_params.get("lang")) or i18n.norm(request.cookies.get(LANG_COOKIE))
            or i18n.from_accept(request.headers.get("accept-language")) or i18n.DEFAULT)


@app.middleware("http")  # zuletzt registriert = äusserste Schicht: gilt auch für 401 aus require_login
async def language(request: Request, call_next):
    lang = req_lang(request)
    token = i18n.set(lang)
    try:
        resp = await call_next(request)
    finally:
        i18n.reset(token)
    # ?lang= merken, damit auch die API-Aufrufe der Seite (Meldungen, Aufträge) diese Sprache nutzen
    if not CFG.ui_lang and i18n.norm(request.query_params.get("lang")) and request.cookies.get(LANG_COOKIE) != lang:
        resp.set_cookie(LANG_COOKIE, lang, max_age=31536000, samesite="strict", path="/",
                        secure=request.url.scheme == "https")
    return resp


_PAGES = {}


def page(name, request):
    """HTML-Seite mit der Sprache der Anfrage im <html lang>; data-lang-fixed=1, wenn UI_LANG gesetzt ist."""
    if name not in _PAGES:
        with open(os.path.join(STATIC, name), encoding="utf-8") as f:
            _PAGES[name] = f.read()
    html = _PAGES[name].replace('<html lang="de">', f'<html lang="{req_lang(request)}" '
                                f'data-lang-fixed="{1 if CFG.ui_lang else 0}">', 1)
    return HTMLResponse(html, headers={"Cache-Control": "no-cache", "Vary": "Cookie, Accept-Language"})


@app.get("/login")
def login_page(request: Request):
    if not CFG.ui_auth or _session_ok(request.cookies.get(SESSION_COOKIE)):
        return RedirectResponse("/", status_code=303)
    return page("login.html", request)


@app.post("/login")
async def login(request: Request):
    body = await request.body()
    if len(body) > 4096:
        return Response(status_code=413)
    form = urllib.parse.parse_qs(body.decode("utf-8", "replace"))
    user = (form.get("username") or [""])[0]
    pw = (form.get("password") or [""])[0]
    if not CFG.ui_auth:
        return RedirectResponse("/", status_code=303)
    if not await asyncio.to_thread(_creds_ok, user, pw):
        log.warning("Anmeldung: falsche Zugangsdaten (Formular) von %s", _client(request))
        await asyncio.sleep(1)  # bremst Durchprobieren
        return RedirectResponse("/login?fehler=1", status_code=303)
    resp = RedirectResponse("/", status_code=303)
    keep = (form.get("remember") or [""])[0] == "1"
    resp.set_cookie(SESSION_COOKIE, _new_session(SESSION_TTL if keep else SESSION_SHORT), max_age=SESSION_TTL if keep else None, httponly=True, samesite="strict", path="/",
                    secure=request.url.scheme == "https")  # über Caddy mit HTTPS: Cookie nur noch verschlüsselt
    return resp


@app.post("/logout")
async def logout(request: Request):
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        SESSIONS.pop(_sid(token), None)
        if LOGIN_ID:
            try:
                LIBRARY.drop_sessions([_sid(token)])
            except sqlite3.Error as e:
                log.warning("Abmeldung nicht gespeichert (%s)", e)
    resp = RedirectResponse("/login" if CFG.ui_auth else "/", status_code=303)
    resp.delete_cookie(SESSION_COOKIE, path="/", httponly=True, samesite="strict")
    return resp


@app.exception_handler(ApiError)
def api_error(_req, exc):
    msg = str(exc)
    for s in CFG.secrets():
        msg = msg.replace(s, "***")
    return JSONResponse({"error": msg}, status_code=502)


def simplify(it):
    m = it.get("media") or {}
    md = m.get("metadata") or {}
    author = md.get("authorName") or ", ".join(a.get("name", "") for a in md.get("authors") or [])
    series = md.get("seriesName") or ", ".join(
        (s.get("name", "") + (f" #{s['sequence']}" if s.get("sequence") else "")) for s in series_list(md))
    if isinstance(m.get("audioFiles"), list):
        nfiles = len([a for a in m["audioFiles"] if not a.get("exclude")])
    else:
        nfiles = m.get("numAudioFiles")
    iid = it.get("id") or ""
    return {"id": iid, "source": "abs", "mark": id8(iid), "title": md.get("title") or "", "author": author,
            "series": series, "duration": m.get("duration") or 0, "files": nfiles,
            "hasCover": bool(m.get("coverPath")), "cover": f"/api/cover/{iid}" if m.get("coverPath") else None,
            "seq": series_seq(md), "added": num(it.get("addedAt")) / 1000}


def simplify_nd(a):
    aid = a.get("id") or ""
    cov = a.get("coverArt")
    return {"id": aid, "source": "nd", "mark": id8(aid, "nd"), "title": a.get("name") or "",
            "author": a.get("artist") or a.get("displayArtist") or "", "series": str(a.get("year") or ""),
            "duration": a.get("duration") or 0, "files": a.get("songCount"), "hasCover": bool(cov),
            "cover": f"/api/nd/cover/{cov}" if cov else None, "seq": None, "added": iso_ts(a.get("created"))}


@app.get("/")
def index(request: Request):
    return page("index.html", request)


@app.get("/api/config")
def get_config():
    return {"tcBase": CFG.tc_base, "tcWeb": CFG.tc_web_url, "maxFiles": MAX_FILES, "discord": bool(CFG.discord_webhook), "readonly": READONLY, "auth": CFG.ui_auth,
            "lang": i18n.get(), "langFixed": bool(CFG.ui_lang), "version": __version__,
            "settings": bool(os.environ.get("TB_CONFIG_FILE")),
            "sources": (["abs"] if ABS else []) + (["nd"] if ND else []) + (["plex"] if PLEX else []) + (["fs"] if FS else [])}


# ---------- Einstellungen ändern (seit 1.2; gleiche Logik wie die Einrichtung, app/setupcore.py)
# Mit Login: nur angemeldet, Speichern zusätzlich mit dem aktuellen Passwort. Ohne Login: Einmal-Code aus dem Log
# (auf Knopfdruck erzeugt, 10 min gültig). Speichern startet teddybridge neu, darum nicht während Übertragungen.
BOOT = secrets.token_hex(8)
SETTINGS_COOKIE = "tb_settings"
_set = {"code": None, "until": 0.0, "sessions": set()}
_set_lock = threading.Lock()


def _settings_store():
    path = os.environ.get("TB_CONFIG_FILE", "")
    if not path:
        raise HTTPException(404, t("Einstellungen im Browser sind nicht aktiv (TB_CONFIG_FILE fehlt)"))
    return setupcore.Store(path)


def _settings_unlocked(request):
    return CFG.ui_auth or request.cookies.get(SETTINGS_COOKIE) in _set["sessions"]


def _settings_guard(request):
    if not _settings_unlocked(request):
        raise HTTPException(401, t("Einmal-Code erforderlich"))


@app.get("/settings")
def settings_page(request: Request):
    _settings_store()
    with open(os.path.join(STATIC, "setup.html"), encoding="utf-8") as f:
        html = f.read()
    html = html.replace('<html lang="de">', f'<html lang="{req_lang(request)}" data-mode="settings" '
                                            f'data-api="/api/settings" data-auth="{int(CFG.ui_auth)}">', 1)
    return HTMLResponse(html, headers={"Cache-Control": "no-store", "Vary": "Cookie, Accept-Language"})


@app.get("/api/settings/ping")
def settings_ping():
    return {"boot": BOOT}


@app.post("/api/settings/code")
def settings_code():
    """Ohne Login: neuen Einmal-Code ins Log schreiben."""
    _settings_store()
    if CFG.ui_auth:
        return {"ok": True}
    with _set_lock:
        if not _set["code"] or time.time() > _set["until"]:
            _set["code"] = setupcore.new_code()
        _set["until"] = time.time() + 600
        log.warning("Einstellungen: Einmal-Code (10 min gültig):  %s", _set["code"])
    return {"ok": True}


@app.post("/api/settings/unlock")
async def settings_unlock(request: Request):
    _settings_store()
    try:
        code = (await request.json()).get("code", "")
    except ValueError:
        code = ""
    with _set_lock:
        want = _set["code"] if time.time() <= _set["until"] else None
        ok = bool(want) and hmac.compare_digest(setupcore.norm_code(code).encode(), setupcore.norm_code(want).encode())
    if not ok:
        log.warning("Einstellungen: falscher oder abgelaufener Einmal-Code von %s", _client(request))
        await asyncio.sleep(1)
        return JSONResponse({"error": t("Einmal-Code falsch oder abgelaufen")}, status_code=403)
    tok = secrets.token_urlsafe(32)
    with _set_lock:
        _set["sessions"].add(tok)
        _set["code"] = None  # nur einmal verwendbar
    resp = JSONResponse({"ok": True})
    resp.set_cookie(SETTINGS_COOKIE, tok, httponly=True, samesite="strict", path="/", secure=request.url.scheme == "https")
    return resp


@app.get("/api/settings/state")
def settings_state(request: Request):
    store = _settings_store()
    _settings_guard(request)
    return {**store.state(), "version": __version__, "boot": BOOT, "auth": CFG.ui_auth}


@app.post("/api/settings/test")
async def settings_test(request: Request):
    store = _settings_store()
    _settings_guard(request)
    try:
        d = await request.json()
    except ValueError:
        d = {}
    return await setupcore.run_test(store, d)


@app.post("/api/settings/save")
async def settings_save(request: Request):
    store = _settings_store()
    _settings_guard(request)
    try:
        payload = await request.json()
    except ValueError:
        payload = {}
    if CFG.ui_auth:
        pw = str(payload.get("currentPass") or "")
        if not (pw and await asyncio.to_thread(_creds_ok, CFG.ui_user, pw)):
            log.warning("Einstellungen: falsches aktuelles Passwort von %s", _client(request))
            await asyncio.sleep(1)
            return JSONResponse({"error": t("Aktuelles Passwort falsch")}, status_code=403)
    busy = [j for j in QUEUE.snapshot() if j["state"] not in FINAL]
    if busy and payload.get("force") is not True:
        return JSONResponse({"error": t("Es läuft noch eine Übertragung – bitte warten, bis die Warteschlange fertig ist"),
                             "busy": len(busy)}, status_code=409)
    with _set_lock:
        status, body = store.save(payload)
    if status == 200:
        if busy:
            log.warning("Einstellungen trotz %d offener Aufträge gespeichert – Neustart verwirft die Warteschlange", len(busy))
        setupcore.restart_later()
    return JSONResponse(body, status_code=status)


def abs_():
    if not ABS:
        raise HTTPException(404, t("Audiobookshelf ist nicht konfiguriert"))
    return ABS


@app.get("/api/libraries")
def libraries():
    return [{"id": l["id"], "name": l["name"]}
            for l in abs_().libraries() if l.get("mediaType", "book") == "book"]


@app.get("/api/libraries/{lib}/items")
def items(lib: str, page: int = Query(0, ge=0), limit: int = Query(48, ge=1, le=200),
          sort: str = Query("media.metadata.title"), desc: bool = False):
    if sort not in ("media.metadata.title", "addedAt", "media.duration", "media.metadata.authorName"):
        sort = "media.metadata.title"
    d = abs_().items(lib, limit, page, sort, desc)
    return {"items": [simplify(i) for i in d.get("results", [])], "total": d.get("total", 0),
            "page": page, "limit": limit}


@app.get("/api/libraries/{lib}/search")
def search(lib: str, q: str = Query(..., min_length=1, max_length=200)):
    d = abs_().search(lib, q)
    return {"items": [simplify(b["libraryItem"]) for b in d.get("book", []) if b.get("libraryItem")]}


@app.get("/api/libraries/{lib}/collections")
def collections(lib: str):
    return [{"id": c["id"], "name": c["name"], "count": len(c.get("books") or [])}
            for c in abs_().collections(lib)]


@app.get("/api/libraries/{lib}/collections/{cid}")
def collection_items(lib: str, cid: str):
    for c in abs_().collections(lib):
        if c.get("id") == cid:
            return {"id": cid, "name": c["name"], "items": [simplify(b) for b in c.get("books") or []]}
    raise HTTPException(404, t("Sammlung nicht gefunden"))


@app.get("/api/libraries/{lib}/series")
def series(lib: str):
    out = [{"id": s["id"], "name": s["name"], "count": len(s.get("books") or []),
            "coverId": (s.get("books") or [{}])[0].get("id")} for s in abs_().series(lib)]
    return sorted(out, key=lambda s: s["name"].lower())


@app.get("/api/libraries/{lib}/series/{sid}/items")
def series_items(lib: str, sid: str, page: int = Query(0, ge=0), limit: int = Query(48, ge=1, le=200)):
    check_id(sid)
    flt = "series." + base64.b64encode(sid.encode()).decode()
    d = abs_().items(lib, limit, page, "sequence", False, filter=flt)
    return {"items": [simplify(i) for i in d.get("results", [])], "total": d.get("total", 0),
            "page": page, "limit": limit}


_cover_cache = {}  # id -> (zeit, bytes, ctype); klein gehalten


@app.get("/api/cover/{item_id}")
def cover(item_id: str):
    check_id(item_id)
    hit = _cover_cache.get(item_id)
    if not hit or time.time() - hit[0] > 3600:
        res = abs_().cover(item_id)
        if not res:
            return Response(status_code=404)
        if len(_cover_cache) > 500:
            _cover_cache.clear()
        hit = (time.time(), *res)
        _cover_cache[item_id] = hit
    return Response(hit[1], media_type=hit[2], headers={"Cache-Control": "private, max-age=86400"})


# ---------------------------------------------------------------- Navidrome (nur lesend)

ND_SORT = {"addedAt:1": "newest", "media.metadata.title:0": "alphabeticalByName",
           "media.metadata.authorName:0": "alphabeticalByArtist"}


def nd():
    if not ND:
        raise HTTPException(404, t("Navidrome ist nicht konfiguriert"))
    return ND


def nd_lib(lib):
    if not lib.isdigit():
        raise HTTPException(422, t("ungültiger Musikordner"))
    return int(lib)


@app.get("/api/nd/libraries")
def nd_libraries():
    return [{"id": str(f["id"]), "name": f["name"]} for f in nd().folders()]


@app.get("/api/nd/libraries/{lib}/items")
def nd_items(lib: str, page: int = Query(0, ge=0), limit: int = Query(48, ge=1, le=200),
             sort: str = Query("media.metadata.title"), desc: bool = False):
    typ = ND_SORT.get(f"{sort}:{int(desc)}", "alphabeticalByName")
    al = nd().albums(nd_lib(lib), typ, limit, page * limit)
    # Subsonic liefert keine Gesamtzahl: bei voller Seite gibt es evtl. mehr
    total = page * limit + len(al) + (1 if len(al) == limit else 0)
    return {"items": [simplify_nd(a) for a in al], "total": total, "page": page, "limit": limit}


def simplify_song(s):
    cov = s.get("coverArt")
    return {"source": "nd", "lib": None, "id": s.get("id"), "track": "", "title": s.get("title") or "", "artist": s.get("artist") or "",
            "album": s.get("album") or "", "duration": s.get("duration") or 0,
            "cover": f"/api/nd/cover/{cov}" if cov else None}


def iso_ts(v):
    """ISO-Zeit (Subsonic „created“) -> Unix-Sekunden, 0 wenn unbekannt."""
    try:
        return datetime.datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return 0


def simplify_playlist(p):
    pid = p.get("id") or ""
    cov = p.get("coverArt")
    return {"id": pid, "source": "nd", "kind": "playlist", "mark": id8(pid, "nd", "playlist"),
            "title": p.get("name") or "", "author": p.get("owner") or "", "series": "Playlist",
            "duration": p.get("duration") or 0, "files": p.get("songCount"), "hasCover": bool(cov),
            "cover": f"/api/nd/cover/{cov}" if cov else None, "seq": None, "added": iso_ts(p.get("created"))}


@app.get("/api/nd/libraries/{lib}/search")
def nd_search(lib: str, q: str = Query(..., min_length=1, max_length=200)):
    albums, songs = nd().search(nd_lib(lib), q, songs=50)
    return {"items": [simplify_nd(a) for a in albums], "songs": [simplify_song(s) for s in songs]}


@app.get("/api/nd/albums/{aid}/songs")
def nd_album_songs(aid: str):
    from .worker import nd_tracks
    a = nd().album(aid)
    return {"id": aid, "name": a.get("name") or "", "songs": [simplify_song({**s, "coverArt": s.get("coverArt") or a.get("coverArt")})
                                                              for s in nd_tracks(a)]}


@app.get("/api/nd/playlists")
def nd_playlists():
    return sorted((simplify_playlist(p) for p in nd().playlists()), key=lambda p: p["title"].lower())


@app.get("/api/nd/libraries/{lib}/series")
def nd_artists(lib: str):
    out = [{"id": a["id"], "name": a.get("name") or "", "count": a.get("albumCount") or 0,
            "cover": f"/api/nd/cover/{a['coverArt']}" if a.get("coverArt") else None}
           for a in nd().artists(nd_lib(lib))]
    return sorted(out, key=lambda a: a["name"].lower())


@app.get("/api/nd/libraries/{lib}/series/{sid}/items")
def nd_artist_albums(lib: str, sid: str, page: int = Query(0, ge=0), limit: int = Query(200, ge=1, le=500)):
    al = nd().artist(sid).get("album") or []
    al.sort(key=lambda a: (a.get("year") or 0, (a.get("name") or "").lower()))
    return {"items": [simplify_nd(a) for a in al[page * limit:(page + 1) * limit]], "total": len(al),
            "page": page, "limit": limit}


ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_nd_cover_cache = {}


@app.get("/api/nd/cover/{cover_id}")
def nd_cover(cover_id: str):
    check_id(cover_id)
    hit = _nd_cover_cache.get(cover_id)
    if not hit or time.time() - hit[0] > 3600:
        res = nd().cover(cover_id)
        if not res:
            return Response(status_code=404)
        if len(_nd_cover_cache) > 500:
            _nd_cover_cache.clear()
        hit = (time.time(), *res)
        _nd_cover_cache[cover_id] = hit
    return Response(hit[1], media_type=hit[2], headers={"Cache-Control": "private, max-age=86400"})


# ---------------------------------------------------------------- Plex (nur lesend)

def plex():
    if not PLEX:
        raise HTTPException(404, t("Plex ist nicht konfiguriert"))
    return PLEX


def simplify_plex(a, kind="album"):
    rk, cov = str(a.get("ratingKey") or ""), cover_id(a)
    pl = kind == "playlist"
    return {"id": rk, "source": "plex", "kind": kind, "mark": id8(rk, "plex", kind), "title": a.get("title") or "",
            "author": "" if pl else a.get("parentTitle") or "", "series": "Playlist" if pl else str(a.get("year") or ""),
            "duration": num(a.get("duration")) / 1000, "files": num(a.get("leafCount")) or None, "hasCover": bool(cov),
            "cover": f"/api/plex/cover/{cov}" if cov else None, "seq": None, "added": num(a.get("addedAt"))}


@app.get("/api/plex/libraries")
def plex_libraries():
    return plex().libraries()


@app.get("/api/plex/libraries/{lib}/items")
def plex_items(lib: str, page: int = Query(0, ge=0), limit: int = Query(48, ge=1, le=200),
               sort: str = Query("media.metadata.title"), desc: bool = False):
    al, total = plex().albums(lib, f"{sort}:{int(desc)}", page * limit, limit)
    return {"items": [simplify_plex(a) for a in al], "total": total, "page": page, "limit": limit}


@app.get("/api/plex/libraries/{lib}/search")
def plex_search(lib: str, q: str = Query(..., min_length=1, max_length=200)):
    albums, songs = plex().search(lib, q)
    return {"items": [simplify_plex(a) for a in albums],
            "songs": [{"source": "plex", "lib": None, "id": str(s["ratingKey"]), "track": "", "title": s.get("title") or "",
                       "artist": track_artist(s), "album": s.get("parentTitle") or "", "duration": num(s.get("duration")) / 1000}
                      for s in songs]}


@app.get("/api/plex/playlists")
def plex_playlists():
    return sorted((simplify_plex(p, "playlist") for p in plex().playlists()), key=lambda p: p["title"].lower())


@app.get("/api/plex/libraries/{lib}/series")
def plex_artists(lib: str):
    out = []
    for a in plex().artists(lib):
        cov = cover_id(a)
        out.append({"id": str(a["ratingKey"]), "name": a.get("title") or "", "count": num(a.get("childCount")) or None,
                    "cover": f"/api/plex/cover/{cov}" if cov else None})
    return out


@app.get("/api/plex/libraries/{lib}/series/{sid}/items")
def plex_artist_albums(lib: str, sid: str, page: int = Query(0, ge=0), limit: int = Query(200, ge=1, le=500)):
    al = plex().artist_albums(lib, sid)
    return {"items": [simplify_plex(a) for a in al[page * limit:(page + 1) * limit]], "total": len(al), "page": page, "limit": limit}


_plex_cover_cache = {}


@app.get("/api/plex/cover/{cid}")
def plex_cover(cid: str):
    hit = _plex_cover_cache.get(cid)
    if not hit:  # die ID enthält den Stand des Bildes, ein neues Cover hat also eine neue ID
        hit = plex().cover(cid)
        if not hit:
            return Response(status_code=404)
        if len(_plex_cover_cache) > 500:
            _plex_cover_cache.clear()
        _plex_cover_cache[cid] = hit
    return Response(hit[0], media_type=hit[1], headers={"Cache-Control": "private, max-age=86400"})


# ---------------------------------------------------------------- Dateiquelle (NAS per NFS/SMB, nur lesend)

FSID = r"^(-|[A-Za-z0-9_-]{1,1400})$"


def fs():
    if not FS:
        raise HTTPException(404, t("Dateiquelle ist nicht konfiguriert"))
    return FS


@app.get("/api/fs/libraries")
def fs_libraries():
    return [{"id": str(i), "name": n} for i, (n, _) in enumerate(fs().roots)]


@app.get("/api/fs/libraries/{lib}/browse")
def fs_browse(lib: str, path: str = Query("-", pattern=FSID)):
    return fs().browse(lib, path)


@app.get("/api/fs/libraries/{lib}/search")
def fs_search(lib: str, q: str = Query(..., min_length=1, max_length=200)):
    return {"items": fs().search(lib, q)}


@app.get("/api/fs/libraries/{lib}/cover/{item_id}")
def fs_cover(lib: str, item_id: str):
    if not re.match(FSID, item_id):
        raise HTTPException(422, t("ungültige Ordner-ID"))
    res = fs().cover(lib, item_id)
    if not res:
        return Response(status_code=404)
    return Response(res[0], media_type=res[1], headers={"Cache-Control": "private, max-age=3600"})


PRESENT_TTL = 120  # s; eigene Übertragungen und „Bibliothek neu einlesen“ wirken sofort


def _index(fresh=False):
    """Stand der TeddyCloud-Bibliothek. Einlesen ist teuer (TeddyCloud öffnet dabei jede Datei), darum gemerkt."""
    return LIBRARY.scan(TC, CFG.tc_scan_bases, since=time.time() - (0 if fresh else PRESENT_TTL))


@app.get("/api/present")
def present():
    """Was liegt in TeddyCloud? tafs: je Kennzeichen die Pfade (relativ zur Bibliothek; ganze TAF zuerst, Teile nach
    Nummer). partial: was als Teil von Sammel-TAFs, Playlists oder Zusammenstellungen vorhanden ist (siehe library)."""
    idx = _index()
    return {"base": CFG.tc_base, "ids": sorted(idx.by_mark), "tafs": {m: idx.paths(m) for m in sorted(idx.by_mark)},
            "partial": LIBRARY.contained(idx)}


class LinkRequest(BaseModel):
    item: str = Field(pattern=r"^(?:abs|nd|plex|fs):(?:pl|)?:?[A-Za-z0-9_\-./=+]{1,200}$")
    linked: bool = True


@app.post("/api/links")
def set_link(req: LinkRequest):
    """Von Hand als „in TeddyCloud vorhanden“ markieren bzw. die Markierung oder Verknüpfung aufheben.
    Für Inhalte, die schon da sind, aber nicht von teddybridge stammen oder aus einer anderen Quelle kamen."""
    if READONLY:
        raise HTTPException(403, t("Nur-Lese-Modus: Übertragen ist deaktiviert"))
    if req.linked:
        LIBRARY.link(req.item, "", "manual")
    else:
        LIBRARY.unlink(req.item)
    return {"ok": True}


class FsMatchRequest(BaseModel):
    lib: str = Field(max_length=10)
    ids: list[str] = Field(max_length=200)


@app.post("/api/fs/match")
def fs_match(req: FsMatchRequest):
    """Ordner der Dateiquelle mit übertragenen Dateien abgleichen: gleiche Prüfsummen wie die Quelldateien
    einer vorhandenen TAF (z. B. dasselbe Album, früher aus Plex übertragen) -> verknüpfen."""
    if not FS:
        raise HTTPException(404, t("Dateiquelle ist nicht konfiguriert"))
    idx, have, linked, checked = _index(), LIBRARY.links(), 0, 0
    for iid in req.ids:
        try:
            mark = FS.mark(req.lib, iid)
            key = item_key("fs", req.lib, iid, mark=mark)
            if mark in idx.by_mark or key in have:
                continue
            _, _, files, _ = FS.item(req.lib, iid)
            if not files or len(files) > 300:
                continue
            checked += 1
            hit = LIBRARY.match(idx, [LIBRARY.cached_fp(p) for p in files])
            if hit:
                LIBRARY.link(key, hit, "files")
                linked += 1
        except (ApiError, OSError, HTTPException) as e:
            log.info("Abgleich %s übersprungen: %s", iid, e)
    return {"checked": checked, "linked": linked}


@app.post("/api/present/rescan")
def rescan():
    idx = _index(fresh=True)
    return {"tafs": len(idx.tafs), "known": sum(1 for x in idx.tafs if x.mark)}


def _first_scan():
    """Beim Start im Hintergrund: übernimmt vorhandene TAFs in die Datenbank, die erste Seite ist dann schneller da."""
    try:
        idx = _index()
        log.info("Bibliothek eingelesen: %d TAFs, davon %d zugeordnet", len(idx.tafs), sum(1 for x in idx.tafs if x.mark))
    except Exception as e:
        log.warning("Bibliothek beim Start nicht lesbar (%s)", e if isinstance(e, ApiError) else type(e).__name__)


threading.Thread(target=_first_scan, daemon=True, name="first-scan").start()


class ModelSpec(BaseModel):
    """Eigenes Modell beim Zuweisen anlegen oder wiederverwenden (#7)."""
    model: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    series: str = Field("", max_length=200)
    episodes: str = Field("", max_length=200)
    pic: str = Field("", max_length=500)
    cover: str = Field("", max_length=300)  # Cover des Eintrags (teddybridge-Adresse) als Bild hochladen, wenn kein pic
    reuse: bool = False  # Modell mit dieser ID gibt es schon: so lassen und nur verwenden
    link: bool = True    # Audio-ID und Hash der TAF dem Modell zuordnen
    figure: bool = False  # auch der Figur dieses Modell geben (sonst bleibt sie erkennbar, das Modell gilt nur für den Inhalt)

    @field_validator("pic")
    @classmethod
    def _pic(cls, v):
        if not models.valid_pic(v):
            raise ValueError(t("ungültiges Bild"))
        return v

    @field_validator("series", "episodes")
    @classmethod
    def _text(cls, v):
        if CTRL_RE.search(v):
            raise ValueError(t("ungültige Zeichen"))
        return v.strip()


class ReserveRequest(BaseModel):
    ruid: str | None = Field(None, pattern=r"^[0-9a-f]{16}$")  # None = Vormerkung entfernen
    expect: str = Field("", max_length=2000)
    model: ModelSpec | None = None


@app.get("/api/tracks")
def track_list(source: str = Query(..., pattern=r"^(abs|nd|plex|fs)$"), id: str = Query(..., pattern=FSID),
               lib: str | None = Query(None, pattern=r"^[A-Za-z0-9_-]{1,64}$"), kind: str = Query("album", pattern=r"^(album|playlist)$")):
    """Einzelne Titel (Dateien bzw. Kapitel einer m4b) eines Hörspiels/Albums/einer Playlist, für Zusammenstellungen."""
    if source == "abs":
        abs_()
    elif source == "nd":
        nd()
    elif source == "plex":
        plex()
    else:
        fs()
    if source != "fs":
        check_id(id)
    name, trs = TRACKS.listing(source, lib, id, kind)
    idx = _index()
    where = LIBRARY.where(idx, [x["ref"] for x in trs])
    whole = idx.paths(id8(id, source, kind) if source != "fs" else FS.mark(lib, id))[:1]  # das Album selbst als TAF
    stem = lambda p: os.path.splitext(os.path.basename(p))[0]  # noqa: E731
    return {"id": id, "name": name,
            "tracks": [{**public(x), "in": sorted({stem(p) for p in whole + where[x["ref"]]})[:5]} for x in trs]}


class TrackRef(BaseModel):
    source: str = Field(pattern=r"^(abs|nd|plex|fs)$")
    lib: str | None = Field(None, pattern=r"^[A-Za-z0-9_-]{1,64}$")
    id: str = Field(pattern=FSID)
    track: str = Field("", pattern=r"^[A-Za-z0-9_-]{0,100}$")
    title: str = Field("", max_length=500)  # nur für Meldungen
    join: bool = False  # mit dem vorherigen Titel zu einem Kapitel verbinden


class JobItem(BaseModel):
    id: str = Field(pattern=FSID)  # Dateiquelle: base64url des relativen Pfads, sonst max. 64 Zeichen (unten geprüft)
    title: str = Field("", max_length=500)
    artist: str = Field("", max_length=200)  # Serie/Autor/Künstler: nur als Vorschlag für ein eigenes Modell
    joins: list[bool] | None = Field(None, max_length=3000)  # eigene Kapitel: je Titel (wie /api/tracks) „mit dem davor verbinden“
    split: bool = False
    merge: bool = False  # >99 Dateien: kürzeste Nachbarn zu einer TAF zusammenfügen (statt aufteilen)
    parts_min: int = Field(0, ge=0, le=600)  # >0: in Teile von etwa so vielen Minuten aufteilen (Oberfläche: 60)
    source: str = Field("abs", pattern=r"^(abs|nd|plex|fs|mix)$")  # mix = Zusammenstellung (kind tracks)
    lib: str | None = Field(None, pattern=r"^[A-Za-z0-9_-]{1,64}$")
    # songs = eigene Playlist nur aus Navidrome (API bis 1.6); tracks = Zusammenstellung aus beliebigen Quellen
    kind: str = Field("album", pattern=r"^(album|playlist|songs|tracks)$")
    tracks: list[TrackRef] = Field(default_factory=list, max_length=500)
    songs: list[str] = Field(default_factory=list, max_length=500)


class JobRequest(BaseModel):
    subfolder: str | None = Field(None, max_length=500)  # None/leer = automatische Ablage
    items: list[JobItem] = Field(min_length=1, max_length=500)
    bundle: str | None = Field(None, max_length=120)  # Name einer Sammel-TAF: alle items in *eine* TAF
    chapter_min: int = Field(0, ge=0, le=120)  # Dateien ohne Kapitelmarken: etwa alle n min ein Kapitel (0 = aus)
    tonie: ReserveRequest | None = None  # gleich beim Einreihen vormerken (nur bei genau einem Auftrag)
    model: ModelSpec | None = None       # eigenes Modell ohne Figur: nach dem Übertragen anlegen/verknüpfen (#7)


@app.post("/api/jobs")
def submit(req: JobRequest):
    if READONLY:
        raise HTTPException(403, t("Nur-Lese-Modus: Übertragen ist deaktiviert"))
    used = {i.source for i in req.items} | {x.source for i in req.items for x in i.tracks}
    if "abs" in used and not ABS:
        raise HTTPException(400, t("Audiobookshelf ist nicht konfiguriert"))
    if "nd" in used and not ND:
        raise HTTPException(400, t("Navidrome ist nicht konfiguriert"))
    if "plex" in used and not PLEX:
        raise HTTPException(400, t("Plex ist nicht konfiguriert"))
    if "fs" in used and not FS:
        raise HTTPException(400, t("Dateiquelle ist nicht konfiguriert"))
    for i in req.items:
        if i.source != "fs" and not ID.match(i.id):
            raise HTTPException(422, t("ungültige ID"))
        if i.source == "plex" and not PLEX_KEY.match(i.id):
            raise HTTPException(422, t("ungültige ID"))
        if i.source == "fs":
            if not (i.lib or "").isdigit():
                raise HTTPException(422, t("Dateiquelle: Freigabe fehlt"))
            FS.resolve(i.lib, i.id)  # wirft bei ungültigem Pfad / ausserhalb der Freigabe
        if i.split and i.merge:
            raise HTTPException(422, t("entweder Aufteilen oder Zusammenfügen"))
        if i.parts_min and (i.split or i.merge):
            raise HTTPException(422, t("entweder Teile nach Dauer oder Aufteilen/Zusammenfügen"))
        if i.parts_min and req.bundle is not None:
            raise HTTPException(422, t("eine Sammel-TAF kann nicht nach Dauer aufgeteilt werden"))
        if 0 < i.parts_min < 10:
            raise HTTPException(422, t("Teile nach Dauer: mindestens 10 min"))
        if (i.kind == "tracks") != (i.source == "mix") or (i.tracks and i.kind != "tracks"):
            raise HTTPException(422, t("Zusammenstellung: ungültige Angaben"))
        if i.kind == "tracks":
            if not i.tracks:
                raise HTTPException(422, t("Zusammenstellung: keine Titel ausgewählt"))
            if not i.title.strip():
                raise HTTPException(422, t("Zusammenstellung: Name fehlt"))
            if req.bundle is not None:
                raise HTTPException(422, t("Zusammenstellung: nicht zusätzlich als Sammel-TAF möglich"))
            i.tracks[0].join = False
            for x in i.tracks:
                if x.source == "fs":
                    if not (x.lib or "").isdigit():
                        raise HTTPException(422, t("Dateiquelle: Freigabe fehlt"))
                    FS.resolve(x.lib, x.id)
                else:
                    if not (PLEX_KEY if x.source == "plex" else ID).match(x.id):
                        raise HTTPException(422, t("ungültige ID"))
                    x.lib = None  # gehört nicht zum Titel: gleiche Titel = gleiches Kennzeichen
            continue
        if i.kind != "album" and i.source != "nd" and not (i.kind == "playlist" and i.source == "plex"):
            raise HTTPException(422, t("Playlists gibt es nur bei Navidrome und Plex"))
        if i.kind == "songs":
            if not i.songs or not all(ID.match(x) for x in i.songs):
                raise HTTPException(422, t("eigene Playlist: ungültige oder leere Titelliste"))
            if not i.title.strip():
                raise HTTPException(422, t("eigene Playlist: Name fehlt"))
    bundle = None
    if req.bundle is not None:
        bundle = req.bundle.strip()
        if not bundle:
            raise HTTPException(422, t("Sammel-TAF: Name fehlt"))
        if len(req.items) < 2:
            raise HTTPException(422, t("Sammel-TAF: mindestens zwei Einträge auswählen"))
        if len({(i.source, i.lib, i.id, i.kind) for i in req.items}) != len(req.items):
            raise HTTPException(422, t("Sammel-TAF: ein Eintrag ist doppelt ausgewählt"))
    if 0 < req.chapter_min < 3:
        raise HTTPException(422, t("Kapitel nach Dauer: mindestens 3 min"))
    sub = (req.subfolder or "").strip() or None
    if sub:
        clean_folder(sub)
    tonie = None
    model = req.model.model_dump() if req.model else None
    if model:
        if len(req.items) != 1 and bundle is None:
            raise HTTPException(422, t("Eigenes Modell geht nur bei einem einzelnen Auftrag"))
        if req.tonie and req.tonie.ruid:
            raise HTTPException(422, t("Modell mit Figur: im Tonie-Teil angeben"))
        model["figure"] = False  # ohne Figur wird keine Figur verändert
    if req.tonie and req.tonie.ruid:
        if len(req.items) != 1 and bundle is None:
            raise HTTPException(422, t("Tonie vormerken geht nur bei einem einzelnen Auftrag"))
        try:
            cur = _current(req.tonie.ruid, req.tonie.expect)
        except AssignError as e:
            raise HTTPException(e.status, str(e)) from None
        tonie = {"ruid": req.tonie.ruid, "name": cur["name"], "expect": cur["source"],
                 "model": req.tonie.model.model_dump() if req.tonie.model else None}
    try:
        bid = QUEUE.submit([i.model_dump() for i in req.items], sub, bundle=bundle, chapter_min=req.chapter_min,
                           tonie=tonie, model=model)
    except Reserved as e:
        raise HTTPException(409, t("„{name}“ ist schon für „{title}“ vorgemerkt", name=tonie["name"], title=str(e))) from None
    if tonie:
        log.info("Stapel %s: Tonie %s (%s) vorgemerkt", bid, tonie["ruid"], tonie["name"])
    return {"batch": bid}


# ---------- Tonie zuweisen (seit 1.5)
# Einzige Änderung an bestehenden TeddyCloud-Einstellungen: die Quelle einer vorhandenen Figur, nur auf Knopfdruck
# mit Bestätigung, nur eigene TAFs. Wie die TeddyCloud-Oberfläche: source=lib://…, dazu nocloud=true und live=false.

RUID = re.compile(r"^[0-9a-f]{16}$")
CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_tonies = {"t": 0.0, "list": [], "pics": {}}
_pic_cache = {}
_assign_lock = threading.Lock()


def _tonie_list(fresh=False):
    if fresh or time.time() - _tonies["t"] > 30:
        out, pics = [], {}
        for tg in TC.tags():
            ruid = str(tg.get("ruid") or "").lower()
            if not RUID.match(ruid) or tg.get("type") not in (None, "tag"):
                continue
            info = tg.get("tonieInfo") if isinstance(tg.get("tonieInfo"), dict) else {}
            name = " – ".join(str(x) for x in (info.get("series"), info.get("episode")) if x) or ruid
            if info.get("picture"):
                pics[ruid] = str(info["picture"])
            out.append({"ruid": ruid, "name": name, "model": str(info.get("model") or ""),
                        "source": str(tg.get("source") or ""), "live": bool(tg.get("live")),
                        "nocloud": bool(tg.get("nocloud")), "hide": bool(tg.get("hide")), "pic": ruid in pics})
        out.sort(key=lambda x: (x["hide"], x["name"].lower()))
        _tonies.update(t=time.time(), list=out, pics=pics)
    return _tonies["list"]


@app.get("/api/tonies")
def tonies():
    return {"tonies": _tonie_list(), "readonly": READONLY}


@app.get("/api/tonies/{ruid}/picture")
def tonie_picture(ruid: str):
    if not RUID.match(ruid):
        raise HTTPException(404)
    if ruid not in _pic_cache:
        url = _tonies["pics"].get(ruid)
        if not url:
            raise HTTPException(404)
        try:  # Adresse kommt von TeddyCloud (tonies.json), nie aus der Anfrage
            if url.startswith("/"):
                r = TC.raw_get(url, "Tonie-Bild")
            elif url.startswith(("https://", "http://")):
                r = httpx.get(url, timeout=10, follow_redirects=True)
            else:
                raise HTTPException(404)
        except (ApiError, httpx.HTTPError):
            raise HTTPException(404) from None
        ctype = r.headers.get("content-type", "").split(";")[0].strip()
        if r.status_code != 200 or not ctype.startswith("image/") or ctype == "image/svg+xml" or len(r.content) > 3 << 20:
            raise HTTPException(404)
        if len(_pic_cache) > 500:
            _pic_cache.clear()
        _pic_cache[ruid] = (ctype, r.content)
    ctype, data = _pic_cache[ruid]
    return Response(data, media_type=ctype, headers={"Cache-Control": "private, max-age=86400"})


class AssignRequest(BaseModel):
    ruid: str = Field(pattern=r"^[0-9a-f]{16}$")
    path: str = Field(min_length=5, max_length=1000)  # TAF relativ zur Bibliothek, z. B. teddybridge/Kinder/x [id].taf
    expect: str = Field("", max_length=2000)          # Quelle, die der Nutzer beim Bestätigen gesehen hat
    model: ModelSpec | None = None                    # dazu ein eigenes Modell (sonst bleibt das Modell der Figur)


class AssignError(Exception):
    def __init__(self, status, msg):
        super().__init__(msg)
        self.status = status


def _check_path(path):
    """Prüfung ohne TeddyCloud-Zugriff auf die Datei. -> neue Quelle lib://…"""
    parts = path.split("/")
    if not path.lower().endswith(".taf") or any(p in ("", ".", "..") or p.startswith("_src_") for p in parts) \
            or CTRL_RE.search(path) or "\\" in path:
        raise AssignError(422, t("ungültiger TAF-Pfad"))
    if not any(not b or path.startswith(b + "/") for b in CFG.tc_scan_bases):
        raise AssignError(422, t("nur TAFs aus dem eigenen Basisordner können zugewiesen werden"))
    new = "lib://" + path
    if len(new.encode()) > 255:  # TeddyCloud speichert höchstens 255 Bytes und kürzt sonst stillschweigend
        raise AssignError(422, t("Pfad zu lang für TeddyCloud ({n} von max. 255 Bytes) – Ordner oder Titel kürzen",
                                 n=len(new.encode())))
    return new


def _current(ruid, expect):
    """Aktuelle Figur; Abbruch, wenn es sie nicht gibt oder die Belegung nicht mehr der bestätigten entspricht."""
    cur = next((x for x in _tonie_list(fresh=True) if x["ruid"] == ruid), None)
    if not cur:
        raise AssignError(404, t("Tonie nicht gefunden (nur bestehende Figuren)"))
    if cur["source"] != expect:
        raise AssignError(409, t("Die Belegung von „{name}“ hat sich inzwischen geändert – bitte neu auswählen",
                                 name=cur["name"]))
    return cur


COVER_RE = re.compile(r"^/api/(?:cover/(?P<abs>[^/]+)|nd/cover/(?P<nd>[^/]+)|plex/cover/(?P<plex>[^/]+)|"
                      r"fs/libraries/(?P<lib>\d+)/cover/(?P<fs>[^/]+))$")


def _with_cover(model):
    """Cover für ein neues Modell holen (dieselben Wege wie die Kachelbilder). Ohne Cover: Modell ohne Bild."""
    if not model or model.get("pic") or model.get("reuse") or not model.get("cover"):
        return model
    m = COVER_RE.match(model["cover"])
    try:
        r = (cover(m["abs"]) if m["abs"] else nd_cover(m["nd"]) if m["nd"] else plex_cover(m["plex"]) if m["plex"]
             else fs_cover(m["lib"], m["fs"])) if m else None
    except (HTTPException, ApiError) as e:
        log.warning("Cover für Modell %s nicht geladen: %s", model["model"], e)
        r = None
    if r is not None and r.status_code == 200 and r.media_type.startswith("image/") and r.media_type != "image/svg+xml":
        return {**model, "_cover": (r.body, r.media_type)}
    return model


def assign_tonie(ruid, path, expect, model=None):
    """Eine eigene TAF einer bestehenden Figur zuweisen (wie die TeddyCloud-Oberfläche). -> {name, old, new, model}
    model: {model, series, episodes, pic, reuse, link} – vorher ein eigenes Modell anlegen/verwenden und der Figur geben."""
    if READONLY:
        raise AssignError(403, t("Nur-Lese-Modus: Zuweisen ist deaktiviert"))
    new = _check_path(path)
    parent, _, name = path.rpartition("/")  # parent "" = oberste Ebene (nur mit TC_BASE=/)
    if not any(f.get("name") == name and not f.get("isDirectory") for f in TC.list_dir(parent) or []):
        raise AssignError(404, t("TAF nicht gefunden: {path}", path=path))
    mid = None
    with _assign_lock:
        cur = _current(ruid, expect)
        if model:  # zuerst: scheitert das Modell, bleibt die Figur unverändert
            mid = models.apply(TC, _with_cover(model), path)
            if model.get("figure") and cur["model"] != mid:
                TC.set_tag(ruid, "tonie_model", mid)
        if cur["source"] != new:
            TC.set_tag(ruid, "source", new)
        if not cur["nocloud"]:
            TC.set_tag(ruid, "nocloud", "true")
        if cur["live"]:
            TC.set_tag(ruid, "live", "false")
        after = next((x for x in _tonie_list(fresh=True) if x["ruid"] == ruid), None)
        if not after or after["source"] != new:
            raise ApiError(t("TeddyCloud hat die Zuweisung nicht übernommen (gelesen: {src})",
                             src=(after or {}).get("source") or "–"))
    if cur["source"] != new:
        log.info("Tonie %s (%s) zugewiesen: Quelle %r -> %r", ruid, cur["name"], cur["source"] or "", new)
    if mid:
        log.info("Tonie %s: Modell %s (%s, %s)", ruid, mid, "verknüpft mit der TAF" if model.get("link") else "ohne Audio",
                 "auch für die Figur" if model.get("figure") else "Figur behält ihr Modell")
    return {"name": cur["name"], "old": cur["source"], "new": new, "model": mid}


@app.get("/api/models")
def custom_models():
    """Eigene Modelle aus TeddyCloud (für Vorschlag und „schon vorhanden“). supported False: TeddyCloud zu alt."""
    entries = TC.custom_models()
    if entries is None:
        return {"supported": False, "models": []}
    return {"supported": True, "models": [models.public(e) for e in entries if e.get("model")]}


@app.get("/api/custom-img")
def custom_img(dir: str = ""):
    """Bilder und Unterordner in TeddyCloud unter www/custom_img."""
    d = dir.strip("/")
    if not models.valid_img_dir(d) or len(d) > 300:
        raise HTTPException(422, t("ungültiger Ordner"))
    files = TC.custom_img(d)
    if files is None:
        raise HTTPException(502, t("TeddyCloud: Bilder konnten nicht gelesen werden"))
    pre = f"/custom_img/{d}/" if d else "/custom_img/"
    return {"dir": d, "dirs": sorted((f["name"] for f in files if f["isDir"]), key=str.lower),
            "images": [{"name": f["name"], "pic": pre + f["name"]}
                       for f in sorted(files, key=lambda f: f["name"].lower())
                       if not f["isDir"] and f["name"].lower().endswith(models.IMG_EXT)
                       and not f["name"].lower().endswith(".svg")]}


@app.get("/api/custom-img/file")
def custom_img_file(pic: str):
    """Vorschau eines Bildes aus custom_img (nur dieser Ordner, nur Bilder, kein SVG)."""
    if not pic or not models.valid_pic(pic) or pic.lower().endswith(".svg"):
        raise HTTPException(404)
    try:
        r = TC.raw_get(urllib.parse.quote(pic), "Bild")
    except ApiError:
        raise HTTPException(404) from None
    ctype = r.headers.get("content-type", "").split(";")[0].strip()
    if r.status_code != 200 or not ctype.startswith("image/") or ctype == "image/svg+xml" or len(r.content) > 3 << 20:
        raise HTTPException(404)
    return Response(r.content, media_type=ctype, headers={"Cache-Control": "private, max-age=3600"})


@app.post("/api/tonies/assign")
def tonie_assign(req: AssignRequest):
    try:
        return {"ok": True, **assign_tonie(req.ruid, req.path.strip(), req.expect,
                                           req.model.model_dump() if req.model else None)}
    except ApiError as e:
        raise HTTPException(502, str(e)) from None
    except AssignError as e:
        raise HTTPException(e.status, str(e)) from None


@app.post("/api/jobs/{jid}/tonie")
def job_tonie(jid: int, req: ReserveRequest):
    """Tonie vormerken: wird zugewiesen, sobald der Auftrag fertig ist (erste TAF bzw. Teil 1)."""
    if READONLY:
        raise HTTPException(403, t("Nur-Lese-Modus: Zuweisen ist deaktiviert"))
    if jid not in QUEUE.jobs:
        raise HTTPException(404, t("Auftrag nicht gefunden"))
    tonie = None
    if req.ruid:
        try:
            cur = _current(req.ruid, req.expect)
        except AssignError as e:
            raise HTTPException(e.status, str(e)) from None
        tonie = {"ruid": req.ruid, "name": cur["name"], "expect": cur["source"],
                 "model": req.model.model_dump() if req.model else None}
    ok, why = QUEUE.set_tonie(jid, tonie)
    if not ok:
        if why == "missing":
            raise HTTPException(404, t("Auftrag nicht gefunden"))
        if why == "final":
            raise HTTPException(409, t("Auftrag ist schon abgeschlossen – bitte direkt zuweisen"))
        raise HTTPException(409, t("„{name}“ ist schon für „{title}“ vorgemerkt", name=tonie["name"], title=why))
    if tonie:
        log.info("Auftrag %s: Tonie %s (%s) vorgemerkt", jid, req.ruid, tonie["name"])
    return {"ok": True, "tonie": tonie}


def _auto_assign(jid, job):
    """Aufruf aus dem Worker, wenn ein Auftrag mit vorgemerktem Tonie oder eigenem Modell fertig/übersprungen ist."""
    tn, tafs = job["tonie"], job.get("tafs") or []
    if not tn:  # nur ein Modell, keine Figur: anlegen bzw. mit der TAF verknüpfen, kein Tag wird verändert
        m = job["model"]
        try:
            if m.get("link") and not tafs:
                raise ApiError(t("keine TAF gefunden"))
            mid = models.apply(TC, _with_cover(m), tafs[0] if tafs else "")
            res, ok = t("Modell „{m}“ {what}", m=mid, what=t("mit der TAF verknüpft") if m.get("link") else
                        t("verwendet") if m.get("reuse") else t("angelegt")), True
        except ApiError as e:
            res, ok = t("Modell nicht angelegt: {err}", err=str(e)), False
            log.warning("Auftrag %s: %s", jid, res)
        QUEUE._set(jid, tonie_result=res, tonie_ok=ok)
        return
    try:
        if not tafs:
            raise AssignError(404, t("keine TAF gefunden"))
        r = assign_tonie(tn["ruid"], tafs[0], tn["expect"], tn.get("model"))
        res, ok = t("Tonie „{name}“ zugewiesen (vorher: {old})", name=r["name"], old=r["old"] or t("Original-Inhalt")), True
        if r.get("model"):
            res += " · " + t("Modell „{m}“", m=r["model"])
    except (AssignError, ApiError) as e:
        res, ok = t("Tonie „{name}“ nicht zugewiesen: {err}", name=tn["name"], err=str(e)), False
        log.warning("Auftrag %s: %s", jid, res)
    QUEUE._set(jid, tonie_result=res, tonie_ok=ok)


QUEUE.on_final = _auto_assign


@app.get("/api/jobs")
def jobs():
    return QUEUE.snapshot()


@app.post("/api/jobs/{jid}/stop")
def job_stop(jid: int):
    """Laufenden Auftrag an der nächsten sicheren Stelle anhalten (ein laufendes Umwandeln wird fertig)."""
    if READONLY:
        raise HTTPException(403, t("Nur-Lese-Modus: Übertragen ist deaktiviert"))
    why = QUEUE.stop(jid)
    if why == "missing":
        raise HTTPException(404, t("Auftrag nicht gefunden"))
    if why == "notrunning":
        raise HTTPException(409, t("Dieser Auftrag läuft nicht"))
    return {"ok": True}


@app.post("/api/jobs/stop-all")
def jobs_stop_all():
    """Laufenden Auftrag anhalten und alle wartenden abbrechen. -> {stopped, cancelled}"""
    if READONLY:
        raise HTTPException(403, t("Nur-Lese-Modus: Übertragen ist deaktiviert"))
    jobs = QUEUE.snapshot()
    cancelled = sum(1 for j in jobs if j["state"] == "waiting" and QUEUE.cancel(j["id"]) is None)
    stopped = sum(1 for j in jobs if j["state"] not in ("waiting", *FINAL) and QUEUE.stop(j["id"]) is None)
    return {"stopped": stopped, "cancelled": cancelled}


@app.post("/api/jobs/{jid}/cancel")
def job_cancel(jid: int):
    """Wartenden Auftrag abbrechen. Laufende nicht: TeddyCloud lässt sich beim Umwandeln nicht anhalten."""
    if READONLY:
        raise HTTPException(403, t("Nur-Lese-Modus: Übertragen ist deaktiviert"))
    why = QUEUE.cancel(jid)
    if why == "missing":
        raise HTTPException(404, t("Auftrag nicht gefunden"))
    if why:
        raise HTTPException(409, t("Auftrag läuft schon oder ist abgeschlossen"))
    return {"ok": True}


class OrderRequest(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=1000)


@app.post("/api/jobs/order")
def job_order(req: OrderRequest):
    if READONLY:
        raise HTTPException(403, t("Nur-Lese-Modus: Übertragen ist deaktiviert"))
    QUEUE.reorder(req.ids)
    return {"ok": True}


class TrackCheck(BaseModel):
    tracks: list[TrackRef] = Field(min_length=1, max_length=500)


@app.post("/api/tracks/check")
def track_check(req: TrackCheck):
    """Gibt es die Titel einer Zusammenstellung noch? Nur lesend; je Titel status ok|missing|error (#17)."""
    refs = []
    for x in req.tracks:
        if x.source != "fs":
            check_id(x.id)
        refs.append({"source": x.source, "lib": x.lib if x.source == "fs" else None, "id": x.id, "track": x.track, "title": x.title})
    return {"items": [{"status": s, "error": m} for s, m in TRACKS.check(refs)]}


# ---------- gespeicherte Zusammenstellungen (nur die Titelliste, keine Audiodateien)

class SavedTrack(TrackRef):
    artist: str = Field("", max_length=500)
    album: str = Field("", max_length=500)
    duration: float = Field(0, ge=0, le=1e6)


class Compilation(BaseModel):
    id: int | None = None  # vorhandene überschreiben
    name: str = Field(min_length=1, max_length=120)
    tracks: list[SavedTrack] = Field(min_length=1, max_length=500)


@app.get("/api/compilations")
def compilations():
    """Alle gespeicherten, neueste zuerst; „present“: liegt genau in dieser Form schon als TAF in TeddyCloud."""
    cs = LIBRARY.compilations()
    idx = _index() if cs else None
    return {"persistent": LIBRARY.persistent,
            "items": [{**c, "present": bool(idx.paths(tracks_mark(c["tracks"])))} for c in cs]}


@app.post("/api/compilations")
def compilation_save(req: Compilation):
    if READONLY:
        raise HTTPException(403, t("Nur-Lese-Modus: Speichern ist deaktiviert"))
    name = req.name.strip()
    if not name:
        raise HTTPException(422, t("Zusammenstellung: Name fehlt"))
    req.tracks[0].join = False
    for x in req.tracks:
        if x.source != "fs":
            x.lib = None  # wie beim Übertragen: gehört nicht zum Titel
    cid = LIBRARY.save_compilation(name, [x.model_dump() for x in req.tracks], req.id)
    if cid is None:
        raise HTTPException(409, t("Zu viele gespeicherte Zusammenstellungen – bitte alte löschen"))
    return {"id": cid}


@app.delete("/api/compilations/{cid}")
def compilation_delete(cid: int):
    """Löscht nur die gespeicherte Liste, nie eine TAF."""
    if READONLY:
        raise HTTPException(403, t("Nur-Lese-Modus: Speichern ist deaktiviert"))
    if not LIBRARY.delete_compilation(cid):
        raise HTTPException(404, t("Zusammenstellung nicht gefunden"))
    return {"ok": True}


# ---------- Rezepte übertragener TAFs (zum Bearbeiten im Compilation Builder)

@app.get("/api/recipes")
def recipes():
    """Übertragene TAFs mit Rezept, neueste zuerst; „present“: liegt noch in TeddyCloud (ganz oder in Teilen)."""
    rs = LIBRARY.recipes()
    idx = _index() if rs else None
    return {"persistent": LIBRARY.persistent,
            "items": [{**r, "present": bool(idx.paths(r["mark"]))} for r in rs]}


@app.post("/api/jobs/clear")
def clear():
    QUEUE.clear_finished()
    return {"ok": True}
