# -*- coding: utf-8 -*-
"""
PROGRAMME QUOTIDIEN « relais locaux » — publie en NON VÉRIFIÉ les offres d'emploi
locales qu'on trouve sur Google, pour que le site ne retombe jamais à « presque tout FNE ».

Sources (toutes lues depuis GitHub, jamais depuis le Mac) :
  1. louma-jobs.com        page listing (cartes data-href) + page détail pour l'employeur
  2. jobinfocamer.com      page listing (regex)
  3. offre-emploi.cm       flux RSS WordPress (3 pages)
  4. emploi.cm / emploi.ci / emploisenegal.com
                           via l'INDEX GOOGLE (API Serper) : ces sites refusent les robots
                           (Cloudflare, même sur leur flux RSS) ; on ne force rien, on lit
                           ce que Google a déjà indexé — exactement comme un humain qui cherche.
                           Une fois par jour, seulement si le secret SERPER_API_KEY existe.

Principes :
  - On s'identifie franchement : User-Agent « SwimpeBot/1.0 (+https://swimpe.com) ».
  - Dépôt par l'edge function `creer_offre` (verifie=false) : doublons refusés, offres écartées
    par l'admin jamais recréées. Côté site : badge « non vérifiée » + mise en garde.
  - SURVEILLANCE : chaque passage est inscrit dans le journal (edge `relais-journal`) ; si une
    source ne renvoie plus rien, le passage se termine EN ERREUR (rouge dans GitHub) et le
    bandeau « santé des offres » de l'admin l'affiche. Une source ne s'éteint plus en silence.
  - CONTRÔLE DU SITE : à chaque passage, la page publique d'une offre récente est ouverte ; si elle
    répond en erreur, le passage est rouge et le bandeau le dit.

  - AUTOMATIQUE SANS HORLOGE : GitHub lance ses passages planifiés avec des heures de retard, ou les saute.
    Le programme relit donc sa MÉMOIRE (edge `relais-journal`, action « etat ») et décide seul : un site
    lisible est relu au plus toutes les 5 h, la recherche Google payante (Serper) au plus une fois par
    20 h — quel que soit le nombre de lancements. On peut le lancer aussi souvent qu'on veut.
  - GRATUIT D'ABORD : les ALERTES GOOGLE (google.com/alerts, livraison « Flux RSS ») signalent les
    nouvelles annonces sans clé ni crédit. Leurs adresses sont rangées dans la table relais_config
    (jamais dans ce dépôt, qui est public).

Lancement : python3 swimpe_moteur/relais_locaux.py   (workflows « Relais locaux » et « moteur »).
No-op si SWIMPE_IMPORT_KEY est absent (exécution locale / tests).
"""
import datetime
import email.utils
import html as htmllib
import json
import os
import re
import sys
import time
import unicodedata
import urllib.parse
import xml.etree.ElementTree as ET

import requests
from bs4 import BeautifulSoup

BASE = os.environ.get("SWIMPE_USINE_URL")        # .../functions/v1/usine-fiches
CLE = os.environ.get("SWIMPE_IMPORT_KEY")
ANON = os.environ.get("SWIMPE_ANON_KEY")
SERPER = os.environ.get("SERPER_API_KEY")
DEBUG = bool(os.environ.get("RELAIS_DEBUG"))
FORCER_GOOGLE = bool(os.environ.get("RELAIS_GOOGLE"))
SONDE = bool(os.environ.get("RELAIS_SONDE"))                 # diagnostic Google, sans dépôt
RATTRAPAGE = bool(os.environ.get("RELAIS_RATTRAPAGE"))       # Google : toute la semaine écoulée, deux fois plus de pages
LIMITE = int(os.environ.get("RELAIS_LIMITE", "40") or 40)     # max offres par source et par passage
if RATTRAPAGE:
    LIMITE = max(LIMITE, 70)
TOUT_RELIRE = DEBUG or bool(os.environ.get("RELAIS_TOUT"))     # relire les sites gratuits même s'ils viennent de l'être
ESSAIS_URL = [u.strip() for u in (os.environ.get("RELAIS_ESSAI_URL") or "").split(",") if u.strip()]
DELAI_GRATUIT = 5      # heures minimum entre deux lectures réussies d'un site lisible
DELAI_ALERTES = 2      # heures minimum entre deux lectures d'un flux d'alertes Google (gratuit)
DELAI_SERPER = 20      # heures minimum entre deux recherches Google payantes pour un même site
ETAT = {}              # mémoire du programme : dernier passage de chaque source + réglages (voir charger_etat)

UA = {"User-Agent": "SwimpeBot/1.0 (+https://swimpe.com)", "Accept-Language": "fr,en;q=0.8"}
SITE = (os.environ.get("SWIMPE_SITE") or "https://app.swimpe.com").rstrip("/")
SOURCE_SITE = "Site Swimpe (page d'une offre)"
VALIDITE_DEFAUT = 21   # jours de validité quand l'annonce ne donne pas de date de clôture

VILLES = {
    "Cameroun": r"(Douala|Yaound[ée]|Bafoussam|Bamenda|Bu[ée]a|Garoua|Maroua|Bertoua|Kribi|Limb[ée]|Ebolowa|Ngaound[ée]r[ée]|Ed[ée]a|Kouss[ée]ri|Nkongsamba|Dschang"
                r"|Kumba|Foumban|Sangm[ée]lima|Mbalmayo|Bangangt[ée]|Mbouda|Meiganga|Batouri|Yagoua|Mokolo|Kumbo|Bafang|Foumbot|Obala)",
    "Côte d'Ivoire": r"(Abidjan|Yamoussoukro|Bouak[ée]|San[- ]P[ée]dro|Korhogo|Daloa|Grand[- ]Bassam"
                     r"|Cocody|Yopougon|Marcory|Treichville|Abobo|Koumassi|Bingerville|Gagnoa|Abengourou|Soubr[ée]|Odienn[ée]|Bondoukou|Vridi|Angr[ée]|Anyama|Port[- ]Bou[ëe]t)",
    "Sénégal": r"(Dakar|Thi[èe]s|Saint[- ]Louis|Ziguinchor|Kaolack|Mbour|Touba|Rufisque|Diamniadio"
               r"|Pikine|Gu[ée]diawaye|Tambacounda|Kolda|Louga|Matam|Fatick|Diourbel|Richard[- ]Toll|K[ée]dougou|S[ée]dhiou|Tivaouane)",
}


def log(*a):
    print(*a, file=sys.stderr)


def heures_depuis(source, reussi=False):
    """Heures écoulées depuis le dernier passage (ou le dernier passage RÉUSSI) de `source` ; None si jamais vu."""
    s_ = (ETAT.get("sources") or {}).get(source) or {}
    quand = s_.get("dernier_ok") if reussi else s_.get("dernier")
    if not quand or not ETAT.get("maintenant"):
        return None
    try:
        a = datetime.datetime.fromisoformat(str(quand).replace("Z", "+00:00"))
        b = datetime.datetime.fromisoformat(str(ETAT["maintenant"]).replace("Z", "+00:00"))
        return max(0.0, (b - a).total_seconds() / 3600)
    except Exception:
        return None


