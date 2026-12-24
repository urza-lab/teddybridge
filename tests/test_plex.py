#!/usr/bin/env python3
"""Plex als Quelle gegen den Mock-Server. Start: venv/bin/python tests/test_plex.py"""
import json
import os
import shutil
import subprocess
import sys
import tempfile

import httpx

import test_audio as ta
import test_e2e as e2e
from test_e2e import A, PY, ROOT, check, taf_lines, wait_http, wait_jobs

ABS_P, TC_P, APP_P, ND_P, PLEX_P = 23579, 28289, 28286, 24734, 32499
TOKEN = "plextoken-Geheim42"
CHS = [4.0, 6.0, 5.0]


def old_plex():
    """Plex lehnt „album.“-Sortierfelder mit HTTP 400 ab -> noch einmal ohne Präfix (#12)"""
    sys.path.insert(0, ROOT)
    from types import SimpleNamespace
    from app.plex import MODES, Plex
    MODES.clear()
    seen = []

    def handle(req):
        seen.append(req.url.params.get("sort"))
        if "album." in (req.url.params.get("sort") or ""):
            return httpx.Response(400)
        return httpx.Response(200, json={"MediaContainer": {"totalSize": 1, "Metadata": [{"ratingKey": "1"}]}})
    p = Plex(SimpleNamespace(plex_url="http://plex.invalid/", plex_token="x"))
    p.c = httpx.Client(base_url="http://plex.invalid/", transport=httpx.MockTransport(handle))
    al, total = p.albums("2", "addedAt:1", 0, 10)
    check(total == 1 and seen == ["album.addedAt:desc", "addedAt:desc"], f"ältere Plex-Version: Sortierung ohne Präfix wiederholt {seen}")


def ignoring_plex():
    """Plex nimmt die Sortierung an (HTTP 200), liefert aber immer dieselbe Reihenfolge (#12) -> erkennen,
    ohne Präfix versuchen, sonst selbst sortieren, über Seiten hinweg einheitlich"""
    sys.path.insert(0, ROOT)
    from types import SimpleNamespace
    from app import plex as P
    names = ["Zebra", "Apfel", "Mond", "Birne", "Kiwi", "Dattel", "Erbse", "Quitte", "Feige", "Gurke", "Olive"]
    al = [{"ratingKey": str(i + 1), "title": n, "parentTitle": "K" + n[::-1], "addedAt": 1000 + (i * 7) % 11} for i, n in enumerate(names)]

    def run(plain_works):
        seen = []

        def handle(req):
            q = req.url.params
            seen.append(q.get("sort"))
            res = al
            if plain_works and q.get("sort") and "album." not in q["sort"]:
                f, _, way = q["sort"].split(",")[0].partition(":")
                f = {"titleSort": "title", "artist.titleSort": "parentTitle"}.get(f, f)
                res = sorted(al, key=lambda a: a[f], reverse=way == "desc")
            st, sz = int(req.headers.get("X-Plex-Container-Start", 0)), int(req.headers.get("X-Plex-Container-Size", 999))
            return httpx.Response(200, json={"MediaContainer": {"totalSize": len(res), "Metadata": res[st:st + sz]}})
        P.MODES.clear()
        P.LOCAL.clear()
        p = P.Plex(SimpleNamespace(plex_url="http://plex.invalid/", plex_token="x"))
        p.c = httpx.Client(base_url="http://plex.invalid/", transport=httpx.MockTransport(handle))
        out = {}
        for so in ("addedAt:1", "media.metadata.title:0", "media.metadata.authorName:0"):
            out[so] = [a["ratingKey"] for pg in range(3) for a in p.albums("2", so, pg * 4, 4)[0]]
        return out, seen
    want = {"addedAt:1": [a["ratingKey"] for a in sorted(al, key=lambda a: -a["addedAt"])],
            "media.metadata.title:0": [a["ratingKey"] for a in sorted(al, key=lambda a: a["title"])],
            "media.metadata.authorName:0": [a["ratingKey"] for a in sorted(al, key=lambda a: a["parentTitle"])]}
    out, seen = run(False)
    check(out == want, f"Plex ignoriert die Sortierung: selbst sortiert, über Seiten einheitlich {out}")
    out, seen = run(True)
    check(out == want and "addedAt:desc" in seen, f"Plex ignoriert nur „album.“: ohne Präfix sortiert {seen}")


