#!/usr/bin/env python3
"""Zusammenstellungen (Compilation Builder) gegen die Mock-Server. Start: venv/bin/python tests/test_compilation.py"""
import json
import os
import shutil
import subprocess
import sys
import tempfile

import httpx

import test_audio as ta
import test_e2e as e2e
from test_e2e import A, B, C, PY, ROOT, check, taf_lines, wait_http, wait_jobs

ABS_P, TC_P, APP_P, ND_P = 23479, 28189, 28186, 24634
M4B = "abba4b00-0000-4000-8000-00000000004b"
CHS = [4.0, 6.0, 5.0]
HOTZ = "N1hotzenplotzAAAAAAAAA"


def tracks_mark_of(trs):
    from app.worker import tracks_mark
    return tracks_mark([{**x, "lib": x["lib"] if x["source"] == "fs" else None} for x in trs])


def main():
    tmp = tempfile.mkdtemp(prefix="tb-comp-")
    lib, keep = os.path.join(tmp, "tclib"), os.path.join(tmp, "keep")
    nas = e2e.make_nas(tmp)
    ff = bool(shutil.which("ffmpeg"))
    extra = []
    if ff:
        os.makedirs(os.path.join(tmp, "gen"))
        m4b = os.path.join(tmp, "buch.m4b")
        ta.m4b(m4b, CHS, os.path.join(tmp, "gen"))
        st = [sum(CHS[:i]) for i in range(len(CHS))]
        extra = ["--abs-m4b", m4b, "--abs-m4b-chapters", json.dumps([[a, a + d] for a, d in zip(st, CHS)])]
        os.makedirs(os.path.join(nas, "hsp", "Getaggt"))
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=7", "-metadata",
                        "title=Schöner Titel", "-metadata", "artist=Die Band", os.path.join(nas, "hsp", "Getaggt", "01.mp3")], check=True)
        shutil.copy(m4b, os.path.join(nas, "hsp", "Getaggt", "02.m4b"))
    env = dict(os.environ, ABS_URL=f"http://127.0.0.1:{ABS_P}", ABS_TOKEN="mocktoken", TC_URL=f"http://127.0.0.1:{TC_P}",
               LISTEN=f"127.0.0.1:{APP_P}", ND_URL=f"http://127.0.0.1:{ND_P}", ND_USER="nduser", ND_PASS=e2e.ND_PW,
               FS_ROOTS=f"Hörspiele={nas}/hsp", UI_LANG="de")
    procs, log = [], open(os.path.join(tmp, "app.log"), "w+")
    try:
        procs.append(subprocess.Popen([PY, "mock/mock_servers.py", "--data", lib, "--clean", "--abs-port", str(ABS_P), "--tc-port",
                                       str(TC_P), "--nd-port", str(ND_P), "--encode-delay", "0.05", "--keep", keep, *extra], cwd=ROOT))
        procs.append(subprocess.Popen([PY, "-m", "app"], cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT))
        wait_http(f"http://127.0.0.1:{TC_P}/_mock/log")
        wait_http(f"http://127.0.0.1:{APP_P}/api/config")
        c = httpx.Client(base_url=f"http://127.0.0.1:{APP_P}", timeout=30)

        def tracks(source, iid, **kw):
            r = c.get("/api/tracks", params={"source": source, "id": iid, **kw})
            assert r.status_code == 200, r.text
            return r.json()["tracks"]

        def ref(x):
            return {k: x[k] for k in ("source", "lib", "id", "track", "title", "join") if k in x}

        def send(title, trs, **kw):
            item = {"id": "custom", "source": "mix", "kind": "tracks", "title": title, "tracks": [ref(x) for x in trs], **kw.pop("item", {})}
            return c.post("/api/jobs", json={"items": [item], **kw})

        def run(title, trs, **kw):
            c.post("/api/jobs/clear")
            r = send(title, trs, **kw)
            assert r.status_code == 200, r.text
            return wait_jobs(c, 1)[0]

        def content(j):
            return taf_lines(os.path.join(lib, j["tafs"][0]))

        print("Titel auflisten")
        a = tracks("abs", A)
        check([x["title"] for x in a] == ["Track 01", "Track 02", "Track 03"] and all(x["duration"] == 60 for x in a), "ABS: Dateien mit Name und Dauer")
        check(len(tracks("abs", B)) == 3, "ABS: ausgeschlossene Datei fehlt")
        hotz = tracks("nd", HOTZ)
        check([x["title"] for x in hotz] == ["Hotz CD1-1", "Hotz CD1-2", "Hotz CD2-1"] and hotz[0]["album"] == "Der Räuber Hotzenplotz",
              "Navidrome: Album in Abspielreihenfolge, mit Album und Interpret")
        pl = tracks("nd", "PLmixEEEEEEEEEEEEEEEEE", kind="playlist")
        check([x["id"] for x in pl] == ["s903", "s11", "s31"], "Navidrome: Playlist in eigener Reihenfolge")
        check(not any("piece" in x or "fetch" in x for x in a + hotz + pl), "keine internen Felder in der Antwort")
        ents = c.get("/api/fs/libraries/0/browse").json()["entries"]
        fsid = next(e["id"] for e in ents if e["files"])
        f = tracks("fs", fsid, lib="0")
        check(len(f) >= 1 and all(x["lib"] == "0" and x["title"] for x in f), f"Dateiquelle: {len(f)} Titel")
        check(nas not in json.dumps(f), "Dateiquelle: keine Pfade in der Antwort")
        check(c.get("/api/tracks", params={"source": "fs", "lib": "0", "id": "Li4vLi4"}).status_code == 502, "Dateiquelle: '../..' abgelehnt")
        check(c.get("/api/tracks", params={"source": "abs", "id": "x" * 70}).status_code == 502, "ungültige ID abgelehnt")

        print("Zusammenstellung übertragen")
        mix = [hotz[2], a[1], f[0], a[0], pl[2]]  # quer durch alle Quellen, ABS-Titel verkehrt herum
        j = run("Lieblinge", mix)
        check(j["state"] == "done" and j["folder"] == "teddybridge/Sammlungen", f"fertig, Ablage Sammlungen ({j['state']} {j['error'] or ''})")
        check("tracks" not in j, "Titelliste nicht bei jeder Statusabfrage mitgeschickt")
        ls = content(j)
        src = open(os.path.join(tmp, "app.log")).read()
        check(len(ls) == 5 and ls[0].startswith("Hotz CD2-1") and f"{A} 2" in ls[1] and f"{A} 1" in ls[3] and ls[4].startswith("Lied"),
              f"5 Kapitel genau in der gewählten Reihenfolge ({ls})")
        check(j["mark"].startswith("t") and len(j["mark"]) == 8 and j["mark"] in j["tafs"][0], "eigenes Kennzeichen t…")
        check(run("Anderer Name", mix)["state"] == "skipped", "gleiche Titel, gleiche Reihenfolge: übersprungen")
        j2 = run("Lieblinge", mix[::-1])
        check(j2["state"] == "done" and content(j2) == ls[::-1], "andere Reihenfolge: eigene TAF, umgekehrt")
        check(run("Via Playlist", [pl[1], a[0]])["mark"] == run("Via Album", [hotz[0], a[0]])["mark"],
              "derselbe Navidrome-Titel aus Playlist und Album ist gleich")
        j = run("Im Ordner", [hotz[0]], subfolder="Kinder/Musik")
        check(j["state"] == "done" and j["folder"].endswith("/Kinder/Musik"), "eigener Unterordner, einzelner Titel")
        check(not any(d.startswith("_src_") for _, ds, _ in os.walk(lib) for d in ds), "keine _src_-Reste")

        print("Eigene Kapitel (Titel verbinden)")
        J = lambda x: {**x, "join": True}  # noqa: E731
        plain = [a[0], a[1], a[2], hotz[0]]
        from app.worker import tracks_mark
        check(tracks_mark([J(x) for x in plain[:3]] + plain[3:]) != tracks_mark(plain)
              and tracks_mark([plain[0], J(plain[1]), J(plain[2]), plain[3]]) == tracks_mark([J(x) for x in plain[:3]] + plain[3:]),
              "Kapitel ändern das Kennzeichen; „verbinden“ beim ersten Titel zählt nicht")
        check(run("Ohne", plain)["mark"] == tracks_mark_of(plain), "ohne Verbindungen: Kennzeichen wie bisher")
        r = c.post("/api/compilations", json={"name": "Mit Kapiteln", "tracks": [{**ref(x), "artist": "", "album": "", "duration": 1} for x in [a[0], J(a[1])]]})
        sv = next(x for x in c.get("/api/compilations").json()["items"] if x["id"] == r.json()["id"])
        check([x.get("join") for x in sv["tracks"]] == [False, True], "gespeicherte Zusammenstellung behält die Kapitel")

        print("Mehr als 99 Titel")
        big = tracks("abs", C)
        check(len(big) == 100, "100 Titel gelistet")
        j = run("Gross", big)
        check(j["state"] == "error" and "100" in j["error"], "ohne Wahl: verständlicher Fehler")
        j = run("Gross", big, item={"split": True})
        check(j["state"] == "done" and len(j["tafs"]) == 2, "Aufteilen: 2 Teile")

        print("Ungültige Anfragen")
        for label, body in (("leer", send("x", [])), ("ohne Name", send(" ", mix)), ("Sammel-TAF dazu", send("x", mix, bundle="y")),
                            ("Pfad nach aussen", send("x", [{**f[0], "id": "Li4vLi4"}])),
                            ("fremde ID", send("x", [{**a[0], "id": "x" * 70}])),
                            ("tracks ohne mix", c.post("/api/jobs", json={"items": [{"id": A, "kind": "tracks", "title": "x", "tracks": [ref(a[0])]}]})),
                            ("mix ohne tracks", c.post("/api/jobs", json={"items": [{"id": "custom", "source": "mix", "title": "x"}]}))):
            check(body.status_code in (422, 502), f"{label}: abgelehnt ({body.status_code})")
        j = run("Weg", [{**a[0], "track": "fgibtsnicht"}])
        check(j["state"] == "error" and "nicht mehr gefunden" in j["error"], "verschwundener Titel: klare Meldung")

        if ff:
            print("Kapitel und Tags (ffmpeg)")
            ch = tracks("abs", M4B)
            check([x["title"] for x in ch] == ["Kapitel 1", "Kapitel 2", "Kapitel 3"] and [round(x["duration"]) for x in ch] == [4, 6, 5],
                  "m4b: Kapitel als einzelne Titel")
            httpx.post(f"http://127.0.0.1:{ABS_P}/_mock/reset")
            tag = next(e["id"] for e in c.get("/api/fs/libraries/0/browse").json()["entries"] if e["title"] == "Getaggt")
            ft = tracks("fs", tag, lib="0")
            check(ft[0]["title"] == "Schöner Titel" and ft[0]["artist"] == "Die Band" and abs(ft[0]["duration"] - 7) < 0.2, f"Dateiquelle: Tags und Dauer ({ft[0]})")
            j = run("Kapitelmix", [ch[2], ft[0], ch[0]])
            t = j["tafs"][0] if j["tafs"] else ""
            kd = os.path.join(keep, t.replace("/", "_"))
            secs = [ta.decoded_seconds(os.path.join(kd, n))[0] for n in sorted(os.listdir(kd))] if os.path.isdir(kd) else []
            check(j["state"] == "done" and len(secs) == 3 and all(abs(x - y) < 0.3 for x, y in zip(secs, [5, 7, 4])),
                  f"Kapitel 3, MP3, Kapitel 1: richtig geschnitten und geordnet ({secs} {j['error'] or ''})")
            dl = [x for x in httpx.get(f"http://127.0.0.1:{ABS_P}/_mock/log").json() if x["path"].endswith("/download")]
            check(len(dl) == 1, f"m4b nur einmal heruntergeladen ({len(dl)})")
            j = run("Kapitel verbunden", [ch[0], J(ch[1]), J(ft[0]), ch[2]])
            t = j["tafs"][0] if j["tafs"] else ""
            kd = os.path.join(keep, t.replace("/", "_"))
            secs = [ta.decoded_seconds(os.path.join(kd, n))[0] for n in sorted(os.listdir(kd))] if os.path.isdir(kd) else []
            check(j["state"] == "done" and len(secs) == 2 and all(abs(x - y) < 0.4 for x, y in zip(secs, [17, 5])),
                  f"m4b-Kapitel und MP3 zu einem Kapitel verbunden ({secs} {j['error'] or ''})")
            check(run("Kapitel verbunden", [J(ch[0]), J(ch[1]), J(ft[0]), ch[2]])["state"] == "skipped", "dieselben Kapitel nochmals: übersprungen")

            print("Eigene Kapitel je Hörbuch (ohne Zusammenstellung)")

            def job(items, **kw):
                c.post("/api/jobs/clear")
                r = c.post("/api/jobs", json={"items": items, **kw})
                assert r.status_code == 200, r.text
                j = wait_jobs(c, 1)[0]
                kd = os.path.join(keep, (j["tafs"][0] if j["tafs"] else "").replace("/", "_"))
                secs = [round(ta.decoded_seconds(os.path.join(kd, n))[0]) for n in sorted(os.listdir(kd))] if os.path.isdir(kd) else []
                return j, secs

            j, secs = job([{"id": M4B, "source": "abs", "joins": [False, True, False]}])
            check(j["state"] == "done" and secs == [10, 5] and j["mark"].startswith("j"), f"m4b: Kapitel 1+2 verbunden, eigene TAF ({secs} {j['mark']} {j['error'] or ''})")
            j, secs = job([{"id": M4B, "source": "abs", "joins": [True, False, False]}])
            check(j["state"] == "done" and secs == [4, 6, 5] and not j["mark"].startswith("j"), "„verbinden“ nur beim ersten Titel: wie ohne Kapitel")
            gt = tracks("fs", tag, lib="0")
            j, secs = job([{"id": M4B, "source": "abs", "joins": [False, True, True]},
                           {"id": tag, "source": "fs", "lib": "0", "joins": [False, True]}], bundle="Zwei Folgen")
            check(j["state"] == "done" and len(gt) == 2 and secs == [15, 22],
                  f"als eine TAF: Folge 1 ein Kapitel, Folge 2 auch eines; jede Folge beginnt ein neues Kapitel ({secs} {len(gt)} {j['error'] or ''})")
            j, secs = job([{"id": tag, "source": "fs", "lib": "0", "joins": [False, True, True]}])
            check(j["state"] == "done" and len(secs) == 2 and "nicht übernommen" in (j.get("note") or ""), f"Titelzahl passt nicht: Hinweis, Kapitel wie bisher ({j.get('note')})")

            print("Rezepte übertragener TAFs (#3/#17)")
            rs = c.get("/api/recipes").json()["items"]
            by = {r["title"]: r for r in rs}
            zwei = by.get("Zwei Folgen") or {}
            check(zwei.get("bundle") and [x["id"] for x in zwei.get("items", [])] == [M4B, tag]
                  and zwei["items"][0]["joins"] == [False, True, True] and zwei["items"][1]["lib"] == "0" and zwei.get("present"),
                  "Sammel-TAF: Folgen, Reihenfolge, eigene Kapitel und Bibliothek gemerkt, liegt in TC")
            check(any(not r["bundle"] and r["items"][0]["id"] == M4B and r["items"][0]["joins"] == [False, True, False] for r in rs),
                  "Hörbuch mit eigenen Kapiteln gemerkt")
            m4b = next(r for r in rs if not r["bundle"] and r["items"][0]["id"] == M4B)["items"][0]
            check(len(m4b.get("tracks") or []) == 3 and all(set(x) == {"id", "track", "title"} and x["title"] for x in m4b["tracks"]),
                  f"Titelfolge mit Kennung und Name gemerkt (#17) {m4b.get('tracks')}")
            check("Kapitel verbunden" not in by, "Zusammenstellungen nicht doppelt (stehen schon unter den gespeicherten)")
            check(all(r["present"] == bool(r["paths"]) and all(x.endswith(".taf") and not x.startswith("/") for x in r["paths"]) for r in rs)
                  and zwei.get("paths"), "aktueller Pfad in TeddyCloud dabei, relativ zur Bibliothek (#17)")
            check(all(set(r) == {"mark", "title", "items", "bundle", "settings", "at", "present", "paths"} for r in rs)
                  and not any(k in json.dumps(rs).lower() for k in ("token", "password", "http")), "nur Kennungen, keine Adressen oder Zugangsdaten")
        log.flush()
        check("Traceback" not in open(os.path.join(tmp, "app.log")).read() and src is not None, "keine unerwarteten Ausnahmen")
    finally:
        for p in procs:
            p.terminate()
        shutil.rmtree(tmp, ignore_errors=True)
    print("\nALLE TESTS OK" if not e2e.fails else f"\n{len(e2e.fails)} FEHLGESCHLAGEN: {e2e.fails}")
    sys.exit(1 if e2e.fails else 0)


if __name__ == "__main__":
    main()
