#!/usr/bin/env python3
"""
Organizator de Fisiere — interfata web moderna, zero dependinte externe.
Ruleaza: python3 fileflow.py
"""

import os, shutil, hashlib, json, threading, webbrowser, secrets
import xml.etree.ElementTree as ET
from datetime import datetime
from collections import Counter
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

try:
    from PIL import Image
    PIL_DISPONIBIL = True
except ImportError:
    PIL_DISPONIBIL = False

LIMITA_MARIME_KB     = 50
FOLDER_BACKUP        = "_backup_sters"
FOLDER_FARA_METADATA = "fara_metadata"
PORT                 = 7491
TOKEN                = secrets.token_hex(16)

# ─────────────────────────────────────────────────────────────
#  LOGICA ORGANIZARE
# ─────────────────────────────────────────────────────────────

def hash_fisier(cale, bloc=65536):
    h = hashlib.blake2b(digest_size=32)
    with open(cale, 'rb') as f:
        while chunk := f.read(bloc):
            h.update(chunk)
    return h.hexdigest()

# Doar formatele care pot contine EXIF — evita Image.open pe video/arhive mari
EXTENSII_EXIF = {"jpg", "jpeg", "tif", "tiff", "png", "webp", "heic", "heif"}

EXIF_SUBIFD             = 0x8769  # pointer catre Exif SubIFD in IFD0
TAG_DATETIME_ORIGINAL   = 36867   # traieste in Exif SubIFD, nu in IFD0
TAG_DATETIME_DIGITIZED  = 36868   # idem
TAG_DATETIME            = 306     # IFD0 — "data ultimei modificari a fisierului"

def data_exif(cale):
    if not PIL_DISPONIBIL:
        return None
    try:
        with Image.open(cale) as img:
            exif = img.getexif()
            if exif:
                # img.getexif() intoarce doar IFD0; DateTimeOriginal e in sub-IFD-ul
                # dedicat Exif, accesibil separat prin get_ifd — altfel nu e vazut
                # niciodata, indiferent cate poze au de fapt data corecta in EXIF.
                sub   = exif.get_ifd(EXIF_SUBIFD)
                bruta = sub.get(TAG_DATETIME_ORIGINAL) or sub.get(TAG_DATETIME_DIGITIZED) \
                    or exif.get(TAG_DATETIME)
                if bruta:
                    return datetime.strptime(bruta, "%Y:%m:%d %H:%M:%S")
            # Fara data in EXIF (sau fara EXIF deloc) — incearca pachetul XMP,
            # scris separat de unele unelte (ex. Windows Photo Gallery).
            return data_xmp(img)
    except Exception:
        pass
    return None

XMP_SEMNATURA = b"http://ns.adobe.com/xap/1.0/"
# ordine de incredere, cel mai apropiat de momentul capturii primul —
# unele unelte (ex. Windows Photo Gallery) scriu doar DateAcquired
CAMPURI_DATA_XMP = ("DateTimeOriginal", "DateCreated", "CreateDate", "DateAcquired")

def data_xmp(img):
    # Pillow are Image.getxmp(), dar necesita pachetul optional defusedxml
    # (altfel intoarce mut {}) — parsam noi pachetul XMP brut cu stdlib,
    # ca sa nu adaugam o dependinta noua doar pentru un fallback de data.
    for segment, continut in getattr(img, "applist", ()):
        if segment != "APP1":
            continue
        semnatura, _, xml_bytes = continut.partition(b"\x00")
        if semnatura != XMP_SEMNATURA:
            continue
        try:
            radacina = ET.fromstring(xml_bytes)
        except ET.ParseError:
            return None
        valori = {}
        for el in radacina.iter():
            nume = el.tag.rsplit('}', 1)[-1]  # scoate namespace-ul Clark {uri}Nume
            if nume in CAMPURI_DATA_XMP and el.text and nume not in valori:
                valori[nume] = el.text
        for camp in CAMPURI_DATA_XMP:
            if camp in valori:
                try:
                    return datetime.fromisoformat(valori[camp].replace('Z', '+00:00'))
                except ValueError:
                    continue
    return None

def obtine_data_creare(cale):
    # Intoarce (data, incerta). incerta=True doar cand extensia e un tip de
    # imagine pentru care AM incercat EXIF/XMP si n-am gasit nimic — pentru
    # orice alt tip de fisier (video, pdf, etc.) nu s-a incercat niciodata
    # altceva decat data fisierului, deci nu e nimic "incert" de semnalat.
    ext = os.path.splitext(cale)[1].lower().lstrip('.')
    incerta = False
    if ext in EXTENSII_EXIF:
        d = data_exif(cale)
        if d:
            return d, False
        incerta = True
    s = os.stat(cale)
    fallback = datetime.fromtimestamp(s.st_birthtime) if hasattr(s, "st_birthtime") \
        else datetime.fromtimestamp(s.st_mtime)
    return fallback, incerta

def rezolva_conflict(cale, ocupate=None):
    # `ocupate` = destinatii deja planificate in aceeasi rulare; in dry-run
    # nimic nu se scrie pe disc, deci doar asa conflictele raman vizibile.
    ocupate = ocupate or set()
    if not os.path.exists(cale) and cale not in ocupate: return cale
    baza, ext = os.path.splitext(cale)
    i = 1
    while os.path.exists(f"{baza}_{i}{ext}") or f"{baza}_{i}{ext}" in ocupate: i += 1
    return f"{baza}_{i}{ext}"

def colecteaza_fisiere(src):
    out = []
    inaccesibile = 0
    def _eroare_acces(_e):
        nonlocal inaccesibile
        inaccesibile += 1
    for r, dirs, fs in os.walk(src, onerror=_eroare_acces):
        dirs[:] = [d for d in dirs if d != FOLDER_BACKUP]
        for f in fs:
            out.append(os.path.join(r, f))
    return out, inaccesibile

def parseaza_extensii(text):
    # Accepta si ".tmp", "TMP", "*.tmp" sau "log,tmp" — altfel un filtru scris
    # "gresit" n-ar potrivi nimic, iar fisierele excluse ar fi totusi atinse.
    bucati = text.lower().replace(',', ' ').replace(';', ' ').split()
    return {b.lstrip('*.') or b for b in bucati}