def main():
    old_plex()
    ignoring_plex()
    tmp = tempfile.mkdtemp(prefix="tb-plex-")
    lib, keep = os.path.join(tmp, "tclib"), os.path.join(tmp, "keep")
    ff, extra = bool(shutil.which("ffmpeg")), []
    if ff:
        os.makedirs(os.path.join(tmp, "gen"))
        m4b = os.path.join(tmp, "buch.m4b")
        ta.m4b(m4b, CHS, os.path.join(tmp, "gen"))
        st = [sum(CHS[:i]) for i in range(len(CHS))]
        extra = ["--abs-m4b", m4b, "--abs-m4b-chapters", json.dumps([[a, a + d] for a, d in zip(st, CHS)])]
    plex = f"http://127.0.0.1:{PLEX_P}"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ABS_", "ND_", "PLEX_", "FS_"))}
    env.update(PLEX_URL=plex + "/", PLEX_TOKEN=TOKEN, TC_URL=f"http://127.0.0.1:{TC_P}", LISTEN=f"127.0.0.1:{APP_P}", UI_LANG="de",
               ABS_URL=f"http://127.0.0.1:{ABS_P}", ABS_TOKEN="mocktoken")
    procs, logname = [], os.path.join(tmp, "app.log")
    log = open(logname, "w")
    try:
        procs.append(subprocess.Popen([PY, "mock/mock_servers.py", "--data", lib, "--clean", "--abs-port", str(ABS_P), "--tc-port", str(TC_P),
                                       "--nd-port", str(ND_P), "--plex-port", str(PLEX_P), "--encode-delay", "0.05", "--keep", keep, *extra], cwd=ROOT))
        procs.append(subprocess.Popen([PY, "-m", "app"], cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT))
        wait_http(f"http://127.0.0.1:{TC_P}/_mock/log")
        wait_http(f"http://127.0.0.1:{APP_P}/api/config")
        c = httpx.Client(base_url=f"http://127.0.0.1:{APP_P}", timeout=30)
        get = lambda p, **q: c.get("/api/plex/" + p, params=q).json()
        tracks = lambda iid, kind="album": c.get("/api/tracks", params={"source": "plex", "id": iid, "kind": kind}).json()["tracks"]

        def run(**body):
            c.post("/api/jobs/clear")
            r = c.post("/api/jobs", json=body)
            assert r.status_code == 200, r.text
            return wait_jobs(c, 1)[0]

        def item(iid, title, kind="album"):
            return {"items": [{"id": iid, "source": "plex", "lib": "2", "kind": kind, "title": title}]}

        def mix(title, trs):
            return {"items": [{"id": "custom", "source": "mix", "kind": "tracks", "title": title,
                               "tracks": [{k: x[k] for k in ("source", "lib", "id", "track", "title")} for x in trs]}]}
        names = lambda j: taf_lines(os.path.join(lib, j["tafs"][0]))

        print("Stöbern")
        check(c.get("/api/config").json()["sources"] == ["abs", "plex"], "Quelle plex gemeldet")
        check([x["name"] for x in get("libraries")] == ["Kindermusik", "Hörbücher"], "nur Musikbibliotheken (keine Filme)")
        d = get("libraries/2/items", limit=48, page=0)
        d2 = get("libraries/2/items", limit=48, page=1)
        check(d["total"] == 65 and len(d["items"]) == 48 and len(d2["items"]) == 17, "Alben seitenweise mit Gesamtzahl")
        check([x["title"] for x in d["items"][:2]] == ["Abbruch", "Altes Album"] and d["items"][1]["files"] == 2 and d["items"][1]["author"] == "Rolf", "Titel A–Z, Anzahl, Künstler")
        check(get("libraries/2/items", sort="addedAt", desc=True)["items"][0]["title"] == "Lieblingslieder", "zuletzt hinzugefügt")
        # Sortierung nach Feldern des Albums, nicht des Künstlers, auch über Seiten hinweg (#12)
        tit = [x["title"] for x in d["items"] + d2["items"]]
        check(tit == sorted(tit, key=str.lower), "Titel A–Z über zwei Seiten nach Albumtitel")
        new = [x["added"] for p in (0, 1) for x in get("libraries/2/items", sort="addedAt", desc=True, limit=48, page=p)["items"]]
        check(len(new) == 65 and new == sorted(new, reverse=True), "zuletzt hinzugefügt über zwei Seiten nach Album")
        au = [(x["author"], x["title"].lower()) for p in (0, 1) for x in get("libraries/2/items", sort="media.metadata.authorName", limit=48, page=p)["items"]]
        check(au == sorted(au) and au[0][0] == "Rolf", "Künstler A–Z, darin Albumtitel")
        arts = get("libraries/2/series")
        check([a["name"] for a in arts] == ["Rolf", "Viele", "Zirkusband"], "Künstler")
        check([a["title"] for a in get("libraries/2/series/201/items")["items"]] == ["Altes Album", "Lieblingslieder"], "Alben eines Künstlers nach Jahr")
        s = get("libraries/2/search", q="rolf")
        check({a["title"] for a in s["items"]} == {"Altes Album", "Lieblingslieder"}, "Suche nach Künstler findet Alben")
        s = get("libraries/2/search", q="Zweites")
        check([x["title"] for x in s["songs"]] == ["Zweites"] and s["songs"][0]["artist"] == "Gast" and s["songs"][0]["duration"] == 61.5, "Suche findet Titel (Interpret, Dauer)")
        pls = get("playlists")
        check([p["title"] for p in pls] == ["Autofahrt"] and pls[0]["files"] == 4 and pls[0]["duration"] == 246, "nur Audio-Playlists")
        check(all(c.get(x["cover"]).headers["content-type"] == "image/png" for x in (d["items"][0], pls[0])), "Cover von Album und Playlist")
        check(all(c.get("/api/plex/cover/" + x).status_code == 404 for x in ("x-1-2", "m-1-2..", "m-1")), "nur bekannte Cover-IDs")
        check(c.get("/api/plex/libraries/2..%2Fx/items").status_code in (404, 502), "ungültige Bibliothek abgelehnt")

        print("Übertragen")
        j = run(**item("301", "Lieblingslieder"))
        check(j["state"] == "done" and names(j) == ["Erstes", "Zweites", "Drittes"], f"Album in Reihenfolge CD/Nummer ({j['state']} {j['error'] or ''})")
        check(j["folder"] == "teddybridge/Kindermusik/Rolf" and j["mark"].startswith("x"), f"Ablage Bibliothek/Künstler ({j['folder']})")
        al = next(a for a in get("libraries/2/items", limit=100)["items"] if a["id"] == "301")
        check(al["mark"] in c.get("/api/present").json()["ids"], "Album als vorhanden erkannt")
        check(run(**item("301", "x"))["state"] == "skipped", "zweites Mal: übersprungen")
        j = run(**item("901", "Autofahrt", "playlist"))
        check(j["state"] == "done" and names(j) == ["Tusch", "Erstes", "Uralt", "Drittes"] and j["folder"] == "teddybridge/Playlists",
              "Playlist: genau in der Reihenfolge von Plex, eine TAF")
        check(j["mark"] == pls[0]["mark"] and j["mark"].startswith("y"), "Playlist-Kennzeichen")
        j = run(**item("305", "Neu getaggt"))
        check(j["state"] == "done" and names(j) == ["Getaggt A", "Getaggt B"], f"Grösse in Plex veraltet (Datei neu getaggt): geht trotzdem ({j['error'] or ''})")
        j = run(**item("306", "Abbruch"))
        check(j["state"] == "error" and "Verbindungsfehler" in j["error"] and not j["tafs"], f"abgebrochener Download wird erkannt ({j['error']})")
        j = run(**item("302", "Altes Album"))
        check(j["state"] == "error" and "404" in j["error"], "fehlende Datei: klare Meldung")

        print("Zusammenstellung")
        a = c.get("/api/tracks", params={"source": "abs", "id": A}).json()["tracks"]
        pl = tracks("901", "playlist")
        check([x["title"] for x in pl] == ["Tusch", "Erstes", "Uralt", "Drittes"], "Playlist-Titel einzeln gelistet")
        j = run(**mix("Mix", [pl[3], a[0], pl[0]]))
        n = names(j)
        check(j["state"] == "done" and n[0] == "Drittes" and A in n[1] and n[2] == "Tusch", "Plex mit Audiobookshelf gemischt")
        check(c.post("/api/jobs", json=mix("x", [{**pl[0], "id": "abc"}])).status_code == 422, "ungültige Titel-ID abgelehnt")
        check(c.post("/api/jobs", json=item("30x", "x")).status_code == 422, "ungültige Album-ID abgelehnt")

        if ff:
            print("m4b-Hörbuch")
            ch = tracks("304")
            check([x["title"] for x in ch] == ["Kap 1", "Kap 2", "Kap 3"] and [round(x["duration"]) for x in ch] == [4, 6, 5], "Kapitel gelistet")
            secs = lambda j: [ta.decoded_seconds(os.path.join(keep, j["tafs"][0].replace("/", "_"), n))[0]
                              for n in sorted(os.listdir(os.path.join(keep, j["tafs"][0].replace("/", "_"))))]
            j = run(**item("304", "Kapitelbuch"))
            check(j["state"] == "done" and len(secs(j)) == 3 and all(abs(x - y) < 0.2 for x, y in zip(secs(j), CHS)), "ganzes Buch: an den Kapiteln geschnitten")
            j = run(**mix("Kapitel", [ch[2], ch[0]]))
            check(j["state"] == "done" and all(abs(x - y) < 0.2 for x, y in zip(secs(j), [5, 4])), "einzelne Kapitel, andere Reihenfolge")

        print("Sicherheit und Einrichtung")
        r = c.post("/api/links", json={"item": "plex::30", "linked": True})
        part = c.get("/api/present").json()["partial"].get("plex::30", {})
        check(r.status_code == 200 and part.get("n") == -1 and part.get("link") == "manual", "von Hand als vorhanden markieren")
        c.post("/api/links", json={"item": "plex::30", "linked": False})
        check("plex::30" not in c.get("/api/present").json()["partial"], "Markierung aufheben")
        check(c.post("/api/links", json={"item": "plex::30/../x y", "linked": True}).status_code == 422, "ungültiger Schlüssel abgelehnt")
        check(c.post("/api/fs/match", json={"lib": "0", "ids": ["x"]}).status_code == 404, "Abgleich ohne Dateiquelle: 404")
        calls = httpx.get(plex + "/_mock/log").json()
        check(calls and all(x["method"] == "GET" for x in calls), "Plex: nur lesende Aufrufe")
        check(not any(TOKEN in x["path"] for x in calls), "Token nie in der Adresse")
        log.flush()
        text = open(logname).read()
        check(TOKEN not in text and TOKEN not in c.get("/").text + str(c.get("/api/config").json()) + str(c.get("/api/jobs").json()), "Token nicht in Log oder Oberfläche")
        check("Traceback" not in text, "keine unerwarteten Ausnahmen")
        probe = ("import os, sys; sys.path.insert(0, '.')\nfrom app import setupcore, config\nfrom app.clients import ApiError\n"
                 f"u={plex!r}\nprint(setupcore.test_plex({{'PLEX_URL': u, 'PLEX_TOKEN': {TOKEN!r}}}))\n"
                 "try: setupcore.test_plex({'PLEX_URL': u, 'PLEX_TOKEN': 'falsch'})\nexcept ApiError as e: print('ERR', e)\n"
                 "try: config.load({'TC_URL': 'http://x', 'PLEX_URL': u})\nexcept SystemExit as e: print('HALB', e)\n"
                 f"s=setupcore.Store('')\nv=s.resolve({{'TC_URL':'http://x','usePlex':True,'PLEX_URL':u,'PLEX_TOKEN':{TOKEN!r},'noLogin':True}})\n"
                 "print('SAVE', v['PLEX_URL']==u, config.load(v).plex_enabled, 'PLEX_TOKEN' in s.state()['secrets'], 'PLEX_TOKEN' in s.state()['values'])\n")
        penv = {k: v for k, v in env.items() if not k.startswith(("PLEX_", "ABS_", "TC_"))}
        out = subprocess.run([PY, "-c", probe], cwd=ROOT, env=penv, capture_output=True, text=True)
        o = out.stdout
        check("2 Musikbibliotheken (Kindermusik, Hörbücher)" in o, f"Verbindungstest ok ({o[:200]}{out.stderr[-300:]})")
        check("ERR Plex: Zugriff verweigert (HTTP 401" in o, "falsches Token: klare Meldung")
        check("HALB Plex: PLEX_TOKEN fehlt" in o, "halb ausgefüllt: Startabbruch")
        check("SAVE True True True False" in o, "Einrichtung speichert Plex, Token nur als „gesetzt“")
    finally:
        for p in procs:
            p.terminate()
        shutil.rmtree(tmp, ignore_errors=True)
    print("\nALLE TESTS OK" if not e2e.fails else f"\n{len(e2e.fails)} FEHLGESCHLAGEN: {e2e.fails}")
    sys.exit(1 if e2e.fails else 0)


if __name__ == "__main__":
    main()
