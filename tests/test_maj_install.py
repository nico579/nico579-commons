"""Tests de maj_install : disposition de l'installation, préparation d'une
mise à jour, et l'assistant pour de vrai.

Les deux essais de bout en bout lancent l'assistant réel du système
(PowerShell sous Windows, sh ailleurs) sur une fausse installation faite dans un
dossier temporaire : une mise à jour qui réussit (dossiers échangés, données
conservées, nouvelle version relancée) et une qui échoue (la nouvelle version
meurt aussitôt : l'ancienne doit revenir et être relancée). Ils durent une
dizaine de secondes chacun.

    python -m unittest discover -s tests
"""

import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
import warnings
import zipfile
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from nico579_commons import atomique, maj_archive, maj_install as mi  # noqa: E402

DEPOT = "nico579/exemple"
APP = mi.Application("exemple", donnees_preservees=("config.json", "state"),
                     noms_toleres=(".exemple.lock",))
WINDOWS = os.name == "nt"


class Reponse(io.BytesIO):
    def __init__(self, contenu: bytes, url: str):
        super().__init__(contenu)
        self.headers = {"Content-Length": str(len(contenu))}
        self._url = url

    def geturl(self):
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        self.close()


def supprimer(chemin: Path, delai_s: float = 30) -> None:
    """rmtree qui patiente : sous Windows, un dossier est verrouillé tant qu'un
    processus lancé dedans tourne encore."""
    fin = time.monotonic() + delai_s
    while chemin.exists():
        try:
            shutil.rmtree(chemin)
        except OSError:
            if time.monotonic() > fin:
                shutil.rmtree(chemin, ignore_errors=True)
                return
            time.sleep(0.5)


class Base(unittest.TestCase):
    def setUp(self):
        self.racine = Path(tempfile.mkdtemp(prefix="maj-install-")).resolve()
        self.addCleanup(supprimer, self.racine)

    def installation(self, systeme="Linux", nom="exemple", contenu=None):
        dossier = self.racine / nom
        dossier.mkdir()
        exe = "exemple.exe" if systeme == "Windows" else "exemple"
        (dossier / exe).write_bytes(b"x")
        (dossier / "_internal").mkdir()
        for autre in contenu or ():
            (dossier / autre).write_text("x")
        return dossier, dossier / exe

    def disposition(self, dossier, exe, systeme="Linux"):
        return mi.disposition(
            APP, asset_name="exemple-linux-x86_64.tar.gz", archive_kind="tar",
            racine_attendue="exemple", executable=exe, systeme=systeme, machine="x86_64",
            fige=True)


class Disposition(Base):
    def test_bundle_dedie_accepte(self):
        dossier, exe = self.installation(contenu=("config.json", ".exemple.lock"))
        disp = self.disposition(dossier, exe)
        self.assertEqual(disp.install_root, dossier)
        self.assertEqual(disp.executable_relative, Path("exemple"))
        self.assertEqual(disp.expected_root, "exemple")

    def test_windows_nomme_l_executable_avec_exe(self):
        dossier, exe = self.installation("Windows")
        disp = self.disposition(dossier, exe, "Windows")
        self.assertEqual(disp.executable_relative, Path("exemple.exe"))

    def test_refus_depuis_les_sources(self):
        with self.assertRaises(maj_archive.ErreurMiseAJour) as c:
            mi.disposition(APP, asset_name="a.zip", archive_kind="zip", racine_attendue="a",
                           fige=False)
        self.assertEqual(c.exception.code, "source_mode")

    def test_refus_d_un_dossier_general(self):
        dossier, exe = self.installation(contenu=("photo.jpg", "notes.txt"))
        with self.assertRaises(maj_archive.ErreurMiseAJour) as c:
            self.disposition(dossier, exe)
        self.assertEqual(c.exception.code, "unsafe_install")
        self.assertIn("photo.jpg", c.exception.valeurs["detail"])

    def test_refus_sans_internal(self):
        dossier, exe = self.installation()
        (dossier / "_internal").rmdir()
        with self.assertRaises(maj_archive.ErreurMiseAJour):
            self.disposition(dossier, exe)

    def test_refus_de_la_racine_du_disque_et_du_dossier_personnel(self):
        for dossier in (Path(self.racine.anchor), Path.home()):
            with self.subTest(dossier=str(dossier)), self.assertRaises(maj_archive.ErreurMiseAJour):
                mi.disposition(APP, asset_name="a.zip", archive_kind="zip", racine_attendue="a",
                               executable=dossier / "exemple", systeme="Linux", fige=True)

    def test_macos_cherche_le_bundle_app(self):
        app = self.racine / "Exemple.app"
        exe = app / "Contents" / "MacOS" / "exemple"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"x")
        disp = mi.disposition(APP, asset_name="exemple-macos-arm64.zip", archive_kind="zip",
                              racine_attendue="Exemple.app", executable=exe, systeme="Darwin",
                              machine="arm64", fige=True)
        self.assertEqual(disp.install_root, app.resolve())
        self.assertEqual(disp.data_relative, Path("Contents") / "MacOS")
        with self.assertRaises(maj_archive.ErreurMiseAJour):     # pas dans un .app
            mi.disposition(APP, asset_name="a", archive_kind="zip", racine_attendue="a",
                           executable=self.racine / "exemple", systeme="Darwin", fige=True)

    def test_macos_accepte_aussi_un_dossier_simple(self):
        # L'archive macOS de blink2video contient un dossier « onedir », pas un .app.
        dossier, exe = self.installation(systeme="Darwin")
        disp = mi.disposition(APP, asset_name="exemple-macos-arm64.zip", archive_kind="zip",
                              racine_attendue="exemple", executable=exe, systeme="Darwin",
                              machine="arm64", fige=True)
        self.assertEqual(disp.install_root, dossier.resolve())
        self.assertEqual(disp.data_relative, Path("."))
        self.assertEqual(disp.executable_relative, Path("exemple"))
        (dossier / "inconnu.txt").write_text("x")      # même contrôle du contenu que sous Linux
        with self.assertRaises(maj_archive.ErreurMiseAJour) as ctx:
            mi.disposition(APP, asset_name="a", archive_kind="zip", racine_attendue="exemple",
                           executable=exe, systeme="Darwin", fige=True)
        self.assertEqual(ctx.exception.code, "unsafe_install")

    def test_possible_refuse_un_dossier_parent_protege(self):
        dossier, exe = self.installation()
        with mock.patch.object(mi, "parent_inscriptible", return_value=False):
            self.assertEqual(mi.possible(lambda: self.disposition(dossier, exe)),
                             (False, "parent_protege"))

    def test_droit_d_ecrire_essaye_pour_de_vrai_et_garde_un_moment(self):
        self.assertTrue(mi.parent_inscriptible(self.racine, forcer=True))
        absent = self.racine / "absent"
        self.assertFalse(mi.parent_inscriptible(absent, forcer=True))
        absent.mkdir()
        self.assertFalse(mi.parent_inscriptible(absent))           # réponse gardée
        plus_tard = time.monotonic() + mi.DUREE_SONDAGE_DROITS_S + 1
        self.assertTrue(mi.parent_inscriptible(absent, maintenant=plus_tard))
        self.assertEqual([p.name for p in self.racine.glob(".maj-droits-*")], [])

    def test_possible(self):
        dossier, exe = self.installation()
        self.assertEqual(mi.possible(lambda: self.disposition(dossier, exe)), (True, ""))
        self.assertEqual(mi.possible(lambda: mi.disposition(
            APP, asset_name="a", archive_kind="zip", racine_attendue="a", fige=False)),
            (False, "source_mode"))