def organizeaza(cfg, progress_cb, stop_event=None):
    src     = cfg["sursa"]
    dest    = cfg["destinatie"]
    metoda  = cfg["metoda"]
    dry_run = cfg.get("dry_run", False)
    actiune = "Mutat" if metoda == "m" else "Copiat"

    ext_inc = parseaza_extensii(cfg.get("ext_include", ""))
    ext_exc = parseaza_extensii(cfg.get("ext_exclude", ""))
    sterge_mici    = cfg.get("sterge_mici", False)
    backup_mici    = cfg.get("backup_mici", False)
    limita_kb      = cfg.get("limita_kb", LIMITA_MARIME_KB)
    omit_dup       = cfg.get("omit_duplicate", False)
    mod_organizare = cfg.get("mod_organizare", "ext")
    separa_fara_data = cfg.get("separa_fara_data", False)

    fisiere, dir_inaccesibile = colecteaza_fisiere(src)
    total   = len(fisiere)
    log     = []
    hashuri = {}
    ocupate = set()
    oprit   = False
    stats   = {"procesat": 0, "sters": 0, "duplicate": 0, "omis_ext": 0, "erori": 0,
               "fara_metadata": 0}

    # Doar fisierele cu marime comuna pot fi duplicate — restul nu se hash-uiesc
    marimi = Counter()
    if omit_dup:
        for c in fisiere:
            try:    marimi[os.path.getsize(c)] += 1
            except OSError: pass

    def inregistreaza(entry, status, stat_key, **kw):
        entry.update(status=status, **kw)
        log.append(entry)
        if stat_key: stats[stat_key] += 1

    for idx, cale in enumerate(fisiere):
        if stop_event is not None and stop_event.is_set():
            oprit = True
            break
        nume      = os.path.basename(cale)
        ext_bruta = os.path.splitext(nume)[1].lower().lstrip('.')
        ext_grup  = ext_bruta or "fara_extensie"
        eroare_marime = None
        try:    marime_b = os.path.getsize(cale)
        except Exception as e: marime_b, eroare_marime = 0, str(e)
        e_link     = os.path.islink(cale)
        marime_kb = marime_b / 1024
        marime_str = f"{marime_kb:.1f} KB"
        entry = {"fisier": nume, "dest": "", "marime": marime_str, "motiv": "", "status": ""}
        h = None

        progress_cb(idx + 1, total, nume)

        # 1. Filtrare extensie
        if ext_inc and ext_grup not in ext_inc:
            inregistreaza(entry, "omis-ext", "omis_ext", motiv=f"extensie '{ext_grup}' neinclusă")
            continue
        if ext_grup in ext_exc:
            inregistreaza(entry, "omis-ext", "omis_ext", motiv=f"extensie '{ext_grup}' exclusă")
            continue

        # Un link relativ mutat nu mai duce nicaieri — la mutare ramane pe loc
        if e_link and metoda == "m":
            inregistreaza(entry, "omis-link", None, motiv="link simbolic, lăsat pe loc")
            continue
        # Marime necunoscuta nu inseamna 0 KB — altfel s-ar sterge ca "fisier mic"
        if eroare_marime:
            inregistreaza(entry, "eroare", "erori", motiv=eroare_marime)
            continue

        # 2. Stergere fisiere mici
        if sterge_mici and marime_kb < limita_kb and not e_link:
            if not dry_run:
                try:
                    # backup esuat => exceptie => originalul nu se mai sterge
                    if backup_mici:
                        bk = os.path.join(src, FOLDER_BACKUP)
                        os.makedirs(bk, exist_ok=True)
                        shutil.copy2(cale, rezolva_conflict(os.path.join(bk, nume)))
                    os.remove(cale)
                    status = "backup+sters" if backup_mici else "sters"
                except Exception as e:
                    inregistreaza(entry, "eroare", "erori", motiv=str(e))
                    continue
            else:
                status = "dry-run"
            inregistreaza(entry, status, "sters", motiv=f"< {limita_kb} KB")
            continue

        # 3. Duplicate (hash doar daca alt fisier are exact aceeasi marime)
        if omit_dup and marimi[marime_b] > 1:
            try:
                h = hash_fisier(cale)
                if h in hashuri:
                    orig = os.path.basename(hashuri[h])
                    inregistreaza(entry, "duplicat", "duplicate", motiv=f"egal cu '{orig}'")
                    continue
                hashuri[h] = cale
            except Exception:
                h = None

        try:
            # 4. Calcul destinatie
            incerta = False
            if mod_organizare == "structura":
                rel_dir  = os.path.dirname(os.path.relpath(cale, src))
                folder_d = os.path.join(dest, rel_dir) if rel_dir else dest
            else:
                data, incerta = obtine_data_creare(cale)
                if separa_fara_data and incerta:
                    folder_d = os.path.join(dest, FOLDER_FARA_METADATA, ext_grup)
                else:
                    folder_d = os.path.join(dest, ext_grup, str(data.year), data.strftime("%m-%B"))
            cale_dest  = rezolva_conflict(os.path.join(folder_d, nume), ocupate)
            ocupate.add(cale_dest)
            dest_rel   = os.path.relpath(cale_dest, dest)
            fara_meta  = separa_fara_data and incerta

            # 5. Copiere / Mutare
            if not dry_run:
                os.makedirs(folder_d, exist_ok=True)
                if metoda == "m": shutil.move(cale, cale_dest)
                else:             shutil.copy2(cale, cale_dest)
                if omit_dup and h is not None: hashuri[h] = cale_dest
            status = "dry-run" if dry_run else actiune.lower()
            motiv  = "fără dată EXIF/XMP" if fara_meta else ""
            inregistreaza(entry, status, "procesat", dest=dest_rel, motiv=motiv)
            if fara_meta:
                stats["fara_metadata"] += 1
        except Exception as e:
            # Originalul n-a ajuns in destinatie — nu-l lasa sa "acopere"
            # fisierele identice care urmeaza
            if omit_dup and h is not None and hashuri.get(h) == cale:
                del hashuri[h]
            inregistreaza(entry, "eroare", "erori", motiv=str(e))

    # Curatare directoare goale (nu si dupa oprire manuala)
    if metoda == "m" and not dry_run and not oprit:
        for r, _, _ in os.walk(src, topdown=False):
            if r == src: continue
            try: os.rmdir(r)
            except OSError: pass

    return {"log": log, "stats": stats, "actiune": actiune, "dry_run": dry_run,
            "oprit": oprit, "dir_inaccesibile": dir_inaccesibile}