def trop_tot(source, delai, apres_echec=1):
    """Vrai s'il est trop tôt pour relire `source` : lue avec succès il y a moins de `delai` heures, ou
    tentée sans succès il y a moins de `apres_echec` heure(s) — après une panne on réessaie vite, sans harceler."""
    s_ = (ETAT.get("sources") or {}).get(source) or {}
    h = heures_depuis(source)
    if h is None:
        return False
    reussi = bool(s_.get("dernier_ok")) and s_.get("dernier_ok") == s_.get("dernier")
    return h < (delai if reussi else min(delai, apres_echec))


def reglage(cle, defaut=None):
    v = (ETAT.get("config") or {}).get(cle)
    return defaut if v is None else v


def get(url, essais=2):
    """GET poli, identité honnête, une relance sur erreur réseau."""
    derniere = None
    for _ in range(essais):
        try:
            return requests.get(url, headers=UA, timeout=30)
        except Exception as e:
            derniere = e
            time.sleep(2)
    raise derniere


def net(s):
    return re.sub(r"\s+", " ", htmllib.unescape(str(s or ""))).strip()


def sans_balises(s, n=700):
    return net(re.sub(r"<[^>]+>", " ", htmllib.unescape(str(s or ""))))[:n]


def iso_date(txt, sep):
    """'22/12/2026' (sep='/') ou '11-12-2026' (sep='-') -> AAAA-MM-JJ, ou ''."""
    m = re.search(r"(\d{1,2})%s(\d{1,2})%s(\d{4})" % (re.escape(sep), re.escape(sep)), txt or "")
    if not m:
        return ""
    j, mo, a = m.groups()
    try:
        return datetime.date(int(a), int(mo), int(j)).isoformat()
    except ValueError:
        return ""


def dans(jours, base=None):
    return ((base or datetime.date.today()) + datetime.timedelta(days=jours)).isoformat()


ACCENTS = {"Yaounde": "Yaoundé", "Buea": "Buéa", "Limbe": "Limbé", "Ngaoundere": "Ngaoundéré", "Edea": "Edéa",
           "Kousseri": "Kousséri", "Sangmelima": "Sangmélima", "Bangangte": "Bangangté", "Bouake": "Bouaké",
           "San Pedro": "San-Pédro", "San-Pedro": "San-Pédro", "Soubre": "Soubré", "Odienne": "Odienné", "Angre": "Angré",
           "Port Bouet": "Port-Bouët", "Port-Bouet": "Port-Bouët", "Grand Bassam": "Grand-Bassam", "Thies": "Thiès",
           "Saint Louis": "Saint-Louis", "Guediawaye": "Guédiawaye", "Kedougou": "Kédougou", "Sedhiou": "Sédhiou",
           "Richard Toll": "Richard-Toll"}


def nom_ville(brut):
    v = net(brut).title()
    return ACCENTS.get(v, v)


def ville_de(texte, pays="Cameroun"):
    m = re.search(VILLES.get(pays, VILLES["Cameroun"]), texte or "", re.I)
    return nom_ville(m.group(1)) if m else ""


def sans_accents(s):
    return "".join(c for c in unicodedata.normalize("NFKD", str(s or "")) if not unicodedata.combining(c)).lower()


def type_de(texte):
    return "stage" if re.search(r"\bstages?\b|stagiaire", texte or "", re.I) else "emploi"


# ───────────────────────── 1. louma-jobs.com ─────────────────────────
def offres_louma():
    r = get("https://louma-jobs.com/cameroun/")
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    out, vus = [], set()
    for c in soup.select("[data-href]"):
        url = c.get("data-href", "")
        if "/louma-" not in url or url in vus:
            continue
        vus.add(url)
        titre = net(c.get("aria-label"))
        if not titre:
            continue
        cls = " ".join(c.get("class", []))
        out.append({"url": url, "titre": titre, "type": "stage" if "stage" in cls.lower() else type_de(titre),
                    "organisation": "", "ville": "", "pays": "Cameroun", "expire_le": "",
                    "source_domaine": "louma-jobs.com"})
        if len(out) >= LIMITE:
            break
    for o in out:   # employeur, ville et date de clôture : sur la page de l'offre
        try:
            d = get(o["url"]).text
        except Exception:
            continue
        mt = re.search(r"<title[^>]*>(.*?)</title>", d, re.S | re.I)
        gauche = net(mt.group(1)).split("|")[0].strip() if mt else ""     # « EMPLOYEUR TITRE »
        if gauche.endswith(o["titre"]):
            o["organisation"] = gauche[: -len(o["titre"])].strip()[:200]
        mv = re.search(r"(?:Lieu|Ville|Localisation)[^A-Za-zÀ-ÿ]{1,40}" + VILLES["Cameroun"], sans_balises(d, 80000), re.I)
        o["ville"] = net(mv.group(1)).title() if mv else ""
        o["expire_le"] = iso_date(d, "/")
        time.sleep(0.3)
    return out


# ───────────────────────── 2. jobinfocamer.com ─────────────────────────
def offres_jobinfocamer():
    racine = "https://www.jobinfocamer.com"
    r = get(racine + "/")
    r.raise_for_status()
    motif = re.compile(r'<a[^>]+href="(/job/\d+/[^"]+)"[^>]*>\s*<strong>(.*?)</strong>\s*</a>(?=(.{0,200}))', re.S | re.I)
    coupe = r"\s*(?:·|\||" + VILLES["Cameroun"] + r"|Publié|Postuler|Nouveau|CDI|CDD|Stage|STAGE|\d)"
    out, vus = [], set()
    for m in motif.finditer(r.text):
        href, titre, apres = m.group(1), net(m.group(2)), sans_balises(m.group(3), 300)
        if href in vus or not titre:
            continue
        vus.add(href)
        out.append({"url": racine + href, "titre": titre, "type": type_de(titre),
                    "organisation": re.split(coupe, apres, 1)[0].strip()[:200],
                    "ville": ville_de(apres), "pays": "Cameroun", "expire_le": "",
                    "source_domaine": "jobinfocamer.com"})
        if len(out) >= LIMITE:
            break
    return out


# ───────────────────────── 3. offre-emploi.cm (flux RSS WordPress) ─────────────────────────
def lire_rss(contenu):
    contenu = re.sub(rb'encoding="[^"]+"', b'encoding="utf-8"', contenu, count=1)
    racine = ET.fromstring(contenu)
    items = []
    for it in racine.iter("item"):
        def t(b, it=it):
            e = it.find(b)
            return (e.text or "").strip() if e is not None and e.text else ""
        items.append({"titre": t("title"), "lien": t("link"), "desc": t("description"), "date": t("pubDate"),
                      "cats": [(c.text or "").strip() for c in it.findall("category")]})
    return items


