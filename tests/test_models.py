#!/usr/bin/env python3
"""Eigene Tonie-Modelle beim Zuweisen (#7): anlegen, wiederverwenden, mit der TAF verknüpfen, Bilder aus custom_img.
Start: venv/bin/python tests/test_models.py"""
import os
import shutil
import subprocess
import sys
import tempfile

import httpx

import test_e2e as e2e
from test_e2e import A, B, PY, ROOT, check, wait_http, wait_jobs

ABS_P, TC_P, APP_P, ND_P = 23779, 28489, 28486, 24934
UP, AP = f"http://127.0.0.1:{TC_P}", f"http://127.0.0.1:{APP_P}"
BOBO, FREMD = "e00403500aaa0001", "e00403500aaa0002"


def main():
    from app.models import free_id, slug
    print("Modell-ID")
    check(slug("Deine Geschwister") == "deine-geschwister" and slug("Bibi & Tina: Ärger!") == "bibi-tina-aerger"
          and slug("   ") == "eigenes-modell", "aus dem Namen, Umlaute ausgeschrieben")
    check(free_id("a", ["A", "a-2"]) == "a-3" and free_id("b", ["a"]) == "b", "nächste freie ID")

    tmp = tempfile.mkdtemp(prefix="tb-models-")
    lib = os.path.join(tmp, "tclib")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ABS_", "ND_", "PLEX_", "FS_", "TB_", "UI_", "TAF_"))}
    env.update(ABS_URL=f"http://127.0.0.1:{ABS_P}", ABS_TOKEN="mocktoken", TC_URL=UP, LISTEN=f"127.0.0.1:{APP_P}", UI_LANG="de")
    logname = os.path.join(tmp, "app.log")
    procs = {}

    def start(*extra):
        for p in procs.values():
            p.terminate(); p.wait(10)
        procs["mock"] = subprocess.Popen([PY, "mock/mock_servers.py", "--data", lib, "--clean", "--abs-port", str(ABS_P), "--tc-port",
                                          str(TC_P), "--nd-port", str(ND_P), "--encode-delay", "0.05", *extra],
                                         cwd=ROOT, stdout=subprocess.DEVNULL)
        wait_http(UP + "/_mock/log")
        procs["app"] = subprocess.Popen([PY, "-m", "app"], cwd=ROOT, env=env, stdout=open(logname, "a"), stderr=subprocess.STDOUT)
        wait_http(AP + "/api/config")
        return httpx.Client(base_url=AP, timeout=30)

    def tag(ruid):
        return httpx.get(UP + "/_mock/tags").json()["tags"][ruid]

    def cur(c, ruid):
        return next(x for x in c.get("/api/tonies").json()["tonies"] if x["ruid"] == ruid)

    try:
        c = start()
        a = wait_jobs(c, 1) if c.post("/api/jobs", json={"items": [{"id": A}]}).status_code == 200 else None
        path = a[0]["tafs"][0]
        print("Bilder aus custom_img")
        r = c.get("/api/custom-img").json()
        check(r["dirs"] == ["Deine Geschwister"] and [x["pic"] for x in r["images"]] == ["/custom_img/eule.png"], f"oberste Ebene, nur Bilder ({r})")
        r = c.get("/api/custom-img", params={"dir": "Deine Geschwister"}).json()
        check([x["pic"] for x in r["images"]] == ["/custom_img/Deine Geschwister/blau.jpg", "/custom_img/Deine Geschwister/gruen.png"],
              "Unterordner")
        check(c.get("/api/custom-img", params={"dir": "../.."}).status_code == 422, "Ordner nach aussen: abgelehnt")
        r = c.get("/api/custom-img/file", params={"pic": "/custom_img/Deine Geschwister/gruen.png"})
        check(r.status_code == 200 and r.headers["content-type"] == "image/png", "Vorschau")
        for bad in ("/custom_img/../config/x.png", "/etc/passwd", "/custom_img/notiz.txt", "https://x/y.png"):
            check(c.get("/api/custom-img/file", params={"pic": bad}).status_code in (404, 422), f"Vorschau abgelehnt: {bad}")

        print("Neues Modell, mit der TAF verknüpft")
        check(c.get("/api/models").json() == {"supported": True, "models": []}, "noch keine eigenen Modelle")
        spec = {"model": "deine-geschwister", "series": "Deine Geschwister", "episodes": "Das Grüne von Fünf",
                "pic": "/custom_img/Deine Geschwister/gruen.png", "link": True, "figure": True}
        before = tag(BOBO)["source"]
        r = c.post("/api/tonies/assign", json={"ruid": BOBO, "path": path, "expect": before, "model": spec})
        check(r.status_code == 200 and r.json()["model"] == "deine-geschwister", f"zugewiesen mit Modell ({r.text[:200]})")
        ms = httpx.get(UP + "/_mock/models").json()
        hdr = next(f for f in httpx.get(UP + "/api/fileIndexV2", params={"path": path.rsplit("/", 1)[0], "special": "library"}).json()["files"]
                   if f["name"] == path.rsplit("/", 1)[1])["tafHeader"]
        check(len(ms) == 1 and ms[0]["series"] == "Deine Geschwister" and ms[0]["title"] == "Deine Geschwister - Das Grüne von Fünf"
              and ms[0]["audio_id"] == [str(hdr["audioId"])] and ms[0]["hash"] == [hdr["sha1Hash"]], f"Eintrag in tonies.custom.json ({ms})")
        tg = tag(BOBO)
        check(tg["tonie_model"] == "deine-geschwister" and tg["source"] == "lib://" + path, "Figur: Modell und Quelle gesetzt")
        x = cur(c, BOBO)
        check(x["name"] == "Deine Geschwister – Das Grüne von Fünf", f"teddybridge zeigt die Figur mit dem neuen Modell ({x['name']})")
        m = c.get("/api/models").json()["models"]
        check(m == [{"model": "deine-geschwister", "series": "Deine Geschwister", "episodes": "Das Grüne von Fünf",
                     "pic": "/custom_img/Deine Geschwister/gruen.png", "audio": 1}], "Modell-Liste für den Browser")

        print("Vorhandenes Modell")
        spec2 = {**spec, "series": "Anders"}
        r = c.post("/api/tonies/assign", json={"ruid": FREMD, "path": path, "expect": tag(FREMD)["source"], "model": spec2})
        check(r.status_code == 502 and "gibt es schon" in r.json()["detail"] and tag(FREMD)["source"] == "lib://fremd/eigenes Hörspiel.taf",
              "gleiche ID ohne „verwenden“: abgelehnt, Figur unverändert")
        r = c.post("/api/tonies/assign", json={"ruid": FREMD, "path": path, "expect": tag(FREMD)["source"], "model": {**spec2, "reuse": True}})
        ms = httpx.get(UP + "/_mock/models").json()
        check(r.status_code == 200 and len(ms) == 1 and ms[0]["series"] == "Deine Geschwister" and len(ms[0]["audio_id"]) == 1,
              f"„verwenden“: Modell bleibt wie es ist, TAF nicht doppelt ({r.text[:120]})")
        check(tag(FREMD)["tonie_model"] == "deine-geschwister", "zweite Figur mit demselben Modell")

        print("TAF gehört schon zu einem anderen Modell")
        r = c.post("/api/tonies/assign", json={"ruid": FREMD, "path": path, "expect": tag(FREMD)["source"],
                                               "model": {"model": "noch-eins", "series": "Noch eins", "link": True}})
        check(r.status_code == 502 and "deine-geschwister" in r.json()["detail"] and len(httpx.get(UP + "/_mock/models").json()) == 1,
              "klare Meldung, nichts angelegt")
        r = c.post("/api/tonies/assign", json={"ruid": FREMD, "path": path, "expect": tag(FREMD)["source"],
                                               "model": {"model": "noch-eins", "series": "Noch eins", "link": False, "figure": True}})
        ms = httpx.get(UP + "/_mock/models").json()
        check(r.status_code == 200 and len(ms) == 2 and "audio_id" not in ms[1] and tag(FREMD)["tonie_model"] == "noch-eins",
              "ohne Verknüpfung: nur Anzeige (Serie, Folge, Bild) für die Figur")

        print("Ohne Modell wie bisher")
        n = len(httpx.get(UP + "/_mock/tags").json()["sets"])
        r = c.post("/api/tonies/assign", json={"ruid": BOBO, "path": path, "expect": tag(BOBO)["source"]})
        sets = httpx.get(UP + "/_mock/tags").json()["sets"][n:]
        check(r.status_code == 200 and r.json()["model"] is None and not any(k == "tonie_model" for _, k, _ in sets),
              "Modell der Figur bleibt unangetastet")

        print("Ungültige Angaben")
        for label, m in (("ID mit Leerzeichen", {"model": "a b", "series": "x"}), ("ID gross", {"model": "Abc", "series": "x"}),
                         ("Bild ausserhalb", {"model": "ok", "series": "x", "pic": "/custom_img/../x.png"}),
                         ("Bild fremd", {"model": "ok", "series": "x", "pic": "https://evil/x.png"}),
                         ("Steuerzeichen", {"model": "ok", "series": "a\nb"})):
            r = c.post("/api/tonies/assign", json={"ruid": BOBO, "path": path, "expect": tag(BOBO)["source"], "model": m})
            check(r.status_code == 422, f"{label}: abgelehnt ({r.status_code})")
        r = c.post("/api/tonies/assign", json={"ruid": BOBO, "path": path, "expect": tag(BOBO)["source"], "model": {"model": "leer", "series": " "}})
        check(r.status_code == 502 and "Serie fehlt" in r.json()["detail"], "neues Modell ohne Serie: abgelehnt")

        print("Vormerken mit Modell")
        c.post("/api/jobs/clear")
        r = c.post("/api/jobs", json={"items": [{"id": B}], "tonie": {"ruid": FREMD, "expect": tag(FREMD)["source"],
                                                                       "model": {"model": "b-buch", "series": "B-Buch", "episodes": "Teil 1", "figure": True}}})
        j = wait_jobs(c, 1)[0]
        for _ in range(30):
            j = c.get("/api/jobs").json()[0]
            if j["tonie_result"]:
                break
            __import__("time").sleep(0.1)
        ms = {m["model"]: m for m in httpx.get(UP + "/_mock/models").json()}
        check(r.status_code == 200 and j["tonie_ok"] and "b-buch" in ms and ms["b-buch"].get("audio_id") and tag(FREMD)["tonie_model"] == "b-buch",
              f"nach dem Übertragen: Modell angelegt, mit der neuen TAF verknüpft, Figur zugewiesen ({j['tonie_result']})")

        print("Figur bleibt erkennbar (Modell nur für den Inhalt)")
        tg0 = tag(BOBO)
        c.post("/api/tonies/assign", json={"ruid": BOBO, "path": path, "expect": tg0["source"], "model": {**spec, "reuse": True, "figure": False}})
        check(tag(BOBO)["tonie_model"] == tg0["tonie_model"], "ohne „Modell der Figur ändern“: tonie_model unverändert")
        ms0 = len(httpx.get(UP + "/_mock/models").json())
        c.post("/api/jobs/clear")
        c.post("/api/jobs", json={"items": [{"id": e2e.F1}]})
        pb = next(j for j in wait_jobs(c, 1) if j["item_id"] == e2e.F1)["tafs"][0]
        n = len(httpx.get(UP + "/_mock/tags").json()["sets"])
        r = c.post("/api/tonies/assign", json={"ruid": BOBO, "path": pb, "expect": tag(BOBO)["source"],
                                               "model": {"model": "einzelfolge", "series": "Einzelfolge", "link": True}})
        ms = {m["model"]: m for m in httpx.get(UP + "/_mock/models").json()}
        sets = httpx.get(UP + "/_mock/tags").json()["sets"][n:]
        check(r.status_code == 200 and len(ms) == ms0 + 1 and ms["einzelfolge"].get("audio_id") and tag(BOBO)["source"] == "lib://" + pb
              and not any(k == "tonie_model" for _, k, _ in sets),
              f"neues Modell B mit der TAF verknüpft, Figur spielt sie und behält ihr Modell ({r.text[:120]})")
        c.post("/api/jobs/clear")

        print("Modell ohne Figur beim Übertragen")
        c.post("/api/jobs/clear")
        n = len(httpx.get(UP + "/_mock/tags").json()["sets"])
        r = c.post("/api/jobs", json={"items": [{"id": "f0050000-0000-4000-8000-000000000105"}], "model": {"model": "vorrat", "series": "Vorrat", "episodes": "Eins", "link": True, "figure": True}})
        j = wait_jobs(c, 1)[0]
        for _ in range(30):
            j = c.get("/api/jobs").json()[0]
            if j["tonie_result"]:
                break
            __import__("time").sleep(0.1)
        ms = {m["model"]: m for m in httpx.get(UP + "/_mock/models").json()}
        check(r.status_code == 200 and j["tonie_ok"] and ms.get("vorrat", {}).get("audio_id") and len(httpx.get(UP + "/_mock/tags").json()["sets"]) == n,
              f"Modell angelegt und mit der neuen TAF verknüpft, keine Figur verändert ({j['tonie_result']})")
        c.post("/api/jobs/clear")
        r = c.post("/api/jobs", json={"items": [{"id": e2e.F2}], "model": {"model": "fuer-spaeter", "series": "Für später", "link": False}})
        for _ in range(60):
            j = c.get("/api/jobs").json()[0]
            if j["tonie_result"]:
                break
            __import__("time").sleep(0.1)
        ms = {m["model"]: m for m in httpx.get(UP + "/_mock/models").json()}
        check(j["tonie_ok"] and "fuer-spaeter" in ms and "audio_id" not in ms["fuer-spaeter"], f"Modell ohne Verknüpfung, für später ({j['tonie_result']})")
        r = c.post("/api/jobs", json={"items": [{"id": A}, {"id": B}], "model": {"model": "x", "series": "X"}})
        check(r.status_code == 422, "Modell bei mehreren Aufträgen: abgelehnt")

        print("Cover als Modellbild")
        c.post("/api/jobs/clear")
        r = c.post("/api/jobs", json={"items": [{"id": "f0060000-0000-4000-8000-000000000106"}],
                                      "model": {"model": "mit-cover", "series": "Mit Cover", "cover": "/api/cover/f0060000-0000-4000-8000-000000000106", "link": False}})
        for _ in range(60):
            j = c.get("/api/jobs").json()[0]
            if j["tonie_result"]:
                break
            __import__("time").sleep(0.1)
        ms = {m["model"]: m for m in httpx.get(UP + "/_mock/models").json()}
        pic = ms.get("mit-cover", {}).get("pic", "")
        check(pic.startswith("/custom_img/teddybridge-mit-cover.") and os.path.isfile(os.path.join(lib + "_www", pic.lstrip("/"))),
              f"Cover nach custom_img hochgeladen und als Bild gesetzt ({pic} {j['tonie_result']})")
        r = c.post("/api/jobs", json={"items": [{"id": "f0060000-0000-4000-8000-000000000106"}],
                                      "model": {"model": "boeses-cover", "series": "X", "cover": "https://evil.example/x.png", "link": False}})
        for _ in range(60):
            j = c.get("/api/jobs").json()[0]
            if j["tonie_result"]:
                break
            __import__("time").sleep(0.1)
        ms = {m["model"]: m for m in httpx.get(UP + "/_mock/models").json()}
        check("boeses-cover" in ms and "pic" not in ms["boeses-cover"], "fremde Cover-Adresse: ignoriert, Modell ohne Bild")

        print("Alte TeddyCloud ohne eigene Modelle")
        c = start("--tc-old")
        a = wait_jobs(c, 1) if c.post("/api/jobs", json={"items": [{"id": A}]}).status_code == 200 else None
        check(c.get("/api/models").json() == {"supported": False, "models": []}, "Modelle: nicht unterstützt")
        r = c.post("/api/tonies/assign", json={"ruid": BOBO, "path": a[0]["tafs"][0], "expect": tag(BOBO)["source"], "model": spec})
        check(r.status_code == 502 and "zu alt" in r.json()["detail"] and tag(BOBO)["source"] == "", "Zuweisen mit Modell: klare Meldung, Figur unverändert")
        check("Traceback" not in open(logname).read(), "keine unerwarteten Ausnahmen")
    finally:
        for p in procs.values():
            p.terminate(); p.wait(10)
        if e2e.fails:
            print(open(logname).read()[-3000:])
        shutil.rmtree(tmp, ignore_errors=True)
    print("\nALLE TESTS OK" if not e2e.fails else f"\n{len(e2e.fails)} FEHLGESCHLAGEN: {e2e.fails}")
    sys.exit(1 if e2e.fails else 0)


if __name__ == "__main__":
    sys.path.insert(0, ROOT)
    main()