def valideaza_cfg(cfg):
    """Normalizeaza cfg in-place; intoarce un mesaj de eroare sau None."""
    sursa = os.path.expanduser(str(cfg.get("sursa", "")))
    dest  = os.path.expanduser(str(cfg.get("destinatie", "")))
    if not os.path.isdir(sursa):
        return f'Sursa nu exista: {sursa}'
    if not dest:
        return 'Destinatia este obligatorie'
    # realpath, nu abspath: destinatia poate fi un symlink catre interiorul sursei
    abs_sursa, abs_dest = os.path.realpath(sursa), os.path.realpath(dest)
    # join(..., '') adauga separatorul o singura data, corect si pentru sursa "/"
    if abs_dest == abs_sursa or abs_dest.startswith(os.path.join(abs_sursa, '')):
        return 'Destinatia nu poate fi sursa sau un subfolder al sursei'
    if cfg.get("metoda") not in ("c", "m"):
        return 'Metoda invalida (asteptat "c" sau "m")'
    if cfg.get("mod_organizare", "ext") not in ("ext", "structura"):
        return 'Mod de organizare invalid'
    try:
        cfg["limita_kb"] = float(cfg.get("limita_kb", LIMITA_MARIME_KB))
    except (TypeError, ValueError):
        return 'limita_kb trebuie sa fie un numar'
    cfg["sursa"], cfg["destinatie"] = sursa, dest
    cfg["ext_include"] = str(cfg.get("ext_include", ""))
    cfg["ext_exclude"] = str(cfg.get("ext_exclude", ""))
    for k in ("dry_run", "sterge_mici", "backup_mici", "omit_duplicate", "separa_fara_data"):
        cfg[k] = bool(cfg.get(k, False))
    return None

# ─────────────────────────────────────────────────────────────
#  STATE GLOBAL
# ─────────────────────────────────────────────────────────────

state = {
    "running":    False,
    "progress":   {"current": 0, "total": 0, "fisier": ""},
    "result":     None,
    "stop_event": None,
}
# Serverul e multi-threaded — lock-ul previne doua /start simultane
state_lock = threading.Lock()

# ─────────────────────────────────────────────────────────────
#  INTERFATA HTML
# ─────────────────────────────────────────────────────────────