class RestesDeTransactions(Base):
    """Le ménage des transactions anciennes, à côté de l'installation."""

    def vieillir(self, chemin, heures=2):
        vieux = time.time() - heures * 3600
        os.utime(chemin, (vieux, vieux))

    def test_efface_les_restes_anciens_et_garde_le_reste(self):
        dossier, exe = self.installation()
        disp = self.disposition(dossier, exe)
        anciens = [".exemple.update-a", ".exemple.backup-b", ".exemple.failed-c"]
        for nom in anciens:
            (self.racine / nom).mkdir()
            (self.racine / nom / "f").write_text("x")
            self.vieillir(self.racine / nom)
        recent = self.racine / ".exemple.update-recent"
        recent.mkdir()
        etranger = self.racine / ".autre.backup-x"
        etranger.mkdir()
        self.vieillir(etranger)
        self.assertEqual(sorted(mi.nettoyer_transactions_anciennes(disp)), sorted(anciens))
        self.assertTrue(recent.exists())           # trop récent : peut-être en cours
        self.assertTrue(etranger.exists())         # une autre application
        self.assertTrue(dossier.exists())

    def test_jamais_si_l_installation_a_disparu(self):
        # Coupure entre les deux déplacements : la sauvegarde est la seule copie.
        dossier, exe = self.installation()
        disp = self.disposition(dossier, exe)
        sauvegarde = self.racine / ".exemple.backup-b"
        sauvegarde.mkdir()
        self.vieillir(sauvegarde)
        shutil.rmtree(dossier)
        self.assertEqual(mi.nettoyer_transactions_anciennes(disp), [])
        self.assertTrue(sauvegarde.exists())

    def test_rien_pendant_une_mise_a_jour_en_cours(self):
        dossier, exe = self.installation()
        disp = self.disposition(dossier, exe)
        reste = self.racine / ".exemple.update-a"
        reste.mkdir()
        self.vieillir(reste)
        with atomique.verrou_inter_processus(mi.chemin_verrou(disp), delai_s=0):
            self.assertEqual(mi.nettoyer_transactions_anciennes(disp), [])
        self.assertTrue(reste.exists())
        self.assertEqual(mi.nettoyer_transactions_anciennes(disp), [".exemple.update-a"])


def zip_bundle(version: str, *, avec_donnee=False, sans_internal=False) -> bytes:
    tampon = io.BytesIO()
    with zipfile.ZipFile(tampon, "w") as z:
        programme = zipfile.ZipInfo("exemple/exemple")
        programme.create_system = 3
        programme.external_attr = (stat.S_IFREG | 0o755) << 16   # exécutable sous Linux et macOS
        z.writestr(programme, f"{version}".encode())
        if not sans_internal:
            z.writestr("exemple/_internal/lib.dat", b"lib")
        if avec_donnee:
            z.writestr("exemple/config.json", b"{}")
    return tampon.getvalue()