STOP_DEBUT = re.compile(r"^(dans|en|pour|afin|nous|vous|profil|notre|votre|missions?|main|description|contexte|poste|lieu|"
                        r"pr[ée]sentation|i|ii|une?|des|ce|cette|il|elle|au|aux)\b", re.I)
LIEU_OU_SERVICE = re.compile(r"(\bnord\b|\bsud\b|\best\b|\bouest\b|\bcentre\b|littoral|adamaoua|extr[êe]me|logone|"
                             r"p[ôo]le|d[ée]partement|r[ée]gion|\bzone\b|h/f|homme|femme|,)", re.I)


def employeur_annonce(suffixe_titre, desc):
    """Nom de l'employeur d'une annonce offre-emploi.cm, ou '' si on n'est pas sûr
    (mieux vaut pas d'employeur qu'un lieu ou un service pris pour un employeur)."""
    d = desc or ""
    m = re.search(r"Employeur\s*:\s*([^—–|]{2,60}?)\s*(?:[—–|]|Lieu\b|$)", d)
    if m:
        return net(m.group(1))
    s = net(suffixe_titre)
    if s and len(s) <= 60 and not LIEU_OU_SERVICE.search(s) and not re.search(VILLES["Cameroun"], s, re.I):
        return s
    d = re.sub(r"^Lieu du poste\s*:\s*[^,]{2,40},\s*Cameroun\s*", "", d)
    d = re.sub(r"^Offre d[’']emploi\s*:\s*", "", d, flags=re.I)
    m = re.match(r"(?:(?:le|la|les|the)\s+|l[’'])?([^,.:;!?]{2,70}?)\s*(?:\([A-Z0-9 &\-]{2,15}\))?\s*(?:,[^.]{0,90}?,)?"
                 r"\s+(?:recrute|recherche|lance|is recruiting)\b", d, re.I)
    if m and not STOP_DEBUT.match(m.group(1).strip()):
        return net(m.group(1))
    m = re.search(r"Pr[ée]sentation de l[’']entreprise\s+([^,.]{2,60})[,.]", d, re.I)
    if m:
        return net(m.group(1))
    m = re.search(r"((?:[A-Z][\w&\-]*\s+){0,3}[A-Z][\w&\-]*)\s+est une? "
                  r"(?:organisation|entreprise|soci[ée]t[ée]|ONG|association|structure|institution)", d)
    if m:
        mots = net(m.group(1)).split()
        moitie = len(mots) // 2
        if len(mots) % 2 == 0 and [x.lower() for x in mots[:moitie]] == [x.lower() for x in mots[moitie:]]:
            mots = mots[moitie:]            # « EFA CAMEROON EFA Cameroon » -> « EFA Cameroon »
        nom = " ".join(mots)
        if not STOP_DEBUT.match(nom):
            return nom
    return ""


def offres_offre_emploi_cm():
    out, vus = [], set()
    for page in (1, 2, 3):
        r = get("https://www.offre-emploi.cm/feed/" + ("?paged=%d" % page if page > 1 else ""))
        if not r.ok:
            if page == 1:
                r.raise_for_status()
            break
        try:
            items = lire_rss(r.content)
        except Exception:
            if page == 1:
                raise
            break
        if not items:
            break
        for it in items:
            lien, brut = it["lien"], net(it["titre"])
            if not lien or lien in vus or not brut:
                continue
            est_offre = re.search(r"offre-emploi\.cm/(?:offres?-|stages?/|recrutement)", lien) or \
                re.match(r"(?:Offres?|Avis|Recrutement|Stage)", brut, re.I)
            if not est_offre:
                continue           # article de blog, conseil… : pas une offre
            vus.add(lien)
            t = re.sub(r"^\s*(?:Offres?|Avis)\s+d[’']\s*emploi\s*(?:\d{4})?\s*[:\-–]\s*", "", brut, flags=re.I)
            t = re.sub(r"^\s*(?:Offres?\s+de\s+stage|Recrutement)\s*(?:\d{4})?\s*[:\-–]\s*", "", t, flags=re.I)
            morceaux = re.split(r"\s+[–—]\s+", t)
            poste, suffixe = (" – ".join(morceaux[:-1]).strip(), morceaux[-1].strip()) if len(morceaux) >= 2 else (t, "")
            cats = " | ".join(it["cats"])
            desc = re.sub(r"The post .*? appeared first on .*$", "", sans_balises(it["desc"]), flags=re.I).strip()
            org = employeur_annonce(suffixe, desc)
            base = None
            try:
                base = email.utils.parsedate_to_datetime(it["date"]).date()
            except Exception:
                pass
            out.append({"url": lien, "titre": poste[:300], "type": type_de(brut + " " + cats),
                        "organisation": org[:200], "ville": ville_de(cats) or ville_de(desc), "pays": "Cameroun",
                        "expire_le": dans(VALIDITE_DEFAUT, base), "description": desc,
                        "source_domaine": "offre-emploi.cm"})
            if len(out) >= LIMITE:
                return out
    return out


# ───────────────────────── 4. emploi.cm & co via l'index Google (Serper) ─────────────────────────
# Ces sites refusent les robots : on lit ce que GOOGLE a indexé, par l'API Serper.
# Trois contraintes, vérifiées le 17 décembre 2026 sur le compte de Swimpe :
#   1. Compte Serper GRATUIT : 10 résultats par recherche au maximum (en demander 20 = refus HTTP 400
#      « Query pattern not allowed for free accounts » ; un refus ne coûte aucun crédit).
#      1 recherche qui ramène des résultats = 1 crédit ; le compte gratuit n'est PAS rechargé chaque mois.
#   2. Depuis fin octobre 2026, Google masque l'adresse de ses résultats : seules les 3 premières
#      adresses arrivent en clair, les autres sous la forme « google.com/goto?url=… ». Serper fournit
#      le service /resolve (0 crédit) pour obtenir la vraie adresse, utilisable une trentaine de
#      secondes après la recherche. Une adresse restée masquée n'est JAMAIS publiée.
#   3. Seuls les liens qui sont de vraies annonces du site (filtre `motif`) sont retenus.
#   4. Google ne donne pas plus d'une trentaine de résultats pour 2 jours d'annonces d'un site (vérifié :
#      une 4e page revient vide et coûte un crédit), et le tri par date (sbd:1) n'est pas appliqué.
#   Coût : 4 crédits par jour en régime normal (annonces des dernières 24 h : 2 + 1 + 1 pages) ; davantage
#   seulement pour rattraper des jours manqués (voir plan_serper).
SITES_GOOGLE = {
    "emploi.cm": {"pays": "Cameroun", "gl": "cm", "pages": 3,
                  "formes": ["site:emploi.cm/offre-emploi-cameroun", "site:emploi.cm offre emploi"],
                  "motif": r"https?://(?:www\.)?emploi\.cm/offre-emploi-cameroun/[^/?#]+"},
    "emploi.ci": {"pays": "Côte d'Ivoire", "gl": "ci", "pages": 2,
                  "formes": ["site:emploi.ci/offre-emploi-cote-ivoire", "site:emploi.ci offre emploi"],
                  "motif": r"https?://(?:www\.)?emploi\.ci/offre-emploi-cote-ivoire/[^/?#]+"},
    "emploisenegal.com": {"pays": "Sénégal", "gl": "sn", "pages": 2,
                          "formes": ["site:emploisenegal.com/offre-emploi-senegal", "site:emploisenegal.com offre emploi"],
                          "motif": r"https?://(?:www\.)?emploisenegal\.com/offre-emploi-senegal/[^/?#]+"},
}
# Passage quotidien : annonces des 2 derniers jours (chacune a donc deux chances d'être vue).
# Rattrapage (lancement à la main) : la semaine entière, deux fois plus de pages.
FRAICHEUR = "qdr:d"            # période par défaut ; la vraie période est choisie par plan_serper()
SOURCE_CREDITS = "Crédits Google (Serper)"

