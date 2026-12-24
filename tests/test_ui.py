#!/usr/bin/env python3
"""Oberfläche in Chromium gegen die Mock-Server (Playwright).
Start: PYTHONPATH=<Verzeichnis von playwright> venv/bin/python tests/test_ui.py"""
import json
import os
import shutil
import subprocess
import sys
import tempfile

from playwright.sync_api import sync_playwright

import test_e2e as e2e
from test_e2e import PY, ROOT, check, wait_http

ABS_P, TC_P, APP_P, ND_P, PLEX_P = 24579, 29289, 29286, 25734, 33499


def main():
    tmp = tempfile.mkdtemp(prefix="tb-ui-")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ABS_", "ND_", "PLEX_", "FS_"))}
    env.update(PLEX_URL=f"http://127.0.0.1:{PLEX_P}/", PLEX_TOKEN="plextoken-Geheim42", TC_URL=f"http://127.0.0.1:{TC_P}",
               LISTEN=f"127.0.0.1:{APP_P}", UI_LANG="de")
    log = open(os.path.join(tmp, "app.log"), "w")
    procs = [subprocess.Popen([PY, "mock/mock_servers.py", "--data", os.path.join(tmp, "tclib"), "--clean", "--abs-port", str(ABS_P),
                               "--tc-port", str(TC_P), "--nd-port", str(ND_P), "--plex-port", str(PLEX_P)], cwd=ROOT,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)]
    procs.append(subprocess.Popen([PY, "-m", "app"], cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT))
    try:
        wait_http(f"http://127.0.0.1:{APP_P}/api/config")
        with sync_playwright() as p:
            b = p.chromium.launch()
            pg = b.new_page()
            errors = []
            pg.on("pageerror", lambda e: errors.append(str(e)))

            print("Plex-Album ohne Titelanzahl (leafCount fehlt, #3)")

            def unknown(route):
                r = route.fetch()
                d = r.json()
                for it in d.get("items", []):
                    it["files"] = None
                route.fulfill(response=r, body=json.dumps(d))
            pg.route("**/api/plex/libraries/*/items*", unknown)
            pg.goto(f"http://127.0.0.1:{APP_P}/")
            pg.wait_for_selector(".tile")
            if pg.locator("#srcTabs button[data-src=plex]").is_visible():
                pg.click("#srcTabs button[data-src=plex]")
            tile = pg.locator(".tile", has_text="Lieblingslieder").first
            tile.locator(".cnt", has_text="3 Titel").wait_for(timeout=10000)
            check("3 Titel ▸" in tile.inner_text(), "Kachel: unbekannte Titelzahl nachgeladen (#3)")
            tile.click()
            check("3 Titel" in pg.inner_text("#selDur"), "Auswahlleiste zeigt die Titelzahl")
            pg.click("#next")
            li = pg.locator("#selList li").first
            li.get_by_text("3 Titel").wait_for(timeout=10000)
            check(not li.locator("button.chev").is_disabled(), "aufklappbar")
            check(li.locator("button.icon").count() == 1, "Kette (ein Kapitel) angeboten")
            check("3 Titel" in li.inner_text(), "Titel nachgeladen und gezählt")
            check(pg.inner_text("#selSum") == "1 Folge · 3 Titel", f"Zusammenfassung {pg.inner_text('#selSum')!r}")
            check("Einzelne Titel bearbeiten" in pg.inner_text("#editTracks"), "Knopf heisst „Einzelne Titel bearbeiten …“")

            print("Übertragen: erst Modell, dann Figur, Modell nur in Schritt 1 (#7)")
            order = pg.evaluate("()=>[...document.querySelectorAll('#sendSheet .sw[id]')].map(x=>x.id).filter(i=>i==='modelRow'||i==='tonieRow')")
            check(order == ["modelRow", "tonieRow"], f"Reihenfolge {order}")
            pg.click("#modelRowBtn")
            pg.locator("#tonie[open] #tmBox").wait_for(timeout=5000)
            check(pg.is_checked("#tmLink") and not pg.locator("#tmAdv").evaluate("d=>d.open"), "TAF verknüpfen an, Option unter „Erweitert“")
            pg.fill("#tmSeries", "Hotzenplotz")
            pg.fill("#tmEp", "Folge 1")
            pg.click("#tcOk")
            pg.locator("#modelRowSum").wait_for(timeout=5000)
            check("Hotzenplotz – Folge 1" in pg.inner_text("#modelRowTxt") and "TAF verknüpft" in pg.inner_text("#modelRowTxt"),
                  f"Modell zusammengefasst: {pg.inner_text('#modelRowTxt')}")
            check(pg.locator("#figLook").is_hidden() and "keine Figur wird verändert" in pg.inner_text("#assignPrev"), "ohne Figur: keine Figur verändert")
            pg.click("#tonieRowBtn")
            pg.locator("#tonieList li[tabindex]").first.click()
            check(pg.locator("#tmWrap").is_hidden() and pg.locator("#tcName").is_visible(), "Figur wählen ohne zweiten Modell-Editor")
            fig = pg.inner_text("#tcName")
            pg.click("#tcOk")
            pg.locator("#figLook").wait_for(timeout=5000)
            check(pg.is_checked("input[name=figLook][value=keep]") and "behält ihren Namen und ihr Bild" in pg.inner_text("#assignPrev")
                  and fig in pg.inner_text("#assignPrev"), f"beides: Figur bleibt erkennbar, Vorschau {pg.inner_text('#assignPrev')!r}")
            pg.check("input[name=figLook][value=model]")
            check("zeigt künftig Name und Bild von „Hotzenplotz – Folge 1“" in pg.inner_text("#assignPrev")
                  and pg.evaluate("()=>sendModel().figure") is True, "Figur bekommt Name und Bild des Modells")
            pg.click("#tonieRowX")
            pg.click("#modelRowX")

            print("Ein Kapitel pro Folge mit Rückgängig (#3)")
            pg.click("#sendSheet .x")
            pg.locator(".tile", has_text="Altes Album").first.click()
            pg.click("#next")
            pg.evaluate("()=>{ document.querySelector('#bundle').checked=true; renderSelList(); }")
            pg.locator("#selSum", has_text="5 Kapitel").wait_for(timeout=10000)
            check(pg.inner_text("#selSum") == "2 Folgen · 5 Titel · 5 Kapitel", f"Zusammenfassung {pg.inner_text('#selSum')!r}")
            pg.click("#oneEach")
            pg.locator("#selSum", has_text="2 Kapitel").wait_for(timeout=10000)
            pressed = pg.locator("#selList button.icon[aria-pressed]").evaluate_all("bs=>bs.map(b=>b.getAttribute('aria-pressed'))")
            check(pressed == ["true", "true"], f"jede Folge ein Kapitel, auch zugeklappt {pressed}")
            pg.click("#oneEach")
            check("2 Kapitel" in pg.inner_text("#selSum"), "zweimal tippen trennt nicht wieder auf")
            pg.click("#undoChap")
            pg.locator("#selSum", has_text="5 Kapitel").wait_for(timeout=5000)
            check(pg.locator("#undoChap").is_hidden(), "Rückgängig stellt die Kapitel wieder her")
            pg.evaluate("()=>{ document.querySelector('#bundle').checked=false; }")

            print("Übertragene TAF wieder bearbeiten (#3/#17)")
            import httpx
            from test_e2e import wait_jobs
            c = httpx.Client(base_url=f"http://127.0.0.1:{APP_P}", timeout=30)
            c.post("/api/jobs", json={"items": [{"id": "301", "source": "plex", "lib": "2", "kind": "album", "title": "Lieblingslieder"}]})
            check(wait_jobs(c, 1)[0]["state"] == "done", "Album übertragen")
            pg.unroute("**/api/plex/libraries/*/items*")
            pg.reload()
            pg.wait_for_selector(".tile")
            print("Gespeicherte Zusammenstellungen: sofort offen, Abschnitte einzeln, Pfad in TeddyCloud (#17)")
            held, failed = [], []
            pg.route("**/api/compilations", lambda r: held.append(r))

            def rec_fail(route):
                if not failed:
                    failed.append(1)
                    return route.fulfill(status=500, content_type="application/json", body=json.dumps({"error": "Testfehler"}))
                route.continue_()
            pg.route("**/api/recipes", rec_fail)
            pg.click("#menuBtn")
            pg.click("#savedBtn")
            pg.locator("#savedSheet[open]").wait_for(timeout=2000)
            check("Lädt" in pg.inner_text("#savedList"), "Dialog offen, bevor die Liste da ist")
            pg.locator("#recList", has_text="Testfehler").wait_for(timeout=5000)
            pg.locator("#recList").get_by_role("button", name="Erneut versuchen").click()
            rec = pg.locator("#recList li", has_text="Lieblingslieder")
            rec.wait_for(timeout=10000)
            check("Lädt" in pg.inner_text("#savedList"), "andere Liste lädt noch, Übertragene TAFs schon da")
            held[0].continue_()
            pg.unroute("**/api/compilations")
            pg.unroute("**/api/recipes")
            pg.locator("#savedList li:not(.loading)").first.wait_for(timeout=5000)
            check("in TC" in rec.inner_text(), "unter „Übertragene TAFs“ mit ✓ in TC")
            path = rec.locator(".tpath code").first.inner_text()
            check(path.endswith(".taf") and "Lieblingslieder" in path, f"aktueller Pfad in TeddyCloud: {path}")
            if os.environ.get("TB_SHOT"):  # Bildschirmfoto zum Anschauen
                pg.screenshot(path=os.environ["TB_SHOT"])
            print("Bearbeiten: Titel in der Quelle geändert, A, B, C -> A, D, C (#17)")

            def changed(route):
                r = route.fetch()
                d = r.json()
                if "id=301" in route.request.url:
                    d["tracks"] = [x if x["title"] != "Zweites" else {**x, "id": "499", "title": "Neu D"} for x in d["tracks"]]
                route.fulfill(response=r, body=json.dumps(d))
            pg.route("**/api/tracks*", changed)
            rec.get_by_role("button", name="Bearbeiten").click()
            pg.locator("#mixSheet[open]").wait_for(timeout=10000)
            check(pg.locator("#compList li").count() == 3 and pg.input_value("#mixName") == "Lieblingslieder",
                  "im Compilation Builder geöffnet: 3 Titel, Name übernommen")
            rows = pg.locator("#compList li .n > div:first-child").all_inner_texts()
            check(rows[1] == "⚠ Zweites" and pg.locator("#compList li.missing").count() == 1, f"fehlender Titel an seiner Stelle {rows}")
            check("Neu D" in pg.inner_text("#mixDiff") and "1 Titel fehlen" in pg.inner_text("#mixDiff"), "Änderung erklärt")
            pg.click("#mixSend")
            check("fehlen in der Quelle" in pg.inner_text("#mixMsg") and pg.locator("#mixSheet[open]").count() == 1, "Weiter gesperrt")
            pg.locator("#compList li.missing select").select_option(label="Neu D")
            rows = pg.locator("#compList li .n > div:first-child").all_inner_texts()
            check(rows[1] == "Neu D" and pg.locator("#compList li.missing").count() == 0 and pg.locator("#mixDiff").is_hidden(),
                  f"durch den neuen Titel ersetzt {rows}")
            pg.unroute("**/api/tracks*")

            print("„+ Weitere hinzufügen“ als eigener Schritt (#8)")
            pg.click("#compAdd")
            pg.locator("#addBar").wait_for(timeout=5000)
            check(pg.locator("#selBar").is_hidden() and pg.locator("#mixBar").is_hidden(), "nur eine Leiste")
            check("bisher 3 Titel" in pg.inner_text("#addTo") and pg.is_disabled("#addSel"), f"Stand: {pg.inner_text('#addTo')}")
            pg.locator(".tile", has_text="Altes Album").first.click()
            check(pg.locator("#next").is_hidden() and "1 ausgewählt" in pg.inner_text("#addInfo"), "Auswahl ohne „Weiter“")
            pg.click("#addSel")
            pg.locator("#addTo", has_text="bisher 5 Titel").wait_for(timeout=10000)
            check(pg.locator("#addBar").is_visible() and pg.is_disabled("#addSel"), "hinzugefügt, weiter auswählen möglich")
            pg.click("#addBack")
            pg.locator("#mixSheet[open]").wait_for(timeout=5000)
            check(pg.locator("#compList li").count() == 5 and pg.locator("#addBar").is_hidden(), "zurück im Builder mit 5 Titeln")
            pg.click("#mixSheet .x")
            check(pg.locator("#mixBar").is_visible(), "danach wieder die normale Leiste")

            print("Warteschlange: Nummern und rotes × (#14)")
            fake = [{"id": 91, "title": "Folge 01-10", "state": "downloading", "n": 1, "m": 3, "mark": "q1"},
                    {"id": 92, "title": "Folge 11-20", "state": "waiting", "mark": "q2"},
                    {"id": 93, "title": "Folge 21-30", "state": "waiting", "mark": "q3"},
                    {"id": 94, "title": "Fertig", "state": "done", "mark": "q4"}]
            pg.route("**/api/jobs", lambda r: r.fulfill(content_type="application/json", body=json.dumps(fake))
                     if r.request.method == "GET" else r.continue_())
            pg.evaluate("()=>poll()")
            pg.locator("#qBtn").click()
            pg.locator("#jobs .qno").nth(2).wait_for(timeout=5000)
            nos = pg.locator("#jobs .qno").all_inner_texts()
            labels = pg.locator("#jobs .qx").evaluate_all("bs=>bs.map(b=>b.getAttribute('aria-label'))")
            check(nos == ["1", "2", "3"], f"laufend und wartend nummeriert, erledigte nicht {nos}")
            check(labels == ["Nach dem aktuellen Schritt anhalten: Folge 01-10", "Wartenden Auftrag abbrechen: Folge 11-20",
                             "Wartenden Auftrag abbrechen: Folge 21-30"], f"× je Zeile {labels}")
            check(pg.locator("#jobs button", has_text="Anhalten").count() == 0, "kein eigener Anhalten-Knopf mehr")
            pg.locator("#jobs .qx").first.click()
            check(pg.locator("#jobs .qx").first.inner_text() == "Wirklich anhalten?", "Anhalten mit zweitem Tippen")
            fake[0]["stopping"] = True
            pg.evaluate("()=>poll()")
            pg.locator("#jobs .qx", has_text="hält an").wait_for(timeout=5000)
            check(pg.locator("#jobs .qx").first.is_disabled(), "„hält an …“, bis es sicher anhält")
            pg.unroute("**/api/jobs")
            check(not errors, f"keine Skriptfehler {errors}")
            b.close()
    finally:
        for x in procs:
            x.terminate()
        shutil.rmtree(tmp, ignore_errors=True)
    print("\nALLE TESTS OK" if not e2e.fails else f"\n{len(e2e.fails)} FEHLGESCHLAGEN: {e2e.fails}")
    sys.exit(1 if e2e.fails else 0)


if __name__ == "__main__":
    main()
