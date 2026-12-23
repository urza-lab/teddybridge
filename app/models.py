"""Eigene Tonie-Modelle (tonies.custom.json in TeddyCloud) beim Zuweisen anlegen oder wiederverwenden.

Ein Modell beschreibt, wie eine Figur in TeddyCloud angezeigt wird (Serie, Folge, Bild). Mit Audio-ID und Hash
einer TAF verknüpft, erkennt TeddyCloud diese TAF als zum Modell gehörig. Die Figur selbst bekommt das Modell
über das Feld tonie_model ihrer Einstellungen (wie in der TeddyCloud-Oberfläche).
"""
import re
import unicodedata

from .clients import ApiError
from .i18n import t

MODEL_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
PIC_RE = re.compile(r"^/custom_img/(?:[^/\x00-\x1f\\]+/)*[^/\x00-\x1f\\]+\.(?:png|jpe?g|gif|webp|bmp|svg)$", re.I)
IMG_EXT = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg")
UMLAUT = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss", "Ä": "ae", "Ö": "oe", "Ü": "ue"})


def slug(text):
    """Modell-ID aus einem Namen: „Deine Geschwister“ -> deine-geschwister."""
    s = unicodedata.normalize("NFKD", (text or "").translate(UMLAUT))
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")[:48].rstrip("-")
    return s or "eigenes-modell"


def free_id(base, taken):
    """base, sonst base-2, base-3 …, die es noch nicht gibt (Gross-/Kleinschreibung egal, wie TeddyCloud)."""
    low = {x.lower() for x in taken}
    if base.lower() not in low:
        return base
    k = 2
    while f"{base}-{k}".lower() in low:
        k += 1
    return f"{base}-{k}"


def valid_pic(pic):
    return not pic or (PIC_RE.match(pic) is not None and ".." not in pic.split("/"))


def valid_img_dir(rel):
    return not rel or (all(p and p not in (".", "..") for p in rel.split("/")) and not re.search(r"[\x00-\x1f\\]", rel))


def public(e):
    """Was der Browser von einem Modell braucht."""
    return {"model": str(e.get("model") or ""), "series": str(e.get("series") or ""),
            "episodes": str(e.get("episodes") or ""), "pic": str(e.get("pic") or ""),
            "audio": len(e.get("audio_id") or [])}


def _pairs(e):
    ids, hs = e.get("audio_id") or [], e.get("hash") or []
    return {(str(a), str(h).lower()) for a, h in zip(ids, hs)}


def apply(tc, spec, path):
    """Modell anlegen bzw. wiederverwenden und (optional) die TAF damit verknüpfen. -> Modell-ID
    spec: {model, series, episodes, pic, reuse, link, figure} (figure setzt der Aufrufer bei der Figur). Wirft ApiError mit verständlicher Meldung."""
    entries = tc.custom_models()
    if entries is None:
        raise ApiError(t("Diese TeddyCloud kann keine eigenen Modelle anlegen (zu alt) – bitte aktualisieren "
                         "oder ohne Modell zuweisen"))
    model = spec["model"]
    found = next((e for e in entries if str(e.get("model") or "").lower() == model.lower()), None)
    if found and not spec.get("reuse"):
        raise ApiError(t("Modell „{model}“ gibt es schon – vorhandenes verwenden oder andere ID wählen", model=model))
    if found:
        entry = dict(found)
        model = str(found["model"])
    else:
        series, episodes = spec["series"].strip(), spec.get("episodes", "").strip()
        if not series:
            raise ApiError(t("Modell: Serie fehlt"))
        entry = {"no": "", "model": model, "series": series, "episodes": episodes,
                 "title": f"{series} - {episodes}" if episodes else series}
        if spec.get("pic"):
            entry["pic"] = spec["pic"]
        elif spec.get("_cover"):  # Cover des Hörbuchs/Albums als Bild übernehmen (#7, automatisch)
            data, ctype = spec["_cover"]
            ext = {"image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}.get(ctype, ".jpg")
            entry["pic"] = tc.upload_img(data, f"teddybridge-{model}{ext}")
    if spec.get("link"):
        parent, _, name = path.rpartition("/")
        hdr = tc.taf_header(parent, name) or {}
        aid, sha = hdr.get("audioId"), str(hdr.get("sha1Hash") or "").lower()
        if not aid or len(sha) != 40:
            raise ApiError(t("Audio-ID der TAF nicht lesbar – ohne Verknüpfung erneut versuchen"))
        pair = (str(aid), sha)
        other = next((e for e in entries if e is not found and pair in _pairs(e)), None)
        if other:
            raise ApiError(t("Diese TAF gehört in TeddyCloud schon zum Modell „{model}“", model=other.get("model")))
        if pair not in _pairs(entry):
            entry["audio_id"] = [str(x) for x in entry.get("audio_id") or []] + [pair[0]]
            entry["hash"] = [str(x) for x in entry.get("hash") or []] + [pair[1]]
    if not found or spec.get("link"):
        tc.upsert_model(entry)
    return model