GOTO = re.compile(r"https?://(?:www\.)?google\.[a-z.]+/goto\?", re.I)
PREFIXE_TITRE = re.compile(r"^Offres?\s+d\W{0,2}emploi\s+(?:Cameroun|C[oô]te\s+d\W{0,2}ivoire|S[ée]n[ée]gal)\s*:\s*", re.I)
SUFFIXE_SITE = re.compile(r"\s*[|\-–]\s*(?:Emploi\s*\.?\s*(?:cm|ci)|Emploi\s*S[ée]n[ée]gal|emploisenegal(?:\.com)?)\s*$", re.I)
HORS_PAYS = re.compile(r"\b(Suisse|France|Canada|Belgique|Allemagne|Maroc|Tunisie|Alg[ée]rie|Duba[iï]|Qatar|Arabie|Europe|USA|"
                       r"[ÉE]tats[- ]Unis|Luxembourg|Espagne|Italie|Chine|Turquie|Royaume[- ]Uni|Angleterre|Paris|Montr[ée]al)\b", re.I)
TELETRAVAIL = re.compile(r"\b(full\s+remote|remote|t[ée]l[ée]travail|[àa]\s+distance)\b", re.I)
TOUT_LE_PAYS = re.compile(r"^(?:cameroun|cameroon|c[oô]te\s+d\W?\s*ivoire|s[ée]n[ée]gal|senegal|tout le (?:pays|territoire)|"
                          r"national|plusieurs villes)$", re.I)
ORPHELINS = re.compile(r"(?:\s+(?:et|de|des|du|en|à|au|aux|pour|la|le|les|d['’]|l['’]|&|-|–))+$", re.I)
MOTS_VIDES = {"pour", "avec", "dans", "chez", "sans", "sous", "entre", "plus"}


class Lot(list):
    """Liste d'offres + une remarque pour le journal (ex. « partiel : … »)."""
    note = ""


def plan_serper(domaine):
    """Faut-il lancer la recherche Google PAYANTE pour ce site, et sur quelle période ?
    Renvoie None (pas maintenant) ou (filtre de date, nombre de pages)."""
    nom = "%s (via Google)" % domaine
    pages = SITES_GOOGLE[domaine]["pages"]
    if not (FORCER_GOOGLE or RATTRAPAGE or SONDE):
        if not ETAT:                                   # mémoire illisible : on ne dépense pas de crédits à l'aveugle
            return None
        h = heures_depuis(nom)
        if h is not None and h < DELAI_SERPER:         # déjà faite (ou tentée) il y a moins de 20 h
            return None
        mode = reglage("mode_google", "les_deux")
        if mode == "sans_serper":
            return None
        h_alertes = heures_depuis("%s (alertes Google)" % domaine, reussi=True)
        if mode == "alertes" and h_alertes is not None and h_alertes < 36:
            return None                                # les alertes gratuites font le travail : Serper en secours
    if os.environ.get("RELAIS_FRAICHEUR"):
        return os.environ["RELAIS_FRAICHEUR"], pages
    depuis = heures_depuis(nom, reussi=True)           # la période couvre tout ce qui a pu paraître depuis
    if RATTRAPAGE or depuis is None or depuis > 54:
        return "qdr:w", pages + 1
    if depuis > 30:
        return "qdr:d2", pages
    return "qdr:d", max(1, pages - 1)


def serper(q, gl, page=1, num=10, fraicheur=None):
    """Une recherche Google via Serper. Renvoie la liste des résultats, ou None si CETTE FORME de
    requête est refusée au compte gratuit (on essaiera la forme suivante)."""
    corps = {"q": q, "gl": gl, "hl": "fr", "num": num, "tbs": fraicheur or FRAICHEUR}
    if page > 1:
        corps["page"] = page
    r = requests.post("https://google.serper.dev/search", timeout=40,
                      headers={"X-API-KEY": SERPER, "Content-Type": "application/json"},
                      data=json.dumps(corps))
    if r.status_code == 400 and "not allowed" in r.text.lower():
        return None
    if not r.ok:
        raise RuntimeError("Serper HTTP %s %s" % (r.status_code, r.text[:80]))
    return (r.json() or {}).get("organic") or []


def credits_serper():
    """Crédits restants sur le compte Serper (None si l'information n'est pas disponible)."""
    if not SERPER:
        return None
    try:
        r = requests.get("https://google.serper.dev/account", timeout=20, headers={"X-API-KEY": SERPER})
        if r.ok:
            solde = (r.json() or {}).get("balance")
            return int(solde) if solde is not None else None
        log("  (solde Serper illisible : HTTP %s)" % r.status_code)
    except Exception as e:
        log("  (solde Serper illisible : %s)" % str(e)[:60])
    return None


