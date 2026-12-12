#!/usr/bin/env python3
"""
Organizator de Fisiere — interfata web moderna, zero dependinte externe.
Ruleaza: python3 fileflow.py
"""

import glob, os, re, shutil, hashlib, json, threading, webbrowser, secrets, struct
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

try:
    # Pillow nu citeste singur HEIC (formatul implicit pe iPhone)
    from pillow_heif import register_heif_opener
    register_heif_opener()
    HEIF_DISPONIBIL = True
except ImportError:
    HEIF_DISPONIBIL = False

LIMITA_MARIME_KB     = 50
FOLDER_BACKUP        = "_backup_sters"
FOLDER_FARA_METADATA = "fara_metadata"
FOLDER_STARE         = ".fileflow"
FOLDER_JURNALE       = os.path.join(os.path.expanduser("~"), FOLDER_STARE, "jurnale")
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
EXTENSII_HEIC = {"heic", "heif"}
EXTENSII_EXIF = {"jpg", "jpeg", "tif", "tiff", "png", "webp"} | EXTENSII_HEIC

EXIF_SUBIFD             = 0x8769  # pointer catre Exif SubIFD in IFD0
TAG_DATETIME_ORIGINAL   = 36867   # traieste in Exif SubIFD, nu in IFD0
TAG_DATETIME_DIGITIZED  = 36868   # idem
TAG_DATETIME            = 306     # IFD0 — "data ultimei modificari a fisierului"

def citeste_data(text):
    # EXIF ("2015:05:05 10:00:00") sau XMP ("2015-05-05T10:00:00Z", "2015-05").
    # Doar ziua: organizarea foloseste anul si luna. "0000:00:00" si alte
    # valori imposibile intorc None, ca sa se incerce sursa urmatoare.
    m = re.match(r"\s*(\d{4})[:-](\d\d)(?:[:-](\d\d))?", str(text or ""))
    if not m or int(m[1]) < 1800:
        return None
    try: return datetime(int(m[1]), int(m[2]), int(m[3] or 1))
    except ValueError: return None

def data_exif(cale):
    """Intoarce (data fotografierii, data slaba) din EXIF/XMP, oricare None.
    Data slaba = a ultimei modificari sau a importului, nu a fotografierii."""
    if not PIL_DISPONIBIL:
        return None, None
    slaba = None
    try:
        with Image.open(cale) as img:
            try:
                exif = img.getexif()
                # img.getexif() intoarce doar IFD0; DateTimeOriginal e in sub-IFD-ul
                # dedicat Exif, accesibil separat prin get_ifd — altfel nu e vazut
                # niciodata, indiferent cate poze au de fapt data corecta in EXIF.
                sub  = exif.get_ifd(EXIF_SUBIFD)
                slaba = citeste_data(exif.get(TAG_DATETIME))
                data  = citeste_data(sub.get(TAG_DATETIME_ORIGINAL)) \
                    or citeste_data(sub.get(TAG_DATETIME_DIGITIZED))
                if data:
                    return data, None
            except Exception:
                pass  # EXIF corupt — XMP-ul poate fi totusi bun
            # Fara data in EXIF (sau fara EXIF deloc) — incearca pachetul XMP,
            # scris separat de unele unelte (ex. Windows Photo Gallery).
            data, slaba_xmp = data_xmp(img)
            return data, slaba or slaba_xmp
    except Exception:
        pass
    return None, slaba

XMP_SEMNATURA = b"http://ns.adobe.com/xap/1.0/"
# ordine de incredere, cel mai apropiat de momentul capturii primul —
# unele unelte (ex. Windows Photo Gallery) scriu doar DateAcquired, care poate
# fi insa data importului in calculator — de aceea e data slaba
CAMPURI_DATA_XMP = ("DateTimeOriginal", "DateCreated", "CreateDate")
CAMP_SLAB_XMP    = "DateAcquired"

def pachet_xmp(img):
    # "xmp" la JPEG/WebP/TIFF/HEIC; cheia lunga e numele blocului text din PNG
    brut = img.info.get("xmp") or img.info.get("XML:com.adobe.xmp")
    if brut:
        return brut.encode() if isinstance(brut, str) else brut
    # Versiunile vechi de Pillow nu pun XMP-ul din JPEG in info
    for segment, continut in getattr(img, "applist", ()):
        semnatura, _, xml_bytes = continut.partition(b"\x00")
        if segment == "APP1" and semnatura == XMP_SEMNATURA:
            return xml_bytes
    return None

def data_xmp(img):
    """(data, data slaba), ca la data_exif."""
    # Pillow are Image.getxmp(), dar necesita pachetul optional defusedxml
    # (altfel intoarce mut {}) — parsam noi pachetul XMP brut cu stdlib,
    # ca sa nu adaugam o dependinta noua doar pentru un fallback de data.
    brut = pachet_xmp(img)
    if not brut:
        return None, None
    try:
        radacina = ET.fromstring(brut.strip(b"\x00 \r\n\t"))
    except ET.ParseError:
        return None, None
    valori = {}
    for el in radacina.iter():
        # Aceeasi data poate fi element (<xmp:CreateDate>...) sau atribut
        # (<rdf:Description xmp:CreateDate="...">), dupa unealta care a scris-o
        for nume, text in [(el.tag, el.text), *el.attrib.items()]:
            nume = nume.rsplit('}', 1)[-1]  # scoate namespace-ul Clark {uri}Nume
            if nume in (*CAMPURI_DATA_XMP, CAMP_SLAB_XMP) and citeste_data(text):
                valori.setdefault(nume, citeste_data(text))
    return next((valori[c] for c in CAMPURI_DATA_XMP if c in valori), None), valori.get(CAMP_SLAB_XMP)

# AAAALLZZ sau AAAA-LL-ZZ (si cu _ . spatiu), optional urmat lipit de ora HHMMSS:
# IMG-20240315-WA0001, PXL_20240315_101112, "WhatsApp Image 2024-03-15 at 10.11".
# Nu si ca bucata dintr-un numar mai lung (id-uri).
DATA_IN_NUME = re.compile(
    r"(?<!\d)((?:19|20)\d\d)([-_. ]?)(\d\d)\2(\d\d)(?=\D|$|\d{6}(?!\d))")

# 15-03-2020, 15.03.2020 — anul la final
DATA_INVERSA_IN_NUME = re.compile(r"(?<!\d)(\d\d)([-_.])(\d\d)\2((?:19|20)\d\d)(?!\d)")
# FB_IMG_1584267000000, 1584267000000 — milisecunde de la 1970, la inceputul numelui
MILISECUNDE_IN_NUME  = re.compile(r"[A-Za-z_-]*(1\d{12})(?!\d)")
# "2020-03 Grecia" — doar an si luna, cautat numai in numele folderelor
LUNA_IN_FOLDER       = re.compile(r"(?<!\d)((?:19|20)\d\d)[-_.](0[1-9]|1[0-2])(?![-_.]?\d)")