HTML = r"""<!DOCTYPE html>
<html lang="ro">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Organizator Fișiere</title>
<style>
  :root {
    --font-ui:   system-ui, -apple-system, 'Segoe UI', Roboto, sans-serif;
    --font-mono: ui-monospace, 'Cascadia Code', 'JetBrains Mono', Menlo, Consolas, monospace;
    --bg:      #0f0f13;
    --surface: #17171e;
    --border:  #2a2a36;
    --accent:  #7c6af7;
    --accent2: #f76a8c;
    --green:   #4ade80;
    --yellow:  #fbbf24;
    --red:     #f87171;
    --muted:   #6b6b80;
    --text:    #e8e8f0;
  }

  *, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }

  body {
    font-family: var(--font-ui);
    background: var(--bg);
    color: var(--text);
    min-height: 100vh;
    overflow-x: hidden;
  }

  body::before {
    content: '';
    position: fixed; inset: 0;
    background-image: url("data:image/svg+xml,%3Csvg viewBox='0 0 200 200' xmlns='http://www.w3.org/2000/svg'%3E%3Cfilter id='n'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='0.9' numOctaves='4' stitchTiles='stitch'/%3E%3C/filter%3E%3Crect width='100%25' height='100%25' filter='url(%23n)' opacity='0.035'/%3E%3C/svg%3E");
    pointer-events: none; z-index: 0;
  }

  .wrap { max-width: 860px; margin: 0 auto; padding: 40px 24px; position: relative; z-index: 1; }

  header { margin-bottom: 44px; }
  .logo { font-size: 11px; font-family: var(--font-mono); color: var(--accent); letter-spacing: 3px; text-transform: uppercase; margin-bottom: 10px; }
  h1 { font-size: clamp(26px, 5vw, 44px); font-weight: 800; line-height: 1.1; }
  h1 span { color: var(--accent); }
  .subtitle { color: var(--muted); font-size: 13px; margin-top: 6px; font-family: var(--font-mono); }

  .card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 24px 28px;
    margin-bottom: 16px;
  }
  .card-title {
    font-size: 10px; font-family: var(--font-mono);
    color: var(--accent); letter-spacing: 2px; text-transform: uppercase;
    margin-bottom: 18px; display: flex; align-items: center; gap: 8px;
  }
  .card-title::after { content: ''; flex: 1; height: 1px; background: var(--border); }

  .field { margin-bottom: 14px; }
  .field:last-child { margin-bottom: 0; }
  label {
    display: block; font-size: 11px; color: var(--muted);
    font-family: var(--font-mono); margin-bottom: 6px;
    letter-spacing: 1px; text-transform: uppercase;
  }
  input[type=text] {
    width: 100%; background: var(--bg);
    border: 1px solid var(--border); border-radius: 8px;
    padding: 10px 14px; color: var(--text); font-family: var(--font-mono);
    font-size: 13px; transition: border-color .2s; outline: none;
  }
  input[type=text]:focus { border-color: var(--accent); }
  input[type=text]::placeholder { color: #383845; }

  .grid2 { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }
  @media (max-width: 580px) { .grid2 { grid-template-columns: 1fr; } }

  .toggle-group { display: flex; gap: 8px; }
  .toggle-btn {
    padding: 8px 20px; border-radius: 8px; border: 1px solid var(--border);
    background: transparent; color: var(--muted); font-family: var(--font-ui);
    font-size: 13px; font-weight: 600; cursor: pointer; transition: all .15s;
  }
  .toggle-btn:hover { border-color: var(--accent); color: var(--text); }
  .toggle-btn.active { background: var(--accent); border-color: var(--accent); color: #fff; }

  .switch-row {
    display: flex; align-items: center; justify-content: space-between;
    padding: 10px 0; border-bottom: 1px solid var(--border);
  }
  .switch-row:last-child { border-bottom: none; padding-bottom: 0; }
  .switch-label { font-size: 14px; }
  .switch-sub { font-size: 11px; color: var(--muted); font-family: var(--font-mono); margin-top: 2px; }
  .switch { position: relative; width: 42px; height: 22px; flex-shrink: 0; }
  .switch input { opacity: 0; width: 0; height: 0; }
  .slider {
    position: absolute; inset: 0; background: var(--border);
    border-radius: 22px; cursor: pointer; transition: background .2s;
  }
  .slider::before {
    content: ''; position: absolute;
    width: 16px; height: 16px; left: 3px; top: 3px;
    background: var(--muted); border-radius: 50%; transition: all .2s;
  }
  .switch input:checked + .slider { background: var(--accent); }
  .switch input:checked + .slider::before { transform: translateX(20px); background: #fff; }

  .btn-run {
    width: 100%; padding: 15px; border-radius: 12px;
    background: linear-gradient(135deg, var(--accent), var(--accent2));
    border: none; color: #fff; font-family: var(--font-ui);
    font-size: 15px; font-weight: 800; cursor: pointer;
    letter-spacing: 1px; text-transform: uppercase;
    transition: opacity .2s, transform .1s;
    position: relative; overflow: hidden;
  }
  .btn-run:hover { opacity: .9; }
  .btn-run:active { transform: scale(.98); }
  .btn-run:disabled { opacity: .35; cursor: not-allowed; }
  .btn-run .shimmer {
    position: absolute; top: 0; left: -100%; width: 60%; height: 100%;
    background: linear-gradient(90deg, transparent, rgba(255,255,255,.15), transparent);
    animation: shimmer 2s infinite;
  }
  @keyframes shimmer { to { left: 200%; } }

  #progress-section { display: none; }
  .progress-bar-wrap { background: var(--border); border-radius: 99px; height: 5px; overflow: hidden; margin: 12px 0; }
  .progress-bar-fill { height: 100%; background: linear-gradient(90deg, var(--accent), var(--accent2)); border-radius: 99px; transition: width .3s; width: 0%; }
  .progress-text { font-family: var(--font-mono); font-size: 12px; color: var(--muted); }
  .progress-file { font-family: var(--font-mono); font-size: 11px; color: var(--accent); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; margin-top: 4px; }

  #result-section { display: none; }

  .stats-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(120px, 1fr)); gap: 10px; margin-bottom: 22px; }
  .stat-card {
    background: var(--bg); border: 1px solid var(--border);
    border-radius: 10px; padding: 14px; text-align: center;
  }
  .stat-num { font-size: 30px; font-weight: 800; line-height: 1; }
  .stat-label { font-size: 10px; color: var(--muted); font-family: var(--font-mono); margin-top: 4px; letter-spacing: 1px; text-transform: uppercase; }
  .stat-card.green .stat-num  { color: var(--green); }
  .stat-card.yellow .stat-num { color: var(--yellow); }
  .stat-card.red .stat-num    { color: var(--red); }
  .stat-card.purple .stat-num { color: var(--accent); }
  .stat-card.muted .stat-num  { color: var(--muted); }

  .table-controls { display: flex; gap: 8px; margin-bottom: 12px; flex-wrap: wrap; align-items: center; }
  .filter-btn {
    padding: 4px 12px; border-radius: 6px; border: 1px solid var(--border);
    background: transparent; color: var(--muted); font-family: var(--font-mono);
    font-size: 10px; cursor: pointer; transition: all .15s; text-transform: uppercase; letter-spacing: 1px;
  }
  .filter-btn:hover, .filter-btn.active { background: var(--accent); border-color: var(--accent); color: #fff; }
  .search-input {
    margin-left: auto; padding: 4px 12px; border-radius: 6px;
    border: 1px solid var(--border); background: var(--bg);
    color: var(--text); font-family: var(--font-mono); font-size: 11px;
    outline: none; width: 180px;
  }
  .search-input:focus { border-color: var(--accent); }

  table { width: 100%; border-collapse: collapse; font-size: 12px; }
  thead th {
    text-align: left; padding: 7px 10px;
    font-family: var(--font-mono); font-size: 10px;
    color: var(--muted); letter-spacing: 1px; text-transform: uppercase;
    border-bottom: 1px solid var(--border); cursor: pointer; user-select: none;
  }
  thead th:hover { color: var(--accent); }
  thead th .sa { margin-left: 3px; opacity: .4; }
  thead th.sorted .sa { opacity: 1; color: var(--accent); }
  tbody tr { border-bottom: 1px solid var(--border); transition: background .1s; }
  tbody tr:hover { background: rgba(124,106,247,.06); }
  td { padding: 7px 10px; font-family: var(--font-mono); vertical-align: middle; }
  td.fn { max-width: 180px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  td.dp { max-width: 220px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; color: var(--muted); font-size: 11px; }
  td.sz { color: var(--muted); white-space: nowrap; }

  .badge { display: inline-block; padding: 2px 7px; border-radius: 99px; font-size: 10px; font-weight: 600; letter-spacing: .5px; text-transform: uppercase; }
  .b-ok    { background: rgba(74,222,128,.15);  color: var(--green); }
  .b-st    { background: rgba(251,191,36,.15);   color: var(--yellow); }
  .b-dup   { background: rgba(107,107,128,.15);  color: var(--muted); }
  .b-dry   { background: rgba(124,106,247,.15);  color: var(--accent); }
  .b-err   { background: rgba(248,113,113,.15);  color: var(--red); }

  .dry-badge {
    display: inline-block; padding: 4px 12px; border-radius: 6px;
    background: rgba(124,106,247,.15); color: var(--accent);
    font-family: var(--font-mono); font-size: 11px; letter-spacing: 1px;
    text-transform: uppercase; margin-bottom: 16px;
  }

  .pagination { display: flex; gap: 5px; justify-content: center; margin-top: 14px; flex-wrap: wrap; }
  .page-btn {
    padding: 3px 10px; border-radius: 5px; border: 1px solid var(--border);
    background: transparent; color: var(--muted); font-family: var(--font-mono);
    font-size: 11px; cursor: pointer; transition: all .15s;
  }
  .page-btn:hover, .page-btn.active { background: var(--accent); border-color: var(--accent); color: #fff; }

  .btn-back {
    display: inline-block; margin-top: 18px; padding: 9px 18px;
    border-radius: 8px; border: 1px solid var(--border);
    background: transparent; color: var(--text); font-family: var(--font-ui);
    font-size: 13px; font-weight: 600; cursor: pointer; transition: all .15s;
  }
  .btn-back:hover { border-color: var(--accent); color: var(--accent); }

  .toast {
    position: fixed; bottom: 20px; right: 20px;
    background: var(--surface); border: 1px solid var(--border);
    border-radius: 10px; padding: 10px 16px;
    font-family: var(--font-mono); font-size: 12px;
    box-shadow: 0 8px 32px rgba(0,0,0,.4);
    transform: translateY(60px); opacity: 0; transition: all .3s; z-index: 999;
  }
  .toast.show { transform: translateY(0); opacity: 1; }
  .toast.ok  { border-color: var(--green); color: var(--green); }
  .toast.err { border-color: var(--red);   color: var(--red); }

  ::-webkit-scrollbar { width: 5px; height: 5px; }
  ::-webkit-scrollbar-track { background: var(--bg); }
  ::-webkit-scrollbar-thumb { background: var(--border); border-radius: 3px; }
</style>
</head>
<body>
<div class="wrap">

  <header>
    <div class="logo">// tool v3.0</div>
    <h1>Organizator<br><span>Fișiere</span></h1>
    <p class="subtitle">zero dependințe &middot; python built-in &middot; linux / mac / windows__PIL_NOTA__</p>
  </header>

  <!-- CONFIG -->
  <div id="config-section">

    <div class="card">
      <div class="card-title">01 — Căi</div>
      <div class="field">
        <label>Sursă</label>
        <input type="text" id="sursa" placeholder="/home/user/Downloads">
      </div>
      <div class="field">
        <label>Destinație</label>
        <input type="text" id="destinatie" placeholder="/home/user/Organizat">
      </div>
    </div>

    <div class="card">
      <div class="card-title">02 — Filtrare extensii</div>
      <button type="button" class="btn-back" id="btn-scan" style="margin-top:0;margin-bottom:14px" onclick="scaneazaExtensii()">Scanează sursa</button>
      <div id="ext-chips" style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:14px"></div>
      <div class="grid2">
        <div class="field">
          <label>Include doar (gol = toate)</label>
          <input type="text" id="ext_include" placeholder="jpg png pdf mp4">
        </div>
        <div class="field">
          <label>Exclude</label>
          <input type="text" id="ext_exclude" placeholder="tmp log ds_store">
        </div>
      </div>
    </div>

    <div class="card">
      <div class="card-title">03 — Operație</div>
      <div class="toggle-group">
        <button class="toggle-btn active" data-val="c" onclick="setMetoda(this)">Copiază</button>
        <button class="toggle-btn" data-val="m" onclick="setMetoda(this)">Mută</button>
      </div>
      <div class="field" style="margin-top:14px">
        <label>Organizare</label>
        <div class="toggle-group">
          <button class="toggle-btn active" data-val="ext" onclick="setModOrganizare(this)">Extensie / An / Lună</button>
          <button class="toggle-btn" data-val="structura" onclick="setModOrganizare(this)">Păstrează structura foldere</button>
        </div>
      </div>
    </div>

    <div class="card">
      <div class="card-title">04 — Opțiuni avansate</div>
      <div class="switch-row">
        <div>
          <div class="switch-label">Șterge fișiere mici</div>
          <div class="switch-sub" id="sterge-sub">elimină fișierele sub
            <input type="number" id="limita_kb" value="50" min="1" max="99999"
              style="width:58px;background:var(--bg);border:1px solid var(--border);border-radius:5px;
                     padding:1px 6px;color:var(--accent);font-family:var(--font-mono);font-size:11px;
                     outline:none;text-align:center;"
              onfocus="this.style.borderColor='var(--accent)'"
              onblur="this.style.borderColor='var(--border)'"
            > KB din sursă
          </div>
        </div>
        <label class="switch"><input type="checkbox" id="sterge_mici" onchange="toggleBackup()"><span class="slider"></span></label>
      </div>
      <div class="switch-row" id="backup-row" style="opacity:.3;pointer-events:none">
        <div>
          <div class="switch-label">Backup înainte de ștergere</div>
          <div class="switch-sub">salvează copie în _backup_sters/</div>
        </div>
        <label class="switch"><input type="checkbox" id="backup_mici"><span class="slider"></span></label>
      </div>
      <div class="switch-row">
        <div>
          <div class="switch-label">Omite duplicate</div>
          <div class="switch-sub">detectare prin hash de conținut (BLAKE2)</div>
        </div>
        <label class="switch"><input type="checkbox" id="omit_duplicate"><span class="slider"></span></label>
      </div>
      <div class="switch-row" id="separa-fara-data-row">
        <div>
          <div class="switch-label">Separă fișierele fără dată sigură</div>
          <div class="switch-sub">pozele fără EXIF/XMP merg în fara_metadata/ în loc să fie datate după fișier</div>
        </div>
        <label class="switch"><input type="checkbox" id="separa_fara_data"><span class="slider"></span></label>
      </div>
      <div class="switch-row">
        <div>
          <div class="switch-label">Dry-run</div>
          <div class="switch-sub">simulare completă, fără modificări reale</div>
        </div>
        <label class="switch"><input type="checkbox" id="dry_run"><span class="slider"></span></label>
      </div>
    </div>

    <button class="btn-run" id="btn-start" onclick="startOrganizare()">
      <span class="shimmer"></span>
      Pornește organizarea
    </button>

  </div>

  <!-- PROGRESS -->
  <div id="progress-section">
    <div class="card">
      <div class="card-title">Se procesează...</div>
      <div class="progress-bar-wrap">
        <div class="progress-bar-fill" id="prog-bar"></div>
      </div>
      <div class="progress-text" id="prog-text">0 / 0 fișiere</div>
      <div class="progress-file" id="prog-file">—</div>
      <button class="btn-back" id="btn-stop" onclick="opresteProcesarea()">■ Oprește</button>
    </div>
  </div>

  <!-- REZULTATE -->
  <div id="result-section">
    <div class="card">
      <div class="card-title">Rezultate</div>
      <div id="err-banner" class="dry-badge" style="display:none;background:rgba(248,113,113,.15);color:var(--red)"></div>
      <div id="stop-badge" class="dry-badge" style="display:none;background:rgba(251,191,36,.15);color:var(--yellow)">■ Oprit manual — procesare incompletă</div>
      <div id="warn-banner" class="dry-badge" style="display:none;background:rgba(251,191,36,.15);color:var(--yellow)"></div>
      <div id="dry-badge" class="dry-badge" style="display:none">⚡ Dry-run — nicio modificare reală</div>
      <div class="stats-grid" id="stats-grid"></div>
      <div class="table-controls">
        <button class="filter-btn active" onclick="filtreaza('toate',this)">Toate</button>
        <button class="filter-btn" onclick="filtreaza('ok',this)">Procesate</button>
        <button class="filter-btn" onclick="filtreaza('sters',this)">Șterse</button>
        <button class="filter-btn" onclick="filtreaza('dup',this)">Duplicate</button>
        <button class="filter-btn" onclick="filtreaza('eroare',this)">Erori</button>
        <input class="search-input" type="text" placeholder="Caută fișier..." oninput="cauta(this.value)">
      </div>
      <div style="overflow-x:auto">
        <table>
          <thead>
            <tr>
              <th onclick="sorteaza('status')">Status <span class="sa">↕</span></th>
              <th onclick="sorteaza('fisier')">Fișier <span class="sa">↕</span></th>
              <th onclick="sorteaza('dest')">Destinație <span class="sa">↕</span></th>
              <th onclick="sorteaza('marime')">Mărime <span class="sa">↕</span></th>
              <th>Motiv</th>
            </tr>
          </thead>
          <tbody id="tbl"></tbody>
        </table>
      </div>
      <div class="pagination" id="pag"></div>
      <button class="btn-back" onclick="resetUI()">← Rulează din nou</button>
    </div>
  </div>

</div>
<div class="toast" id="toast"></div>

<script>
  const TOKEN = '__TOKEN__';

  // Numele de fisiere sunt date nesigure — escape inainte de orice innerHTML
  function esc(s) {
    return String(s).replace(/[&<>"']/g, c =>
      ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  }

  let metoda = 'c';
  let modOrganizare = 'ext';
  let allData = [], filteredData = [];
  let sortCol = '', sortAsc = true;
  let curPage = 1;
  const PER = 50;
  let activeFilter = 'toate', searchTerm = '';
  let pollIv = null;

  function setMetoda(btn) {
    btn.parentElement.querySelectorAll('.toggle-btn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    metoda = btn.dataset.val;
  }

  function setModOrganizare(btn) {
    btn.parentElement.querySelectorAll('.toggle-btn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    modOrganizare = btn.dataset.val;
    // fara data are sens doar cand se organizeaza dupa data (mod "ext")
    const row = document.getElementById('separa-fara-data-row');
    row.style.opacity = modOrganizare === 'ext' ? '1' : '.3';
    row.style.pointerEvents = modOrganizare === 'ext' ? 'auto' : 'none';
  }

  async function scaneazaExtensii() {
    const sursa = document.getElementById('sursa').value.trim();
    if (!sursa) { toast('Completează sursa înainte de scanare!', 'err'); return; }
    try {
      const r = await fetch('/scaneaza?sursa=' + encodeURIComponent(sursa), {
        headers: {'X-FileFlow-Token': TOKEN}
      });
      if (!r.ok) throw new Error(await r.text());
      const rezultat = await r.json();
      if (rezultat.dir_inaccesibile > 0)
        toast(`⚠ ${rezultat.dir_inaccesibile} foldere nu au putut fi citite (permisiuni)`, 'err');
      const cont = document.getElementById('ext-chips');
      if (!rezultat.extensii.length) { cont.innerHTML = '<span class="switch-sub">Niciun fișier găsit în sursă.</span>'; return; }
      cont.innerHTML = rezultat.extensii.map(it =>
        `<button type="button" class="filter-btn active" data-ext="${esc(it.ext)}" onclick="toggleExt(this)">${esc(it.ext)} (${it.nr})</button>`
      ).join('');
      syncExtInclude();
    } catch(e) {
      toast('Eroare scanare: ' + e.message, 'err');
    }
  }

  function toggleExt(btn) {
    btn.classList.toggle('active');
    syncExtInclude();
  }

  function syncExtInclude() {
    const chips = [...document.querySelectorAll('#ext-chips .filter-btn')];
    const active = chips.filter(c => c.classList.contains('active'));
    document.getElementById('ext_include').value =
      (active.length === chips.length) ? '' : active.map(c => c.dataset.ext).join(' ');
  }

  function toggleBackup() {
    const on = document.getElementById('sterge_mici').checked;
    const row = document.getElementById('backup-row');
    row.style.opacity = on ? '1' : '.3';
    row.style.pointerEvents = on ? 'auto' : 'none';
  }

  function toast(msg, type='ok') {
    const t = document.getElementById('toast');
    t.textContent = msg;
    t.className = `toast show ${type}`;
    setTimeout(() => t.classList.remove('show'), 3000);
  }

  async function startOrganizare() {
    const sursa = document.getElementById('sursa').value.trim();
    const dest  = document.getElementById('destinatie').value.trim();
    if (!sursa || !dest) { toast('Completează sursa și destinația!', 'err'); return; }

    const cfg = {
      sursa, destinatie: dest, metoda,
      mod_organizare: modOrganizare,
      ext_include:    document.getElementById('ext_include').value.trim(),
      ext_exclude:    document.getElementById('ext_exclude').value.trim(),
      sterge_mici:    document.getElementById('sterge_mici').checked,
      limita_kb:      parseInt(document.getElementById('limita_kb').value) || 50,
      backup_mici:    document.getElementById('backup_mici').checked,
      omit_duplicate: document.getElementById('omit_duplicate').checked,
      separa_fara_data: document.getElementById('separa_fara_data').checked,
      dry_run:        document.getElementById('dry_run').checked,
    };

    document.getElementById('btn-start').disabled = true;
    document.getElementById('config-section').style.display = 'none';
    document.getElementById('progress-section').style.display = 'block';

    try {
      const r = await fetch('/start', {
        method: 'POST',
        headers: {'Content-Type': 'application/json', 'X-FileFlow-Token': TOKEN},
        body: JSON.stringify(cfg)
      });
      if (!r.ok) throw new Error(await r.text());
      pollIv = setInterval(pollProgress, 400);
    } catch(e) {
      toast('Eroare: ' + e.message, 'err');
      resetUI();
    }
  }

  async function pollProgress() {
    try {
      const d = await (await fetch('/progress')).json();
      if (d.total > 0) {
        const pct = Math.round(d.current / d.total * 100);
        document.getElementById('prog-bar').style.width = pct + '%';
        document.getElementById('prog-text').textContent = `${d.current} / ${d.total} fișiere (${pct}%)`;
        document.getElementById('prog-file').textContent = d.fisier || '—';
      }
      if (!d.running && d.result) {
        clearInterval(pollIv);
        showResult(d.result);
      }
    } catch(e) {}
  }

  function showResult(res) {
    document.getElementById('progress-section').style.display = 'none';
    document.getElementById('result-section').style.display = 'block';
    if (res.dry_run) document.getElementById('dry-badge').style.display = 'inline-block';
    if (res.eroare) {
      const eb = document.getElementById('err-banner');
      eb.textContent = '✕ Eroare: ' + res.eroare;
      eb.style.display = 'inline-block';
    }
    if (res.oprit) document.getElementById('stop-badge').style.display = 'inline-block';
    if (res.dir_inaccesibile > 0) {
      const wb = document.getElementById('warn-banner');
      wb.textContent = `⚠ ${res.dir_inaccesibile} foldere nu au putut fi citite (permisiuni)`;
      wb.style.display = 'inline-block';
    }
    const s = res.stats;
    document.getElementById('stats-grid').innerHTML = `
      <div class="stat-card green">  <div class="stat-num">${s.procesat}</div>  <div class="stat-label">${res.actiune || 'Procesate'}</div></div>
      <div class="stat-card yellow"> <div class="stat-num">${s.sters}</div>     <div class="stat-label">Șterse</div></div>
      <div class="stat-card purple"> <div class="stat-num">${s.duplicate}</div> <div class="stat-label">Duplicate</div></div>
      <div class="stat-card muted">  <div class="stat-num">${s.omis_ext}</div>  <div class="stat-label">Omise ext.</div></div>
      <div class="stat-card yellow"> <div class="stat-num">${s.fara_metadata||0}</div> <div class="stat-label">Fără metadată</div></div>
      <div class="stat-card red">    <div class="stat-num">${s.erori}</div>     <div class="stat-label">Erori</div></div>
    `;
    allData = res.log;
    applyFilter();
  }

  function badge(status) {
    const m = {
      'copiat': ['b-ok','Copiat'], 'mutat': ['b-ok','Mutat'],
      'sters': ['b-st','Șters'], 'backup+sters': ['b-st','Backup+Șters'],
      'duplicat': ['b-dup','Duplicat'], 'omis-ext': ['b-dup','Omis ext.'],
      'omis-link': ['b-dup','Omis link'],
      'dry-run': ['b-dry','Dry-run'], 'eroare': ['b-err','Eroare'],
    };
    const [cls, lbl] = m[status] || ['b-dup', esc(status)];
    return `<span class="badge ${cls}">${lbl}</span>`;
  }

  function applyFilter() {
    let data = [...allData];
    if (activeFilter !== 'toate') {
      const m = {
        'ok':     s => s==='copiat'||s==='mutat'||s==='dry-run',
        'sters':  s => s==='sters'||s==='backup+sters',
        'dup':    s => s==='duplicat'||s==='omis-ext',
        'eroare': s => s==='eroare',
      };
      if (m[activeFilter]) data = data.filter(r => m[activeFilter](r.status));
    }
    if (searchTerm) {
      const q = searchTerm.toLowerCase();
      data = data.filter(r => r.fisier.toLowerCase().includes(q) || r.dest.toLowerCase().includes(q));
    }
    if (sortCol) {
      data.sort((a, b) => {
        let va = a[sortCol]||'', vb = b[sortCol]||'';
        if (sortCol==='marime') { va=parseFloat(va); vb=parseFloat(vb); }
        return sortAsc ? (va>vb?1:-1) : (va<vb?1:-1);
      });
    }
    filteredData = data;
    curPage = 1;
    renderTable();
  }

  function renderTable() {
    const start = (curPage-1)*PER;
    document.getElementById('tbl').innerHTML = filteredData.slice(start, start+PER).map(r => `
      <tr>
        <td>${badge(r.status)}</td>
        <td class="fn" title="${esc(r.fisier)}">${esc(r.fisier)}</td>
        <td class="dp" title="${esc(r.dest)}">${esc(r.dest)||'—'}</td>
        <td class="sz">${esc(r.marime)}</td>
        <td style="font-size:11px;color:var(--muted)">${esc(r.motiv||'')}</td>
      </tr>`).join('');
    const pages = Math.ceil(filteredData.length/PER);
    document.getElementById('pag').innerHTML = pages<=1 ? '' :
      Array.from({length:pages},(_,i)=>i+1)
        .map(i=>`<button class="page-btn ${i===curPage?'active':''}" onclick="goPage(${i})">${i}</button>`)
        .join('');
  }

  function goPage(p) { curPage=p; renderTable(); }

  function filtreaza(f, btn) {
    activeFilter = f;
    // doar butoanele din rezultate — nu si chip-urile de extensii din config
    document.querySelectorAll('#result-section .filter-btn').forEach(b=>b.classList.remove('active'));
    btn.classList.add('active');
    applyFilter();
  }

  async function opresteProcesarea() {
    try {
      const r = await fetch('/stop', {method:'POST', headers:{'X-FileFlow-Token': TOKEN}});
      if (!r.ok) throw new Error(await r.text());
      document.getElementById('btn-stop').disabled = true;
      toast('Oprire cerută — se finalizează fișierul curent...');
    } catch(e) {
      toast('Eroare: ' + e.message, 'err');
    }
  }

  function cauta(v) { searchTerm=v; applyFilter(); }

  function sorteaza(col) {
    if (sortCol===col) sortAsc=!sortAsc; else { sortCol=col; sortAsc=true; }
    document.querySelectorAll('thead th').forEach(th=>th.classList.remove('sorted'));
    const idx = ['status','fisier','dest','marime'].indexOf(col);
    if (idx>=0) {
      const th = document.querySelectorAll('thead th')[idx];
      th.classList.add('sorted');
      th.querySelector('.sa').textContent = sortAsc?'↑':'↓';
    }
    applyFilter();
  }

  function resetUI() {
    document.getElementById('config-section').style.display = 'block';
    document.getElementById('progress-section').style.display = 'none';
    document.getElementById('result-section').style.display = 'none';
    document.getElementById('btn-start').disabled = false;
    document.getElementById('btn-stop').disabled = false;
    document.getElementById('dry-badge').style.display = 'none';
    document.getElementById('err-banner').style.display = 'none';
    document.getElementById('stop-badge').style.display = 'none';
    document.getElementById('warn-banner').style.display = 'none';
    document.getElementById('prog-bar').style.width = '0%';
    allData = []; filteredData = [];
  }
</script>
</body>
</html>
"""