def devoiler(liens, attente=35):
    """Vraies adresses des liens que Google masque (google.com/goto?…), par le service /resolve de
    Serper (0 crédit). Renvoie {lien masqué: vraie adresse} ; un lien non dévoilé est absent."""
    reels = {}
    reste = list(dict.fromkeys(liens))
    for essai in range(3):
        if not reste:
            break
        time.sleep(attente)
        suivant = 20
        for i in range(0, len(reste), 10):
            lot = reste[i:i + 10]
            t0 = time.time()
            try:
                r = requests.post("https://google.serper.dev/resolve", timeout=75,
                                  headers={"X-API-KEY": SERPER, "Content-Type": "application/json"},
                                  data=json.dumps({"organic": [{"link": l} for l in lot]}))
            except Exception as e:
                log("  (adresses masquées : %s)" % str(e)[:80])
                continue
            if not r.ok:
                log("  (adresses masquées : HTTP %s %s)" % (r.status_code, r.text[:120]))
                if r.status_code in (401, 403, 404):
                    return reels            # service indisponible pour ce compte : inutile d'insister
                continue
            try:
                d = r.json() or {}
            except Exception:
                continue
            recus = d.get("organic") or []
            if len(recus) == len(lot):      # même ordre, une réponse par lien — sinon on ne devine pas
                for avant, apres in zip(lot, recus):
                    l = str((apres or {}).get("link") or "")
                    if l.startswith("http") and not GOTO.match(l):
                        reels[avant] = l
            if DEBUG or SONDE:
                log("### RESOLVE essai %d : %d lien(s) envoyé(s), %d dévoilé(s) en %.1f s ; clés=%s ; retryAfter=%s ; credits=%s" % (
                    essai + 1, len(lot), sum(1 for l in lot if l in reels), time.time() - t0,
                    sorted(d.keys()), d.get("retryAfter"), d.get("credits")))
            try:
                suivant = max(suivant, int(float(d.get("retryAfter") or 0)))
            except Exception:
                pass
        reste = [l for l in reste if l not in reels]
        attente = min(max(suivant, 10), 60)
    return reels


def villes_de(texte, pays):
    trouvees = []
    for m in re.finditer(VILLES[pays], texte or "", re.I):
        v = nom_ville(m.group(1))
        if v not in trouvees:
            trouvees.append(v)
    return trouvees


def date_google(txt):
    """« il y a 2 jours » -> date de parution (ou None)."""
    m = re.search(r"il y a\s+(\d+)\s+(minute|heure|jour|semaine)", txt or "", re.I)
    if not m:
        return None
    n, u = int(m.group(1)), m.group(2).lower()
    jours = n if u.startswith("jour") else n * 7 if u.startswith("semaine") else 0
    return datetime.date.today() - datetime.timedelta(days=jours)


PAS_UN_LIEU = re.compile(r"\d|\b(h/f|f/h|cdd|cdi|stage|stagiaire|direction|service|d[ée]partement|agence|si[èe]ge|groupe|soci[ée]t[ée]|"
                         r"entreprise|association|startup|clients?|ventes?|commercial|marketing|finance|projets?|support|technique|"
                         r"g[ée]n[ée]rale?|junior|senior|confirm[ée]e?|exp[ée]riment[ée]e?|bilingue|terrain|international|national|"
                         r"r[ée]gional|freelance|urgent)\b", re.I)


def poste_et_lieu(titre, pays):
    """Titre Google d'une annonce (« Offre d'emploi Cameroun : Poste - Ville ») -> (poste, ville, pays),
    ou None si le poste est à l'étranger. Dans le doute, on garde le titre entier et on laisse la ville vide."""
    brut = net(titre)
    tronque = bool(re.search(r"(?:\.\.\.|…)\s*$", brut))            # Google a coupé le titre
    t = SUFFIXE_SITE.sub("", PREFIXE_TITRE.sub("", brut))
    t = re.sub(r"\s*(?:\.\.\.|…)\s*$", "", t).strip(" -–|")
    segs = [x.strip() for x in t.split(" - ") if x.strip()]
    segs = [x for i, x in enumerate(segs) if i == 0 or x.lower() != segs[i - 1].lower()]   # « Ngor - Ngor »
    lieux = []
    while len(segs) > 1:
        der = segs[-1]
        ici = villes_de(der, pays)
        if ici:                                        # ville(s) connue(s) : « Douala, Yaoundé, Kribi »
            lieux = ici + lieux
            segs.pop()
            continue
        if not lieux:                                  # seulement pour le tout dernier morceau
            ailleurs = next(((p, villes_de(der, p)) for p in VILLES if p != pays and villes_de(der, p)), None)
            if ailleurs:                               # annonce d'un pays voisin relayée sur ce site
                pays, lieux = ailleurs
                segs.pop()
            elif HORS_PAYS.search(der):
                return None                            # poste à l'étranger : hors sujet (et terrain d'arnaques)
            elif TELETRAVAIL.search(der):
                lieux = ["Télétravail"]
                segs.pop()
            elif TOUT_LE_PAYS.match(der):              # « - Cameroun » : tout le pays, pas une ville
                segs.pop()
            elif (not tronque and len(der) <= 40 and len(der.split()) <= 3 and not PAS_UN_LIEU.search(der)
                  and all(w[:1].isupper() for w in der.split())):
                lieux = [der]                          # petite ville ou quartier absent de nos listes (« Bonoua »)
                segs.pop()
        break
    poste = " - ".join(segs)
    if tronque:
        poste = ORPHELINS.sub("", poste)               # « Technicien Industrielle et » -> « Technicien Industrielle »
    return poste, ", ".join(dict.fromkeys(lieux)), pays


def extrait_coherent(poste, extrait):
    """Vrai si l'extrait Google parle bien du poste du titre. Sur ces sites, Google reprend parfois le
    texte d'une AUTRE annonce affichée sur la même page (« offres similaires ») ou la mise en garde du
    site : on ne publie pas ce texte-là sous le mauvais titre."""
    e = sans_accents(extrait)
    if not e or e.startswith("soyez vigilant"):
        return False
    mots = [m for m in re.findall(r"[a-z]{4,}", sans_accents(poste)) if m not in MOTS_VIDES]
    return any(m[:6] in e for m in mots)


def annonce_google(it, lien, domaine, cfg):
    """Un résultat Google (+ sa vraie adresse) -> une offre, ou None si ce n'est pas une annonce
    du site, ou si le poste est hors de nos pays."""
    m = re.match(cfg["motif"], lien or "")
    if not m:
        return None
    pl = poste_et_lieu(it.get("title"), cfg["pays"])
    if not pl or len(pl[0]) < 3:
        return None
    poste, ville, pays = pl
    extrait = net(it.get("snippet"))
    if not extrait_coherent(poste, extrait):
        extrait = ""                                   # texte d'une autre annonce : ni description, ni employeur, ni ville
    if not ville:                                      # l'adresse de l'annonce contient souvent la ville
        fin_adresse = m.group(0).rsplit("/", 1)[-1].replace("-", " ")
        ville = ", ".join(villes_de(fin_adresse, pays)[:3]) or ", ".join(villes_de(extrait, pays)[:3])
    return {"url": m.group(0), "titre": poste[:300], "type": type_de(poste),
            "organisation": employeur_annonce("", extrait)[:200],
            "ville": ville[:120], "pays": pays,
            "expire_le": dans(VALIDITE_DEFAUT, it.get("jour") or date_google(it.get("date"))),
            "description": (extrait + " — Annonce publiée sur %s." % domaine) if extrait else "",
            "source_domaine": domaine}


