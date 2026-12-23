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
            pg.locator(".tile", has_text="Lieblingslieder").first.click()
            pg.click("#next")
            li = pg.locator("#selList li").first
            li.get_by_text("3 Titel").wait_for(timeout=10000)
            check(not li.locator("button.chev").is_disabled(), "aufklappbar")
            check(li.locator("button.icon").count() == 1, "Kette (ein Kapitel) angeboten")
            check("3 Titel" in li.inner_text(), "Titel nachgeladen und gezählt")

            print("Übertragene TAF wieder bearbeiten (#3/#17)")
            import httpx
            from test_e2e import wait_jobs
            c = httpx.Client(base_url=f"http://127.0.0.1:{APP_P}", timeout=30)
            c.post("/api/jobs", json={"items": [{"id": "301", "source": "plex", "lib": "2", "kind": "album", "title": "Lieblingslieder"}]})
            check(wait_jobs(c, 1)[0]["state"] == "done", "Album übertragen")
            pg.unroute("**/api/plex/libraries/*/items*")
            pg.reload()
            pg.wait_for_selector(".tile")
            pg.click("#menuBtn")
            pg.click("#savedBtn")
            rec = pg.locator("#recList li", has_text="Lieblingslieder")
            rec.wait_for(timeout=10000)
            check("in TC" in rec.inner_text(), "unter „Übertragene TAFs“ mit ✓ in TC")
            if os.environ.get("TB_SHOT"):  # Bildschirmfoto zum Anschauen
                pg.screenshot(path=os.environ["TB_SHOT"])
            rec.get_by_role("button", name="Bearbeiten").click()
            pg.locator("#mixSheet[open]").wait_for(timeout=10000)
            check(pg.locator("#compList li").count() == 3 and pg.input_value("#mixName") == "Lieblingslieder",
                  "im Compilation Builder geöffnet: 3 Titel, Name übernommen")

            print("Fehlender Titel beim Bearbeiten (#17)")
            pg.click("#mixClear")
            c.post("/api/compilations", json={"name": "Mit Lücke", "tracks": [
                {"source": "plex", "id": "401", "title": "Erstes"}, {"source": "plex", "id": "499", "title": "Tusch", "join": True},
                {"source": "plex", "id": "404", "title": "Uralt"}]})
            pg.click("#menuBtn")
            pg.click("#savedBtn")
            pg.locator("#savedList li", has_text="Mit Lücke").get_by_role("button", name="Öffnen").click()
            miss = pg.locator("#compList li.missing")
            miss.wait_for(timeout=10000)
            check(miss.count() == 1 and "Tusch" in miss.inner_text() and "Fehlt in der Quelle" in miss.inner_text(), "gelöschter Titel markiert, Platz bleibt")
            if os.environ.get("TB_SHOT"):
                pg.set_viewport_size({"width": 390, "height": 844})
                pg.screenshot(path=os.environ["TB_SHOT"].replace(".png", "-fehlt.png"))
                pg.set_viewport_size({"width": 1280, "height": 720})
            pg.click("#mixSend")
            check(pg.locator("#mixMsg").is_visible() and "1 Titel fehlen" in pg.inner_text("#mixMsg"), "Weiter gesperrt: nie still überspringen")
            miss.get_by_role("button", name="Ersatz suchen: Tusch").click()
            add = pg.locator("#songs li", has_text="Tusch").locator("button.add")
            add.wait_for(timeout=10000)
            add.click()
            pg.click("#mixOpen")
            pg.locator("#mixSheet[open]").wait_for()
            rows = pg.locator("#compList li")
            check(rows.count() == 3 and "Tusch" in rows.nth(1).inner_text() and "joined" in (rows.nth(1).get_attribute("class") or "")
                  and pg.locator("#compList li.missing").count() == 0, "Ersatz am selben Platz, im selben Kapitel")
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