def data_din_nume(nume):
    candidati = [(m[1], m[3], m[4]) for m in DATA_IN_NUME.finditer(nume)]
    for m in DATA_INVERSA_IN_NUME.finditer(nume):
        zi, luna = m[1], m[3]
        if int(luna) > 12:                   zi, luna = luna, zi  # 03-15-2020, format american
        elif int(zi) <= 12 and zi != luna:   continue  # 03-04-2020: martie sau aprilie?
        candidati.append((m[4], luna, zi))
    for an, luna, zi in candidati:
        try: data = datetime(int(an), int(luna), int(zi))
        except ValueError: continue  # ex. luna 13 — nu e o data
        if data <= datetime.now():
            return data
    return None

def data_din_milisecunde(nume):
    m = MILISECUNDE_IN_NUME.match(nume)
    data = datetime.fromtimestamp(int(m[1]) // 1000) if m else None
    return data if data and data <= datetime.now() else None

def data_din_folder(cale, sursa):
    """Inceputul perioadei din numele celui mai apropiat folder datat, pana la sursa
    inclusiv (mai sus nu: ar fi nume care nu tin de ce s-a ales, ex. un backup)."""
    folder, baza = os.path.dirname(os.path.abspath(cale)), os.path.abspath(sursa)
    while True:
        nume = os.path.basename(folder)
        data = data_din_nume(nume)
        luna = LUNA_IN_FOLDER.search(nume)
        if not data and luna: data = datetime(int(luna[1]), int(luna[2]), 1)
        if data and data <= datetime.now(): return data
        if folder == baza or os.path.dirname(folder) == folder: return None
        folder = os.path.dirname(folder)

EXTENSII_MP4   = {"mp4", "mov", "m4v", "3gp"}  # data inregistrarii e in atomul moov/mvhd
EXTENSII_VIDEO = EXTENSII_MP4 | {"mkv", "avi", "webm", "mts", "m2ts", "wmv", "mpg", "mpeg"}
EPOCA_MP4      = 2082844800  # secunde intre 1904-01-01 (epoca MP4) si 1970-01-01

def cauta_atom(f, tip, sfarsit):
    """Lasa f la continutul primului atom `tip`; intoarce unde se termina (None = lipsa)."""
    while f.tell() + 8 <= sfarsit:
        start = f.tell()
        marime, gasit = struct.unpack(">I4s", f.read(8))
        if marime == 1:   marime = struct.unpack(">Q", f.read(8))[0]
        elif marime == 0: marime = sfarsit - start  # pana la capat
        if start + marime < f.tell(): return None  # atom corupt
        if gasit == tip: return min(start + marime, sfarsit)
        f.seek(start + marime)
    return None

def data_mp4(cale):
    try:
        with open(cale, "rb") as f:
            sfarsit = cauta_atom(f, b"moov", os.path.getsize(cale))
            if sfarsit is None or cauta_atom(f, b"mvhd", sfarsit) is None: return None
            versiune = f.read(4)[0]
            secunde  = struct.unpack(">Q", f.read(8))[0] if versiune == 1 \
                else struct.unpack(">I", f.read(4))[0]
        data = datetime.fromtimestamp(secunde - EPOCA_MP4)  # UTC -> ora locala
    except (OSError, ValueError, OverflowError, IndexError, struct.error):
        return None
    # 0 (1904) si 1970 inseamna "nesetat"
    return data if data.year >= 1990 and data <= datetime.now() else None

PRAG_INCREDERE = 50  # sub atat, data e "nesigura"

def obtine_data_creare(cale, sursa=None):
    """Intoarce (data, incredere, explicatie) — increderea e 0-100, dupa cate surse
    independente confirma data. None = alt tip decat poza/video: acolo nu exista
    decat data fisierului, deci nu e nimic de confruntat.
    Numele folderelor (pana la `sursa`) doar confirma sau completeaza: nu rastoarna
    data fotografierii sau pe cea din nume."""
    nume, ext = os.path.splitext(os.path.basename(cale))
    ext    = ext.lower().lstrip('.')
    s      = os.stat(cale)
    fisier = datetime.fromtimestamp(getattr(s, "st_birthtime", s.st_mtime))
    e_poza = ext in EXTENSII_EXIF
    if not e_poza and ext not in EXTENSII_VIDEO:
        return fisier, None, ""

    # data modificarii, nu a crearii: ea se pastreaza la copiere
    modificat = datetime.fromtimestamp(s.st_mtime)
    din_nume  = data_din_nume(nume)
    slaba     = None
    if e_poza: meta, slaba = data_exif(cale)
    else:      meta = data_mp4(cale) if ext in EXTENSII_MP4 else None
    folder = data_din_folder(cale, sursa) if sursa else None
    # fisierul exista dinaintea perioadei din folder => e data unui backup, nu a pozei
    if folder and (modificat.date() - folder.date()).days < -1: folder = None

    # o zi toleranta: diferente de fus orar (numele unui video e local sau UTC)
    def aceeasi_zi(a, b): return abs((a.date() - b.date()).days) <= 1
    # folderul da doar inceputul: o luna intreaga sau o vacanta care tine mai mult
    def in_folder(d): return bool(folder) and -1 <= (d.date() - folder.date()).days <= 32

    for m in (meta, slaba):
        if m and din_nume and aceeasi_zi(m, din_nume):
            return (m if e_poza else din_nume), 100, "numele și metadatele coincid"
    if meta and din_nume:
        diferente = f"{din_nume:%Y-%m-%d} în nume, dar {meta:%Y-%m-%d} în metadate"
        if in_folder(meta) != in_folder(din_nume):
            return (meta if in_folder(meta) else din_nume), 70, diferente + " — decide folderul"
        # La video, un re-export rescrie data interna cu una mai noua; la poze,
        # EXIF pastreaza data fotografierii, deci ramane sursa preferata
        return (meta if e_poza else min(meta, din_nume)), 40, diferente
    if meta:
        if not folder:      return meta, 80, "din metadate"
        if in_folder(meta): return meta, 90, "din metadate, confirmată de folder"
        return meta, 60, f"din metadate, dar folderul indică {folder:%Y-%m}"

    # Milisecundele din nume sunt adesea data salvarii, deci pornesc mai jos
    d, incredere, sursa_d = din_nume, 60, "din nume"
    if not d: d, incredere, sursa_d = data_din_milisecunde(nume), 50, "din numărul din nume"
    if d:
        if aceeasi_zi(d, modificat): return d, incredere + 10, f"{sursa_d}, confirmată de data fișierului"
        if in_folder(d):             return d, incredere + 10, f"{sursa_d}, confirmată de folder"
        if folder: return d, incredere - 5, f"{sursa_d}, dar folderul indică {folder:%Y-%m}"
        return d, incredere, f"doar {sursa_d}"
    if slaba and in_folder(slaba):
        return slaba, 70, "data modificării sau a importului, confirmată de folder"
    if folder: return folder, 55, "doar din numele folderului"
    if slaba:  return slaba, 45, "din metadate, dar e data modificării sau a importului"
    return fisier, 20, "doar data fișierului"

def copiaza(sursa, dest):
    # `dest` nu exista dinainte (rezolva_conflict), deci ce ramane dupa o eroare
    # e doar copia trunchiata — cu nume normal ar parea un fisier bun
    try: shutil.copy2(sursa, dest)
    except BaseException:
        try: os.remove(dest)
        except OSError: pass
        raise

def muta(sursa, dest):
    # intre discuri diferite, mutarea e o copiere urmata de stergere
    shutil.move(sursa, dest, copy_function=copiaza)

def verifica_spatiu(dest, muta_fisiere, marimi):
    """Ridica OSError daca fisierele sigur nu incap. marimi = {sursa: total octeti}"""
    dest = os.path.abspath(dest)
    while not os.path.exists(dest):
        parinte = os.path.dirname(dest)
        if parinte == dest: return  # disc inexistent (Windows) — eroarea apare la copiere
        dest = parinte
    disc = os.stat(dest).st_dev
    # pe acelasi disc, mutarea e doar o redenumire
    necesar = sum(m for src, m in marimi.items() if not (muta_fisiere and os.stat(src).st_dev == disc))
    liber   = shutil.disk_usage(dest).free
    if necesar > liber:
        raise OSError(f"Spațiu insuficient în destinație: necesar {necesar / 1024**2:.1f} MB, "
                      f"liber {liber / 1024**2:.1f} MB. Nu s-a modificat nimic.")

def rezolva_conflict(cale, ocupate=None):
    # `ocupate` = destinatii deja planificate in aceeasi rulare; in dry-run
    # nimic nu se scrie pe disc, deci doar asa conflictele raman vizibile.
    ocupate = ocupate or set()
    if not os.path.exists(cale) and cale not in ocupate: return cale
    baza, ext = os.path.splitext(cale)
    i = 1
    while os.path.exists(f"{baza}_{i}{ext}") or f"{baza}_{i}{ext}" in ocupate: i += 1
    return f"{baza}_{i}{ext}"

def e_repo_git(nume):
    # .git e folder la repo-uri obisnuite, fisier la submodule/worktree;
    # un repo "bare" n-are .git, ci direct continutul lui
    return ".git" in nume or {"HEAD", "objects", "refs"} <= nume

def colecteaza_fisiere(src):
    """Intoarce (fisiere, nr. foldere inaccesibile, {folder: radacina repo-ului git})."""
    out = []
    dir_repo = {}
    inaccesibile = 0
    def _eroare_acces(_e):
        nonlocal inaccesibile
        inaccesibile += 1
    for r, dirs, fs in os.walk(src, onerror=_eroare_acces):
        # FOLDER_STARE: cu sursa = home, jurnalul activ s-ar muta pe sine
        dirs[:] = [d for d in dirs if d not in (FOLDER_BACKUP, FOLDER_STARE)]
        # aceeasi forma ca dirname(fisier), chiar daca sursa se termina cu "/"
        folder  = os.path.dirname(os.path.join(r, ''))
        parinte = os.path.dirname(folder)
        if parinte in dir_repo:               dir_repo[folder] = dir_repo[parinte]
        elif e_repo_git({*dirs, *fs}):        dir_repo[folder] = folder
        for f in fs:
            out.append(os.path.join(r, f))
    return out, inaccesibile, dir_repo

def foldere_goale(src):
    out = []
    for r, dirs, fs in os.walk(src):
        if not dirs and not fs and r != src:
            out.append(r)
        dirs[:] = [d for d in dirs if d not in (FOLDER_BACKUP, FOLDER_STARE)]
    return out

def marimi_destinatie(dest, surse):
    """{marime: [cai]} pentru fisierele aflate deja in destinatie."""
    out = {}
    stat_surse = [os.stat(src) for src in surse]
    for r, dirs, fs in os.walk(dest):
        try:
            # O sursa poate fi in interiorul destinatiei — altfel fiecare fisier
            # ar fi "duplicatul" lui insusi si nu s-ar mai procesa nimic
            stat_r = os.stat(r)
            if any(os.path.samestat(stat_r, s) for s in stat_surse):
                dirs[:] = []
                continue
        except OSError: continue
        dirs[:] = [d for d in dirs if d not in (FOLDER_BACKUP, FOLDER_STARE)]
        for f in fs:
            cale = os.path.join(r, f)
            # un link nu e o copie reala (poate duce chiar inapoi in sursa)
            if os.path.islink(cale) or not os.path.isfile(cale): continue
            try:    out.setdefault(os.path.getsize(cale), []).append(cale)
            except OSError: pass
    return out

def baze_structura(surse, dest, include_sursa):
    """{sursa: radacina sub care modul "structura" ii reproduce arborele}"""
    if not include_sursa: return {src: dest for src in surse}
    baze, folosite = {}, set()
    for src in surse:
        # /a/Poze si /b/Poze raman separate: Poze si Poze_2
        nume = unic = os.path.basename(os.path.abspath(src))
        i = 2
        while unic.lower() in folosite: unic, i = f"{nume}_{i}", i + 1
        folosite.add(unic.lower())
        baze[src] = os.path.join(dest, unic)
    return baze

def parseaza_extensii(text):
    # Accepta si ".tmp", "TMP", "*.tmp" sau "log,tmp" — altfel un filtru scris
    # "gresit" n-ar potrivi nimic, iar fisierele excluse ar fi totusi atinse.
    bucati = text.lower().replace(',', ' ').replace(';', ' ').split()
    return {b.lstrip('*.') or b for b in bucati}

class Jurnal:
    """Un fisier JSONL per rulare, cu tot ce dispare din sursa (copierile nu apar).

    Randul se scrie INAINTE de operatie: daca programul moare la mijloc, urma
    exista deja; daca jurnalul nu se poate scrie, exceptia opreste operatia.
    """
    def __init__(self, sursa, destinatie):
        self.antet = {"sursa": os.path.abspath(sursa), "destinatie": os.path.abspath(destinatie),
                      "data": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
        self.f  = None  # creat abia la prima operatie, ca sa nu ramana jurnale goale
        self.nr = 0

    def adauga(self, op, de, la=None, creat=None):
        if self.f is None:
            os.makedirs(FOLDER_JURNALE, mode=0o700, exist_ok=True)
            nume = datetime.now().strftime("%Y%m%d-%H%M%S") + ".jsonl"
            f = open(rezolva_conflict(os.path.join(FOLDER_JURNALE, nume)), "x", encoding="utf-8")
            scrie_rand(f, self.antet)
            self.f = f
        self.nr += 1
        rand = {"id": self.nr, "op": op, "de": os.path.abspath(de)}
        if la is not None: rand["la"] = os.path.abspath(la)
        if creat is not None: rand["creat"] = os.path.abspath(creat)  # folder gol facut in destinatie
        scrie_rand(self.f, rand)
        return self.nr

    def termina(self):
        if self.f is not None: self.f.close()

def scrie_rand(f, rand):
    f.write(json.dumps(rand) + "\n")
    f.flush()

def inchide_op(f, id_op):
    # Operatia a esuat sau a fost deja anulata — nu mai e nimic de refacut.
    # O eroare aici nu strica nimic: anularea verifica oricum ce e pe disc.
    try: scrie_rand(f, {"id": id_op, "op": "inchis"})
    except OSError: pass

def citeste_jurnal(nume):
    """Intoarce (antet, {id: operatie}) doar cu operatiile inca neanulate."""
    antet, operatii = None, {}
    with open(os.path.join(FOLDER_JURNALE, nume), encoding="utf-8") as f:
        for linie in f:
            try: rand = json.loads(linie)
            except ValueError: continue  # rand gol sau trunchiat de o intrerupere
            if "sursa" in rand:          antet = rand
            elif rand["op"] == "inchis": operatii.pop(rand["id"], None)
            else:                        operatii[rand["id"]] = rand
    return antet, operatii

def lista_jurnale(limita=10):
    """Cele mai noi rulari care mai au fisiere sau foldere goale de adus inapoi."""
    out = []
    try: nume_jurnale = sorted(os.listdir(FOLDER_JURNALE), reverse=True)
    except OSError: return out
    for nume in nume_jurnale:
        if not nume.endswith(".jsonl"): continue
        try: antet, operatii = citeste_jurnal(nume)
        except OSError: continue
        nr = sum("la" in o for o in operatii.values())
        nr_foldere = sum("creat" in o for o in operatii.values())
        if antet and (nr or nr_foldere):
            out.append({"id": nume, "nr": nr, "nr_foldere": nr_foldere, **antet})
            if len(out) == limita: break
    return out

def sterge_goale_in_sus(folder, baza):
    # Sterge folderul si parintii lui cat timp sunt goi, fara baza insasi
    while folder.startswith(os.path.join(baza, '')) and folder != baza:
        try: os.rmdir(folder)
        except OSError: break
        folder = os.path.dirname(folder)

def anuleaza(nume_jurnal, progress_cb, stop_event=None):
    """Aduce inapoi fisierele unei rulari. Nu suprascrie nimic si se poate relua."""
    antet, operatii = citeste_jurnal(nume_jurnal)
    if not os.path.isdir(antet["sursa"]):
        # Poate fi doar un disc nemontat — nu recream tacut sursa in alt loc
        raise ValueError(f'Folderul sursă nu există (disc nemontat sau șters?): {antet["sursa"]}')
    log   = []
    oprit = False
    stats = {"procesat": 0, "sters": 0, "duplicate": 0, "omis_ext": 0, "erori": 0,
             "fara_metadata": 0}

    with open(os.path.join(FOLDER_JURNALE, nume_jurnal), "a", encoding="utf-8") as f:
        f.write("\n")  # desparte de un eventual ultim rand trunchiat
        for idx, o in enumerate(reversed(list(operatii.values()))):
            if stop_event is not None and stop_event.is_set():
                oprit = True
                break
            de, la = o["de"], o.get("la")
            nume   = os.path.basename(de)
            progress_cb(idx + 1, len(operatii), nume)
            if o["op"] == "folder":
                entry = {"fisier": nume + "/", "dest": de, "marime": "", "motiv": "folder gol",
                         "status": "refacut"}
                try:
                    os.makedirs(de, exist_ok=True)
                    if "creat" in o: sterge_goale_in_sus(o["creat"], antet["destinatie"])
                    inchide_op(f, o["id"])
                except OSError as e:
                    entry.update(status="eroare", motiv=str(e))
                    stats["erori"] += 1
                if "creat" in o or entry["status"] == "eroare": log.append(entry)
                continue
            entry = {"fisier": nume, "dest": de, "marime": "", "motiv": "", "status": "refacut"}
            log.append(entry)
            if la is None:
                entry.update(status="sters", motiv="șters fără backup — nu se poate recupera")
                stats["sters"] += 1
                continue
            try:
                if os.path.lexists(de):
                    if os.path.lexists(la):
                        raise FileExistsError("există deja un fișier la locul inițial")
                    entry["motiv"] = "era deja la locul inițial"
                elif not os.path.lexists(la):
                    raise FileNotFoundError(f"nu mai există: {la}")
                else:
                    entry["marime"] = f"{os.path.getsize(la) / 1024:.1f} KB"
                    os.makedirs(os.path.dirname(de), exist_ok=True)
                    muta(la, de)
                    # scoate folderele ramase goale in urma, fara baza insasi
                    baza = antet["destinatie"] if o["op"] == "mutat" else antet["sursa"]
                    sterge_goale_in_sus(os.path.dirname(la), baza)
                inchide_op(f, o["id"])
                stats["procesat"] += 1
            except Exception as e:
                entry.update(status="eroare", motiv=str(e))
                stats["erori"] += 1

    return {"log": log, "stats": stats, "actiune": "Refăcut", "dry_run": False,
            "oprit": oprit, "dir_inaccesibile": 0}

def organizeaza(cfg, progress_cb, stop_event=None):
    surse   = cfg.get("surse") or [cfg["sursa"]]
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
    baze_dest      = baze_structura(surse, dest, cfg.get("include_sursa", False))

    fisiere, dir_inaccesibile, dir_repo = [], 0, {}  # fisiere = [(sursa, cale)]
    for src in surse:
        gasite, inaccesibile, repo = colecteaza_fisiere(src)
        fisiere += [(src, c) for c in gasite]
        dir_inaccesibile += inaccesibile
        dir_repo.update(repo)
    # Sortarea dupa extensie/data ar imprastia un repo git — acolo ramane intreg pe loc
    repouri = Counter()
    if mod_organizare != "structura" and dir_repo:
        repouri = Counter((s, dir_repo[os.path.dirname(c)]) for s, c in fisiere
                          if os.path.dirname(c) in dir_repo)
        fisiere = [(s, c) for s, c in fisiere if os.path.dirname(c) not in dir_repo]
    # inainte de mutare, ca dry-run-ul sa vada exact aceleasi foldere
    goale = [(s, r) for s in surse for r in foldere_goale(s)] if mod_organizare == "structura" else []
    # Cu omitere de duplicate, cat se copiaza efectiv se afla abia pe parcurs
    if not omit_dup:
        marimi_necesare = Counter()
        for src, c in fisiere:
            ext = os.path.splitext(c)[1].lower().lstrip('.') or "fara_extensie"
            if (ext_inc and ext not in ext_inc) or ext in ext_exc: continue
            try:    m = os.path.getsize(c)
            except OSError: continue
            if not (sterge_mici and m / 1024 < limita_kb): marimi_necesare[src] += m
        verifica_spatiu(dest, metoda == "m", marimi_necesare)
    total   = len(fisiere)
    log     = []
    hashuri = {}
    ocupate = set()
    # cate un jurnal de sursa: fiecare se poate anula separat, chiar daca
    # discul alteia nu mai e conectat
    jurnale = {src: Jurnal(src, dest) for src in surse}
    heic_necitite = 0
    oprit   = False
    stats   = {"procesat": 0, "sters": 0, "duplicate": 0, "omis_ext": 0, "erori": 0,
               "fara_metadata": 0}

    # Doar fisierele cu marime comuna pot fi duplicate — restul nu se hash-uiesc
    marimi = Counter()
    in_dest, hashuri_dest = {}, {}  # ce exista in destinatie dinainte de rulare
    if omit_dup:
        in_dest = marimi_destinatie(dest, surse)
        for _, c in fisiere:
            try:    marimi[os.path.getsize(c)] += 1
            except OSError: pass

    def inregistreaza(entry, status, stat_key, **kw):
        entry.update(status=status, **kw)
        log.append(entry)
        if stat_key: stats[stat_key] += 1

    for (src, radacina), nr in repouri.items():
        inregistreaza({"fisier": os.path.basename(radacina) + "/", "dest": "", "marime": "", "sursa": src},
                      "omis-git", None,
                      motiv=f"repo git ({nr} fișiere), lăsat pe loc — se mută doar cu structura păstrată")

    for idx, (src, cale) in enumerate(fisiere):
        if stop_event is not None and stop_event.is_set():
            oprit = True
            break
        jurnal    = jurnale[src]
        nume      = os.path.basename(cale)
        ext_bruta = os.path.splitext(nume)[1].lower().lstrip('.')
        ext_grup  = ext_bruta or "fara_extensie"
        eroare_marime = None
        try:    marime_b = os.path.getsize(cale)
        except Exception as e: marime_b, eroare_marime = 0, str(e)
        e_link     = os.path.islink(cale)
        marime_kb = marime_b / 1024
        marime_str = f"{marime_kb:.1f} KB"
        entry = {"fisier": nume, "dest": "", "marime": marime_str, "motiv": "", "status": "",
                 "sursa": src}
        h = None
        id_op = None  # operatia din jurnal, de inchis daca esueaza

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
        # (nu si din repo-uri git: aproape tot codul e sub limita)
        if sterge_mici and marime_kb < limita_kb and not e_link \
                and os.path.dirname(cale) not in dir_repo:
            if not dry_run:
                try:
                    # backup esuat => exceptie => originalul nu se mai sterge
                    if backup_mici:
                        bk = os.path.join(src, FOLDER_BACKUP)
                        os.makedirs(bk, exist_ok=True)
                        cale_bk = rezolva_conflict(os.path.join(bk, nume))
                        id_op   = jurnal.adauga("backup+sters", cale, cale_bk)
                        copiaza(cale, cale_bk)
                    else:
                        id_op = jurnal.adauga("sters", cale)
                    os.remove(cale)
                    status = "backup+sters" if backup_mici else "sters"
                except Exception as e:
                    if id_op: inchide_op(jurnal.f, id_op)
                    inregistreaza(entry, "eroare", "erori", motiv=str(e))
                    continue
            else:
                status = "dry-run"
            inregistreaza(entry, status, "sters", motiv=f"< {limita_kb} KB")
            continue

        # 3. Duplicate (hash doar daca alt fisier are exact aceeasi marime)
        if omit_dup and (marimi[marime_b] > 1 or marime_b in in_dest):
            # Cele din destinatie cu marimea asta se hash-uiesc o singura data; cheia
            # ramane (lista goala), ca si urmatoarele fisiere sa fie comparate
            if marime_b in in_dest:
                for c in in_dest[marime_b]:
                    try:    hashuri_dest.setdefault(hash_fisier(c), c)
                    except OSError: pass
                in_dest[marime_b] = []
            try:
                h = hash_fisier(cale)
                if h in hashuri_dest:
                    orig = os.path.relpath(hashuri_dest[h], dest)
                    inregistreaza(entry, "duplicat", "duplicate", motiv=f"există deja în destinație: '{orig}'")
                    continue
                if h in hashuri:
                    orig = os.path.basename(hashuri[h])
                    inregistreaza(entry, "duplicat", "duplicate", motiv=f"egal cu '{orig}'")
                    continue
                hashuri[h] = cale
            except Exception:
                h = None

        try:
            # 4. Calcul destinatie
            incerta, motiv = False, ""
            if mod_organizare == "structura":
                rel_dir  = os.path.dirname(os.path.relpath(cale, src))
                folder_d = os.path.join(baze_dest[src], rel_dir) if rel_dir else baze_dest[src]
            else:
                if ext_bruta in EXTENSII_HEIC and not HEIF_DISPONIBIL: heic_necitite += 1
                data, incredere, explicatie = obtine_data_creare(cale, src)
                if incredere is not None:
                    incerta = incredere < PRAG_INCREDERE
                    motiv   = f"dată {incredere}% sigură: {explicatie}"
                pe_ext = [ext_grup] if mod_organizare == "ext" else []
                if separa_fara_data and incerta:
                    folder_d = os.path.join(dest, FOLDER_FARA_METADATA, *pe_ext)
                else:
                    folder_d = os.path.join(dest, *pe_ext, str(data.year), data.strftime("%m-%B"))
            cale_dest  = rezolva_conflict(os.path.join(folder_d, nume), ocupate)
            ocupate.add(cale_dest)
            dest_rel   = os.path.relpath(cale_dest, dest)

            # 5. Copiere / Mutare
            if not dry_run:
                os.makedirs(folder_d, exist_ok=True)
                if metoda == "m":
                    id_op = jurnal.adauga("mutat", cale, cale_dest)
                    muta(cale, cale_dest)
                else:
                    copiaza(cale, cale_dest)
                if omit_dup and h is not None: hashuri[h] = cale_dest
            status = "dry-run" if dry_run else actiune.lower()
            inregistreaza(entry, status, "procesat", dest=dest_rel, motiv=motiv)
            if incerta:  # si cand nu se separa: numarul arata cate date sunt nesigure
                stats["fara_metadata"] += 1
        except Exception as e:
            # Originalul n-a ajuns in destinatie — nu-l lasa sa "acopere"
            # fisierele identice care urmeaza
            if omit_dup and h is not None and hashuri.get(h) == cale:
                del hashuri[h]
            if id_op: inchide_op(jurnal.f, id_op)
            inregistreaza(entry, "eroare", "erori", motiv=str(e))

    # Folderele goale fac parte din structura — le reproducem in destinatie
    nereproduse = set()
    for src, r in ([] if oprit else goale):
        jurnal   = jurnale[src]
        folder_d = os.path.join(baze_dest[src], os.path.relpath(r, src))
        if os.path.isdir(folder_d): continue
        entry = {"fisier": os.path.basename(r) + "/", "dest": os.path.relpath(folder_d, dest),
                 "marime": "", "motiv": "folder gol", "status": "", "sursa": src}
        id_op = None
        try:
            if os.path.lexists(folder_d):
                raise FileExistsError("există deja un fișier cu numele folderului")
            if not dry_run:
                if metoda == "m": id_op = jurnal.adauga("folder", r, creat=folder_d)
                os.makedirs(folder_d)
            inregistreaza(entry, "dry-run" if dry_run else "folder", None)
        except OSError as e:
            if id_op: inchide_op(jurnal.f, id_op)
            nereproduse.add(r)
            inregistreaza(entry, "eroare", "erori", motiv=str(e))

    # Curatare directoare goale (nu si dupa oprire manuala)
    if metoda == "m" and not dry_run and not oprit:
        for src, r in [(s, r) for s in surse for r, _, _ in os.walk(s, topdown=False)]:
            if r == src or r in nereproduse: continue
            # fara refs/ si objects/, chiar goale, git nu mai recunoaste repo-ul
            if mod_organizare != "structura" and r in dir_repo: continue
            try:
                os.rmdir(r)
                jurnale[src].adauga("folder", r)
            except OSError: pass
    for jurnal in jurnale.values(): jurnal.termina()

    return {"log": log, "stats": stats, "actiune": actiune, "dry_run": dry_run,
            "oprit": oprit, "dir_inaccesibile": dir_inaccesibile,
            "nr_surse": len(surse), "heic_necitite": heic_necitite}

def unitati():
    """Locurile in care apar stick-urile, discurile externe si partitiile."""
    if os.name == "nt":
        return [f"{litera}:\\" for litera in "ABCDEFGHIJKLMNOPQRSTUVWXYZ" if os.path.exists(f"{litera}:\\")]
    # fara isdir: pe un NAS deconectat ar bloca toata lista
    return sorted(c for tipar in ("/media/*/*", "/run/media/*/*", "/mnt/*", "/Volumes/*")
                  for c in glob.glob(tipar))

def listeaza_foldere(cale):
    """Continutul navigatorului de foldere. Ridica OSError daca nu se poate citi."""
    acasa = os.path.expanduser("~")
    cale  = os.path.abspath(os.path.expanduser(cale)) if cale else acasa
    # destinatia scrisa poate sa nu existe inca — pornim de la ce exista din ea
    while not os.path.isdir(cale):
        parinte = os.path.dirname(cale)
        if parinte == cale: cale = acasa; break
        cale = parinte
    foldere = []
    with os.scandir(cale) as intrari:
        for e in intrari:
            try:
                if not e.name.startswith(".") and e.is_dir(): foldere.append(e.name)
            except OSError: pass  # un link rupt nu ascunde restul listei
    parinte = os.path.dirname(cale)
    return {
        "cale":    cale,
        "parinte": parinte if parinte != cale else None,
        "foldere": [{"nume": n, "cale": os.path.join(cale, n)} for n in sorted(foldere, key=str.lower)],
        "scurtaturi": [{"nume": "Acasă", "cale": acasa}]
                      + [{"nume": os.path.basename(u) or u, "cale": u} for u in unitati()],
    }

def e_in(cale, folder):
    """cale e chiar folder sau in interiorul lui (ambele trecute prin realpath)."""
    # join(..., '') adauga separatorul o singura data, corect si pentru "/"
    return cale == folder or cale.startswith(os.path.join(folder, ''))

def verifica_surse(surse):
    """Intoarce un mesaj de eroare sau None."""
    if not surse:
        return 'Sursa este obligatorie'
    for src in surse:
        if not os.path.isdir(src):
            return f'Sursa nu exista: {src}'
    # Altfel aceleasi fisiere ar fi procesate de doua ori
    reale = [os.path.realpath(src) for src in surse]
    for i, a in enumerate(reale):
        for j, b in enumerate(reale):
            if i != j and e_in(a, b):
                return f'Sursele se suprapun: {surse[i]} e deja inclusa in {surse[j]}'
    return None

def valideaza_cfg(cfg):
    """Normalizeaza cfg in-place; intoarce un mesaj de eroare sau None."""
    # "surse" = lista; "sursa" = forma veche, cu un singur folder
    surse = cfg.get("surse", [cfg.get("sursa", "")])
    if not isinstance(surse, list):
        return 'surse trebuie sa fie o lista'
    surse = [os.path.expanduser(str(src)) for src in surse if src]
    dest  = os.path.expanduser(str(cfg.get("destinatie", "")))
    eroare = verifica_surse(surse)
    if eroare:
        return eroare
    if not dest:
        return 'Destinatia este obligatorie'
    # realpath, nu abspath: destinatia poate fi un symlink catre interiorul sursei
    # si destinatia FINALA: /a/Poze pus in /a cu folderul sursa inclus ajunge tot in /a/Poze
    # Cu mai multe surse, structura pastreaza mereu folderul sursa, ca sa nu se amestece
    include_sursa = (bool(cfg.get("include_sursa")) or len(surse) > 1) \
        and cfg.get("mod_organizare") == "structura"
    for baza in baze_structura(surse, dest, include_sursa).values():
        if any(e_in(os.path.realpath(baza), os.path.realpath(src)) for src in surse):
            return 'Destinatia nu poate fi sursa sau un subfolder al sursei'
    if cfg.get("metoda") not in ("c", "m"):
        return 'Metoda invalida (asteptat "c" sau "m")'
    if cfg.get("mod_organizare", "ext") not in ("ext", "an", "structura"):
        return 'Mod de organizare invalid'
    try:
        cfg["limita_kb"] = float(cfg.get("limita_kb", LIMITA_MARIME_KB))
    except (TypeError, ValueError):
        return 'limita_kb trebuie sa fie un numar'
    cfg["surse"], cfg["destinatie"], cfg["include_sursa"] = surse, dest, include_sursa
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

  .rand-cale { display: flex; gap: 8px; }
  .rand-cale + .rand-cale { margin-top: 8px; }
  .rand-cale .btn-back { margin: 0; flex-shrink: 0; }

  #navigator {
    margin: auto; width: min(560px, calc(100vw - 32px)); padding: 24px; border-radius: 14px;
    background: var(--surface); border: 1px solid var(--border); color: var(--text);
  }
  #navigator::backdrop { background: rgba(0,0,0,.6); }
  #nav-scurtaturi { display: flex; flex-wrap: wrap; gap: 6px; }
  #nav-cale { margin: 12px 0 8px; font-family: var(--font-mono); font-size: 12px; color: var(--accent); overflow-wrap: anywhere; }
  #nav-lista { height: 300px; overflow-y: auto; border: 1px solid var(--border); border-radius: 8px; padding: 6px; margin-bottom: 10px; }
  #nav-scurtaturi button, #nav-lista button {
    padding: 7px 10px; border-radius: 6px; border: 1px solid transparent; background: transparent;
    color: var(--text); font-family: var(--font-mono); font-size: 12px; text-align: left; cursor: pointer;
  }
  #nav-scurtaturi button { border-color: var(--border); }
  #nav-lista button { display: block; width: 100%; overflow-wrap: anywhere; }
  #nav-scurtaturi button:hover, #nav-lista button:hover { background: rgba(124,106,247,.15); }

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
        <div id="surse">
          <div class="rand-cale">
            <input type="text" class="sursa" placeholder="/home/user/Downloads">
            <button type="button" class="btn-back" onclick="alegeFolder(this)">Alege…</button>
          </div>
        </div>
        <button type="button" class="btn-back" style="margin-top:8px" onclick="adaugaSursa()">+ Adaugă sursă</button>
      </div>
      <div class="field">
        <label>Destinație</label>
        <div class="rand-cale">
          <input type="text" id="destinatie" placeholder="/home/user/Organizat">
          <button type="button" class="btn-back" onclick="alegeFolder(this)">Alege…</button>
        </div>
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
          <button class="toggle-btn" data-val="an" onclick="setModOrganizare(this)">An / Lună</button>
          <button class="toggle-btn" data-val="structura" onclick="setModOrganizare(this)">Păstrează structura foldere</button>
        </div>
      </div>
      <div class="switch-row" id="include-sursa-row" style="opacity:.3;pointer-events:none">
        <div>
          <div class="switch-label">Include și folderul sursă</div>
          <div class="switch-sub">Poze/ ajunge ca destinație/Poze/..., nu doar conținutul lui (mereu pornit la mai multe surse)</div>
        </div>
        <label class="switch"><input type="checkbox" id="include_sursa"><span class="slider"></span></label>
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
          <div class="switch-sub">după conținut (BLAKE2), în sursă și față de ce e deja în destinație</div>
        </div>
        <label class="switch"><input type="checkbox" id="omit_duplicate"><span class="slider"></span></label>
      </div>
      <div class="switch-row" id="separa-fara-data-row">
        <div>
          <div class="switch-label">Separă fișierele fără dată sigură</div>
          <div class="switch-sub">pozele și videoclipurile cu data sub 50% sigură (lipsă, contradictorie sau doar a modificării) merg în fara_metadata/</div>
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

    <div class="card" id="jurnale-card" style="display:none;margin-top:20px">
      <div class="card-title">Anulează o rulare</div>
      <div id="jurnale-lista"></div>
    </div>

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
              <th id="th-sursa" onclick="sorteaza('sursa')">Sursă <span class="sa">↕</span></th>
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