def offres_google(domaine):
    """Offres du site `domaine` telles que Google les a indexées ces derniers jours.
    None = pas à ce passage ; 'non_configure' = secret SERPER_API_KEY absent."""
    plan = plan_serper(domaine)
    if plan is None:
        return None
    if not SERPER:
        return "non_configure"
    fraicheur, pages = plan
    cfg = SITES_GOOGLE[domaine]
    bruts, acceptee = [], False
    for forme in cfg["formes"]:
        bruts = []
        for page in range(1, pages + 1):
            organiques = serper(forme, cfg["gl"], page=page, fraicheur=fraicheur)
            if organiques is None:             # forme refusée au compte gratuit : on passe à la suivante
                break
            acceptee = True
            bruts.extend(organiques)
            if len(organiques) < 10:
                break
        if bruts:
            break
    if not acceptee:
        raise RuntimeError("Serper refuse toutes les formes de recherche (compte gratuit)")
    masques = [str(it.get("link")) for it in bruts if GOTO.match(str(it.get("link") or ""))]
    reels = devoiler(masques) if masques else {}
    out, vus, perdus = Lot(), set(), 0
    for it in bruts:
        lien = str(it.get("link") or "")
        if GOTO.match(lien):
            lien = reels.get(lien, "")
            if not lien:
                perdus += 1
                continue
        o = annonce_google(it, lien, domaine, cfg)
        if o and o["url"] not in vus:
            vus.add(o["url"])
            out.append(o)
    if DEBUG or SONDE:
        log("### GOOGLE %s (%s, %d page(s)) : %d résultat(s), %d adresse(s) masquée(s) dont %d non dévoilée(s), %d annonce(s) retenue(s)" % (
            domaine, fraicheur, pages, len(bruts), len(masques), perdus, len(out)))
    if perdus:
        log("  (%s : %d annonce(s) sur %d dont Google n'a pas dévoilé l'adresse)" % (domaine, perdus, len(bruts)))
    if perdus >= 3 and perdus * 4 >= len(bruts):       # un quart ou plus de perdu : on le signale au journal
        out.note = "partiel : %d annonce(s) sur %d dont Google n'a pas dévoilé l'adresse" % (perdus, len(bruts))
    del out[LIMITE:]
    return out


# ───────────────────────── 5. Alertes Google (gratuit, officiel, sans clé) ─────────────────────────
# google.com/alerts : une alerte « site:emploi.cm/offre-emploi-cameroun », livraison « Flux RSS », donne une
# adresse de flux que Google alimente quand il trouve de nouvelles pages. Aucun crédit, aucune clé. Les
# adresses sont dans relais_config (clé « alertes » : { "emploi.cm": ["https://www.google.com/alerts/feeds/…"] }).
ATOM = "{http://www.w3.org/2005/Atom}"


def vraie_adresse(lien):
    """Lien d'un flux d'alertes (google.com/url?…&url=<vraie adresse>&…) -> la vraie adresse."""
    try:
        u = urllib.parse.urlparse(lien or "")
        if re.search(r"(^|\.)google\.[a-z.]+$", u.netloc, re.I) and u.path == "/url":
            q = urllib.parse.parse_qs(u.query)
            return (q.get("url") or q.get("q") or [lien])[0]
    except Exception:
        pass
    return lien or ""


def flux_alertes(domaine):
    """Flux d'alertes propres à ce site (table relais_config, clé « alertes »)."""
    f = (reglage("alertes", {}) or {}).get(domaine) or []
    f = [f] if isinstance(f, str) else f
    return [u for u in f if isinstance(u, str) and u.startswith("https://www.google.com/alerts/feeds/")]


def flux_generaux():
    """Flux d'alertes Google que le moteur lit déjà (sources.json, source de type « veille_alertes » :
    « offre d'emploi … Cameroun », « avis de concours … »). Le moteur n'en garde que les liens officiels ;
    ici on y reprend les annonces des sites relais, qu'il laisse de côté."""
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "sources.json"), encoding="utf-8") as f:
            racine = json.load(f)
    except Exception:
        return []
    urls = []

    def parcours(o):
        if isinstance(o, dict):
            if o.get("type") == "veille_alertes" and o.get("actif") is not False:
                urls.extend(u for u in (o.get("urls") or []) if isinstance(u, str))
            for v in o.values():
                parcours(v)
        elif isinstance(o, list):
            for v in o:
                parcours(v)
    parcours(racine)
    return [u for u in dict.fromkeys(urls) if u.startswith("https://www.google.com/alerts/feeds/")]


CACHE_FLUX = {}      # un flux n'est lu qu'une fois par passage, même s'il sert à plusieurs sites


def lire_flux_alertes(u):
    """Entrées d'un flux d'alertes Google : [{title, snippet, jour, link (vraie adresse)}]."""
    if u in CACHE_FLUX:
        return CACHE_FLUX[u]
    r = get(u)
    if not r.ok:
        raise RuntimeError("flux d'alertes HTTP %s" % r.status_code)
    entrees = []
    for e in ET.fromstring(r.content).iter(ATOM + "entry"):
        lien = ""
        for l in e.findall(ATOM + "link"):
            lien = l.get("href") or lien
        jour = None
        try:
            jour = datetime.datetime.fromisoformat((e.findtext(ATOM + "published") or "").replace("Z", "+00:00")).date()
        except Exception:
            pass
        auj = datetime.date.today()
        if jour and not (auj - datetime.timedelta(days=45) <= jour <= auj + datetime.timedelta(days=1)):
            jour = None    # date absurde : Google met 1970-01-01 sur les premières entrées d'une alerte neuve (vu le 17/12/2026)
        entrees.append({"title": sans_balises(e.findtext(ATOM + "title") or "", 300),
                        "snippet": sans_balises(e.findtext(ATOM + "content") or "", 400),
                        "jour": jour, "link": vraie_adresse(lien)})
    CACHE_FLUX[u] = entrees
    return entrees


def offres_alertes(domaine):
    """Offres du site `domaine` signalées par les alertes Google (ses flux à lui + les flux généraux du
    moteur). None = aucun flux, ou flux lus il y a moins de 2 h. Aucune annonce pour l'instant n'est pas
    une panne (Google remplit les flux au fil des jours) ; aucun flux lisible en est une."""
    urls = list(dict.fromkeys(flux_alertes(domaine) + flux_generaux()))
    if not urls or (not TOUT_RELIRE and trop_tot("%s (alertes Google)" % domaine, DELAI_ALERTES, apres_echec=DELAI_ALERTES)):
        return None
    cfg = SITES_GOOGLE[domaine]
    entrees, erreurs = [], []
    for u in urls:
        try:
            entrees.extend(lire_flux_alertes(u))
        except Exception as e:
            erreurs.append(str(e)[:60])
    if erreurs and len(erreurs) == len(urls):
        raise RuntimeError("aucun flux d'alertes lisible (%s)" % erreurs[0])
    candidats = [it for it in entrees if GOTO.match(it["link"]) or re.match(cfg["motif"], it["link"])]
    masques = [it["link"] for it in candidats if GOTO.match(it["link"])]
    reels = devoiler(masques, attente=3) if masques and SERPER else {}    # /resolve de Serper : 0 crédit
    out, vus = Lot(), set()
    for it in candidats:
        lien = reels.get(it["link"], "") if GOTO.match(it["link"]) else it["link"]
        o = annonce_google(it, lien, domaine, cfg)
        if o and o["url"] not in vus:
            vus.add(o["url"])
            out.append(o)
    if DEBUG:
        log("### ALERTES %s : %d flux (%d illisible(s)), %d entrée(s), %d adresse(s) masquée(s), %d annonce(s) retenue(s)" % (
            domaine, len(urls), len(erreurs), len(entrees), len(masques), len(out)))
    if not out:
        out.note = "attente : aucune annonce de ce site dans les alertes pour l'instant (%d entrée(s) lues)" % len(entrees)
    del out[LIMITE:]
    return out