# ─────────────────────────────────────────────────────────────
#  HTTP SERVER
# ─────────────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args): pass

    def _host_valid(self):
        # Anti DNS-rebinding: un site extern poate rezolva propriul domeniu
        # spre 127.0.0.1 si ar citi pagina (inclusiv token-ul) daca nu
        # verificam ca cererea e adresata chiar noua.
        port = self.server.server_port
        return self.headers.get('Host', '') in (
            f'127.0.0.1:{port}', f'localhost:{port}', '127.0.0.1', 'localhost'
        )

    def _token_valid(self):
        return secrets.compare_digest(self.headers.get('X-FileFlow-Token', ''), TOKEN)

    def do_GET(self):
        if not self._host_valid():
            self._send(403, 'text/plain', b'Host invalid'); return
        path = urlparse(self.path).path
        if path == '/':
            nota_pil = '' if PIL_DISPONIBIL else (
                ' &middot; <span style="color:var(--yellow)">EXIF indisponibil — '
                'pozele se sortează după data fișierului (pip install pillow)</span>'
            )
            pagina = HTML.replace('__TOKEN__', TOKEN).replace('__PIL_NOTA__', nota_pil)
            self._send(200, 'text/html; charset=utf-8', pagina.encode())
        elif path == '/progress':
            prog = state["progress"]  # o singura citire — worker-ul inlocuieste dict-ul intreg
            data = {
                "running": state["running"],
                "current": prog["current"],
                "total":   prog["total"],
                "fisier":  prog["fisier"],
                "result":  state["result"],
            }
            self._send(200, 'application/json', json.dumps(data).encode())
        elif path == '/scaneaza':
            if not self._token_valid():
                self._send(403, 'text/plain', b'Token invalid'); return
            sursa = os.path.expanduser(parse_qs(urlparse(self.path).query).get('sursa', [''])[0])
            if not os.path.isdir(sursa):
                self._send(400, 'text/plain', f'Sursa nu exista: {sursa}'.encode()); return
            fisiere, dir_inaccesibile = colecteaza_fisiere(sursa)
            contor = Counter()
            for cale in fisiere:
                ext = os.path.splitext(cale)[1].lower().lstrip('.') or 'fara_extensie'
                contor[ext] += 1
            rezultat = {
                "extensii": sorted(
                    ({"ext": e, "nr": n} for e, n in contor.items()),
                    key=lambda x: -x["nr"]
                ),
                "dir_inaccesibile": dir_inaccesibile,
            }
            self._send(200, 'application/json', json.dumps(rezultat).encode())
        else:
            self._send(404, 'text/plain', b'Not found')

    def do_POST(self):
        if not self._host_valid():
            self._send(403, 'text/plain', b'Host invalid'); return
        if self.path == '/start':
            if not self._token_valid():
                self._send(403, 'text/plain', b'Token invalid'); return

            try:
                length = int(self.headers.get('Content-Length', 0))
            except ValueError:
                length = -1
            if not 0 < length <= 1_000_000:
                self._send(400, 'text/plain', b'Content-Length invalid'); return
            try:
                cfg = json.loads(self.rfile.read(length))
                if not isinstance(cfg, dict): raise ValueError
            except Exception:
                self._send(400, 'text/plain', b'Bad JSON'); return

            eroare = valideaza_cfg(cfg)
            if eroare:
                self._send(400, 'text/plain', eroare.encode()); return

            with state_lock:
                if state["running"]:
                    self._send(409, 'text/plain', b'Already running'); return
                state["running"]    = True
                state["result"]     = None
                state["progress"]   = {"current": 0, "total": 0, "fisier": ""}
                state["stop_event"] = threading.Event()

            stop_event = state["stop_event"]

            def run():
                def cb(cur, tot, f):
                    state["progress"] = {"current": cur, "total": tot, "fisier": f}
                try:
                    state["result"] = organizeaza(cfg, cb, stop_event)
                except Exception as e:
                    state["result"] = {
                        "log": [], "actiune": "", "dry_run": False,
                        "stats": {"procesat": 0, "sters": 0, "duplicate": 0,
                                  "omis_ext": 0, "erori": 0, "fara_metadata": 0},
                        "eroare": str(e),
                    }
                finally:
                    state["running"] = False

            threading.Thread(target=run, daemon=True).start()
            self._send(200, 'application/json', b'{"ok":true}')
        elif self.path == '/stop':
            if not self._token_valid():
                self._send(403, 'text/plain', b'Token invalid'); return
            ev = state["stop_event"]
            if state["running"] and ev is not None:
                ev.set()
                self._send(200, 'application/json', b'{"ok":true}')
            else:
                self._send(409, 'text/plain', b'Niciun proces in curs')
        else:
            self._send(404, 'text/plain', b'Not found')

    def _send(self, code, ctype, body):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', len(body))
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Content-Security-Policy',
                         "default-src 'none'; script-src 'unsafe-inline'; "
                         "style-src 'unsafe-inline'; connect-src 'self'; "
                         "img-src data:; base-uri 'none'; form-action 'none'; "
                         "frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)


# ─────────────────────────────────────────────────────────────
#  ENTRY POINT
# ─────────────────────────────────────────────────────────────

if __name__ == '__main__':
    server = None
    for port in range(PORT, PORT + 10):
        try:
            server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
            break
        except OSError:
            continue
    if server is None:
        raise SystemExit(f'Niciun port liber intre {PORT} si {PORT + 9}.')
    url = f'http://127.0.0.1:{server.server_port}'
    print(f'\n  Organizator Fisiere')
    print(f'  ---------------------')
    print(f'  Deschide:  {url}')
    print(f'  Oprire:    Ctrl+C\n')
    threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('\n  Server oprit.')