class Preparation(Base):
    def info(self, donnees: bytes, version="9.0.0", nom="exemple-linux-x86_64.zip"):
        return {"version": version, "assets": [{
            "name": nom, "state": "uploaded", "size": len(donnees),
            "digest": "sha256:" + hashlib.sha256(donnees).hexdigest(),
            "browser_download_url": f"https://github.com/{DEPOT}/releases/download/v{version}/{nom}"}]}

    def preparer(self, donnees, **options):
        dossier, exe = self.installation()
        disp = mi.disposition(APP, asset_name="exemple-linux-x86_64.zip", archive_kind="zip",
                              racine_attendue="exemple", executable=exe, systeme="Linux",
                              fige=True)
        info = self.info(donnees)
        url = info["assets"][0]["browser_download_url"]
        self.dossier = dossier
        return mi.preparer(APP, info, DEPOT, disp, auto_test=False,
                           ouvrir=lambda *a, **k: Reponse(donnees, url), **options)

    def test_prepare_sans_toucher_a_l_installation(self):
        prep = self.preparer(zip_bundle("9.0.0"))
        try:
            self.assertEqual((self.dossier / "exemple").read_bytes(), b"x")
            self.assertEqual((prep.payload_root / "exemple").read_bytes(), b"9.0.0")
            self.assertEqual(prep.version, "9.0.0")
            self.assertTrue(prep.staging_root.name.startswith(".exemple.update-"))
            self.assertFalse(prep.backup_root.exists() or prep.failed_root.exists())
        finally:
            mi.nettoyer(prep)
        self.assertFalse(prep.staging_root.exists())

    def test_donnee_modifiable_dans_le_bundle_refusee_et_staging_nettoye(self):
        with self.assertRaises(maj_archive.ErreurMiseAJour) as c:
            self.preparer(zip_bundle("9.0.0", avec_donnee=True))
        self.assertEqual(c.exception.code, "invalid_payload")
        self.assertEqual([n for n in os.listdir(self.racine) if n.startswith(".exemple.update-")], [])

    def test_internal_absent_refuse(self):
        with self.assertRaises(maj_archive.ErreurMiseAJour) as c:
            self.preparer(zip_bundle("9.0.0", sans_internal=True))
        self.assertEqual(c.exception.code, "invalid_payload")

    def test_archive_corrompue_ou_empreinte_fausse(self):
        donnees = zip_bundle("9.0.0")
        dossier, exe = self.installation()
        disp = self.disposition(dossier, exe)
        disp = mi.Disposition(**{**disp.__dict__, "asset_name": "exemple-linux-x86_64.zip",
                                 "archive_kind": "zip"})
        info = self.info(donnees)
        info["assets"][0]["digest"] = "sha256:" + "0" * 64
        url = info["assets"][0]["browser_download_url"]
        with self.assertRaises(maj_archive.ErreurMiseAJour) as c:
            mi.preparer(APP, info, DEPOT, disp, auto_test=False,
                        ouvrir=lambda *a, **k: Reponse(donnees, url))
        self.assertEqual(c.exception.categorie, "integrity_failed")
        self.assertEqual([n for n in os.listdir(self.racine) if n.startswith(".exemple.update-")], [])

    def test_fichier_de_release_absent(self):
        dossier, exe = self.installation()
        disp = self.disposition(dossier, exe)
        with self.assertRaises(maj_archive.ErreurMiseAJour) as c:
            mi.preparer(APP, {"version": "9", "assets": []}, DEPOT, disp, auto_test=False)
        self.assertEqual(c.exception.code, "asset_absent")

    def test_version_absente(self):
        dossier, exe = self.installation()
        disp = mi.Disposition(**{**self.disposition(dossier, exe).__dict__,
                                 "asset_name": "exemple-linux-x86_64.zip", "archive_kind": "zip"})
        info = self.info(zip_bundle("9"))
        info["version"] = ""
        with self.assertRaises(maj_archive.ErreurMiseAJour) as c:
            mi.preparer(APP, info, DEPOT, disp, auto_test=False)
        self.assertEqual(c.exception.code, "version_absente")

    def test_valider_exige_un_assistant_pret(self):
        prep = self.preparer(zip_bundle("9.0.0"))
        try:
            with self.assertRaises(maj_archive.ErreurMiseAJour) as c:
                mi.valider(prep, ecrire=lambda *_: None)
            self.assertEqual(c.exception.code, "helper_failed")
        finally:
            mi.nettoyer(prep)

    def test_chemins_de_transaction_controles(self):
        prep = self.preparer(zip_bundle("9.0.0"))
        try:
            ailleurs = mi.Preparation(**{**prep.__dict__, "staging_root": self.racine / "ailleurs"})
            with self.assertRaises(maj_archive.ErreurMiseAJour):
                mi.lancer(APP, ailleurs, ecrire=lambda *_: None)
            deja = mi.Preparation(**{**prep.__dict__, "backup_root": self.dossier})
            with self.assertRaises(maj_archive.ErreurMiseAJour):
                mi.lancer(APP, deja, ecrire=lambda *_: None)
        finally:
            mi.nettoyer(prep)

    def test_nom_de_donnee_avec_le_separateur_refuse(self):
        prep = self.preparer(zip_bundle("9.0.0"))
        try:
            app = mi.Application("exemple", donnees_preservees=("a|b",))
            with self.assertRaises(maj_archive.ErreurMiseAJour) as c:
                mi.lancer(app, prep, ecrire=lambda *_: None)
            self.assertEqual(c.exception.code, "helper_failed")
        finally:
            mi.nettoyer(prep)

    def test_argument_de_relance_avec_tabulation_ou_fin_de_ligne_refuse(self):
        prep = self.preparer(zip_bundle("9.0.0"))
        try:
            for mauvais in ("a\tb", "a\nb", "a\rb"):
                with self.subTest(argument=repr(mauvais)), \
                        self.assertRaises(maj_archive.ErreurMiseAJour) as c:
                    mi.lancer(APP, prep, ecrire=lambda *_: None, verbes=[["start", mauvais]])
                self.assertEqual(c.exception.code, "helper_failed")
        finally:
            mi.nettoyer(prep)

    def test_annuler_pose_le_marqueur(self):
        prep = self.preparer(zip_bundle("9.0.0"))
        try:
            mi.annuler(prep)
            self.assertTrue((prep.staging_root / "helper.abort").exists())
        finally:
            mi.nettoyer(prep)


# ----------------------------------------------------- l'assistant, pour de vrai

SCRIPT_PARENT = r'''
import json, sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from nico579_commons import maj_install as mi
d = json.loads(sys.argv[2])
disp = mi.Disposition(system=d["system"], machine="x86_64", asset_name="a", archive_kind="zip",
                      expected_root="exemple", install_root=Path(d["install"]),
                      data_relative=Path("."), executable_relative=Path(d["exe"]))
prep = mi.Preparation(version="9.9.9", token=d["token"], disposition=disp,
                      staging_root=Path(d["staging"]), payload_root=Path(d["payload"]),
                      backup_root=Path(d["backup"]), failed_root=Path(d["failed"]))
app = mi.Application("exemple", donnees_preservees=("config.json", "state"),
                     verbes_relance=(("--ouvrir",), ("watch", "--loop", "60")),
                     fenetre="Minimized")
mi.lancer(app, prep, pids=d.get("pids"))
mi.valider(prep)
'''


def faux_programme(dossier: Path, version: str, *, meurt_aussitot: bool) -> str:
    """Écrit un faux exécutable (script) qui note son démarrage, et rend son
    nom relatif. Il tourne ~10 s s'il ne « meurt aussitôt »."""
    if WINDOWS:
        nom = "app.cmd"
        corps = f"@echo off\r\necho {version} %* > \"%~dp0demarre-{version}-%1.txt\"\r\n"
        if not meurt_aussitot:
            corps += "ping -n 10 127.0.0.1 >nul\r\n"
        (dossier / nom).write_text(corps)
    else:
        nom = "app"
        corps = f"#!/bin/sh\necho \"{version} $*\" > \"$(dirname \"$0\")/demarre-{version}-$1.txt\"\n"
        # Son cgroup, pour vérifier qu'il n'est pas resté dans l'unité de l'assistant.
        corps += f"cat /proc/self/cgroup > \"$(dirname \"$0\")/cgroup-{version}-$1.txt\" 2>/dev/null\n"
        if not meurt_aussitot:
            corps += "sleep 10\n"
        (dossier / nom).write_text(corps)
        (dossier / nom).chmod((dossier / nom).stat().st_mode | stat.S_IXUSR)
    return nom