<!-- NAVIGATOR DE FOLDERE -->
<dialog id="navigator">
  <div class="card-title">Alege folderul</div>
  <div id="nav-scurtaturi"></div>
  <div id="nav-cale"></div>
  <div id="nav-lista"></div>
  <input type="text" id="nav-nou" placeholder="Folder nou aici (opțional)">
  <div style="display:flex;gap:8px;justify-content:flex-end;margin-top:14px">
    <button type="button" class="btn-back" style="margin:0" onclick="navigator_.close()">Renunță</button>
    <button type="button" class="toggle-btn active" onclick="confirmaFolder()">Alege acest folder</button>
  </div>
</dialog>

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
  let maiMulteSurse = false;

  function setMetoda(btn) {
    btn.parentElement.querySelectorAll('.toggle-btn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    metoda = btn.dataset.val;
  }

  function setModOrganizare(btn) {
    btn.parentElement.querySelectorAll('.toggle-btn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    modOrganizare = btn.dataset.val;
    // fara data are sens doar cand se organizeaza dupa data (modurile "ext" si "an")
    const row = document.getElementById('separa-fara-data-row');
    row.style.opacity = modOrganizare !== 'structura' ? '1' : '.3';
    row.style.pointerEvents = modOrganizare !== 'structura' ? 'auto' : 'none';
    // folderul sursa se poate pastra doar cand se pastreaza structura
    const rowSursa = document.getElementById('include-sursa-row');
    rowSursa.style.opacity = modOrganizare === 'structura' ? '1' : '.3';
    rowSursa.style.pointerEvents = modOrganizare === 'structura' ? 'auto' : 'none';
  }

  function adaugaSursa() {
    const rand = document.createElement('div');
    rand.className = 'rand-cale';
    rand.innerHTML = '<input type="text" class="sursa" placeholder="/media/user/stick">' +
      '<button type="button" class="btn-back" onclick="alegeFolder(this)">Alege…</button>' +
      '<button type="button" class="btn-back" title="Scoate sursa" onclick="this.parentElement.remove()">✕</button>';
    document.getElementById('surse').appendChild(rand);
    rand.firstChild.focus();
  }

  const navigator_ = document.getElementById('navigator');
  let navCamp = null, navCale = '';  // campul de completat si folderul afisat

  async function alegeFolder(btn) {
    navCamp = btn.parentElement.querySelector('input');
    // o sursa trebuie sa existe deja; destinatia poate fi un folder nou
    const nou = document.getElementById('nav-nou');
    nou.value = '';
    nou.style.display = navCamp.id === 'destinatie' ? '' : 'none';
    if (await deschideFolder(navCamp.value.trim())) navigator_.showModal();
  }

  async function deschideFolder(cale) {
    try {
      const r = await fetch('/foldere?cale=' + encodeURIComponent(cale), {headers: {'X-FileFlow-Token': TOKEN}});
      if (!r.ok) throw new Error(await r.text());
      const d = await r.json();
      const buton = (f, text) =>
        `<button type="button" data-cale="${esc(f.cale)}" onclick="deschideFolder(this.dataset.cale)">${esc(text)}</button>`;
      navCale = d.cale;
      document.getElementById('nav-cale').textContent = d.cale;
      document.getElementById('nav-scurtaturi').innerHTML = d.scurtaturi.map(s => buton(s, s.nume)).join('');
      const lista = document.getElementById('nav-lista');
      lista.innerHTML = (d.parinte ? buton({cale: d.parinte}, '↑ Folderul de deasupra') : '') +
        (d.foldere.map(f => buton(f, '📁 ' + f.nume)).join('') || '<div class="switch-sub">Niciun subfolder aici.</div>');
      lista.scrollTop = 0;
      return true;
    } catch(e) {
      // un dialog modal acopera toast-ul, deci eroarea apare in el cand e deschis
      if (navigator_.open) document.getElementById('nav-cale').textContent = `${navCale} — ✕ ${e.message}`;
      else toast(e.message, 'err');
      return false;
    }
  }

  function confirmaFolder() {
    const nou = document.getElementById('nav-nou').value.trim();
    const sep = navCale.includes('\\') ? '\\' : '/';
    navCamp.value = nou ? navCale + (navCale.endsWith(sep) ? '' : sep) + nou : navCale;
    navigator_.close();
  }

  function citesteSurse() {
    return [...document.querySelectorAll('.sursa')].map(i => i.value.trim()).filter(Boolean);
  }

  function notaHeic(nr) {
    return `⚠ Poze HEIC (iPhone) cu data EXIF necitită: ${nr} — lipsește pillow-heif`;
  }

  async function scaneazaExtensii() {
    const surse = citesteSurse();
    if (!surse.length) { toast('Completează sursa înainte de scanare!', 'err'); return; }
    try {
      const r = await fetch('/scaneaza?' + surse.map(s => 'sursa=' + encodeURIComponent(s)).join('&'), {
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
      ).join('') + (rezultat.heic_necitite ?
        `<div class="switch-sub" style="width:100%;color:var(--yellow)">${notaHeic(rezultat.heic_necitite)}</div>` : '');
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
    const surse = citesteSurse();
    const dest  = document.getElementById('destinatie').value.trim();
    if (!surse.length || !dest) { toast('Completează sursa și destinația!', 'err'); return; }

    const cfg = {
      surse, destinatie: dest, metoda,
      mod_organizare: modOrganizare,
      ext_include:    document.getElementById('ext_include').value.trim(),
      ext_exclude:    document.getElementById('ext_exclude').value.trim(),
      sterge_mici:    document.getElementById('sterge_mici').checked,
      limita_kb:      parseInt(document.getElementById('limita_kb').value) || 50,
      backup_mici:    document.getElementById('backup_mici').checked,
      omit_duplicate: document.getElementById('omit_duplicate').checked,
      separa_fara_data: document.getElementById('separa_fara_data').checked,
      include_sursa:  document.getElementById('include_sursa').checked,
      dry_run:        document.getElementById('dry_run').checked,
    };
    await pornesteJob('/start', cfg);
  }

  async function incarcaJurnale() {
    try {
      const r = await fetch('/jurnale', {headers: {'X-FileFlow-Token': TOKEN}});
      if (!r.ok) throw new Error(await r.text());
      const jurnale = await r.json();
      const descriere = j => `${j.nr} fișiere` + (j.nr_foldere ? `, ${j.nr_foldere} foldere goale` : '');
      document.getElementById('jurnale-card').style.display = jurnale.length ? 'block' : 'none';
      document.getElementById('jurnale-lista').innerHTML = jurnale.map(j => `
        <div class="switch-row">
          <div style="min-width:0;overflow-wrap:anywhere">
            <div class="switch-label">${esc(j.data)} — ${esc(descriere(j))}</div>
            <div class="switch-sub">${esc(j.sursa)} → ${esc(j.destinatie)}</div>
          </div>
          <button type="button" class="btn-back" style="margin:0 0 0 14px;flex-shrink:0"
            data-id="${esc(j.id)}" data-descriere="${esc(descriere(j))}" onclick="anuleazaRulare(this)">Anulează</button>
        </div>`).join('');
    } catch(e) {
      toast('Eroare la citirea jurnalelor: ' + e.message, 'err');
    }
  }

  async function anuleazaRulare(btn) {
    if (!confirm(`Aduci înapoi la locul inițial ${btn.dataset.descriere}?`)) return;
    await pornesteJob('/undo', {id: btn.dataset.id});
  }

  async function pornesteJob(ruta, cfg) {
    document.getElementById('btn-start').disabled = true;
    document.getElementById('config-section').style.display = 'none';
    document.getElementById('progress-section').style.display = 'block';

    try {
      const r = await fetch(ruta, {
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
    const avertismente = [];
    if (res.dir_inaccesibile > 0)
      avertismente.push(`⚠ ${res.dir_inaccesibile} foldere nu au putut fi citite (permisiuni)`);
    if (res.heic_necitite > 0) avertismente.push(notaHeic(res.heic_necitite));
    if (avertismente.length) {
      const wb = document.getElementById('warn-banner');
      wb.textContent = avertismente.join(' · ');
      wb.style.display = 'inline-block';
    }
    // coloana Sursa spune ceva doar cand sunt mai multe
    maiMulteSurse = res.nr_surse > 1;
    document.getElementById('th-sursa').style.display = maiMulteSurse ? '' : 'none';
    const s = res.stats;
    document.getElementById('stats-grid').innerHTML = `
      <div class="stat-card green">  <div class="stat-num">${s.procesat}</div>  <div class="stat-label">${res.actiune || 'Procesate'}</div></div>
      <div class="stat-card yellow"> <div class="stat-num">${s.sters}</div>     <div class="stat-label">Șterse</div></div>
      <div class="stat-card purple"> <div class="stat-num">${s.duplicate}</div> <div class="stat-label">Duplicate</div></div>
      <div class="stat-card muted">  <div class="stat-num">${s.omis_ext}</div>  <div class="stat-label">Omise ext.</div></div>
      <div class="stat-card yellow"> <div class="stat-num">${s.fara_metadata||0}</div> <div class="stat-label">Dată nesigură</div></div>
      <div class="stat-card red">    <div class="stat-num">${s.erori}</div>     <div class="stat-label">Erori</div></div>
    `;
    allData = res.log;
    applyFilter();
  }

  function badge(status) {
    const m = {
      'copiat': ['b-ok','Copiat'], 'mutat': ['b-ok','Mutat'],
      'refacut': ['b-ok','Refăcut'], 'folder': ['b-ok','Folder'],
      'sters': ['b-st','Șters'], 'backup+sters': ['b-st','Backup+Șters'],
      'duplicat': ['b-dup','Duplicat'], 'omis-ext': ['b-dup','Omis ext.'],
      'omis-link': ['b-dup','Omis link'], 'omis-git': ['b-dup','Omis git'],
      'dry-run': ['b-dry','Dry-run'], 'eroare': ['b-err','Eroare'],
    };
    const [cls, lbl] = m[status] || ['b-dup', esc(status)];
    return `<span class="badge ${cls}">${lbl}</span>`;
  }

  function applyFilter() {
    let data = [...allData];
    if (activeFilter !== 'toate') {
      const m = {
        'ok':     s => s==='copiat'||s==='mutat'||s==='refacut'||s==='folder'||s==='dry-run',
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
        ${maiMulteSurse ? `<td class="dp" title="${esc(r.sursa||'')}">${esc((r.sursa||'').split(/[\\/]/).filter(Boolean).slice(-2).join('/'))}</td>` : ''}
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
    const idx = ['status','fisier','dest','marime','sursa'].indexOf(col);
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
    incarcaJurnale();
  }

  incarcaJurnale();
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
            lipsa = ''
            if not PIL_DISPONIBIL:
                lipsa = ('EXIF indisponibil — pozele se sortează după data din nume '
                         'sau a fișierului (pip install pillow)')
            nota_pil = lipsa and f' &middot; <span style="color:var(--yellow)">{lipsa}</span>'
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
            # parametrul se repeta pentru mai multe surse: ?sursa=/a&sursa=/b
            surse = [os.path.expanduser(s) for s in parse_qs(urlparse(self.path).query).get('sursa', [])]
            eroare = verifica_surse(surse)
            if eroare:
                self._send(400, 'text/plain', eroare.encode()); return
            contor, dir_inaccesibile = Counter(), 0
            for sursa in surse:
                fisiere, inaccesibile, _ = colecteaza_fisiere(sursa)
                dir_inaccesibile += inaccesibile
                for cale in fisiere:
                    ext = os.path.splitext(cale)[1].lower().lstrip('.') or 'fara_extensie'
                    contor[ext] += 1
            rezultat = {
                "extensii": sorted(
                    ({"ext": e, "nr": n} for e, n in contor.items()),
                    key=lambda x: -x["nr"]
                ),
                "dir_inaccesibile": dir_inaccesibile,
                "heic_necitite": 0 if HEIF_DISPONIBIL else sum(contor[e] for e in EXTENSII_HEIC),
            }
            self._send(200, 'application/json', json.dumps(rezultat).encode())
        elif path == '/foldere':
            if not self._token_valid():
                self._send(403, 'text/plain', b'Token invalid'); return
            cale = parse_qs(urlparse(self.path).query).get('cale', [''])[0]
            try:
                rezultat = listeaza_foldere(cale)
            except (OSError, ValueError) as e:
                motiv = getattr(e, 'strerror', None) or e
                self._send(400, 'text/plain', f'Folderul nu poate fi citit: {motiv}'.encode()); return
            self._send(200, 'application/json', json.dumps(rezultat).encode())
        elif path == '/jurnale':
            if not self._token_valid():
                self._send(403, 'text/plain', b'Token invalid'); return
            self._send(200, 'application/json', json.dumps(lista_jurnale()).encode())
        else:
            self._send(404, 'text/plain', b'Not found')

    def do_POST(self):
        if not self._host_valid():
            self._send(403, 'text/plain', b'Host invalid'); return
        if self.path in ('/start', '/undo'):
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

            if self.path == '/undo':
                # doar un id din lista — nu o cale arbitrara venita din cerere
                eroare = None if cfg.get("id") in [j["id"] for j in lista_jurnale()] \
                    else 'Rularea nu mai poate fi anulata'
                functie, argument = anuleaza, cfg.get("id")
            else:
                eroare = valideaza_cfg(cfg)
                functie, argument = organizeaza, cfg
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
                    state["result"] = functie(argument, cb, stop_event)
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