def diag_alertes():
    """Diagnostic : de quels sites viennent les liens des flux d'alertes ? (pour savoir quels relais on peut y lire)"""
    sites, total = {}, 0
    for u in list(dict.fromkeys(sum((flux_alertes(d) for d in SITES_GOOGLE), []) + flux_generaux())):
        try:
            for it in lire_flux_alertes(u):
                total += 1
                h = urllib.parse.urlparse(it["link"]).netloc.lower().replace("www.", "")
                sites[h] = sites.get(h, 0) + 1
        except Exception as e:
            log("### ALERTES flux …%s illisible : %s" % (u[-6:], str(e)[:60]))
    haut = sorted(sites.items(), key=lambda kv: -kv[1])[:25]
    log("### ALERTES : %d entrée(s) dans %d flux ; sites les plus fréquents : %s" % (
        total, len(CACHE_FLUX), ", ".join("%s (%d)" % kv for kv in haut)))


def sonde_google():
    """Diagnostic (workflow lancé avec « sonde ») : fait tout le travail Google pour chaque site et
    montre les offres qui SERAIENT déposées. Ne dépose rien dans Swimpe."""
    if not SERPER:
        log("### SONDE : secret SERPER_API_KEY absent")
        return
    log("### SONDE crédits avant : %s" % credits_serper())
    for domaine in SITES_GOOGLE:
        try:
            lot = offres_google(domaine)
        except Exception as e:
            log("### SONDE %s -> ERREUR %s" % (domaine, str(e)[:160]))
            continue
        log("### SONDE %s -> %d offre(s) prête(s)%s" % (domaine, len(lot), (" | " + lot.note) if lot.note else ""))
        for o in lot:
            log("      %s | %s | %s | %s | expire %s | %s" % (
                o["titre"][:60], o["ville"] or "—", o["organisation"] or "—", o["pays"], o["expire_le"], o["url"][-70:]))
    log("### SONDE crédits après : %s" % credits_serper())


# (nom au journal, fonction de lecture, délai minimum en heures entre deux lectures réussies — None : la
#  fonction décide elle-même). Les alertes gratuites passent avant la recherche payante.
SOURCES = [
    ("louma-jobs.com", offres_louma, DELAI_GRATUIT),
    ("jobinfocamer.com", offres_jobinfocamer, DELAI_GRATUIT),
    ("offre-emploi.cm", offres_offre_emploi_cm, DELAI_GRATUIT),
]
SOURCES += [("%s (alertes Google)" % d, (lambda d=d: offres_alertes(d)), None) for d in SITES_GOOGLE]
SOURCES += [("%s (via Google)" % d, (lambda d=d: offres_google(d)), None) for d in SITES_GOOGLE]


# ───────────────────────── Diagnostic (workflow lancé à la main avec « debug ») ─────────────────────────
FLUX_CANDIDATS = ["https://emploi.cm/robots.txt", "https://www.offre-emploi.cm/feed/",
                  "https://louma-jobs.com/cameroun/", "https://www.jobinfocamer.com/"]


def diag_flux():
    for u in FLUX_CANDIDATS + ESSAIS_URL:
        try:
            r = requests.get(u, headers=UA, timeout=30)
            corps = r.text
            pu = urllib.parse.urlparse(u)
            nom = u if u in FLUX_CANDIDATS else "(adresse d'essai) %s%s…" % (pu.netloc, pu.path[:22])
            log("### FLUX %s -> HTTP %s | type=%s | taille=%d | items=%d | entrées=%d" % (
                nom, r.status_code, r.headers.get("content-type", ""), len(corps), corps.count("<item"), corps.count("<entry")))
            if u.endswith("robots.txt"):
                log(corps[:3000])
            if u in ESSAIS_URL:                       # forme des liens et des titres, sans recopier le contenu
                liens = re.findall(r'<link[^>]*href="([^"]+)"', corps) + re.findall(r"<link>([^<]+)</link>", corps)
                for l in liens[1:4]:
                    l = htmllib.unescape(l)
                    log("      lien : %s… -> vraie adresse : %s" % (l[:60], vraie_adresse(l)[:70]))
                for t in re.findall(r"<title[^>]*>(.*?)</title>", corps, re.S)[1:4]:
                    log("      titre : %s" % sans_balises(t, 110))
            log("### fin flux ###")
        except Exception as e:
            log("### FLUX -> erreur %s" % str(e)[:100])


# ───────────────────────── Contrôle du site : une offre s'ouvre-t-elle vraiment ? ─────────────────────────
def controle_site():
    """Ouvre, comme un visiteur, la page publique d'une offre récente du site. Renvoie une ligne pour le
    journal, ou None si le contrôle n'a pas pu être fait.
    Pourquoi : du 9 au 17 décembre 2026, ouvrir une offre affichait « 500 Internal Error » alors que la
    liste des offres marchait ; personne ne l'a vu pendant 8 jours. Publier des offres ne sert à rien si
    elles ne s'ouvrent pas : ce contrôle rend la panne visible en 6 heures au plus."""
    if not BASE or not ANON:
        return None
    ligne = None
    try:
        r = requests.get(BASE.split("/functions/")[0] + "/rest/v1/offres_locales_pub", timeout=20,
                         params={"select": "id,titre", "canal": "eq.lien", "order": "cree_le.desc", "limit": "1"},
                         headers={"apikey": ANON, "Authorization": "Bearer " + ANON})
        if r.ok:
            ligne = (r.json() or [None])[0]
    except Exception:
        pass
    if not ligne or not ligne.get("id"):
        log("  (contrôle du site impossible : aucune offre à ouvrir)")
        return None
    base = {"source": SOURCE_SITE, "reperees": 0, "publiees": 0, "doublons": 0}
    url = "%s/offre/%s" % (SITE, ligne["id"])
    try:
        p = requests.get(url, headers=UA, timeout=30)
    except Exception as e:
        return dict(base, etat="erreur : site injoignable (%s)" % str(e)[:60])
    if p.status_code in (403, 429):                    # le pare-feu du site refuse le robot : on ne conclut rien
        log("  (contrôle du site impossible : HTTP %s)" % p.status_code)
        return None
    if p.status_code != 200:
        return dict(base, etat="erreur : ouvrir une offre répond HTTP %s (%s)" % (p.status_code, url[-40:]))
    lettres = lambda t: re.sub(r"[^a-z0-9]", "", sans_accents(htmllib.unescape(t or "")))
    if lettres(ligne.get("titre"))[:20] not in lettres(p.text):
        return dict(base, etat="erreur : la page d'une offre s'ouvre sans son titre (%s)" % url[-40:])
    return dict(base, reperees=1, etat="ok")