class AssistantReel(Base):
    def lancer_scenario(self, *, nouvelle_meurt: bool, pids=None):
        install = self.racine / "exemple"
        install.mkdir()
        exe = faux_programme(install, "ancienne", meurt_aussitot=False)
        (install / "_internal").mkdir()
        (install / "config.json").write_text('{"reglage": 1}')
        (install / "state").mkdir()
        (install / "state" / "etat.json").write_text("[1]")
        staging = self.racine / ".exemple.update-abc"
        payload = staging / "extracted" / "exemple"
        payload.mkdir(parents=True)
        faux_programme(payload, "nouvelle", meurt_aussitot=nouvelle_meurt)
        donnees = {"system": "Windows" if WINDOWS else "Linux", "install": str(install),
                   "exe": exe, "staging": str(staging), "payload": str(payload),
                   "backup": str(self.racine / ".exemple.backup-t0k3n"),
                   "failed": str(self.racine / ".exemple.failed-t0k3n"), "pids": pids,
                   # Un jeton par scénario : sous systemd (runner Linux), l'assistant tourne
                   # dans une unité nommée d'après lui, et deux essais rapprochés au même
                   # nom faisaient refuser le second par systemd-run.
                   "token": uuid.uuid4().hex}
        parent = subprocess.run([sys.executable, "-c", SCRIPT_PARENT, str(SRC), json.dumps(donnees)],
                                capture_output=True, text=True, timeout=90)
        self.assertEqual(parent.returncode, 0, parent.stdout + parent.stderr)
        return install, staging

    def attendre(self, condition, delai_s=90):
        fin = time.monotonic() + delai_s
        while time.monotonic() < fin:
            if condition():
                return True
            time.sleep(0.5)
        return False

    def test_mise_a_jour_reussie(self):
        install, staging = self.lancer_scenario(nouvelle_meurt=False)
        # Le faux programme de la nouvelle version a le même nom que l'ancien :
        # le contenu de « exemple/ » est donc celui du bundle de la nouvelle.
        self.assertTrue(self.attendre(lambda: (install / "demarre-nouvelle---ouvrir.txt").exists()
                                      and (install / "demarre-nouvelle-watch.txt").exists()),
                        "la nouvelle version n'a pas été relancée (deux processus attendus)")
        self.assertTrue(self.attendre(lambda: not staging.exists()),
                        "l'assistant n'a pas nettoyé son dossier")
        self.assertFalse((self.racine / ".exemple.backup-t0k3n").exists())
        # Les données à conserver ont suivi, copiées de l'ancienne installation.
        self.assertEqual((install / "config.json").read_text(), '{"reglage": 1}')
        self.assertEqual((install / "state" / "etat.json").read_text(), "[1]")
        # Relancée une fois par processus demandé, chacun avec ses arguments.
        self.assertIn("--ouvrir", (install / "demarre-nouvelle---ouvrir.txt").read_text())
        self.assertIn("watch --loop 60", (install / "demarre-nouvelle-watch.txt").read_text())
        self.assertEqual([p.name for p in install.glob("demarre-ancienne*")], [])

    @unittest.skipUnless(sys.platform.startswith("linux"), "cgroups systemd : Linux seul")
    def test_relance_dans_une_portee_a_soi(self):
        # blink2video #164 : relancée par un simple « & », l'application restait
        # dans le cgroup de l'unité transitoire de l'assistant (<app>-update-…),
        # et systemd la tuait à la fin de celle-ci. Là où systemd-run --user
        # répond, elle doit naître dans sa propre portée.
        essai = subprocess.run(["systemd-run", "--user", "--scope", "--quiet", "--", "true"],
                               capture_output=True, timeout=30, check=False) \
            if shutil.which("systemd-run") else None
        if essai is None or essai.returncode != 0:
            self.skipTest("systemd-run --user --scope indisponible")
        install, _ = self.lancer_scenario(nouvelle_meurt=False)
        cgroup = install / "cgroup-nouvelle---ouvrir.txt"
        self.assertTrue(self.attendre(lambda: cgroup.exists() and cgroup.stat().st_size > 0))
        chemin = cgroup.read_text().strip().splitlines()[-1]
        self.assertTrue(chemin.endswith(".scope"), chemin)
        self.assertNotIn("-update-", chemin)

    def test_nouvelle_version_qui_meurt_remet_l_ancienne(self):
        install, staging = self.lancer_scenario(nouvelle_meurt=True)
        self.assertTrue(self.attendre(lambda: (install / "demarre-ancienne---ouvrir.txt").exists()
                                      and (install / "demarre-ancienne-watch.txt").exists()),
                        "l'ancienne version n'a pas été relancée après l'échec (deux processus)")
        self.assertTrue(self.attendre(lambda: any(
            p.name.startswith(".exemple.failed-") for p in self.racine.iterdir())))
        # L'ancienne installation est intacte, avec ses données.
        self.assertEqual((install / "config.json").read_text(), '{"reglage": 1}')
        self.assertTrue((install / "_internal").is_dir())
        journal = (staging / "update-helper.log")
        self.assertTrue(self.attendre(journal.exists))
        self.assertIn("restart failed" if WINDOWS else "new version did not stay running",
                      journal.read_text(encoding="utf-8", errors="replace"))

    def test_l_echange_attend_la_fin_de_chaque_processus(self):
        # blink2video tourne en plusieurs processus : l'assistant doit attendre la fin
        # de chacun, pas seulement de celui qui a lancé la mise à jour.
        autre = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(12)"])
        self.addCleanup(autre.kill)
        debut = time.monotonic()
        install, staging = self.lancer_scenario(nouvelle_meurt=False, pids=[autre.pid])
        # Le parent a fini, l'autre processus vit encore : rien n'est échangé.
        time.sleep(max(0.0, 6 - (time.monotonic() - debut)))
        self.assertIsNone(autre.poll(), "le processus témoin devait encore tourner")
        self.assertFalse((install / "demarre-nouvelle---ouvrir.txt").exists(),
                         "l'assistant a échangé sans attendre l'autre processus")
        self.assertTrue((staging / "extracted" / "exemple").exists())
        autre.wait(30)
        self.assertTrue(self.attendre(lambda: (install / "demarre-nouvelle---ouvrir.txt").exists()),
                        "la nouvelle version n'a pas été relancée après la fin de l'autre processus")


SCRIPT_PARENT_VERBES = r'''
import json, sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from nico579_commons import maj_install as mi
d = json.loads(sys.argv[2])
disp = mi.Disposition(system=d["system"], machine="x86_64", asset_name="a", archive_kind="zip",
                      expected_root="exemple", install_root=Path(d["install"]),
                      data_relative=Path("."), executable_relative=Path(d["exe"]))
prep = mi.Preparation(version="9.9.9", token=d["token"], disposition=disp,
                      staging_root=Path(d["staging"]), payload_root=Path(d["payload"]),
                      backup_root=Path(d["backup"]), failed_root=Path(d["failed"]))
mi.lancer(mi.Application("exemple"), prep, verbes=d["verbes"], ecrire=lambda *_: None)
mi.valider(prep)
'''

