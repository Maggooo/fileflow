#!/usr/bin/env python3
"""
Teste pentru FileFlow — doar biblioteca standard.
Ruleaza: python3 -m unittest

Fiecare test lucreaza intr-un folder temporar propriu, cu HOME si jurnalele
redirectionate acolo: nu ating niciodata fisierele sau jurnalele reale.
"""

import json, os, shutil, struct, subprocess, sys, tempfile, threading, time, unittest
import urllib.error, urllib.parse, urllib.request
from unittest import mock

import fileflow as F

MARE = b"x" * 99999  # peste pragul implicit de 50 KB
FARA_LINKURI = os.name == "nt"  # pe Windows linkurile cer drepturi speciale


class Baza(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="fileflow_test_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.s, self.d = os.path.join(self.tmp, "s"), os.path.join(self.tmp, "d")
        self.home = os.path.join(self.tmp, "home")
        self.jurnale = os.path.join(self.home, F.FOLDER_STARE, "jurnale")
        os.makedirs(self.s)
        os.makedirs(self.home)
        for p in (mock.patch.object(F, "FOLDER_JURNALE", self.jurnale),
                  mock.patch.dict(os.environ, {"HOME": self.home, "USERPROFILE": self.home})):
            p.start()
            self.addCleanup(p.stop)

    def scrie(self, rel, continut=b"x", baza=None):
        cale = os.path.join(baza or self.s, *rel.split("/"))
        os.makedirs(os.path.dirname(cale), exist_ok=True)
        with open(cale, "wb") as f: f.write(continut)
        return cale

    def citeste(self, rel, baza=None):
        with open(os.path.join(baza or self.s, rel), "rb") as f: return f.read()

    def cfg(self, **kw):
        return {"sursa": self.s, "destinatie": self.d, "metoda": "c", **kw}

    def ruleaza(self, **kw):
        cfg = self.cfg(**kw)
        self.assertIsNone(F.valideaza_cfg(cfg))
        return F.organizeaza(cfg, lambda *a: None)

    def anuleaza(self, stop=None):
        return F.anuleaza(F.lista_jurnale()[0]["id"], lambda *a: None, stop)

    @staticmethod
    def arbore(baza):
        """Toate fisierele si folderele (cu / la final), relativ la baza."""
        return sorted(
            os.path.relpath(os.path.join(r, n), baza).replace(os.sep, "/") + ("/" if n in ds else "")
            for r, ds, fs in os.walk(baza) for n in ds + fs)

    def fisiere(self, baza):
        return [x for x in self.arbore(baza) if not x.endswith("/")]

    def instantaneu(self):
        out = {}
        for r, _, fs in os.walk(self.s):
            for n in fs:
                c = os.path.join(r, n)
                with open(c, "rb") as f: out[c] = (f.read(), os.stat(c).st_mtime_ns)
        return out


class TestFiltre(Baza):
    def test_forme_de_extensie(self):
        for text in (".tmp", "TMP", "*.tmp", "log,tmp", "log;.TMP", "tmp"):
            self.assertIn("tmp", F.parseaza_extensii(text), text)

    def test_exclus_nu_e_atins(self):
        self.scrie("a.db")
        self.ruleaza(ext_exclude=".db", sterge_mici=True, metoda="m")
        self.assertEqual(self.fisiere(self.s), ["a.db"])

    def test_include(self):
        self.scrie("a.TXT"); self.scrie("b.pdf"); self.scrie("fara")
        r = self.ruleaza(ext_include=".txt fara_extensie")
        self.assertEqual((r["stats"]["procesat"], r["stats"]["omis_ext"]), (2, 1))


class TestValidare(Baza):
    def eroare(self, **kw): return F.valideaza_cfg(self.cfg(**kw))

    def test_destinatie_in_sursa(self):
        self.assertTrue(self.eroare(destinatie=self.s))
        self.assertTrue(self.eroare(destinatie=os.path.join(self.s, "in")))
        self.assertTrue(self.eroare(sursa=os.path.abspath(os.sep)))
        self.assertIsNone(self.eroare(destinatie=self.s + "2"))

    @unittest.skipIf(FARA_LINKURI, "linkuri simbolice")
    def test_destinatie_symlink_in_sursa(self):
        os.makedirs(os.path.join(self.s, "in"))
        os.symlink(os.path.join(self.s, "in"), self.d)
        self.assertTrue(self.eroare())

    def test_include_sursa_peste_ea_insasi(self):
        kw = dict(destinatie=self.tmp, mod_organizare="structura")
        self.assertIsNone(self.eroare(**kw))
        self.assertTrue(self.eroare(include_sursa=True, **kw))

    def test_tilda(self):
        self.scrie("a.txt")
        self.ruleaza(destinatie="~/Org")
        self.assertEqual(len(self.fisiere(os.path.join(self.home, "Org"))), 1)


class TestRobustete(Baza):
    def test_backup_esuat_nu_sterge(self):
        self.scrie("mare.txt", MARE); self.scrie("mic.txt")
        self.scrie(F.FOLDER_BACKUP)  # un fisier ocupa numele folderului de backup
        r = self.ruleaza(sterge_mici=True, backup_mici=True)
        self.assertEqual(r["stats"]["procesat"], 1)
        self.assertIn("mic.txt", self.fisiere(self.s))

    @unittest.skipIf(FARA_LINKURI, "linkuri simbolice")
    def test_linkuri(self):
        self.scrie("a.txt"); self.scrie("tinta.bin", baza=self.tmp)
        os.symlink("../tinta.bin", os.path.join(self.s, "l.bin"))
        os.symlink("/nu/exista", os.path.join(self.s, "rupt"))
        r = self.ruleaza()
        self.assertEqual((r["stats"]["procesat"], r["stats"]["erori"]), (2, 1))
        shutil.rmtree(self.d)
        r = self.ruleaza(metoda="m")
        self.assertEqual((r["stats"]["procesat"], r["stats"]["erori"]), (1, 0))
        self.ruleaza(sterge_mici=True)
        self.assertEqual(sorted(os.listdir(self.s)), ["l.bin", "rupt"])

    def test_conflict_de_nume(self):
        self.scrie("1/a.txt", b"1"); self.scrie("2/a.txt", b"2")
        dry, real = self.ruleaza(dry_run=True), self.ruleaza()
        self.assertEqual([e["dest"] for e in dry["log"]], [e["dest"] for e in real["log"]])
        self.assertEqual(len(self.fisiere(self.d)), 2)

    def test_copie_intrerupta_nu_lasa_fisier_trunchiat(self):
        def intrerupta(sursa, dest, **kw):
            with open(dest, "wb") as f: f.write(b"juma")
            raise OSError("disc plin")
        # rename esuat = mutare intre discuri diferite
        for metoda, kw in (("c", {}), ("m", {}), ("c", dict(sterge_mici=True, backup_mici=True))):
            with self.subTest(metoda=metoda, **kw):
                self.scrie("a.txt")
                with mock.patch("shutil.copy2", intrerupta), \
                        mock.patch("os.rename", side_effect=OSError("alt disc")):
                    r = self.ruleaza(metoda=metoda, **kw)
                self.assertEqual(r["stats"]["erori"], 1)
                self.assertEqual(self.fisiere(self.d), [])
                self.assertEqual(self.fisiere(self.s), ["a.txt"])

    def test_undo_intrerupt_se_poate_relua(self):
        self.scrie("a.txt", b"tot")
        self.ruleaza(metoda="m")
        def intrerupta(sursa, dest, **kw):
            with open(dest, "wb") as f: f.write(b"t")
            raise OSError("disc plin")
        with mock.patch("shutil.copy2", intrerupta), \
                mock.patch("os.rename", side_effect=OSError("alt disc")):
            self.assertEqual(self.anuleaza()["stats"]["erori"], 1)
        self.assertEqual(self.anuleaza()["stats"]["erori"], 0)
        self.assertEqual(self.citeste("a.txt"), b"tot")

    def test_spatiu_insuficient(self):
        self.scrie("a.txt", MARE); self.scrie("b.log", MARE)
        def liber(n): return mock.patch("shutil.disk_usage", return_value=mock.Mock(free=n))
        with liber(len(MARE)):
            for dry in (True, False):
                with self.assertRaisesRegex(OSError, "Spațiu insuficient"): self.ruleaza(dry_run=dry)
            self.assertFalse(os.path.exists(self.d))
            # doar ce trece de filtru conteaza
            self.assertEqual(self.ruleaza(ext_exclude="log")["stats"]["procesat"], 1)
        with liber(0):  # pe acelasi disc, mutarea nu cere spatiu
            self.assertEqual(self.ruleaza(metoda="m")["stats"]["procesat"], 2)


class TestStructura(Baza):
    def date(self):
        self.scrie("a.txt"); self.scrie("P/q/p.jpg"); self.scrie("proiect/.git/HEAD")
        os.makedirs(os.path.join(self.s, "gol", "sub"))
        return self.arbore(self.s)

    def test_arbore_identic_si_dry_run(self):
        for include in (False, True):
            for metoda in "cm":
                with self.subTest(include=include, metoda=metoda):
                    shutil.rmtree(self.s); os.makedirs(self.s)
                    shutil.rmtree(self.d, ignore_errors=True)
                    initial = self.date()
                    kw = dict(metoda=metoda, include_sursa=include, mod_organizare="structura")
                    dry = self.ruleaza(dry_run=True, **kw)
                    self.assertEqual(self.arbore(self.s), initial)
                    self.assertFalse(os.path.exists(self.d))
                    real = self.ruleaza(**kw)
                    self.assertEqual(self.arbore(os.path.join(self.d, "s") if include else self.d), initial)
                    self.assertEqual(self.arbore(self.s), [] if metoda == "m" else initial)
                    self.assertEqual([e["dest"] for e in dry["log"]], [e["dest"] for e in real["log"]])

    def test_folder_gol_imposibil_ramane_in_sursa(self):
        os.makedirs(os.path.join(self.s, "gol")); self.scrie("gol", baza=self.d)
        r = self.ruleaza(metoda="m", mod_organizare="structura")
        self.assertEqual(r["stats"]["erori"], 1)
        self.assertEqual(self.arbore(self.s), ["gol/"])


class TestSurseMultiple(Baza):
    def setUp(self):
        super().setUp()
        self.a, self.b = (os.path.join(self.tmp, x, "Poze") for x in "ab")
        os.makedirs(self.a); os.makedirs(self.b)

    def cfg(self, **kw):
        return {"surse": [self.a, self.b], "destinatie": self.d, "metoda": "c", **kw}

    def test_o_singura_rulare_cu_undo_pe_sursa(self):
        self.scrie("x/f.txt", b"1", self.a); self.scrie("f.txt", b"22", self.b)
        initial = self.arbore(self.a), self.arbore(self.b)
        dry, real = self.ruleaza(metoda="m", dry_run=True), self.ruleaza(metoda="m")
        self.assertEqual([e["dest"] for e in dry["log"]], [e["dest"] for e in real["log"]])
        self.assertEqual([e["sursa"] for e in real["log"]], [self.a, self.b])
        self.assertEqual((real["stats"]["procesat"], len(self.fisiere(self.d))), (2, 2))
        self.assertEqual((self.arbore(self.a), self.arbore(self.b)), ([], []))
        jurnale = F.lista_jurnale()
        self.assertEqual({j["sursa"] for j in jurnale}, {self.a, self.b})
        for j in jurnale: F.anuleaza(j["id"], lambda *a: None)
        self.assertEqual((self.arbore(self.a), self.arbore(self.b)), initial)
        self.assertEqual((self.citeste("x/f.txt", self.a), self.citeste("f.txt", self.b)), (b"1", b"22"))

    def test_duplicate_intre_surse(self):
        self.scrie("1.txt", b"la fel", self.a); self.scrie("2.txt", b"la fel", self.b)
        for dry in (True, False):
            r = self.ruleaza(omit_duplicate=True, dry_run=dry)
            self.assertEqual((r["stats"]["procesat"], r["stats"]["duplicate"]), (1, 1))
        # sursele aflate in destinatie nu sunt propriile lor duplicate
        r = self.ruleaza(omit_duplicate=True, destinatie=self.tmp, dry_run=True)
        self.assertEqual(r["stats"]["duplicate"], 2)  # cu copia din self.d
        shutil.rmtree(self.d)
        r = self.ruleaza(omit_duplicate=True, destinatie=self.tmp, dry_run=True)
        self.assertEqual(r["stats"]["procesat"], 1)

    def test_structura_nu_amesteca_foldere_cu_acelasi_nume(self):
        self.scrie("f.txt", baza=self.a); self.scrie("f.txt", baza=self.b)
        os.makedirs(os.path.join(self.b, "gol"))
        self.ruleaza(mod_organizare="structura", metoda="m")
        self.assertEqual(self.arbore(self.d),
                         ["Poze/", "Poze/f.txt", "Poze_2/", "Poze_2/f.txt", "Poze_2/gol/"])

    def test_backup_ramane_in_sursa_lui(self):
        self.scrie("a.txt", baza=self.a); self.scrie("b.txt", baza=self.b)
        self.ruleaza(sterge_mici=True, backup_mici=True)
        self.assertEqual(self.fisiere(self.a), [F.FOLDER_BACKUP + "/a.txt"])
        self.assertEqual(self.fisiere(self.b), [F.FOLDER_BACKUP + "/b.txt"])

    def test_spatiul_se_aduna(self):
        self.scrie("a.bin", MARE, self.a); self.scrie("b.bin", MARE, self.b)
        with mock.patch("shutil.disk_usage", return_value=mock.Mock(free=len(MARE) + 1)):
            with self.assertRaisesRegex(OSError, "Spațiu insuficient"): self.ruleaza()

    def test_validare(self):
        def eroare(**kw): return F.valideaza_cfg(self.cfg(**kw))
        self.assertIsNone(eroare())
        sub = os.path.join(self.a, "sub"); os.makedirs(sub)
        for surse in ([self.a, sub], [sub, self.a], [self.a, self.a + os.sep]):
            self.assertIn("suprapun", eroare(surse=surse))
        self.assertIsNone(eroare(surse=[self.a, "", self.b]))
        for surse in ([], [""], "text", [self.a, "/nu/exista"]):
            self.assertTrue(eroare(surse=surse), surse)
        self.assertTrue(eroare(destinatie=os.path.join(self.b, "d")))
        # structura ar pune Poze peste una dintre surse
        self.assertTrue(eroare(destinatie=os.path.dirname(self.b), mod_organizare="structura"))


class TestAvertismentHeic(Baza):
    def test_numara_doar_pozele_heic_procesate(self):
        self.scrie("a.heic"); self.scrie("b.HEIF"); self.scrie("c.jpg")
        for disponibil, kw, asteptat in ((False, {}, 2), (False, dict(ext_exclude="heif"), 1),
                                         (False, dict(mod_organizare="structura"), 0), (True, {}, 0)):
            with self.subTest(disponibil=disponibil, **kw), \
                    mock.patch.object(F, "HEIF_DISPONIBIL", disponibil):
                self.assertEqual(self.ruleaza(dry_run=True, **kw)["heic_necitite"], asteptat)


class TestDataDinNume(Baza):
    def test_nume_recunoscute(self):
        for nume in ("IMG-20240315-WA0001", "PXL_20240315_101112345", "IMG_20240315_101112",
                     "20240315101112", "Screenshot_2024-03-15-10-11-12", "2024.03.15 munte",
                     "WhatsApp Image 2024-03-15 at 10.11.12", "x_20241399_20240315"):
            self.assertEqual(F.data_din_nume(nume), F.datetime(2024, 3, 15), nume)

    def test_nume_care_nu_sunt_date(self):
        for nume in ("IMG_1234", "DSC20240", "120240315", "202403151", "20241315", "20240230",
                     "20990101", "18500101", "2024-0315", "poza 2024"):
            self.assertIsNone(F.data_din_nume(nume), nume)

    def test_anul_la_final(self):
        for nume in ("15-03-2020", "poza 15.03.2020", "03_15_2020"):
            self.assertEqual(F.data_din_nume(nume), F.datetime(2020, 3, 15), nume)
        self.assertEqual(F.data_din_nume("05-05-2020"), F.datetime(2020, 5, 5))
        for nume in ("03-04-2020", "15-03_2020", "45-03-2020", "115-03-2020", "15-03-20201"):
            self.assertIsNone(F.data_din_nume(nume), nume)

    def test_milisecunde(self):
        for nume in ("FB_IMG_1584267000000", "1584267000000", "1584267000000_2"):
            self.assertEqual(F.data_din_milisecunde(nume), F.datetime.fromtimestamp(1584267000), nume)
        for nume in ("FB_IMG_158426700000", "FB_IMG_15842670000001", "1999999999999", "x 1 1584267000000"):
            self.assertIsNone(F.data_din_milisecunde(nume), nume)

    def test_data_din_folder(self):
        def data(rel): return F.data_din_folder(os.path.join(self.s, *rel.split("/")), self.s)
        for rel in ("2020-03 Grecia/a.jpg", "2020_03/alte/a.jpg", "2019-01/2020.03/a.jpg"):
            self.assertEqual(data(rel), F.datetime(2020, 3, 1), rel)
        self.assertEqual(data("2020-03-15 munte/a.jpg"), F.datetime(2020, 3, 15))
        for rel in ("a.jpg", "Grecia 2020/a.jpg", "2019-2020/a.jpg", "2020-13/a.jpg", "2099-01/a.jpg"):
            self.assertIsNone(data(rel), rel)
        # numele sursei conteaza, ce e deasupra ei nu
        sus = os.path.join(self.s, "2020-03", "x")
        self.assertIsNone(F.data_din_folder(os.path.join(sus, "a.jpg"), sus))
        self.assertIsNotNone(F.data_din_folder(os.path.join(sus, "a.jpg"), os.path.dirname(sus)))

    def test_folosita_doar_la_poze_si_marcheaza_data_sigura(self):
        self.scrie("IMG-20200315-WA1.jpg"); self.scrie("IMG_1.jpg"); self.scrie("f_20200315.pdf")
        r = self.ruleaza(separa_fara_data=True)
        dest = {e["fisier"]: e["dest"].replace(os.sep, "/") for e in r["log"]}
        self.assertTrue(dest["IMG-20200315-WA1.jpg"].startswith("jpg/2020/03-"))
        self.assertTrue(dest["IMG_1.jpg"].startswith(F.FOLDER_FARA_METADATA))
        self.assertFalse(dest["f_20200315.pdf"].startswith("pdf/2020"))


class TestDataVideo(Baza):
    def video(self, nume, data=None, versiune=0, modificat=None):
        """MP4 minim, cu moov dupa mdat (ca la telefoane)."""
        def atom(tip, continut): return struct.pack(">I4s", 8 + len(continut), tip) + continut
        secunde = int(F.datetime(*data, 12).timestamp()) + F.EPOCA_MP4 if data else 0
        mvhd = bytes([versiune, 0, 0, 0]) + struct.pack(">Q" if versiune else ">I", secunde)
        cale = self.scrie(nume, atom(b"ftyp", b"isom") + atom(b"mdat", b"x" * 99)
                          + atom(b"moov", atom(b"mvhd", mvhd + bytes(20))))
        if modificat:
            t = F.datetime(*modificat, 12).timestamp()
            os.utime(cale, (t, t))
        return cale

    def verifica(self, cale, asteptat, incredere):
        data, gasit, _ = F.obtine_data_creare(cale, self.s)
        self.assertEqual(((data.year, data.month, data.day), gasit), (asteptat, incredere), cale)

    def test_folderul_confirma_sau_completeaza(self):
        martie, iunie = (2020, 3, 15), (2021, 6, 1)
        f = "2020-03 Grecia/"
        self.verifica(self.video(f + "a.mp4"), (2020, 3, 1), 55)
        self.verifica(self.video(f + "b.mp4", martie), martie, 90)
        self.verifica(self.video(f + "VID_20200315.mkv"), martie, 70)
        self.verifica(self.video(f + "FB_VID_1584267000000.mkv"), martie, 60)
        # nu rastoarna o sursa mai buna
        self.verifica(self.video(f + "c.mp4", iunie), iunie, 60)
        self.verifica(self.video(f + "VID_20210601.mkv"), iunie, 55)
        self.verifica(self.video("2021-06/FB_VID_1584267000000.mkv"), martie, 45)
        # dar departajeaza doua surse care se contrazic
        self.verifica(self.video(f + "VID_20210601_1.mp4", martie), martie, 70)
        self.verifica(self.video("2021-06/VID_20210601_1.mp4", martie), iunie, 70)
        # fisier mai vechi decat folderul: folderul e un backup
        if not hasattr(os.stat(self.s), "st_birthtime"):
            self.verifica(self.video("backup 2021-06-01/d.mp4", modificat=martie), martie, 20)

    def test_incredere_dupa_surse(self):
        martie, iunie = (2020, 3, 15), (2021, 6, 1)
        self.verifica(self.video("VID_20200315_1.mp4", martie), martie, 100)
        self.verifica(self.video("VID_20200315_2.mov", (2020, 3, 16)), martie, 100)  # fus orar
        self.verifica(self.video("a.mp4", martie, versiune=1), martie, 80)
        self.verifica(self.video("VID_20200315_3.mp4", modificat=martie), martie, 70)
        self.verifica(self.video("VID_20200315_4.mkv"), martie, 60)
        # se contrazic: cea mai veche, indiferent din ce sursa vine
        self.verifica(self.video("VID_20200315_5.mp4", iunie), martie, 40)
        self.verifica(self.video("VID_20210601_6.mp4", martie), martie, 40)
        if not hasattr(os.stat(self.s), "st_birthtime"):
            self.verifica(self.video("b.mp4", modificat=martie), martie, 20)

    def test_fisiere_corupte(self):
        for i, c in enumerate((b"", b"abc", b"\0\0\0\0moov", b"\0\0\0\x02junk" * 9,
                               b"\0\0\0\x01mdat", b"\0\0\0\x10moov\0\0\0\x08mvhd")):
            self.assertIsNone(F.data_mp4(self.scrie(f"{i}.mp4", c)), c)

    def test_increderea_alege_folderul(self):
        self.video("VID_20200315_1.mp4", (2020, 3, 15))
        self.video("VID_20200315_2.mp4", (2021, 6, 1))
        self.video("fara.mp4")
        for separa, nesigure in ((True, 2), (False, 0)):
            r = self.ruleaza(separa_fara_data=separa, dry_run=True)
            dest = [e["dest"] for e in r["log"]]
            self.assertEqual(sum(d.startswith(F.FOLDER_FARA_METADATA) for d in dest), nesigure)
            # contorul arata cate sunt nesigure si cand nu se separa
            self.assertEqual(r["stats"]["fara_metadata"], 2)
            self.assertTrue(all("% sigură" in e["motiv"] for e in r["log"]))

    def test_mod_an_aduna_tipurile_la_un_loc(self):
        self.scrie("IMG_20200315.jpg"); self.scrie("alt/IMG_20200315.jpg", b"y")
        self.video("VID_20200315.mp4", (2020, 3, 15))
        self.video("fara.mp4")
        initial = self.instantaneu()
        kw = dict(metoda="m", mod_organizare="an", separa_fara_data=True)
        dry, real = self.ruleaza(dry_run=True, **kw), self.ruleaza(**kw)
        self.assertEqual([e["dest"] for e in dry["log"]], [e["dest"] for e in real["log"]])
        luna = F.datetime(2020, 3, 15).strftime("2020/%m-%B/")
        self.assertEqual(self.fisiere(self.d), sorted(
            [luna + n for n in ("IMG_20200315.jpg", "IMG_20200315_1.jpg", "VID_20200315.mp4")]
            + [F.FOLDER_FARA_METADATA + "/fara.mp4"]))
        self.anuleaza()
        self.assertEqual(self.instantaneu(), initial)


@unittest.skipUnless(F.PIL_DISPONIBIL, "Pillow neinstalat")
class TestMetadatePoze(Baza):
    ELEMENT = '<rdf:Description xmlns:x1="u"><x1:CreateDate>{}</x1:CreateDate></rdf:Description>'
    ATRIBUT = '<rdf:Description xmlns:x1="u" x1:CreateDate="{}"/>'
    FORMATE = ["jpg", "png", "webp", "tiff"] + (["heic"] if F.HEIF_DISPONIBIL else [])

    def poza(self, nume, xmp=None, original=None, modificat=None):
        from PIL import Image, PngImagePlugin
        kw = {}
        if xmp:
            xmp = ('<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf='
                   '"http://www.w3.org/1999/02/22-rdf-syntax-ns#">' + xmp + '</rdf:RDF></x:xmpmeta>')
            if nume.endswith("png"):
                kw["pnginfo"] = PngImagePlugin.PngInfo()
                kw["pnginfo"].add_itxt("XML:com.adobe.xmp", xmp)
            elif nume.endswith("tiff"): kw["tiffinfo"] = {700: xmp.encode()}
            else:                       kw["xmp"] = xmp.encode()
        if original or modificat:
            kw["exif"] = exif = Image.Exif()
            if modificat: exif[F.TAG_DATETIME] = modificat
            if original:  exif.get_ifd(F.EXIF_SUBIFD)[F.TAG_DATETIME_ORIGINAL] = original
        cale = os.path.join(self.s, nume)
        Image.new("RGB", (64, 64)).save(cale, **kw)
        return cale

    def verifica(self, cale, *asteptat):
        data, incredere, _ = F.obtine_data_creare(cale)
        self.assertEqual((data.year, data.month, data.day), asteptat, cale)
        self.assertGreaterEqual(incredere, F.PRAG_INCREDERE, cale)

    def test_xmp_in_toate_formatele(self):
        for ext in self.FORMATE:
            for forma in (self.ELEMENT, self.ATRIBUT):
                with self.subTest(ext=ext, forma=forma):
                    self.verifica(self.poza("a." + ext, forma.format("2015-05-06T10:00:00Z")), 2015, 5, 6)

    def test_exif_in_formate(self):
        for ext in self.FORMATE:
            if ext == "tiff": continue  # Pillow nu scrie sub-IFD-ul Exif asa la TIFF
            with self.subTest(ext=ext):
                for nume, asteptat in (("IMG_20140203.", 100), ("a.", 80), ("IMG_20200101.", 40)):
                    cale = self.poza(nume + ext, original="2014:02:03 10:00:00",
                                     modificat="2022:01:01 00:00:00")
                    # la poze, EXIF castiga si cand numele il contrazice
                    data, incredere, _ = F.obtine_data_creare(cale)
                    self.assertEqual((data, incredere), (F.datetime(2014, 2, 3), asteptat))

    def test_data_invalida_trece_la_sursa_urmatoare(self):
        zero = "0000:00:00 00:00:00"
        self.verifica(self.poza("b.jpg", self.ATRIBUT.format("2015-05"), zero), 2015, 5, 1)
        self.verifica(self.poza("IMG_20200304.jpg", self.ATRIBUT.format("aiurea"), zero), 2020, 3, 4)

    def test_data_modificarii_sau_a_importului_e_slaba(self):
        import_ = '<rdf:Description xmlns:x1="u" x1:DateAcquired="2013-01-02"/>'
        os.makedirs(os.path.join(self.s, "2013-01 schi"))
        for kw in (dict(modificat="2013:01:02 00:00:00"), dict(xmp=import_)):
            for nume, asteptat, incredere in (
                    ("a.jpg", (2013, 1, 2), 45), ("IMG_20130102.jpg", (2013, 1, 2), 100),
                    ("IMG_20100506.jpg", (2010, 5, 6), 60), ("2013-01 schi/a.jpg", (2013, 1, 2), 70)):
                with self.subTest(nume=nume, **kw):
                    data, gasit, _ = F.obtine_data_creare(self.poza(nume, **kw), self.s)
                    self.assertEqual((data, gasit), (F.datetime(*asteptat), incredere))
        # data fotografierii din XMP bate data modificarii din EXIF
        self.verifica(self.poza("b.jpg", self.ATRIBUT.format("2010-05-06"),
                                modificat="2013:01:02 00:00:00"), 2010, 5, 6)

    def test_fara_nicio_data_e_incerta(self):
        self.assertLess(F.obtine_data_creare(self.poza("a.jpg"))[1], F.PRAG_INCREDERE)


class TestGit(Baza):
    def repo(self, rel, bare=False):
        baza = rel if bare else rel + "/.git"
        self.scrie(baza + "/HEAD", b"ref: refs/heads/main\n")
        self.scrie(baza + "/config")
        for gol in ("objects/info", "refs/heads", "refs/tags"):
            os.makedirs(os.path.join(self.s, baza, gol))
        if not bare: self.scrie(rel + "/src/main.py")

    def test_mod_ext_lasa_repo_ul_intreg(self):
        self.repo("cod/p"); self.repo("b.git", bare=True)
        self.scrie("wt/.git"); self.scrie("wt/x/y.py")  # worktree/submodul
        ramase = self.arbore(self.s)
        self.scrie("poza.jpg"); self.scrie("cod/nota.txt")
        os.makedirs(os.path.join(self.s, "gol"))
        for metoda in "cm":
            for sursa in (self.s, self.s + os.sep):
                kw = dict(metoda=metoda, sursa=sursa, sterge_mici=False)
                dry, real = self.ruleaza(dry_run=True, **kw), self.ruleaza(**kw)
                for r in (dry, real):
                    omise = {e["fisier"]: e["motiv"] for e in r["log"] if e["status"] == "omis-git"}
                    self.assertEqual(set(omise), {"p/", "b.git/", "wt/"})
                    self.assertIn("3 fișiere", omise["p/"])
                self.assertFalse([x for x in self.fisiere(self.d) if not x.startswith(("jpg/", "txt/"))])
        self.assertEqual(self.arbore(self.s), ramase)

    def test_mod_an_lasa_repo_ul_intreg(self):
        self.repo("p"); ramase = self.arbore(self.s)
        self.scrie("poza.jpg")
        r = self.ruleaza(metoda="m", mod_organizare="an")
        self.assertEqual(r["stats"]["procesat"], 1)
        self.assertEqual(self.arbore(self.s), ramase)

    def test_sursa_insasi_e_repo(self):
        self.repo("."); inainte = self.arbore(self.s)
        for sursa in (self.s, self.s + os.sep):
            self.assertEqual(self.ruleaza(metoda="m", sursa=sursa)["stats"]["procesat"], 0)
        self.assertEqual(self.arbore(self.s), inainte)

    def test_fisierele_mici_din_repo_nu_se_sterg(self):
        for mod in ("ext", "structura"):
            with self.subTest(mod=mod):
                shutil.rmtree(self.s); os.makedirs(self.s)
                self.repo("p"); inainte = self.arbore(self.s)
                self.scrie("mic.txt")
                r = self.ruleaza(sterge_mici=True, mod_organizare=mod)
                self.assertEqual(r["stats"]["sters"], 1)
                self.assertEqual(self.arbore(self.s), inainte)

    def test_structura_muta_repo_ul_intreg(self):
        self.repo("p"); inainte = self.arbore(self.s)
        self.ruleaza(metoda="m", mod_organizare="structura")
        self.assertEqual((self.arbore(self.d), self.arbore(self.s)), (inainte, []))

    @unittest.skipUnless(shutil.which("git"), "git neinstalat")
    def test_git_real_inca_functioneaza(self):
        p = os.path.join(self.s, "p")
        subprocess.run(["git", "init", "-q", p], check=True)
        self.ruleaza(metoda="m", sterge_mici=True)
        r = subprocess.run(["git", "-C", p, "rev-parse", "--absolute-git-dir"], capture_output=True, text=True)
        self.assertEqual(os.path.realpath(r.stdout.strip()), os.path.join(p, ".git"), r.stderr)


class TestDuplicate(Baza):
    def test_in_sursa(self):
        self.scrie("a.txt", b"1"); self.scrie("z/b.txt", b"1"); self.scrie("c.txt", b"2")
        r = self.ruleaza(omit_duplicate=True)
        self.assertEqual((r["stats"]["procesat"], r["stats"]["duplicate"]), (2, 1))

    def test_rulare_repetata_adauga_doar_ce_e_nou(self):
        for mod in ("ext", "structura"):
            with self.subTest(mod=mod):
                shutil.rmtree(self.d, ignore_errors=True)
                shutil.rmtree(self.s); os.makedirs(self.s)
                self.scrie("a.txt", b"unu"); self.scrie("b.txt", b"doi2")
                kw = dict(omit_duplicate=True, mod_organizare=mod)
                self.ruleaza(**kw)
                self.scrie("nou.txt", b"trei")  # aceeasi marime ca b.txt, alt continut
                dry, r = self.ruleaza(dry_run=True, **kw), self.ruleaza(**kw)
                self.assertEqual(dry["stats"], r["stats"])
                self.assertEqual((r["stats"]["procesat"], r["stats"]["duplicate"]), (1, 2))
                self.assertEqual(len(self.fisiere(self.d)), 3)

    def test_mai_multe_cu_aceeasi_marime(self):
        self.scrie("x/1.txt", b"1", self.d); self.scrie("x/2.txt", b"2", self.d)
        for n in "123": self.scrie(n + ".txt", n.encode())
        r = self.ruleaza(omit_duplicate=True)
        self.assertEqual((r["stats"]["procesat"], r["stats"]["duplicate"]), (1, 2))

    def test_la_mutare_duplicatul_ramane_in_sursa(self):
        self.scrie("a.txt", b"1"); self.scrie("vechi.txt", b"1", self.d)
        r = self.ruleaza(omit_duplicate=True, metoda="m")
        self.assertIn("vechi.txt", r["log"][0]["motiv"])
        self.assertEqual(self.fisiere(self.s), ["a.txt"])

    def test_sursa_in_interiorul_destinatiei(self):
        self.scrie("a.txt", b"1"); self.scrie("z/b.txt", b"2")
        r = self.ruleaza(omit_duplicate=True, destinatie=self.tmp, metoda="m")
        self.assertEqual((r["stats"]["procesat"], r["stats"]["duplicate"]), (2, 0))

    @unittest.skipIf(FARA_LINKURI, "linkuri simbolice")
    def test_link_din_destinatie_nu_e_copie(self):
        a = self.scrie("a.txt", b"1"); os.makedirs(self.d)
        os.symlink(a, os.path.join(self.d, "link.txt"))
        self.assertEqual(self.ruleaza(omit_duplicate=True)["stats"]["procesat"], 1)

    def test_fara_optiune_se_copiaza_din_nou(self):
        self.scrie("a.txt"); self.ruleaza(); self.ruleaza()
        self.assertEqual(len(self.fisiere(self.d)), 2)


class TestUndo(Baza):
    def test_mutare_si_anulare(self):
        for mod in ("ext", "structura"):
            with self.subTest(mod=mod):
                self.scrie("a.txt", b"1"); self.scrie("z/a.txt", b"2"); self.scrie("z/ă „x”.jpg")
                os.makedirs(os.path.join(self.s, "gol", "sub"), exist_ok=True)
                inainte, arbore = self.instantaneu(), self.arbore(self.s)
                self.ruleaza(metoda="m", mod_organizare=mod)
                self.assertEqual(self.arbore(self.s), [])
                self.assertEqual(self.anuleaza()["stats"]["erori"], 0)
                self.assertEqual((self.instantaneu(), self.arbore(self.s)), (inainte, arbore))
                self.assertEqual((os.listdir(self.d), F.lista_jurnale()), ([], []))

    def test_backup(self):
        self.scrie("mic.txt")
        self.ruleaza(sterge_mici=True, backup_mici=True)
        self.anuleaza()
        self.assertEqual(self.arbore(self.s), ["mic.txt"])

    def test_fara_jurnal_la_copiere_si_dry_run(self):
        self.scrie("a.txt"); self.ruleaza(); self.ruleaza(metoda="m", dry_run=True)
        self.assertFalse(os.path.exists(self.jurnale))

    def test_nu_suprascrie_si_se_reia(self):
        self.scrie("a.txt", b"vechi"); self.scrie("b.txt")
        self.ruleaza(metoda="m")
        nou = self.scrie("a.txt", b"nou")
        self.assertEqual(self.anuleaza()["stats"]["erori"], 1)
        self.assertEqual(self.citeste("a.txt"), b"nou")
        os.remove(nou)
        self.anuleaza()
        self.assertEqual(self.citeste("a.txt"), b"vechi")

    def test_jurnal_imposibil_nu_muta_nimic(self):
        self.scrie("a.txt"); self.scrie("jurnale", baza=os.path.dirname(self.jurnale))
        self.assertEqual(self.ruleaza(metoda="m")["stats"]["erori"], 1)
        self.assertEqual(self.fisiere(self.s), ["a.txt"])

    def test_sursa_disparuta(self):
        self.scrie("a.txt"); self.ruleaza(metoda="m"); os.rmdir(self.s)
        with self.assertRaises(ValueError): self.anuleaza()

    def test_oprire_si_rand_trunchiat(self):
        self.scrie("a.txt"); self.scrie("b.txt"); self.ruleaza(metoda="m")
        stop = threading.Event(); stop.set()
        self.assertTrue(self.anuleaza(stop)["oprit"])
        with open(os.path.join(self.jurnale, os.listdir(self.jurnale)[0]), "a") as f:
            f.write('{"id": 2, "op": "inch')
        self.anuleaza()
        self.assertEqual(self.fisiere(self.s), ["a.txt", "b.txt"])

    def test_jurnalul_din_sursa_nu_se_muta(self):
        self.scrie("a.txt", baza=self.home)
        self.ruleaza(sursa=self.home, metoda="m"); self.ruleaza(sursa=self.home, metoda="m")
        self.assertEqual(len(os.listdir(self.jurnale)), 1)

    def test_proces_omorat_la_mijloc(self):
        for i in range(3000): self.scrie(f"{i % 50}/f{i}.txt", str(i).encode())
        inainte = self.instantaneu()
        cod = ("import sys, fileflow as F; F.FOLDER_JURNALE = sys.argv[3]\n"
               "F.organizeaza({'sursa': sys.argv[1], 'destinatie': sys.argv[2], 'metoda': 'm'},"
               " lambda *a: None)")
        p = subprocess.Popen([sys.executable, "-c", cod, self.s, self.d, self.jurnale],
                             cwd=os.path.dirname(os.path.abspath(F.__file__)))
        limita = time.time() + 30
        while len(self.fisiere(self.d)) < 100 and p.poll() is None and time.time() < limita:
            time.sleep(0.002)
        p.kill(); p.wait()
        self.assertGreater(len(self.fisiere(self.d)), 0)
        self.anuleaza()
        self.assertEqual(self.instantaneu(), inainte)


class TestServer(Baza):
    def setUp(self):
        super().setUp()
        self.server = F.ThreadingHTTPServer(("127.0.0.1", 0), F.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def cere(self, ruta, date=None, **antete):
        """Intoarce (cod, corp)."""
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_port}{ruta}",
            data=None if date is None else json.dumps(date).encode(),
            headers={"X-FileFlow-Token": F.TOKEN, **antete})
        try:
            with urllib.request.urlopen(req, timeout=10) as r: return r.status, r.read()
        except urllib.error.HTTPError as e:
            with e: return e.code, e.read()

    def asteapta(self):
        limita = time.time() + 10
        while time.time() < limita:
            d = json.loads(self.cere("/progress")[1])
            if not d["running"]: return d["result"]
            time.sleep(0.02)
        self.fail("jobul nu s-a terminat")

    def test_token_si_host(self):
        fals = {"X-FileFlow-Token": "x"}
        for ruta, date in (("/scaneaza?sursa=/", None), ("/jurnale", None), ("/foldere?cale=/", None),
                           ("/start", {}), ("/undo", {}), ("/stop", {})):
            self.assertEqual(self.cere(ruta, date, **fals)[0], 403, ruta)
        self.assertEqual(self.cere("/", Host="rau.example")[0], 403)

    def test_navigator_de_foldere(self):
        def foldere(cale):
            cod, corp = self.cere("/foldere?" + urllib.parse.urlencode({"cale": cale}))
            self.assertEqual(cod, 200, corp)
            return json.loads(corp)
        for f in ("b & c", "Ăla", "a", ".ascuns"): os.makedirs(os.path.join(self.s, f))
        self.scrie("fisier.txt")
        d = foldere(self.s)
        self.assertEqual((d["cale"], d["parinte"]), (self.s, self.tmp))
        self.assertEqual([f["nume"] for f in d["foldere"]], ["a", "b & c", "Ăla"])
        self.assertEqual(foldere(d["foldere"][1]["cale"])["cale"], os.path.join(self.s, "b & c"))
        # destinatie care nu exista inca, si nimic scris: folderul personal
        self.assertEqual(foldere(os.path.join(self.s, "nu", "exista"))["cale"], self.s)
        for cale in ("", "~"): self.assertEqual(foldere(cale)["cale"], self.home)
        self.assertIsNone(foldere(os.path.abspath(os.sep))["parinte"])
        with mock.patch("os.scandir", side_effect=PermissionError(13, "Permission denied")):
            self.assertEqual(self.cere("/foldere?cale=/")[0], 400)

    def test_flux_complet(self):
        self.scrie("a.txt")
        cod, corp = self.cere("/scaneaza?sursa=" + urllib.parse.quote(self.s))
        self.assertEqual((cod, json.loads(corp)["extensii"]), (200, [{"ext": "txt", "nr": 1}]))
        alta = os.path.join(self.tmp, "alta")
        self.scrie("b.txt", baza=alta); self.scrie("c.heic", baza=alta)
        ruta = "/scaneaza?" + urllib.parse.urlencode({"sursa": [self.s, alta]}, doseq=True)
        with mock.patch.object(F, "HEIF_DISPONIBIL", False):
            d = json.loads(self.cere(ruta)[1])
        self.assertEqual((d["extensii"][0], d["heic_necitite"]), ({"ext": "txt", "nr": 2}, 1))
        self.assertEqual(self.cere("/scaneaza")[0], 400)
        self.assertEqual(self.cere("/start", self.cfg(metoda="m"))[0], 200)
        self.assertEqual(self.asteapta()["stats"]["procesat"], 1)
        jurnale = json.loads(self.cere("/jurnale")[1])
        self.assertEqual(self.cere("/undo", {"id": "../../x"})[0], 400)
        self.assertEqual(self.cere("/undo", {"id": jurnale[0]["id"]})[0], 200)
        self.assertEqual(self.asteapta()["stats"]["procesat"], 1)
        self.assertEqual(self.fisiere(self.s), ["a.txt"])


if __name__ == "__main__":
    unittest.main()