# ───────────────────────── Dépôt + journal ─────────────────────────
def entetes():
    h = {"x-import-key": CLE, "Content-Type": "application/json"}
    if ANON:
        h["Authorization"] = "Bearer " + ANON
        h["apikey"] = ANON
    return h


def deposer(o):
    offre = {
        "titre": o["titre"][:300],
        "organisation": (o.get("organisation") or "")[:200],
        "pays": o.get("pays") or "Cameroun",
        "ville": (o.get("ville") or "")[:120],
        "type": o.get("type", "emploi"),
        "description": o.get("description") or
                       "Annonce relayée depuis %s — détails et candidature sur l'annonce d'origine." % o["source_domaine"],
        "canal": "lien",
        "postuler_valeur": o["url"],
        "source_url": o["url"],
        "source_domaine": o["source_domaine"],
        "expire_le": o.get("expire_le") or dans(VALIDITE_DEFAUT),
    }
    try:
        r = requests.post(BASE, headers=entetes(), timeout=25,
                          data=json.dumps({"action": "creer_offre", "offre": offre, "verifie": False}))
        return r.json()
    except Exception as e:
        return {"ok": False, "erreur": str(e)[:120]}


def charger_etat():
    """Relit la mémoire du programme : dernier passage de chaque source + réglages (flux d'alertes…)."""
    global ETAT
    ETAT = {}
    try:
        r = requests.post(BASE.replace("usine-fiches", "relais-journal"), headers=entetes(), timeout=20,
                          data=json.dumps({"action": "etat"}))
        d = r.json() if r.ok else {}
        if d.get("ok"):
            ETAT = d
        else:
            log("  (mémoire du programme illisible : HTTP %s)" % r.status_code)
    except Exception as e:
        log("  (mémoire du programme illisible : %s)" % str(e)[:80])


def journaliser(bilan):
    """Inscrit le passage dans le journal (battement de cœur). Jamais bloquant."""
    if not bilan:
        return
    try:
        r = requests.post(BASE.replace("usine-fiches", "relais-journal"), headers=entetes(), timeout=20,
                          data=json.dumps({"passage": bilan}))
        if not r.ok:
            log("  (journal non enregistré : HTTP %s)" % r.status_code)
    except Exception as e:
        log("  (journal non enregistré : %s)" % str(e)[:80])


def main():
    if not BASE or not CLE:
        log("SWIMPE_IMPORT_KEY/URL absents : no-op (local).")
        return 0
    charger_etat()
    CACHE_FLUX.clear()
    if SONDE:
        sonde_google()
        return 0
    if DEBUG:
        diag_flux()
        log("### MÉMOIRE : %s" % json.dumps({k: [round(heures_depuis(k) or 0, 1), str(v.get("etat", ""))[:30]]
                                            for k, v in (ETAT.get("sources") or {}).items()}, ensure_ascii=False)[:1500])
        log("### RÉGLAGES : mode_google=%s · flux d'alertes configurés : %s" % (
            reglage("mode_google", "les_deux"), {d: len(flux_alertes(d)) for d in SITES_GOOGLE}))
        diag_alertes()
    bilan, pannes, sautees = [], [], []
    for nom, lire, *reste in SOURCES:
        delai = reste[0] if reste else None
        if delai and not TOUT_RELIRE and trop_tot(nom, delai):
            sautees.append(nom)                # lue avec succès il y a peu : rien à refaire
            continue
        try:
            lot = lire()
        except Exception as e:
            bilan.append({"source": nom, "reperees": 0, "publiees": 0, "doublons": 0, "etat": "erreur : " + str(e)[:120]})
            pannes.append(nom)
            log("✗ %s : ERREUR %s" % (nom, str(e)[:120]))
            continue
        if lot is None:                       # source non interrogée à ce passage
            continue
        if lot == "non_configure":
            bilan.append({"source": nom, "reperees": 0, "publiees": 0, "doublons": 0, "etat": "non_configure"})
            log("– %s : pas encore branché (secret SERPER_API_KEY absent)" % nom)
            continue
        ok = dup = refus = 0
        for o in lot:
            res = deposer(o)
            if res.get("existante"):
                dup += 1
            elif res.get("ok") and not res.get("ecartee"):
                ok += 1
            else:
                refus += 1
                if not res.get("ecartee"):
                    log("  ! dépôt refusé : %s (%s)" % (res.get("erreur"), o["titre"][:40]))
        note = getattr(lot, "note", "")
        en_attente = note.startswith("attente")
        if not lot and not en_attente:
            pannes.append(nom)
        bilan.append({"source": nom, "reperees": len(lot), "publiees": ok, "doublons": dup, "etat": note or "ok"})
        log("%s %s : %d repérée(s) · %d publiée(s) · %d déjà connue(s)%s%s" % (
            "✓" if lot else ("…" if en_attente else "✗"), nom, len(lot), ok, dup,
            (" · %d refusée(s)" % refus) if refus else "", (" · " + note) if note else ""))
    if sautees:
        log("– déjà lues il y a moins de %d h : %s" % (DELAI_GRATUIT, ", ".join(sautees)))
    if SERPER and any("via Google" in b["source"] and b["etat"] != "non_configure" for b in bilan):
        solde = credits_serper()            # les crédits gratuits ne se rechargent pas : on surveille le solde
        if solde is not None:
            bilan.append({"source": SOURCE_CREDITS, "reperees": solde, "publiees": 0, "doublons": 0, "etat": "ok"})
            log("  Crédits Google (Serper) restants : %d" % solde)
    site = controle_site()
    if site:
        bilan.append(site)
        if site["etat"] != "ok":
            pannes.append(SOURCE_SITE)
        log("%s %s : %s" % ("✓" if site["etat"] == "ok" else "✗", SOURCE_SITE, site["etat"]))
    journaliser(bilan)
    log("Relais locaux — publiées : %d · sources en panne : %s" % (
        sum(b["publiees"] for b in bilan if b["source"] not in (SOURCE_CREDITS, SOURCE_SITE)), ", ".join(pannes) or "aucune"))
    return 1 if pannes else 0     # rouge dans GitHub si une source ne renvoie plus rien


if __name__ == "__main__":
    sys.exit(main())