# Note la liste exacte de ses arguments, un fichier par processus, puis vit assez
# longtemps pour que l'assistant le juge bien démarré (il vérifie après 5 s).
NOTE_ARGUMENTS = r'''
import json, os, sys, time
from pathlib import Path
Path(__file__).with_name("argv-%d.json" % os.getpid()).write_text(
    json.dumps(sys.argv[1:]), encoding="utf-8")
time.sleep(12)
'''


def programme_qui_note(dossier: Path) -> str:
    if WINDOWS:
        (dossier / "note.py").write_text(NOTE_ARGUMENTS, encoding="utf-8")
        (dossier / "app.cmd").write_text(f'@"{sys.executable}" "%~dp0note.py" %*\r\n',
                                         encoding="utf-8")
        return "app.cmd"
    exe = dossier / "app"
    exe.write_text(f"#!{sys.executable}\n{NOTE_ARGUMENTS}", encoding="utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    return "app"


class ArgumentsDeRelance(Base):
    """Chaque processus relancé retrouve ses arguments à l'identique.

    Le 2026-10-17, les deux assistants perdaient un argument vide : relancé par
    0.5.0, blink2video voyait « --trusted-host "" watch » devenir « --trusted-host
    watch », et perdait sa relève. Le faux programme d'AssistantReel ne note que
    ses arguments recollés, où un vide ne se voit pas : celui-ci note la liste."""

    LIGNES = [
        ["serve", "--trusted-host", "", "watch", "--loop", "10"],
        ["", "a b", 'gui"llemet', "C:\\dossier avec espace\\", "fin\\", "é", "*", ""],
    ]

    def test_chaque_argument_revient_a_l_identique(self):
        install = self.racine / "exemple"
        install.mkdir()
        exe = programme_qui_note(install)
        staging = self.racine / ".exemple.update-abc"
        payload = staging / "extracted" / "exemple"
        payload.mkdir(parents=True)
        programme_qui_note(payload)
        donnees = {"system": "Windows" if WINDOWS else "Linux", "install": str(install),
                   "exe": exe, "verbes": self.LIGNES, "staging": str(staging),
                   "payload": str(payload), "backup": str(self.racine / ".exemple.backup-t0k3n"),
                   "failed": str(self.racine / ".exemple.failed-t0k3n"),
                   "token": uuid.uuid4().hex}
        parent = subprocess.run(
            [sys.executable, "-c", SCRIPT_PARENT_VERBES, str(SRC), json.dumps(donnees)],
            capture_output=True, text=True, timeout=90)
        self.assertEqual(parent.returncode, 0, parent.stdout + parent.stderr)
        fin = time.monotonic() + 90
        while len(list(install.glob("argv-*.json"))) < len(self.LIGNES) and time.monotonic() < fin:
            time.sleep(0.5)
        recus = sorted(json.loads(note.read_text(encoding="utf-8"))
                       for note in install.glob("argv-*.json"))
        self.assertEqual(recus, sorted(self.LIGNES))
        # Laisser l'assistant conclure (il range son dossier) avant le ménage.
        while staging.exists() and time.monotonic() < fin:
            time.sleep(0.5)


class FauxVerificateur:
    page_des_releases = "https://github.com/nico579/exemple/releases/latest"

    version_locale = "1.0.0"

    def __init__(self, info, repond=True):
        self.info = info
        self.verifications = 0
        self.repond = repond
        self.verifie_a = None

    def verifier(self):
        self.verifications += 1
        if self.repond:
            self.verifie_a = 1_700_000_000.0
        return self.repond

    def disponible(self):
        return self.info


class BaseInstallateur(Base):
    """preparer, lancer et valider remplacés : pas de réseau, pas d'assistant."""

    def setUp(self):
        super().setUp()
        from unittest import mock
        self.mock = mock
        self.dossier, self.exe = self.installation()
        self.staging = self.racine / ".exemple.update-x"
        self.staging.mkdir()
        self.prep = mi.Preparation(
            version="9.0.0", token="t", disposition=self.disposition(self.dossier, self.exe),
            staging_root=self.staging, payload_root=self.staging / "p",
            backup_root=self.racine / ".exemple.backup-t", failed_root=self.racine / ".exemple.failed-t")
        self.appels = []
        self.messages = []
        self.quitte = []

    def installateur(self, info="defaut", construire=None, **options):
        if info == "defaut":
            info = {"version": "9.0.0", "assets": []}
        installateur = mi.Installateur(
            APP, DEPOT, FauxVerificateur(info),
            construire or (lambda: self.disposition(self.dossier, self.exe)),
            quitter=lambda: self.quitte.append(True), ecrire=self.messages.append, **options)
        # Le verrou tenu après le feu vert l'est jusqu'à la fin du processus : ici, on le
        # rend à la fin du test, sinon Windows refuserait d'effacer le dossier temporaire.
        self.addCleanup(lambda: installateur._verrou_maj and installateur._verrou_maj.close())
        return installateur

    def verrou_libre(self):
        try:
            with atomique.verrou_inter_processus(
                    mi.chemin_verrou(self.disposition(self.dossier, self.exe)), delai_s=0):
                return True
        except TimeoutError:
            return False

    def patches(self, **remplacements):
        defaut = {
            "preparer": lambda *a, **k: (self.appels.append("preparer"), self.prep)[1],
            "lancer": lambda *a, **k: self.appels.append("lancer"),
            "valider": lambda *a, **k: self.appels.append("valider"),
            "annuler": lambda *a, **k: self.appels.append("annuler"),
            "nettoyer": lambda *a, **k: self.appels.append("nettoyer"),
        }
        defaut.update(remplacements)
        pile = [self.mock.patch.object(mi, nom, fonction) for nom, fonction in defaut.items()]
        for patch in pile:
            patch.start()
            self.addCleanup(patch.stop)

    def lancer_et_attendre(self, installateur):
        self.assertTrue(installateur.demarrer())
        installateur.attendre(10)
        return installateur.etat()

class InstallateurTests(BaseInstallateur):
    """L'orchestration : l'enchaînement, l'état et le nettoyage."""

    def test_enchainement_complet_puis_arret(self):
        self.patches()
        installateur = self.installateur()
        etat = self.lancer_et_attendre(installateur)
        self.assertEqual(self.appels, ["preparer", "lancer", "valider"])
        self.assertEqual(self.quitte, [True])
        self.assertEqual(etat["etat"], "redemarrage")
        self.assertEqual(etat["version"], "9.0.0")
        self.assertEqual(installateur.verificateur.verifications, 1)

    def test_les_verbes_a_relancer_sont_pris_a_l_instant_de_la_mise_a_jour(self):
        vus = []
        etat = {"verbes": [["start"]]}
        self.patches(lancer=lambda app, prep, **options: vus.append(options.get("verbes")))
        installateur = mi.Installateur(
            APP, DEPOT, FauxVerificateur({"version": "9.0.0", "assets": []}),
            lambda: self.disposition(self.dossier, self.exe), quitter=lambda: None,
            ecrire=self.messages.append, verbes_relance=lambda: etat["verbes"])
        etat["verbes"] = [["start"], ["watch", "--loop"]]       # ce qui tourne maintenant
        self.lancer_et_attendre(installateur)
        self.assertEqual(vus, [[["start"], ["watch", "--loop"]]])

    def test_sans_verbes_l_installateur_laisse_l_application_decider(self):
        vus = []
        self.patches(lancer=lambda app, prep, **options: vus.append(options.get("verbes", "absent")))
        self.lancer_et_attendre(self.installateur())
        self.assertEqual(vus, [None])

    def test_deja_en_cours_refuse_un_second_demarrage(self):
        import threading
        porte = threading.Event()

        def bloque(*a, **k):
            porte.wait(5)
            return self.prep

        self.patches(preparer=bloque)
        installateur = self.installateur()
        self.assertTrue(installateur.demarrer())
        self.assertFalse(installateur.demarrer())
        self.assertEqual(installateur.etat()["etat"], "telechargement")
        porte.set()
        installateur.attendre(10)
        self.assertEqual(installateur.etat()["etat"], "redemarrage")

    def test_la_progression_est_visible_dans_l_etat(self):
        def prepare(app, info, depot, disp, **options):
            options["progression"](5, 10)
            self.vu = installateur.etat()
            return self.prep

        self.patches(preparer=prepare)
        installateur = self.installateur()
        self.lancer_et_attendre(installateur)
        self.assertEqual((self.vu["etat"], self.vu["recu"], self.vu["total"]),
                         ("telechargement", 5, 10))

    def test_rien_a_installer_n_est_pas_une_erreur(self):
        # Déjà à jour : un bouton « Installer » resté affiché d'avant un redémarrage. Le
        # bandeau affichait « Fichier de release absent ou en double : release ».
        self.patches()
        etat = self.lancer_et_attendre(self.installateur(info=None))
        self.assertEqual(etat["etat"], "inactif")
        self.assertIsNone(etat["erreur"])
        self.assertEqual(self.appels, [])
        self.assertEqual(self.quitte, [])

    def test_installation_non_remplacable(self):
        self.patches()

        def refuse():
            raise maj_archive.ErreurMiseAJour("source_mode")

        etat = self.lancer_et_attendre(self.installateur(construire=refuse))
        self.assertEqual((etat["etat"], etat["erreur"]["code"]), ("erreur", "source_mode"))
        self.assertIn("sources", etat["erreur"]["message"]["fr"])
        self.assertIn("sources", etat["erreur"]["message"]["en"])

    def test_echec_de_preparation_ne_quitte_pas(self):
        def echoue(*a, **k):
            raise maj_archive.ErreurMiseAJour("archive_empreinte_incorrecte", obtenue="a", sha256="b")

        self.patches(preparer=echoue)
        etat = self.lancer_et_attendre(self.installateur())
        self.assertEqual(etat["erreur"]["categorie"], "integrity_failed")
        self.assertEqual(self.quitte, [])
        self.assertEqual(self.appels, [])        # rien n'avait été préparé : rien à nettoyer

    def test_echec_de_l_assistant_nettoie_et_ne_quitte_pas(self):
        def echoue(*a, **k):
            raise maj_archive.ErreurMiseAJour("helper_failed", detail="pas prêt")

        self.patches(lancer=echoue)
        etat = self.lancer_et_attendre(self.installateur())
        self.assertEqual(etat["erreur"]["code"], "helper_failed")
        self.assertEqual(self.appels, ["preparer", "annuler", "nettoyer"])
        self.assertEqual(self.quitte, [])

    def test_echec_du_feu_vert_annule(self):
        def echoue(*a, **k):
            raise maj_archive.ErreurMiseAJour("helper_failed", detail="pas d'accusé")

        self.patches(valider=echoue)
        etat = self.lancer_et_attendre(self.installateur())
        self.assertEqual(etat["etat"], "erreur")
        self.assertEqual(self.appels, ["preparer", "lancer", "annuler", "nettoyer"])
        self.assertEqual(self.quitte, [])

    def test_exception_inattendue_devient_prepare_failed(self):
        def casse(*a, **k):
            raise RuntimeError("boum")

        self.patches(preparer=casse)
        etat = self.lancer_et_attendre(self.installateur())
        self.assertEqual(etat["erreur"]["code"], "prepare_failed")
        self.assertEqual(etat["erreur"]["message"]["fr"], "boum")

    def test_on_peut_reessayer_apres_une_erreur(self):
        essais = []

        def prepare_casse_une_fois(app, info, depot, disp, **options):
            essais.append(info["version"])
            if len(essais) == 1:
                raise RuntimeError("coupure réseau")
            return self.prep

        self.patches(preparer=prepare_casse_une_fois)
        installateur = self.installateur()
        self.assertEqual(self.lancer_et_attendre(installateur)["etat"], "erreur")
        etat = self.lancer_et_attendre(installateur)
        self.assertEqual(etat["etat"], "redemarrage")
        self.assertIsNone(etat["erreur"])

    def test_possible(self):
        self.patches()
        self.assertEqual(self.installateur().possible(), (True, ""))
        self.assertEqual(self.installateur(construire=lambda: mi.disposition(
            APP, asset_name="a", archive_kind="zip", racine_attendue="a", fige=False)).possible(),
            (False, "source_mode"))


class InstallateurRobuste(BaseInstallateur):
    """Verrou entre processus, droits du dossier parent, processus multiples, ménage."""

    def test_une_seconde_mise_a_jour_simultanee_est_refusee(self):
        self.patches()
        with atomique.verrou_inter_processus(
                mi.chemin_verrou(self.disposition(self.dossier, self.exe)), delai_s=0):
            etat = self.lancer_et_attendre(self.installateur())
        self.assertEqual(etat["erreur"]["code"], "installation_en_cours")
        self.assertEqual(self.appels, [])
        self.assertEqual(self.quitte, [])

    def test_le_verrou_reste_tenu_apres_le_feu_vert_et_rendu_apres_un_echec(self):
        self.patches()
        self.assertEqual(self.lancer_et_attendre(self.installateur())["etat"], "redemarrage")
        self.assertFalse(self.verrou_libre())      # jusqu'à la fin du processus
        self.dossier, self.exe = self.installation(nom="autre")

        def casse(*a, **k):
            raise maj_archive.ErreurMiseAJour("prepare_failed", detail="boum")

        self.patches(preparer=casse)
        self.assertEqual(self.lancer_et_attendre(self.installateur())["etat"], "erreur")
        self.assertTrue(self.verrou_libre())

    def test_dossier_parent_protege_refuse_avant_tout_telechargement(self):
        self.patches()
        with mock.patch.object(mi, "parent_inscriptible", return_value=False):
            etat = self.lancer_et_attendre(self.installateur())
        self.assertEqual(etat["erreur"]["code"], "parent_protege")
        self.assertIn("protégé", etat["erreur"]["message"]["fr"])
        self.assertEqual(self.appels, [])

    def test_les_processus_a_attendre_sont_passes_a_l_assistant(self):
        vus = {}
        self.patches(lancer=lambda *a, **k: vus.update(k))
        self.lancer_et_attendre(self.installateur(pids_a_attendre=lambda: [111, 222]))
        self.assertEqual(vus["pids"], [111, 222])

    def test_la_mise_a_jour_efface_les_restes_anciens(self):
        reste = self.racine / ".exemple.failed-ancien"
        reste.mkdir()
        vieux = time.time() - 7200
        os.utime(reste, (vieux, vieux))
        self.patches()
        self.lancer_et_attendre(self.installateur())
        self.assertFalse(reste.exists())
        self.assertTrue(self.staging.exists())     # la préparation en cours, récente
        self.assertTrue(any("restes" in m for m in self.messages))

    def test_nettoyer_restes_au_demarrage_ne_leve_jamais(self):
        def casse():
            raise maj_archive.ErreurMiseAJour("source_mode")
        self.assertEqual(self.installateur(construire=casse).nettoyer_restes(), [])


class PidsDeLAssistant(Base):
    def test_pid_invalide_refuse(self):
        dossier, exe = self.installation()
        staging = self.racine / ".exemple.update-x"
        (staging / "p").mkdir(parents=True)
        prep = mi.Preparation(version="9", token="t", disposition=self.disposition(dossier, exe),
                              staging_root=staging, payload_root=staging / "p",
                              backup_root=self.racine / ".exemple.backup-t",
                              failed_root=self.racine / ".exemple.failed-t")
        for pids in (["abc"], [0], [-5]):
            with self.assertRaises(maj_archive.ErreurMiseAJour, msg=str(pids)) as ctx:
                mi.lancer(APP, prep, pids=pids)
            self.assertEqual(ctx.exception.code, "helper_failed")


class VerbesDeRelance(Base):
    def test_processus_a_relancer(self):
        un = mi.Application("a", arguments_relance=("--port", "9000"))
        plusieurs = mi.Application("a", verbes_relance=(("start",), ("watch", "--loop")))
        self.assertEqual(mi.processus_a_relancer(un), [["--port", "9000"]])
        self.assertEqual(mi.processus_a_relancer(plusieurs), [["start"], ["watch", "--loop"]])
        # Ce qui tourne à l'instant de la mise à jour l'emporte sur la déclaration.
        self.assertEqual(mi.processus_a_relancer(plusieurs, [["serve", 8080]]), [["serve", "8080"]])
        self.assertEqual(mi.processus_a_relancer(plusieurs, []), [])
        self.assertEqual(mi.processus_a_relancer(mi.Application("a")), [[]])

    def test_relancer_verbes_un_processus_par_entree(self):
        lances = []
        mi_commandes = mi.relancer_verbes(
            Path("/opt/app/exemple"), [["start"], ["watch", "--loop", "60"]],
            demarrer=lambda commande, **options: lances.append((commande, options)),
            cwd=Path("/opt/app"), env={"X": "1"})
        self.assertEqual(mi_commandes, [["/opt/app/exemple".replace("/", os.sep), "start"],
                                        ["/opt/app/exemple".replace("/", os.sep), "watch", "--loop", "60"]])
        self.assertEqual([c for c, _ in lances], mi_commandes)
        for _, options in lances:
            self.assertEqual(options["env"], {"X": "1"})
            self.assertEqual(options["stdin"], subprocess.DEVNULL)

    def test_relancer_verbes_sans_verbe_relance_la_valeur_par_defaut(self):
        lances = []
        mi.relancer_verbes(Path("/x/exemple"), [], par_defaut=("start",),
                           demarrer=lambda commande, **options: lances.append(commande))
        self.assertEqual([c[1:] for c in lances], [["start"]])

    def test_relancer_verbes_sans_demarreur_detache_vraiment(self):
        # Un vrai processus (python qui écrit son argument), détaché.
        programme = self.racine / "ecrit.py"
        programme.write_text("import sys; open(sys.argv[1] + '.' + sys.argv[2], 'w').write(sys.argv[2])")
        sortie = self.racine / "sortie"
        with warnings.catch_warnings():
            # Détachés exprès : personne n'attend ces processus.
            warnings.simplefilter("ignore", ResourceWarning)
            mi.relancer_verbes(Path(sys.executable), [[str(programme), str(sortie), "un"],
                                                      [str(programme), str(sortie), "deux"]])
        fin = time.monotonic() + 30
        while time.monotonic() < fin and not (
                (self.racine / "sortie.un").exists() and (self.racine / "sortie.deux").exists()):
            time.sleep(0.2)
        self.assertEqual((self.racine / "sortie.un").read_text(), "un")
        self.assertEqual((self.racine / "sortie.deux").read_text(), "deux")

    def test_le_fichier_de_relance_porte_un_processus_par_ligne(self):
        prep_dossier = self.racine / "prep"
        prep_dossier.mkdir()
        fichier = mi._ecrire_relance(prep_dossier, [["start"], ["watch", "--loop", "60"]])
        octets = fichier.read_bytes()
        # Fins de ligne « \n » seules, même sous Windows (l'assistant les lit telles quelles).
        self.assertNotIn(b"\r", octets)
        lignes = octets.decode("utf-8").split("\n")
        self.assertEqual(lignes[-1], "")
        self.assertEqual([l.split("\t") for l in lignes[:-1]], [["start"], ["watch", "--loop", "60"]])


class ArchiveStandard(unittest.TestCase):
    def test_convention_de_gpxsolar_et_lidar2map(self):
        cas = (("Windows", "AMD64", ("a-windows-x86_64.zip", "zip", "a-windows-x86_64")),
               ("Linux", "x86_64", ("a-linux-x86_64.tar.gz", "tar", "a-linux-x86_64")),
               ("Darwin", "arm64", ("a-macos-arm64.zip", "zip", "A.app")),
               ("Darwin", "x86_64", ("a-macos-x86_64.zip", "zip", "A.app")))
        for systeme, machine, attendu in cas:
            with self.subTest(systeme=systeme, machine=machine):
                self.assertEqual(mi.archive_standard("a", racine_macos="A.app", systeme=systeme,
                                                     machine=machine), attendu)

    def test_systemes_non_publies_refuses(self):
        for systeme, machine in (("Linux", "aarch64"), ("Windows", "arm64"), ("FreeBSD", "x86_64")):
            with self.subTest(systeme=systeme, machine=machine), \
                    self.assertRaises(maj_archive.ErreurMiseAJour) as c:
                mi.archive_standard("a", racine_macos="A.app", systeme=systeme, machine=machine)
            self.assertEqual(c.exception.code, "unsupported_target")


class RoutesBandeau(BaseInstallateur):
    """/api/maj et /api/maj-installer : ce que lit et déclenche le bandeau."""

    def routes(self, info="defaut", langue="fr", **options):
        self.patches(**options)
        installateur = self.installateur(info=info)
        get, post = mi.routes(installateur, lambda: langue)
        return installateur, get["maj"], post["maj-installer"]

    def test_version_disponible_et_possibilite(self):
        installateur, etat, _ = self.routes(info={"version": "9.1.0", "page": "https://x/r", "assets": []})
        d = etat()
        self.assertEqual((d["version"], d["page"], d["possible"], d["raison"]),
                         ("9.1.0", "https://x/r", True, ""))
        self.assertEqual(d["etat"]["etat"], "inactif")
        self.assertIn("{version}", d["libelles"]["disponible"])

    def test_rien_de_nouveau(self):
        _, etat, _ = self.routes(info=None)
        d = etat()
        self.assertIsNone(d["version"])
        self.assertEqual(d["etat"]["etat"], "inactif")

    def test_langue_de_l_application_et_repli_anglais(self):
        _, etat, _ = self.routes(langue="en")
        self.assertEqual(etat()["libelles"]["installer"], "Install")
        _, etat, _ = self.routes(langue="de")           # langue inconnue : anglais
        self.assertEqual(etat()["libelles"]["installer"], "Install")
        _, etat, _ = self.routes(langue="FR-ca")
        self.assertEqual(etat()["libelles"]["installer"], "Installer")

    def test_l_etat_donne_la_version_locale_et_la_derniere_verification(self):
        _, etat, _ = self.routes()
        d = etat()
        self.assertEqual(d["version_locale"], "1.0.0")
        self.assertIsNone(d["verifie_a"])                  # jamais vérifié
        for cle in ("reglages", "reglages_titre", "version", "verifier", "verification",
                    "a_jour", "echec_verification", "derniere_verification"):
            self.assertIn(cle, d["libelles"])

    def test_l_etat_donne_les_libelles_dans_toutes_les_langues(self):
        _, etat, _ = self.routes(langue="fr")
        d = etat()
        self.assertEqual(sorted(d["libelles_par_langue"]), ["en", "fr"])
        self.assertEqual(d["libelles_par_langue"]["en"]["reglages_titre"], "Settings")
        self.assertEqual(d["libelles_par_langue"]["fr"]["reglages_titre"], "Réglages")
        self.assertEqual(d["libelles"], d["libelles_par_langue"]["fr"])

    def test_verifier_maintenant_interroge_et_rend_l_etat(self):
        installateur, etat, _ = self.routes(info={"version": "9.1.0", "page": "https://x/r", "assets": []})
        get, post = mi.routes(installateur, lambda: "fr")
        d = post["maj-verifier"]({})
        self.assertTrue(d["ok"])
        self.assertEqual(installateur.verificateur.verifications, 1)
        self.assertEqual(d["version"], "9.1.0")
        self.assertEqual(d["verifie_a"], 1_700_000_000.0)

    def test_deux_clics_rapproches_ne_font_qu_une_question(self):
        installateur, _, _ = self.routes()
        get, post = mi.routes(installateur, lambda: "fr")
        post["maj-verifier"]({})
        post["maj-verifier"]({})
        post["maj-verifier"]({})
        self.assertEqual(installateur.verificateur.verifications, 1)

    def test_verification_impossible_est_annoncee_sans_erreur(self):
        self.patches()
        installateur = self.installateur(info=None)
        installateur.verificateur.repond = False
        get, post = mi.routes(installateur, lambda: "fr")
        d = post["maj-verifier"]({})
        self.assertFalse(d["ok"])
        self.assertIsNone(d["version"])

    def test_installer_demarre_et_l_etat_le_montre(self):
        installateur, etat, installer = self.routes()
        self.assertEqual(installer({}), {"ok": True})
        installateur.attendre(10)
        self.assertEqual(etat()["etat"]["etat"], "redemarrage")
        self.assertEqual(self.quitte, [True])

    def test_deuxieme_demande_pendant_l_installation(self):
        import threading
        porte = threading.Event()
        installateur, _, installer = self.routes(preparer=lambda *a, **k: (porte.wait(5), self.prep)[1])
        self.assertEqual(installer({}), {"ok": True})
        self.assertEqual(installer({}), {"ok": False})
        porte.set()
        installateur.attendre(10)

    def test_erreur_dans_la_langue_de_l_application(self):
        def echoue(*a, **k):
            raise maj_archive.ErreurMiseAJour("helper_failed", detail="pas prêt")

        installateur, etat, installer = self.routes(langue="en", lancer=echoue)
        installer({})
        installateur.attendre(10)
        d = etat()
        self.assertEqual(d["etat"]["etat"], "erreur")
        self.assertEqual(d["etat"]["erreur"]["message"], "The update helper failed: pas prêt")

    def test_installation_impossible_depuis_les_sources(self):
        self.patches()
        installateur = self.installateur(construire=lambda: mi.disposition(
            APP, asset_name="a", archive_kind="zip", racine_attendue="a", fige=False))
        get, _ = mi.routes(installateur)
        d = get["maj"]()
        self.assertEqual((d["possible"], d["raison"]), (False, "source_mode"))


if __name__ == "__main__":
    unittest.main()
