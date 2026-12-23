#!/usr/bin/env python3
"""Wiedererkennen über Quellen hinweg (Prüfsummen, Verknüpfungen, von Hand markiert). Start: python3 tests/test_links.py"""
import os, sys, tempfile, shutil
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app.library import Library, fingerprint  # noqa: E402

fails = []


def check(ok, name):
    print(("  ok   " if ok else "  FEHL ") + name)
    if not ok:
        fails.append(name)


class Idx:
    def __init__(self, marks):
        self.by_mark = {m: [f"Musik/{m}.taf"] for m in marks}

    def paths(self, m):
        return self.by_mark.get(m, [])


tmp = tempfile.mkdtemp(prefix="tb-links-")
try:
    lib = Library(os.path.join(tmp, "db.sqlite"))
    a, b, c = (os.path.join(tmp, n) for n in ("a.mp3", "b.mp3", "c.mp3"))
    for p, data in ((a, b"A" * 300000), (b, b"B" * 1000), (c, b"A" * 300000 + b"x")):
        open(p, "wb").write(data)
    check(fingerprint(a) != fingerprint(c), "Grösse gehört zur Prüfsumme")
    check(fingerprint(a) == lib.cached_fp(a) == lib.cached_fp(a), "Zwischenspeicher liefert dasselbe")
    lib.remember_files("x0000001", [fingerprint(a), fingerprint(b), None])
    idx = Idx(["x0000001"])
    check(lib.match(idx, [fingerprint(a), fingerprint(b)]) == "x0000001", "alle Dateien gefunden -> TAF")
    check(lib.match(idx, [fingerprint(a)]) == "x0000001", "Teilmenge (eine CD eines Albums) zählt auch")
    check(lib.match(idx, [fingerprint(a), fingerprint(c)]) is None, "fremde Datei dabei -> keine Verknüpfung")
    check(lib.match(Idx([]), [fingerprint(a)]) is None, "TAF gelöscht -> keine Verknüpfung")
    check(lib.match(idx, []) is None, "leer -> nichts")
    lib.link("fs:s1234567", "x0000001", "files")
    lib.link("plex::77", "", "manual")
    got = lib.contained(idx)
    check(got.get("fs:s1234567", {}).get("n") == -1 and got["fs:s1234567"]["tafs"] == ["Musik/x0000001.taf"], "verknüpft gilt als ganz drin")
    check(got.get("plex::77", {}).get("link") == "manual", "von Hand markiert gilt als drin")
    check("fs:s1234567" not in lib.contained(Idx([])) and "plex::77" in lib.contained(Idx([])), "Verknüpfung fällt mit der TAF weg, Markierung nicht")
    lib.unlink("plex::77")
    check("plex::77" not in lib.contained(idx), "Markierung aufheben")
    os.utime(a, (1, 1))
    check(lib.cached_fp(a) == fingerprint(a), "geänderte Datei wird neu gerechnet")
finally:
    shutil.rmtree(tmp, ignore_errors=True)
print("\nALLE TESTS OK" if not fails else f"\n{len(fails)} FEHLGESCHLAGEN: {fails}")
sys.exit(1 if fails else 0)
