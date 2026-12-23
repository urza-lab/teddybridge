#!/usr/bin/env python3
"""Datenbank, Wiedererkennen, Namen ohne Kennzeichen, Warteschlange, Zusammenstellungen, Anmeldung.
Start: venv/bin/python tests/test_library.py"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

import httpx

import test_e2e as e2e
from test_e2e import A, B, C, PY, ROOT, check, wait_http, wait_jobs

ABS_P, TC_P, APP_P, ND_P = 23679, 28389, 28386, 24834
HOTZ = "N1hotzenplotzAAAAAAAAA"
UP, AP = f"http://127.0.0.1:{TC_P}", f"http://127.0.0.1:{APP_P}"


def main():
    from app import pwhash
    tmp = tempfile.mkdtemp(prefix="tb-lib-")
    lib, conf = os.path.join(tmp, "tclib"), os.path.join(tmp, "config")
    os.makedirs(conf)
    base = {k: v for k, v in os.environ.items() if not k.startswith(("ABS_", "ND_", "PLEX_", "FS_", "TB_", "UI_", "TAF_"))}
    base.update(ABS_URL=f"http://127.0.0.1:{ABS_P}", ABS_TOKEN="mocktoken", TC_URL=UP, LISTEN=f"127.0.0.1:{APP_P}", UI_LANG="de",
                ND_URL=f"http://127.0.0.1:{ND_P}", ND_USER="nduser", ND_PASS=e2e.ND_PW, TB_CONFIG_FILE=os.path.join(conf, "teddybridge.env"))
    logname = os.path.join(tmp, "app.log")
    procs = {}

    def stop(name):
        p = procs.pop(name, None)
        if p:
            p.terminate()
            p.wait(10)

    def mock(*extra):
        stop("mock")
        procs["mock"] = subprocess.Popen([PY, "mock/mock_servers.py", "--data", lib, "--abs-port", str(ABS_P), "--tc-port", str(TC_P),
                                          "--nd-port", str(ND_P), "--encode-delay", "0.05", *extra], cwd=ROOT, stdout=subprocess.DEVNULL)
        wait_http(UP + "/_mock/log")

    def app(**env):
        stop("app")
        procs["app"] = subprocess.Popen([PY, "-m", "app"], cwd=ROOT, env={**base, **env}, stdout=open(logname, "a"), stderr=subprocess.STDOUT)
        wait_http(AP + ("/login" if env.get("UI_USER") else "/api/config"))
        return httpx.Client(base_url=AP, timeout=30)

    def run(c, items, **kw):
        c.post("/api/jobs/clear")
        r = c.post("/api/jobs", json={"items": items, **kw})
        assert r.status_code == 200, r.text
        return wait_jobs(c, 1 if kw.get("bundle") else len(items))

    def comp(title, trs):
        return {"id": "custom", "source": "mix", "kind": "tracks", "title": title,
                "tracks": [{k: x[k] for k in ("source", "lib", "id", "track", "title")} for x in trs]}

    def present(c):
        c.post("/api/present/rescan")
        return c.get("/api/present").json()

    def move(src, dst):
        os.makedirs(os.path.dirname(os.path.join(lib, dst)), exist_ok=True)
        os.rename(os.path.join(lib, src), os.path.join(lib, dst))

    try:
        mock("--clean")
        c = app()
        print("Wiedererkennen am Audio-Hash")
        ja, jb = run(c, [{"id": A}, {"id": B}])
        ta, tb = ja["tafs"][0], jb["tafs"][0]
        check(re.search(r"\[[0-9a-f]{8}\]\.taf$", ta), f"Standard: Kennzeichen im Namen ({ta})")
        check(oct(os.stat(os.path.join(conf, "teddybridge.db")).st_mode & 0o777) == "0o600", "Datenbank nur für den Dienst lesbar")
        move(ta, "teddybridge/Umbenannt/Schöner Name.taf")
        p = present(c)
        check(p["tafs"].get(ja["mark"]) == ["teddybridge/Umbenannt/Schöner Name.taf"], "umbenannt und verschoben: weiter „in TC“, neuer Pfad")
        j = run(c, [{"id": A}])[0]
        check(j["state"] == "skipped" and j["tafs"] == ["teddybridge/Umbenannt/Schöner Name.taf"], "nicht nochmals übertragen")
        c = app()
        check(present(c)["tafs"].get(ja["mark"]) == ["teddybridge/Umbenannt/Schöner Name.taf"], "auch nach einem Neustart")
        os.remove(os.path.join(lib, "teddybridge/Umbenannt/Schöner Name.taf"))
        check(ja["mark"] not in present(c)["tafs"], "gelöscht: nicht mehr „in TC“")

        print("Bestand übernehmen")
        stop("app")
        os.remove(os.path.join(conf, "teddybridge.db"))
        c = app()
        check(jb["mark"] in present(c)["tafs"], "neue Datenbank: alte TAFs über den Namen erkannt")
        move(tb, "teddybridge/B ohne ID.taf")
        check(present(c)["tafs"].get(jb["mark"]) == ["teddybridge/B ohne ID.taf"], "danach auch ohne Kennzeichen")

        print("Ordner, die TeddyCloud nicht öffnen kann")
        lang = "teddybridge/" + "/".join(["Ein recht langer Ordnername"] * 5)
        os.makedirs(os.path.join(lib, lang))
        os.makedirs(os.path.join(lib, "teddybridge/UNLESBAR"))
        shutil.copy(os.path.join(lib, "teddybridge/B ohne ID.taf"), os.path.join(lib, lang, "x.taf"))
        c = app(TC_BASE_EXTRA="gibt/es/nicht")
        t0 = time.time()
        r = c.post("/api/present/rescan")
        p = c.get("/api/present").json()
        check(r.status_code == 200 and p["tafs"].get(jb["mark"]) == ["teddybridge/B ohne ID.taf"] and time.time() - t0 < 5,
              f"fehlender, unlesbarer oder zu langer Ordner: Scan läuft trotzdem durch ({r.status_code} {r.text[:120]}, {time.time() - t0:.1f} s)")
        j = run(c, [{"id": e2e.E}], subfolder="/".join(["Ein recht langer Ordnername"] * 5))[0]
        check(j["state"] == "done" and len(j["folder"].encode()) <= 113 and j["mark"] in present(c)["tafs"],
              f"zu langer Zielordner gekürzt, TAF danach auffindbar ({j['folder']}, {j.get('error')})")
        shutil.rmtree(os.path.join(lib, "teddybridge/Ein recht langer Ordnername"))
        os.rmdir(os.path.join(lib, "teddybridge/UNLESBAR"))
        c = app()

        print("Namen ohne Kennzeichen (TAF_ID=0)")
        c = app(TAF_ID="0")
        j = run(c, [{"id": A}])[0]
        check(j["state"] == "done" and "[" not in j["tafs"][0] and not j["warning"], f"Name ohne Kennzeichen ({j['tafs']} {j['error'] or j['warning'] or ''})")
        check(run(c, [{"id": A}])[0]["state"] == "skipped", "trotzdem wiedererkannt")
        al = c.get("/api/tracks", params={"source": "nd", "id": HOTZ}).json()["tracks"]
        x1, x2 = run(c, [comp("Gleicher Name", al[:1])])[0], run(c, [comp("gleicher name", al[:2])])[0]
        check(x1["tafs"][0].endswith("/Gleicher Name.taf") and re.search(r"/gleicher name \[t[0-9a-f]{7}\]\.taf$", x2["tafs"][0]),
              f"gleicher Name für anderen Inhalt: nichts überschrieben ({x2['tafs']})")
        j = run(c, [{"id": C, "split": True}])[0]
        check(j["state"] == "done" and [os.path.basename(x).rsplit(" - ", 1)[1] for x in j["tafs"]] == ["Teil 1 von 2.taf", "Teil 2 von 2.taf"], f"Teile ohne Kennzeichen ({j['tafs']})")
        os.remove(os.path.join(lib, j["tafs"][1]))
        j2 = run(c, [{"id": C, "split": True}])[0]
        check(j2["state"] == "done" and j2["tafs"] == j["tafs"] and j2["parts"] == 1, f"nur der fehlende Teil neu ({j2['tafs']} {j2['error'] or ''})")
        os.remove(os.path.join(lib, j["tafs"][1]))
        j3 = run(c, [{"id": C, "parts_min": 30}])[0]
        check(j3["state"] == "error" and "2 Teilen" in j3["error"], "anders aufgeteilt: nicht gemischt")
        folder = os.path.join(lib, "teddybridge/Sammlungen")
        with open(os.path.join(folder, "Halb.taf"), "w") as f:
            f.write("kaputt")
        j = run(c, [comp("Halb", al[1:2])])[0]
        check(j["state"] == "error" and "unvollständige" in j["error"] and open(os.path.join(folder, "Halb.taf")).read() == "kaputt",
              "halbe TAF am Ziel: gemeldet, nicht angefasst")
        os.remove(os.path.join(folder, "Halb.taf"))

        print("Teilweise in TC")
        pl = run(c, [{"id": "PLmixEEEEEEEEEEEEEEEEE", "source": "nd", "kind": "playlist"}])[0]
        bu = run(c, [{"id": A}, {"id": B}], bundle="Beide")[0]
        p = present(c)["partial"]
        check(p.get(f"nd::{HOTZ}", {}).get("n") == 2, f"Album: 2 Titel aus Zusammenstellungen ({p.get('nd::' + HOTZ)})")
        check(p.get(f"abs::{B}", {}).get("n") == -1 and bu["tafs"][0] in p[f"abs::{B}"]["tafs"], "Hörbuch ganz in einer Sammel-TAF")
        trs = c.get("/api/tracks", params={"source": "nd", "id": HOTZ}).json()["tracks"]
        check(len(trs[0]["in"]) == 3 and len(trs[1]["in"]) == 1 and trs[2]["in"] == [], f"je Titel: in welchen TAFs ({[x['in'] for x in trs]})")
        a3 = c.get("/api/tracks", params={"source": "abs", "id": B}).json()["tracks"]
        run(c, [comp("Einer von B", a3[:1])])
        os.remove(os.path.join(lib, bu["tafs"][0]))
        x = present(c)["partial"].get(f"abs::{B}")
        check(x and x["n"] == 1 and x["total"] == 3, f"Sammel-TAF gelöscht: nur noch 1 von 3 ({x})")
        check(pl["state"] == "done" and not any(k in str(trs) for k in ("ref", "piece")), "keine internen Felder")

        print("Warteschlange")
        c.post("/api/jobs/clear")
        httpx.post(UP + "/_mock/encode-delay", json={"secs": 2})
        for k in range(4):
            c.post("/api/jobs", json={"items": [comp(f"W{k}", [al[k % 3], a3[(k + k // 3) % 3], al[(k + 1) % 3]])]})
        time.sleep(0.8)
        js = {x["title"]: x for x in c.get("/api/jobs").json()}
        ids = [js[f"W{k}"]["id"] for k in range(4)]
        check(js["W0"]["state"] not in ("waiting", "done") and js["W1"]["state"] == "waiting", "erster läuft, Rest wartet")
        check(c.post("/api/jobs/order", json={"ids": [ids[3], ids[1], ids[0], 99999]}).status_code == 200, "umsortieren (laufende und unbekannte ignoriert)")
        check([x["title"] for x in c.get("/api/jobs").json()] == ["W0", "W3", "W1", "W2"], "neue Reihenfolge sichtbar, nicht genannte folgen")
        check(c.post(f"/api/jobs/{ids[1]}/cancel").status_code == 200, "wartenden abbrechen")
        check(c.post(f"/api/jobs/{ids[0]}/cancel").status_code == 409 and c.post("/api/jobs/99999/cancel").status_code == 404, "laufenden nicht, unbekannten nicht")
        js = wait_jobs(c, 4)
        httpx.post(UP + "/_mock/encode-delay", json={"secs": 0.05})
        st = {x["title"]: x for x in js}
        check([st[f"W{k}"]["state"] for k in range(4)] == ["done", "cancelled", "done", "done"] and not st["W1"]["tafs"], "abgebrochener nicht übertragen")
        check(st["W3"]["finished"] < st["W2"]["finished"], "in der neuen Reihenfolge abgearbeitet")

        print("Laufenden anhalten")
        c.post("/api/jobs/clear")
        httpx.post(UP + "/_mock/encode-delay", json={"secs": 1.5})
        r = c.post("/api/jobs", json={"items": [{"id": e2e.C, "split": True}]})  # 100 Dateien -> 2 Teile
        for _ in range(100):
            j = c.get("/api/jobs").json()[0]
            if j["state"] == "encoding":
                break
            time.sleep(0.1)
        c.post("/api/jobs", json={"items": [comp("Danach", al[:1])]})
        r = c.post(f"/api/jobs/{j['id']}/stop")
        check(r.status_code == 200 and c.get("/api/jobs").json()[0].get("stopping"), "anhalten angenommen, als „hält an“ sichtbar")
        r = c.post("/api/jobs/stop-all").json()
        check(r == {"stopped": 1, "cancelled": 1}, f"alles abbrechen: Zahlen ({r})")
        js = {x["title"]: x for x in wait_jobs(c, 2)}
        httpx.post(UP + "/_mock/encode-delay", json={"secs": 0.05})
        x = next(v for k, v in js.items() if k != "Danach")
        check(x["state"] == "cancelled" and len(x["tafs"]) == 1 and "angehalten" in x["note"] and os.path.exists(os.path.join(lib, x["tafs"][0])),
              f"laufendes Umwandeln fertig, Teil 2 ausgelassen ({x['state']} {x['tafs']} {x['note']})")
        check(js["Danach"]["state"] == "cancelled" and not any(d.startswith("_src_") for _, ds, _ in os.walk(lib) for d in ds), "wartender abgebrochen, keine Reste")
        check(c.post(f"/api/jobs/{x['id']}/stop").status_code == 409, "fertigen anhalten: abgelehnt")
        check(c.post("/api/jobs/clear").status_code == 200 and c.get("/api/jobs").json() == [], "aufgeräumt")

        print("Gespeicherte Zusammenstellungen")
        full = [{k: x[k] for k in ("source", "lib", "id", "track", "title", "artist", "album", "duration")} for x in al]
        cid = c.post("/api/compilations", json={"name": "Lieblinge", "tracks": full[:2]}).json()["id"]
        c = app(TAF_ID="0")
        d = c.get("/api/compilations").json()
        check(d["persistent"] and d["items"][0]["name"] == "Lieblinge" and d["items"][0]["tracks"] == [{**x, "join": False} for x in full[:2]] and d["items"][0]["present"],
              "nach Neustart noch da, mit allen Angaben, „in TC“ erkannt")
        check(c.post("/api/compilations", json={"id": cid, "name": "Neu", "tracks": full[::-1]}).json()["id"] == cid
              and len(c.get("/api/compilations").json()["items"]) == 1, "überschreiben statt doppelt")
        check(c.post("/api/compilations", json={"name": "Neu", "tracks": full[::-1]}).json()["id"] == cid, "gleicher Name und Inhalt: kein zweiter Eintrag")
        check(not c.get("/api/compilations").json()["items"][0]["present"], "andere Reihenfolge: noch nicht in TC")
        for body in ({"name": " ", "tracks": full}, {"name": "x", "tracks": []}, {"name": "x", "tracks": [{"source": "x", "id": "1"}]}):
            check(c.post("/api/compilations", json=body).status_code == 422, "ungültig: abgelehnt")
        n = sum(len(f) for *_, f in os.walk(lib))
        check(c.delete(f"/api/compilations/{cid}").status_code == 200 and c.delete(f"/api/compilations/{cid}").status_code == 404
              and sum(len(f) for *_, f in os.walk(lib)) == n, "löschen entfernt nur die Liste, keine TAF")

        print("Angemeldet bleiben")
        login = dict(UI_USER="papa", UI_PASS_HASH=pwhash.make("geheim-12345"))

        def sign_in(**extra):
            b = httpx.Client(base_url=AP, timeout=30)
            r = b.post("/login", data={"username": "papa", "password": "geheim-12345", **extra})
            return b, r.headers.get("set-cookie", "")
        app(**login)
        (keep, ck), (short, cs) = sign_in(remember="1"), sign_in()
        check("max-age=2592000" in ck.lower() and "max-age" not in cs.lower(), "mit Haken 30 Tage, ohne nur bis Browserende")
        tok = keep.cookies.get("tb_session")
        check(tok.encode() not in open(os.path.join(conf, "teddybridge.db"), "rb").read(), "Token nie im Klartext gespeichert")
        app(**login)
        check(keep.get("/api/config").status_code == 200, "Neustart: noch angemeldet")
        keep.post("/logout")
        app(**login)
        check(httpx.get(AP + "/api/config", headers={"Cookie": f"tb_session={tok}"}).status_code == 401, "abgemeldet bleibt abgemeldet")
        check(short.get("/api/config").status_code == 200, "andere Anmeldung unberührt")
        app(UI_USER="papa", UI_PASS_HASH=pwhash.make("anderes-12345"))
        check(short.get("/api/config").status_code == 401, "neues Passwort: alle abgemeldet")

        print("Ohne Hash oder Datenbank")
        mock("--tc-old")
        c = app(TAF_ID="0")
        j = run(c, [{"id": "f0070000-0000-4000-8000-000000000107"}])[0]
        check(j["state"] == "done" and (re.search(r"\[[0-9a-f]{8}\]\.taf$", j["tafs"][0])), f"TeddyCloud ohne Audio-Hash: Kennzeichen bleibt im Namen ({j['tafs']} {j['error'] or ''})")
        mock()
        with open(os.path.join(conf, "teddybridge.db"), "wb") as f:
            f.write(b"kaputte Datenbank" * 100)
        c = app(TAF_ID="0")
        check(c.get("/api/compilations").json()["persistent"] is False, "kaputte Datenbank: läuft im Speicher weiter")
        check(open(os.path.join(conf, "teddybridge.db"), "rb").read(17) == b"kaputte Datenbank", "und wird nicht überschrieben")
        j = run(c, [{"id": "f0080000-0000-4000-8000-000000000108"}])[0]
        check(j["state"] == "done" and "[" in j["tafs"][0], "dann immer mit Kennzeichen")
        check("Traceback" not in open(logname).read(), "keine unerwarteten Ausnahmen")
    finally:
        for n in list(procs):
            stop(n)
        if e2e.fails:
            print(open(logname).read()[-3000:])
        shutil.rmtree(tmp, ignore_errors=True)
    print("\nALLE TESTS OK" if not e2e.fails else f"\n{len(e2e.fails)} FEHLGESCHLAGEN: {e2e.fails}")
    sys.exit(1 if e2e.fails else 0)


if __name__ == "__main__":
    sys.path.insert(0, ROOT)
    main()
