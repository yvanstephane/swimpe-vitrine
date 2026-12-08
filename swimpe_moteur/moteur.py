#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SWIMPE — moteur d'extraction d'offres (volet local) — v3 multi-sources.

Lit UNIQUEMENT des sources de confiance declarees dans sources.json (liste blanche),
extrait les offres, ne garde que les NON EXPIREES, et ecrit offres.json au schema du site.

Connecteurs disponibles :
  - rss           : tout flux RSS/Atom d'une source de confiance (sans cle ni inscription)
  - reliefweb_api : API officielle ReliefWeb V2 (necessite un appname pre-approuve)
  - un_careers_api : API JSON publique du portail careers.un.org (texte complet, lieu d'affectation)
  - jooble_api    : API officielle Jooble (cle gratuite par formulaire)
  - html          : page HTML officielle lisible (selecteurs CSS)
  - concours_html : reperage d'avis de concours sur sites officiels

Principes anti-arnaque :
- Aucune source hors liste blanche n'est lue.
- Chaque offre garde son lien source (source_url) et le domaine (source_domaine).
- methode_verif = "auto" : l'offre vient d'une source de confiance, verifiee a la date du jour.
- Les offres expirees sont ecartees ; celles sans date limite recoivent une fenetre
  d'expiration automatique (fenetre_jours) pour garantir la fraicheur.
- RÈGLE RELAIS (06/12/2026) : un site relais/agrégateur (CameroonDesks, AfriqueEmplois…)
  n'est JAMAIS la « page officielle » ni « Vérifié ». On va toujours scraper à la source :
  l'offre est publiee depuis la page de l'organisme, sinon elle reste « à valider ».
- RÈGLE PAYS (06/12/2026) : le pays se lit dans le texte de l'offre, jamais impose par la
  source ; hors Cameroun / Sénégal / Côte d'Ivoire, l'offre est jetee. Le code pays que le
  relais pose lui-meme sur la page (AfriqueEmplois : meta onesignal-country-code, titre
  « | Emplois Burkina Faso ») fait foi : hors cible = jetee avant toute recherche de source.
- LECTURE DES RELAIS (06/12/2026) : on lit l'article avec un navigateur « normal » (UA_NAVIGATEUR) ;
  si le site renvoie vers son accueil, on n'a PAS lu l'article : on reessaie, jamais on ne
  prend les liens de l'accueil pour ceux de l'offre.

Usage :
  python3 moteur.py                 # extraction reelle -> ecrit offres.json
  python3 moteur.py --out chemin    # choisir le fichier de sortie
  python3 moteur.py --probe         # SONDE : teste TOUTES les sources (meme inactives), n'ecrit rien
  python3 moteur.py --self-test     # test hors-ligne (donnees simulees), n'ecrit rien
"""

import argparse
import datetime
import hashlib
import html as htmllib
import json
import os
import re
import sys

SCHEMA_VERSION = "1"

# --- dependances externes (installees via requirements.txt) ---
try:
    import requests
except Exception:
    requests = None
try:
    from bs4 import BeautifulSoup
except Exception:
    BeautifulSoup = None

UA = {"User-Agent": "SwimpeBot/1.0 (+https://swimpe.com)"}


def _get(url, source):
    """GET avec User-Agent, timeout et option verify_ssl (pour sites gouv. au certificat cassé)."""
    verify = source.get("verify_ssl", True)
    if verify is False:
        try:
            import urllib3
            urllib3.disable_warnings()
        except Exception:
            pass
    return requests.get(url, timeout=int(source.get("timeout", 30)), headers=UA, verify=verify)


def trouver_lien_officiel(article_url, relais_domaine, confiance):
    """Option 1 (resilience) : ouvre l'article d'un RELAIS et cherche a l'interieur un lien
    sortant vers un domaine OFFICIEL (present dans domaines_confiance), different du relais.
    Garde la vraie source officielle meme si le relais disparait.
    Retourne (url_officielle, domaine_officiel) ou (None, None). Ne leve jamais d'exception."""
    try:
        import urllib.parse as _up
        if not article_url or not str(article_url).startswith("http") or not confiance:
            return (None, None)
        r = requests.get(article_url, timeout=20, headers=UA)
        if not getattr(r, "ok", False):
            return (None, None)
        html_src = r.text or ""
        relais = (relais_domaine or "").replace("www.", "").lower()
        exclus = ("facebook.com", "fb.com", "instagram.com", "twitter.com", "x.com",
                  "wa.me", "whatsapp.com", "t.me", "telegram.me", "bit.ly", "tinyurl.com",
                  "lnkd.in", "linkedin.com", "youtube.com", "youtu.be", "tiktok.com",
                  "google.com", "gstatic.com", "gravatar.com", "wordpress.org", "w.org")
        for h in re.findall(r'href=["\']([^"\']+)["\']', html_src):
            h = h.strip()
            if not h.startswith("http"):
                continue
            dom = (_up.urlparse(h).hostname or "").replace("www.", "").lower()
            if not dom or "." not in dom:
                continue
            if dom == relais or dom.endswith("." + relais):
                continue
            if any(dom == e or dom.endswith("." + e) for e in exclus):
                continue
            if dom in confiance or any(dom.endswith("." + c) for c in confiance):
                return (h, dom)
    except Exception:
        return (None, None)
    return (None, None)


# ===========================================================================
# RÈGLE FIXE — SITES RELAIS (agrégateurs : CameroonDesks, AfriqueEmplois, …)
# ===========================================================================
# Décision de Yvan (06/12/2026) : « Il faut TOUJOURS aller scraper l'information
# à la source. Je ne veux plus de site relais sur la page officielle. »
#
# Concrètement, pour TOUTE offre qui vient d'un relais :
#   1. le moteur ouvre l'article du relais et en extrait les liens SORTANTS
#      (site de l'organisme, PDF de l'avis, e-mail de candidature) ;
#   2. l'offre devient un CANDIDAT : le trieur (trier_candidats) va LIRE LA PAGE
#      OFFICIELLE elle-même et publie l'offre depuis cette page ;
#   3. si aucun domaine officiel connu n'est trouvé, l'offre reste « à valider »
#      (une validation humaine du domaine suffit, puis c'est automatique) ;
#   4. le relais est gardé en mémoire (lien_relais) mais n'apparaît JAMAIS
#      comme « Offre officielle », ni avec le badge « Vérifié ».
# Un garde-fou final (appliquer_regle_relais) retire des offres publiables tout
# ce qui pointerait encore vers un relais, quelle que soit la source.
# Pages qui ne sont pas des offres (revues de presse, commentaires, récapitulatifs
# multi-offres, articles d'info) : jamais publiées — règle « non-offre ».
RE_PAS_OFFRE = re.compile(
    r"^(revue de presse|commentaires? sur|informations? |annales? |my applications$)"
    r"|grand r[ée]capitulatif|r[ée]capitulatif (du|des)|s[ée]lection des offres|à l[’']honneur"
    r"|à conna[îi]tre|comment r[ée]ussir|comment changer|comment postuler|salaire d[’']un|pourquoi, et comment|voici pourquoi",
    re.I)

DOMAINES_RELAIS = {
    "cameroondesks.com", "cameroondeskacademy.com",
    "afriqueemplois.com",
    "concoursn.com",
    "lesopportunites.com",
    "kamerpower.com",
    "commentpostuler.com", "zind-naaba.com", "emploidakar.com", "emploisburkina.bf",
    "minajobs.net", "emploi.cm", "jobinfocamer.com", "camerjobs.com",
}
_EXCLUS_SORTANTS = (
    "facebook.com", "fb.com", "instagram.com", "twitter.com", "x.com",
    "wa.me", "whatsapp.com", "t.me", "telegram.me", "bit.ly", "tinyurl.com",
    "lnkd.in", "linkedin.com", "youtube.com", "youtu.be", "tiktok.com",
    "google.com", "gstatic.com", "gravatar.com", "wordpress.org", "w.org",
    "blogger.com", "blogspot.com", "googleusercontent.com", "googleapis.com",
    "doubleclick.net", "googlesyndication.com", "pinterest.com", "apple.com",
    "play.google.com", "addthis.com", "sharethis.com", "feedburner.com",
    "paripesa.cm", "1xbet.com", "betwinner.com", "aplitrak.com", "smrtr.io", "safelinks.protection.outlook.com",
    "addtoany.com", "forms.gle", "forms.cloud.microsoft", "docs.google.com", "kobotoolbox.org",
    "sharepoint.com", "yahoo.frsite", "wa.link", "chat.whatsapp.com",
)
_EMAILS_GENERIQUES = ("gmail.com", "yahoo.com", "yahoo.fr", "hotmail.com",
                      "outlook.com", "live.com", "icloud.com", "aol.com", "mail.com")


_CACHE_ARTICLE = {}
_DERNIER_ACCES = {}
_ETIQUETTES_VUES = {}
# Étiquette « pays » posée par le relais sur l'article (catégorie WordPress) : si elle
# nomme un pays hors cible, l'offre est hors cible, quoi qu'en dise notre base.
ETIQUETTES_HORS_CIBLE = {"france", "mali", "niger", "togo", "bénin", "benin", "guinée", "guinee", "gabon",
                         "congo", "rdc", "rd congo", "tchad", "rca", "centrafrique", "maroc", "tunisie",
                         "algérie", "algerie", "ghana", "nigeria", "rwanda", "kenya", "burkina", "burkina faso",
                         "belgique", "suisse", "canada", "europe", "international"}
ETIQUETTES_CIBLE = {"cameroun", "cameroon", "sénégal", "senegal", "côte d'ivoire", "cote d'ivoire", "côte d’ivoire"}
# Code pays ISO posé par certains relais (AfriqueEmplois : <meta name="onesignal-country-code" content="BF">)
CODES_PAYS = {"bf": "burkina faso", "ml": "mali", "ne": "niger", "tg": "togo", "bj": "bénin", "gn": "guinée",
              "ga": "gabon", "cg": "congo", "cd": "rdc", "td": "tchad", "cf": "rca", "ma": "maroc", "tn": "tunisie",
              "dz": "algérie", "gh": "ghana", "ng": "nigeria", "rw": "rwanda", "ke": "kenya", "fr": "france",
              "cm": "cameroun", "ci": "côte d'ivoire", "sn": "sénégal"}
# Navigateur « normal » pour lire les articles des relais : certains (AfriqueEmplois) renvoient
# les robots vers leur page d'accueil, et le moteur lisait alors la mauvaise page.
PAUSE_HOTE = {"afriqueemplois.com": 10.0}   # bloque l'adresse après une dizaine de lectures rapprochées
UA_NAVIGATEUR = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                               "(KHTML, like Gecko) Chrome/120.0 Safari/537.36",
                 "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.5"}


def etiquettes_pays_page(html_src):
    """Étiquettes « pays » lisibles dans l'en-tête d'une page relais : code ISO (meta
    onesignal-country-code), suffixe du <title> « | Emplois Burkina Faso », mots-clés."""
    out = []
    m = re.search(r'name=["\']onesignal-country-code["\']\s+content=["\']([a-z]{2})["\']', html_src or "", re.I)
    if m and m.group(1).lower() in CODES_PAYS:
        out.append(CODES_PAYS[m.group(1).lower()])
    m = re.search(r"<title>[^<]*\|\s*(?:emplois?|jobs?|offres?)\s+(?:au\s+|en\s+|aux\s+)?([^<|]{3,30})</title>", html_src or "", re.I | re.S)
    if m:
        out.append(nettoyer_html(m.group(1)).strip().lower())
    return out


def etiquette_hors_cible(etiquettes):
    """-> nom de l'étiquette hors cible, ou '' (une étiquette cible présente l'emporte)."""
    e = [str(x).strip().lower() for x in (etiquettes or [])]
    if any(x in ETIQUETTES_CIBLE for x in e):
        return ""
    for x in e:
        if x in ETIQUETTES_HORS_CIBLE:
            return x
    return ""


def lire_article_relais(url):
    """Lit UNE fois l'article d'un relais (cache), 3 tentatives avec pause (429, délais),
    et au moins 2 s entre deux accès au même site. Retourne (statut, html)."""
    import time as _time
    import urllib.parse as _up
    if url in _CACHE_ARTICLE:
        return _CACHE_ARTICLE[url]
    host = (_up.urlparse(url).hostname or "").replace("www.", "")
    statut, html_src = "?", ""
    for essai in range(3):
        # politesse : 2 s entre deux lectures d'un même site, plus pour ceux qui bloquent vite
        attente = PAUSE_HOTE.get(host, 2.0) - (_time.time() - _DERNIER_ACCES.get(host, 0))
        if attente > 0:
            _time.sleep(attente)
        try:
            _DERNIER_ACCES[host] = _time.time()
            r = requests.get(url, timeout=25, headers=UA_NAVIGATEUR)
            statut, html_src = getattr(r, "status_code", "?"), (r.text or "")
            # Renvoyé vers l'accueil (ou une autre page) = on n'a PAS lu l'article : on réessaie.
            final = str(getattr(r, "url", "") or url)
            if final.rstrip("/") != url.rstrip("/") and _up.urlparse(final).path.strip("/") == "":
                statut, html_src = "redirigé vers l'accueil", ""
            elif getattr(r, "ok", False) and len(html_src) > 5000:
                break
        except Exception:
            statut, html_src = "?", ""
        _time.sleep(4 + 6 * essai)   # 429 / délai : on laisse souffler le site
    if os.environ.get("MOTEUR_VERBEUX"):
        print("    · article relais : statut %s, %d car." % (statut, len(html_src)), file=sys.stderr)
    _CACHE_ARTICLE[url] = (statut, html_src if len(html_src) > 5000 else "")
    return _CACHE_ARTICLE[url]


def deballer_redirection(u):
    """google.com/url?q=…, safelinks ?url=…, ?u=… -> l'adresse réelle."""
    import urllib.parse as _up
    try:
        p = _up.urlparse(u)
        host = (p.hostname or "").lower()
        if any(k in host for k in ("google.", "safelinks", "aplitrak", "redirect", "l.facebook", "lm.facebook")):
            q = _up.parse_qs(p.query)
            for k in ("q", "url", "u", "target", "dest", "redirect"):
                if q.get(k) and str(q[k][0]).startswith("http"):
                    return _up.unquote(q[k][0])
    except Exception:
        pass
    return u


def est_relais(domaine, sources=None):
    """Vrai si ce domaine est un site relais (liste fixe + sources marquees relais)."""
    d = (domaine or "").replace("www.", "").lower()
    if not d:
        return False
    if d in DOMAINES_RELAIS or any(d.endswith("." + r) for r in DOMAINES_RELAIS):
        return True
    for s in (sources or []):
        if s.get("relais") and s.get("domaine"):
            sd = s["domaine"].replace("www.", "").lower()
            if d == sd or d.endswith("." + sd):
                return True
    return False


def liens_sortants_article(article_url, relais_domaine, confiance=None):
    """Ouvre l'article d'un RELAIS et renvoie ses liens sortants, les meilleurs d'abord :
    domaines officiels connus > PDF/candidature > site cite par un e-mail > autres.
    Chaque element : {"lien", "domaine", "email"?}. Ne leve jamais d'exception."""
    import urllib.parse as _up
    out, vus = [], set()
    emails = []
    try:
        if not article_url or not str(article_url).startswith("http"):
            return out, emails
        _st, html_src = lire_article_relais(article_url)
        if not html_src:
            return out, emails
        etq = [nettoyer_html(x).strip() for x in re.findall(r'rel=["\']category tag["\'][^>]*>(.*?)</a>', html_src, re.I | re.S)]
        etq += [nettoyer_html(x).strip() for x in re.findall(r'class=["\']meta-category["\'][^>]*>\s*<a[^>]*>(.*?)</a>', html_src, re.I | re.S)]
        etq += [x.replace("-", " ") for x in re.findall(r'/category/(?:[a-z0-9-]+/)*([a-z0-9-]+)/', html_src, re.I)[:6]]
        etq += etiquettes_pays_page(html_src)
        _ETIQUETTES_VUES[article_url] = etq[:12]
        relais = (relais_domaine or "").replace("www.", "").lower()
        confiance = confiance or {}

        def _ok_dom(dom):
            if not dom or "." not in dom:
                return False
            if relais and (dom == relais or dom.endswith("." + relais)):
                return False
            if est_relais(dom):
                return False
            return not any(dom == e or dom.endswith("." + e) for e in _EXCLUS_SORTANTS)

        # 1) liens href avec leur texte d'ancre (pour reperer « postuler », « avis », PDF)
        cands = []
        for m in re.finditer(r'<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', html_src, re.I | re.S):
            h, ancre = deballer_redirection(htmllib.unescape(m.group(1).strip())), nettoyer_html(m.group(2)).lower()
            if not h.startswith("http"):
                continue
            dom = (_up.urlparse(h).hostname or "").replace("www.", "").lower()
            if not _ok_dom(dom):
                continue
            score = 0
            if dom in confiance or any(dom.endswith("." + c) for c in confiance):
                score += 100
            if h.lower().endswith(".pdf") or ".pdf" in h.lower():
                score += 30
            if re.search(r"postul|candidat|apply|career|carri[eè]re|recrut|avis|communiqu|offre", ancre + " " + h.lower()):
                score += 20
            cands.append((score, h.split("?utm")[0].split("&utm")[0], dom))
        # 1 bis) sites cités en texte brut (« portail officiel : www.deloitte.com »)
        texte_art = nettoyer_html(html_src)[:30000]
        for m in re.finditer(r"(?:site|portail|plateforme)[^.\n]{0,40}?(?:www\.)?([a-z0-9][a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,})", texte_art, re.I):
            dom = m.group(1).lower()
            if _ok_dom(dom) and dom not in {c[2] for c in cands}:
                score = 100 if (dom in confiance or any(dom.endswith("." + c) for c in confiance)) else 10
                cands.append((score, "https://" + dom, dom))
        # 2) e-mails de candidature : le domaine de l'e-mail = site de l'organisme
        for em in re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", nettoyer_html(html_src)[:20000]):
            dm = em.split("@")[1].lower()
            if dm in _EMAILS_GENERIQUES or not _ok_dom(dm):
                continue
            emails.append(em)
            score = 100 if (dm in confiance or any(dm.endswith("." + c) for c in confiance)) else 15
            cands.append((score, "https://" + dm, dm))
        for score, h, dom in sorted(cands, key=lambda x: -x[0]):
            if dom in vus:
                continue
            vus.add(dom)
            out.append({"lien": h, "domaine": dom})
            if len(out) >= 8:
                break
    except Exception:
        pass
    return out, emails


# ===========================================================================
# RÈGLE FIXE — DOCUMENT OFFICIEL (Yvan, 06/12/2026)
# ===========================================================================
# « Si le site est officiel, les conditions de l'offre doivent être extraites et
#   publiées sur Swimpe, et le lien "page officielle" doit renvoyer au DOCUMENT
#   ORIGINAL si l'offre n'est pas sur le site. »
#
# Cas typique : une université ou un ministère publie un communiqué PAPIER (scanné,
# posté sur Facebook) que les relais recopient. Le moteur :
#   1. repère dans l'article du relais les images qui sont des SCANS de communiqué
#      (OCR : en-tête « République du Cameroun », « Communiqué », référence N/Réf…) ;
#   2. lit sur l'en-tête le site officiel imprimé (ex. univ-bertoua.cm) et vérifie
#      qu'il est dans domaines_confiance -> c'est l'organisme, pas le relais ;
#   3. ARCHIVE le scan dans le dépôt (documents/<slug>/page-N.jpg + index.html),
#      servi sur https://swimpe.com/documents/<slug>/ : c'est le « document original » ;
#   4. publie l'offre avec : description = texte OCR (les conditions), source_url =
#      la page du document, source_domaine = le site officiel de l'organisme,
#      canal « dépôt » si le communiqué dit où déposer. Le relais n'apparaît jamais.
# Si l'OCR est indisponible ou l'en-tête n'est pas reconnu, l'offre reste à valider.
MOTS_ENTETE_OFFICIEL = ("republique du cameroun", "republic of cameroon", "paix-travail-patrie",
                        "peace-work-fatherland", "communique", "n/ref", "le recteur", "le ministre",
                        "le directeur general", "appel a candidature", "avis de recrutement",
                        "république du sénégal", "république de côte d'ivoire")
DOSSIER_DOCUMENTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "documents")
URL_DOCUMENTS = "https://swimpe.com/documents/"


def _sans_accents(s):
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFD", s or "") if unicodedata.category(c) != "Mn").lower()


def ocr_image(contenu):
    """Texte d'une image (bytes) via tesseract (fra+eng). '' si tesseract absent.
    Deux passes : niveaux de gris (mise en page), puis CANAL ROUGE (un cachet ou une
    signature rouges deviennent blancs : la ligne « date limite » sous le cachet réapparaît)."""
    try:
        import io
        import pytesseract
        from PIL import Image, ImageOps
        im = Image.open(io.BytesIO(contenu)).convert("RGB")
        if im.width < 1200:  # les scans de téléphone sont petits : on agrandit pour l'OCR
            im = im.resize((im.width * 2, im.height * 2))
        gris = pytesseract.image_to_string(im.convert("L"), lang="fra+eng", config="--psm 4") or ""
        rouge = pytesseract.image_to_string(ImageOps.autocontrast(im.split()[0]), lang="fra+eng", config="--psm 6") or ""
        return gris + "\n" + rouge
    except Exception:
        return ""


def domaine_officiel_sur_entete(texte, confiance):
    """Site imprimé sur l'en-tête -> domaine de confiance. Tolère les lettres d'OCR
    fausses (« uniy-bertoua.em » lu pour univ-bertoua.cm : 1 faute sur un domaine court,
    2 sur un domaine long), jamais un relais. À défaut de site, reconnaît l'ORGANISME
    par son nom sur l'en-tête (« University of Bamenda » -> uniba.cm)."""
    tn = _sans_accents(texte)
    confiance = confiance or {}
    for brut in re.findall(r"(?:https?://)?(?:www\.)?([a-z0-9][a-z0-9.-]+\.[a-z]{2,})", tn):
        parts = brut.strip(".").split(".")
        # « avww.uniy-bertoua.em » : on essaie aussi sans les premiers morceaux (déchets d'OCR)
        for d in [".".join(parts[i:]) for i in range(0, max(1, len(parts) - 1))]:
            if est_relais(d) or d.count(".") < 1:
                continue
            if d in confiance or any(d.endswith("." + c) for c in confiance):
                return d
            for c in confiance:
                if est_relais(c) or len(c) < 8:
                    continue
                tol = 2 if len(c) >= 12 else 1
                if _lev(d, c) <= tol:
                    return c
    # nom de l'organisme sur l'en-tête (étiquette du domaine de confiance)
    for c, etiquette in confiance.items():
        if est_relais(c):
            continue
        nom = _sans_accents((etiquette or "").split("—")[0].split("(")[0]).strip()
        for variante in {nom, nom.replace("universite de", "university of"), nom.replace("university of", "universite de")}:
            if len(variante) >= 12 and variante in tn:
                return c
    return ""


def images_article(article_url, relais_domaine):
    """Images « grandes » d'un article de relais (candidates à être des scans)."""
    import urllib.parse as _up
    import time as _time
    out = []
    try:
        _st, html_src = lire_article_relais(article_url)
        if not html_src:
            return out
        bruts = []
        # <img src> / data-src / data-original / srcset (chargement différé Blogger, WordPress)
        for m in re.finditer(r'<img\b[^>]*>', html_src, re.I):
            tag = m.group(0)
            for att in ("data-src", "data-original", "data-lazy-src", "src"):
                mm = re.search(att + r'=["\']([^"\']+)["\']', tag, re.I)
                if mm and mm.group(1).startswith("http"):
                    bruts.append(mm.group(1).strip())
                    break
            ms = re.search(r'srcset=["\']([^"\']+)["\']', tag, re.I)
            if ms:
                bruts.append(ms.group(1).split(",")[-1].strip().split(" ")[0])
        # <a href="...jpg"> : Blogger enveloppe chaque image d'un lien vers la taille d'origine
        for m in re.finditer(r'<a\b[^>]*href=["\']([^"\']+\.(?:jpe?g|png|webp)(?:\?[^"\']*)?)["\']', html_src, re.I):
            bruts.append(m.group(1).strip())
        for u in bruts:
            if not u.startswith("http"):
                continue
            nom = u.rsplit("/", 1)[-1].split("?")[0].lower()
            if re.search(r"(^|[^a-z])(logo|icon|avatar|banner|emoji|button|share|sprite|pixel)([^a-z]|$)", nom) \
                    or nom.endswith((".svg", ".gif", ".webp")) and "scan" not in nom:
                continue
            # Blogger : s16000 / s320 -> on demande la taille d'origine
            u = re.sub(r"/s\d+(-rw)?/", "/s1600/", u)
            if u not in out:
                out.append(u)
    except Exception:
        pass
    return out[:6]


def document_officiel_depuis_relais(article_url, relais_domaine, confiance):
    """Cherche des scans de communiqué officiel dans l'article d'un relais.
    Retourne {"pages":[bytes], "texte":str, "domaine":str, "reference":str, "date":str} ou None."""
    pages, textes = [], []
    imgs = images_article(article_url, relais_domaine)
    verbeux = os.environ.get("MOTEUR_VERBEUX")
    if verbeux:
        print("    · document ? %d image(s) dans %s" % (len(imgs), article_url[:80]), file=sys.stderr)
    for u in imgs:
        try:
            r = requests.get(u, timeout=20, headers=UA)
            if not getattr(r, "ok", False) or len(r.content) < 40_000:
                if verbeux:
                    print("      - %s : %s octets, ignorée" % (u[-40:], len(getattr(r, "content", b""))), file=sys.stderr)
                continue   # trop petit pour être un scan lisible
            t = ocr_image(r.content)
            tn = _sans_accents(t)
            hits = sum(1 for k in MOTS_ENTETE_OFFICIEL if _sans_accents(k) in tn)
            if verbeux:
                print("      - %s : %d octets, OCR %d car., en-tête %d" % (u[-40:], len(r.content), len(t), hits), file=sys.stderr)
            if not t.strip():
                continue
            if hits >= 2 or (pages and len(t) > 400):
                pages.append(r.content)
                textes.append(t)
        except Exception as e:
            if verbeux:
                print("      - %s : erreur %s" % (u[-40:], e), file=sys.stderr)
            continue
    if not pages:
        return None
    texte = re.sub(r"[ \t]+", " ", "\n".join(textes)).strip()
    # site officiel imprimé sur l'en-tête -> doit être un domaine de confiance
    domaine = domaine_officiel_sur_entete(texte, confiance)
    if verbeux:
        vus = re.findall(r"(?:https?://)?(?:www\.)?([a-z0-9][a-z0-9.-]+\.[a-z]{2,})", _sans_accents(texte))
        print("    · document : %d page(s), domaines lus sur le scan %s -> officiel : %s"
              % (len(pages), sorted(set(vus))[:6], domaine or "AUCUN"), file=sys.stderr)
    if not domaine:
        return None   # en-tête sans site officiel connu -> reste à valider
    ref = (re.search(r"n[°o/]\s*r[eé]f\.?\s*:?\s*([A-Z0-9/ .\-]{4,40})", texte, re.I) or [None, ""])[1] if re.search(r"n[°o/]\s*r[eé]f", texte, re.I) else ""
    m = re.search(r"le\s+(\d{1,2})\s*([A-Za-zéû]{3,9})\.?\s*(\d{4})", texte)
    date_doc = " ".join(m.groups()) if m else ""
    return {"pages": pages, "texte": texte, "domaine": domaine, "reference": ref.strip(" ._"), "date": date_doc}


def archiver_document(slug, doc, titre, organisation, site_officiel):
    """Écrit documents/<slug>/page-N.jpg + index.html dans le dépôt (publié par Cloudflare).
    Retourne l'URL publique du document."""
    dossier = os.path.join(DOSSIER_DOCUMENTS, slug)
    os.makedirs(dossier, exist_ok=True)
    noms = []
    for i, b in enumerate(doc["pages"], 1):
        nom = "page-%d.jpg" % i
        with open(os.path.join(dossier, nom), "wb") as fh:
            fh.write(b)
        noms.append(nom)
    imgs = "\n".join('<div class="page"><img src="%s" alt="%s — page %d" loading="%s"></div>'
                     % (n, htmllib.escape(titre), i, "eager" if i == 1 else "lazy") for i, n in enumerate(noms, 1))
    meta = []
    if doc.get("reference"):
        meta.append("<div><b>Référence</b><br><span>%s</span></div>" % htmllib.escape(doc["reference"]))
    if doc.get("date"):
        meta.append("<div><b>Date du document</b><br><span>%s</span></div>" % htmllib.escape(doc["date"]))
    meta.append('<div><b>Site officiel</b><br><span><a href="https://%s" rel="noopener">%s</a></span></div>' % (site_officiel, site_officiel))
    page = """<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" href="/favicon.svg" type="image/svg+xml"><title>%(t)s — document officiel — Swimpe</title>
<style>:root{--encre:#EAF1FB;--encre-2:#C3D0E2;--papier:#0B2545;--blanc:#12304F;--sceau:#F28C28;--ambre:#F6C98A;--ambre-fond:#3A2A12;--vert:#4FD08A;--vert-fond:#123A28;--muet:#90A2BB;--filet:#23466B;--sans:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;--mono:ui-monospace,Menlo,Consolas,monospace}
*{margin:0;padding:0;box-sizing:border-box}body{font-family:var(--sans);font-size:16.5px;line-height:1.6;color:var(--encre);background:var(--papier)}a{color:var(--sceau)}
.wrap{max-width:860px;margin:0 auto;padding:20px clamp(16px,4vw,32px) 56px}.retour{display:inline-block;margin:6px 0 18px;padding:9px 14px;border:1px solid var(--filet);border-radius:10px;color:var(--encre);text-decoration:none;background:var(--blanc);font-weight:600}
.etiquette{display:inline-flex;gap:8px;font:600 12.5px/1 var(--mono);letter-spacing:.06em;text-transform:uppercase;color:var(--vert);background:var(--vert-fond);border:1px solid rgba(79,208,138,.35);padding:7px 11px;border-radius:999px;margin-bottom:12px}
h1{font-size:clamp(22px,4.6vw,30px);line-height:1.2;margin-bottom:8px}.sous{color:var(--encre-2);margin-bottom:18px}
.meta{display:grid;gap:6px 14px;background:var(--blanc);border:1px solid var(--filet);border-radius:14px;padding:14px 16px;margin-bottom:18px;font-size:15px}.meta span{color:var(--encre-2)}@media(min-width:620px){.meta{grid-template-columns:1fr 1fr}}
.avis{background:var(--ambre-fond);border:1px solid rgba(246,201,138,.4);border-radius:14px;padding:14px 16px;margin:0 0 20px;color:var(--ambre);font-size:15px}.avis b{color:#fff}
.page{background:#fff;border-radius:10px;overflow:hidden;box-shadow:0 10px 30px rgba(0,0,0,.35);margin:0 0 16px}.page img{display:block;width:100%%;height:auto}
.source{border-top:1px solid var(--filet);padding-top:14px;color:var(--muet);font-size:13.5px;margin-top:10px}</style></head>
<body><div class="wrap"><a class="retour" href="javascript:history.length>1?history.back():location.assign('/offres.html')">← Retour</a>
<div class="etiquette">● Document original · communiqué officiel</div><h1>%(t)s</h1>
<p class="sous">Communiqué de %(o)s, reproduit tel quel. C'est ce document qui fait foi.</p>
<div class="meta">%(m)s</div>
<div class="avis"><b>Rappel.</b> Le dépôt d'un dossier est <b>gratuit</b> : personne ne doit te demander d'argent. Vérifie la date limite sur le document.</div>
%(i)s
<p class="source">Document publié par %(o)s sur ses canaux officiels, archivé par Swimpe le %(d)s pour que le lien ne disparaisse pas. Site officiel vérifié : <a href="https://%(s)s" rel="noopener">%(s)s</a>. Swimpe n'est pas l'organisme recruteur et ne reçoit aucun dossier.</p>
</div></body></html>""" % {"t": htmllib.escape(titre), "o": htmllib.escape(organisation or site_officiel), "m": "\n".join(meta),
                           "i": imgs, "d": today(), "s": site_officiel}
    with open(os.path.join(dossier, "index.html"), "w", encoding="utf-8") as fh:
        fh.write(page)
    return URL_DOCUMENTS + slug + "/"


def publier_depuis_document(c, confiance, pays_cibles):
    """Pour un candidat venu d'un relais : si l'article contient un communiqué officiel
    scanné, l'archive et renvoie une offre publiable depuis ce document. Sinon None."""
    doc = document_officiel_depuis_relais(c.get("lien_relais", ""), (c.get("expediteur") or "").replace("relais ", ""), confiance)
    if not doc:
        return None
    verbeux = os.environ.get("MOTEUR_VERBEUX")
    titre = (c.get("sujet") or "")[:140]
    texte = doc["texte"]
    pays = detecter_pays(" ".join([titre, texte[:4000], c.get("texte_relais", "")[:2000]]), pays_cibles)
    if not pays:
        if verbeux:
            print("    · document : pays cible non détecté -> non publié", file=sys.stderr)
        return None
    expire = date_limite_texte(texte) or c.get("expire") or date_limite_texte(c.get("texte_relais", "")) or ""
    if expire and not non_expiree(expire):
        if verbeux:
            print("    · document : date limite %s déjà passée -> non publié" % expire, file=sys.stderr)
        return None
    organisation = (confiance.get(doc["domaine"], "") or "").split("—")[0].strip()[:90] or c.get("organisation", "")
    slug = re.sub(r"[^a-z0-9]+", "-", _sans_accents(organisation + " " + titre))[:70].strip("-") + "-" + hashlib.md5(c.get("lien_relais", "").encode()).hexdigest()[:6]
    url_doc = archiver_document(slug, doc, titre, organisation, doc["domaine"])
    corps = texte
    m0 = re.search(r"communiqu[eé]|avis de recrutement|appel [aà] candidature", _sans_accents(texte))
    if m0 and m0.start() < 1500:
        corps = texte[m0.start():]
    corps = re.sub(r"\n{3,}", "\n\n", corps).strip()
    desc = (corps[:3500] + "…") if len(corps) > 3500 else corps
    o = _offre({"domaine": doc["domaine"]}, c.get("id_origine") or id_stable("document", c.get("lien_relais", "")),
               detecter_type(titre, c.get("type") or "emploi"), titre, organisation, pays, "", "",
               desc, url_doc, c.get("recu_le", today()), expire or (datetime.date.today() + datetime.timedelta(days=21)).isoformat())
    # canal : e-mail officiel s'il est sur le document, sinon dépôt (adresse dans le texte)
    mode, valeur = "lien", url_doc
    for em in re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", texte):
        if verifier_domaine(em.split("@")[1].lower(), confiance)[0] == "ok":
            mode, valeur = "email", em
            break
    o["comment_postuler"] = {"mode": mode, "valeur": valeur}
    o["document_officiel"] = url_doc
    o["lien_relais"] = c.get("lien_relais", "")
    o["ajoute_par"] = "document-officiel"
    return o


def offre_vers_candidat(o, relais_domaine, confiance=None):
    """Transforme une offre lue sur un RELAIS en candidat « a valider » : l'offre ne sera
    publiee QUE depuis sa page officielle (trier_candidats), jamais depuis le relais."""
    article = o.get("source_url") or ""
    liens, emails = liens_sortants_article(article, relais_domaine, confiance)
    cp = o.get("comment_postuler") or {}
    return {
        "sujet": (o.get("titre") or "")[:160],
        "expediteur": "relais %s" % (relais_domaine or ""),
        "recu_le": o.get("publie_le") or today(),
        "liens": liens,
        "emails": emails,
        "pays": o.get("pays", ""),
        "expire": o.get("expire_le", ""),
        "type": o.get("type", ""),
        "organisation": o.get("organisation", ""),
        "lien_relais": article,
        "etiquettes": _ETIQUETTES_VUES.get(article, []),
        "id_origine": o.get("id", ""),   # la version officielle REMPLACE l'offre relais (même id)
        "texte_relais": (o.get("description") or "")[:4000],
        "statut": "a_valider",
        "_rappel": "Offre lue sur un RELAIS. Règle : on publie uniquement depuis la page "
                   "officielle de l'organisme. Si un domaine ci-dessus est bien officiel, "
                   "l'ajouter à domaines_confiance.json : la suite devient automatique.",
    }


def appliquer_regle_relais(offres, sources, confiance=None):
    """GARDE-FOU FINAL : aucune offre publiable ne doit pointer vers un relais
    (source_url ou lien de candidature). Celles qui le font deviennent des candidats.
    Retourne (offres_propres, candidats_relais)."""
    import urllib.parse as _up
    propres, cands = [], []
    for o in offres:
        cp = (o.get("comment_postuler") or {})
        urls = [o.get("source_url") or ""]
        if cp.get("mode") == "lien":
            urls.append(cp.get("valeur") or "")
        doms = [(_up.urlparse(u).hostname or "") for u in urls if str(u).startswith("http")]
        rel = next((d for d in doms if est_relais(d, sources)), None)
        if rel:
            cands.append(offre_vers_candidat(o, rel.replace("www.", "").lower(), confiance))
        else:
            propres.append(o)
    return propres, cands


def today():
    return datetime.date.today().isoformat()


def jour(iso):
    """Normalise une date (ISO ou AAAA-MM-JJTHH...) en AAAA-MM-JJ, ou '' si invalide."""
    if not iso:
        return ""
    m = re.match(r"(\d{4}-\d{2}-\d{2})", str(iso))
    return m.group(1) if m else ""


def non_expiree(expire_le):
    return bool(expire_le) and expire_le >= today()


def id_stable(prefixe, lien):
    """ID stable d'une offre (md5 du lien) : ne change pas d'une execution a l'autre."""
    h = hashlib.md5(lien.encode("utf-8", "ignore")).hexdigest()[:10]
    return "%s-%s" % (prefixe, h)


def nettoyer_html(s):
    """HTML -> texte lisible EN GARDANT LA STRUCTURE : paragraphes, titres et listes deviennent
    des sauts de ligne (les <li> des puces « • »). L'app et la vitrine s'appuient dessus pour
    afficher une offre propre (sections, listes) au lieu d'un bloc à plat."""
    if not s:
        return ""
    if "<" not in s:
        return re.sub(r"[ \t]+", " ", htmllib.unescape(s)).strip()
    s = re.sub(r"(?is)<(script|style|noscript|svg|iframe)[^>]*>.*?</\1>", " ", s)
    s = re.sub(r"(?i)<br\s*/?>", "\n", s)
    s = re.sub(r"(?i)<li[^>]*>", "\n• ", s)
    s = re.sub(r"(?i)</(p|div|li|ul|ol|tr|section|article|blockquote|dd|dt|td|th)\s*>", "\n", s)
    s = re.sub(r"(?i)</?h[1-6][^>]*>", "\n", s)
    s = re.sub(r"(?i)<(p|div|ul|ol|table|section|article|blockquote)[^>]*>", "\n", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = htmllib.unescape(s).replace("\xa0", " ")
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    s = re.sub(r" *\n *", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    s = re.sub(r"\n+(• )", r"\n\1", s)  # les puces se suivent sans ligne vide
    return s.strip()


def texte_pdf(url, source):
    """Telecharge un avis PDF officiel (taille plafonnee) et extrait le texte
    des premieres pages avec pypdf. Retourne "" si illisible (PDF scanne) ou pypdf absent."""
    try:
        from pypdf import PdfReader
    except Exception:
        return ""  # pypdf non installe : la carte reste valable (lien vers le PDF)
    import io
    try:
        r = _get(url, source)
        r.raise_for_status()
        if len(r.content) > 8_000_000:
            return ""
        lecteur = PdfReader(io.BytesIO(r.content))
        morceaux = []
        for page in lecteur.pages[:4]:
            morceaux.append(page.extract_text() or "")
        return re.sub(r"\s+", " ", " ".join(morceaux)).strip()
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# DETECTIONS (pays, type d'offre, date limite dans un texte)
# ---------------------------------------------------------------------------
PAYS_DETECT = {
    "Cameroun": ["cameroun", "cameroon", "yaound", "douala"],
    "Côte d'Ivoire": ["côte d'ivoire", "cote d'ivoire", "ivory coast", "abidjan"],
    "Sénégal": ["sénégal", "senegal", "dakar"],
}

# Pays ReliefWeb -> libelle Swimpe
PAYS_RW = {"Cameroon": "Cameroun", "Senegal": "Sénégal", "Côte d'Ivoire": "Côte d'Ivoire",
           "Cote d'Ivoire": "Côte d'Ivoire", "Ivory Coast": "Côte d'Ivoire"}


def detecter_pays(texte, pays_cibles):
    t = (texte or "").lower().replace("’", "'")
    for fr, variantes in PAYS_DETECT.items():
        if pays_cibles and fr not in pays_cibles:
            continue
        for v in variantes:
            if v in t:
                return fr
    return ""


# RÈGLE FIXE — PAYS (Yvan, 06/12/2026) : « on a même le Burkina Faso, une offre de
# Ouagadougou ». Le pays se lit dans le TEXTE de l'offre ; une source ne peut pas
# l'imposer. Si le texte nomme un pays/une capitale HORS cible et aucun pays cible,
# l'offre est jetée (journalisée), quelle que soit la source.
PAYS_HORS_CIBLE = {
    "Burkina Faso": ["burkina", "ouagadougou", "bobo-dioulasso"],
    "Mali": ["mali ", "bamako"],
    "Niger": ["niger ", "niamey"],
    "Togo": ["togo", "lomé", "lome "],
    "Bénin": ["bénin", "benin", "cotonou", "porto-novo"],
    "Guinée": ["guinée", "guinea", "conakry"],
    "Gabon": ["gabon", "libreville"],
    "Congo": ["congo", "brazzaville", "kinshasa", "rdc "],
    "Tchad": ["tchad", "chad ", "n'djamena", "ndjamena"],
    "RCA": ["centrafri", "bangui"],
    "Maroc": ["maroc", "morocco", "casablanca", "rabat"],
    "Tunisie": ["tunisie", "tunisia", "tunis "],
    "Algérie": ["algérie", "algeria", "alger "],
    "Ghana": ["ghana", "accra"],
    "Nigeria": ["nigeria", "lagos", "abuja"],
    "Rwanda": ["rwanda", "kigali"],
    "Kenya": ["kenya", "nairobi"],
    "France": ["paris ", "lyon ", "marseille"],
}


def pays_hors_cible(texte):
    """Renvoie le nom du pays HORS cible nomme dans le texte, ou ''."""
    t = " " + (texte or "").lower().replace("’", "'") + " "
    for nom, variantes in PAYS_HORS_CIBLE.items():
        if any(v in t for v in variantes):
            return nom
    return ""


def appliquer_regle_pays(offres, pays_cibles):
    """GARDE-FOU FINAL : garde une offre seulement si son texte confirme un pays cible.
    Retourne (offres_gardees, journal)."""
    gardees, journal = [], []
    for o in offres:
        texte = " ".join([o.get("titre", ""), o.get("ville", ""), o.get("organisation", ""),
                          (o.get("description") or "")[:3000]])
        cible = detecter_pays(texte, pays_cibles)
        autre = pays_hors_cible(texte)
        if autre and not cible:
            journal.append("jeté « %s » : %s (hors cible), pays annoncé par la source = %s"
                           % (o.get("titre", "")[:60], autre, o.get("pays", "")))
            continue
        if cible:
            o["pays"] = cible          # le texte fait foi, pas la source
        elif o.get("pays") not in (pays_cibles or []):
            # ni pays cible dans le texte, ni pays cible annoncé : hors périmètre
            journal.append("jeté « %s » : pays « %s » hors cible et aucun pays cible dans le texte"
                           % (o.get("titre", "")[:60], o.get("pays", "")))
            continue
        # sinon : la source annonce un pays cible et le texte ne contredit rien -> on garde
        gardees.append(o)
    return gardees, journal


def detecter_type(titre, defaut="emploi"):
    t = (titre or "").lower()
    if "concours" in t:
        return "concours"
    # mots entiers seulement : « International » ne doit pas devenir un stage
    if re.search(r"\bstag(?:e|es|iaire|iaires)\b", t) or re.search(r"\bintern(?:ship|ships|s|e|es)?\b", t):
        return "stage"
    if "volont" in t or "volunt" in t or "bénévol" in t or "benevol" in t:
        return "volontariat"
    for k in ("formation", "training", "fellow", "séminaire", "seminaire", "workshop", "bootcamp"):
        if k in t:
            return "formation"
    return defaut


def type_offre_rw(noms_type):
    t = " ".join(noms_type).lower()
    if "intern" in t or "stage" in t:
        return "stage"
    if "volunt" in t or "volont" in t:
        return "volontariat"
    if "training" in t or "formation" in t or "fellow" in t or "workshop" in t or "séminaire" in t or "seminaire" in t:
        return "formation"
    return "emploi"


def _mois_num(s):
    s = (s or "").strip(". ").lower()
    table = [("janv", 1), ("jan", 1), ("fév", 2), ("fev", 2), ("feb", 2), ("mars", 3), ("mar", 3),
             ("avr", 4), ("apr", 4), ("mai", 5), ("may", 5), ("juin", 6), ("juil", 7), ("jun", 6),
             ("jul", 7), ("août", 8), ("aout", 8), ("aug", 8), ("sept", 9), ("sep", 9),
             ("oct", 10), ("nov", 11), ("déc", 12), ("dec", 12)]
    for pref, num in table:
        if s.startswith(pref):
            return num
    return 0


def date_limite_texte(texte):
    """Cherche une date limite ('Closing date: 9 Nov 2026', 'Date limite : 30/11/2026'...)."""
    t = (texte or "").lower()
    # motif « 9 nov 2026 » / « 9 novembre 2026 »
    m = re.search(r"(?:closing date|date limite|deadline|cl[ôo]ture|avant le|au plus tard le|jusqu'au|jusqu.au)\s*[:\-]?\s*"
                  r"(\d{1,2})(?:er)?\s+([a-zéûôA-Z\.]+)\s+(\d{4})", t)
    if m:
        mois = _mois_num(m.group(2))
        if mois:
            try:
                return datetime.date(int(m.group(3)), mois, int(m.group(1))).isoformat()
            except ValueError:
                pass
    # motif « 30/11/2026 » ou « 30-11-2026 »
    m = re.search(r"(?:closing date|date limite|deadline|cl[ôo]ture|avant le)\D{0,12}?"
                  r"(\d{1,2})[/\-\.](\d{1,2})[/\-\.](\d{4})", t)
    if m:
        try:
            return datetime.date(int(m.group(3)), int(m.group(2)), int(m.group(1))).isoformat()
        except ValueError:
            pass
    return ""


def date_rss(s):
    """Date RSS (RFC822) ou Atom (ISO) -> AAAA-MM-JJ."""
    if not s:
        return ""
    s = s.strip()
    try:
        from email.utils import parsedate_to_datetime
        d = parsedate_to_datetime(s)
        if d:
            return d.date().isoformat()
    except Exception:
        pass
    return jour(s)


def _offre(source, oid, type_offre, titre, organisation, pays, ville, domaine,
           description, lien, publie_le, expire_le):
    return {
        "id": oid,
        "domaine_swimpe": "local",
        "type": type_offre,
        "titre": titre,
        "organisation": organisation,
        "pays": pays,
        "ville": ville,
        "domaine": domaine,
        "description": description,
        "comment_postuler": {"mode": "lien", "valeur": lien},
        "publie_le": publie_le,
        "expire_le": expire_le,
        "verifie": True,
        "source_url": lien,
        "source_domaine": source.get("domaine", ""),
        "methode_verif": "auto",
        "verifie_le": today(),
        "ajoute_par": "moteur",
        "profil_international": False,
    }


# ---------------------------------------------------------------------------
# CONNECTEUR RSS/ATOM generique (sans cle, sans inscription)
# ---------------------------------------------------------------------------
def fetch_rss(source, _mock=None):
    """Essaie chaque URL de flux declaree jusqu'a obtenir du XML valide. Retourne bytes/str."""
    if _mock is not None:
        return _mock
    if requests is None:
        raise RuntimeError("Le module 'requests' est requis (pip install -r requirements.txt).")
    urls = source.get("urls") or ([source["url"]] if source.get("url") else [])
    if not urls:
        raise RuntimeError("aucune URL de flux declaree (champ 'urls').")
    derniere = None
    for u in urls:
        try:
            r = _get(u, source)
            r.raise_for_status()
            debut = r.content[:2000].lower()
            if b"<rss" in debut or b"<feed" in debut or b"<?xml" in debut:
                return r.content
            derniere = RuntimeError("reponse non-XML sur %s" % u)
        except Exception as e:
            derniere = e
    raise derniere or RuntimeError("aucune URL de flux n'a repondu")


def parser_flux(donnees):
    """Parse RSS 2.0 ou Atom avec la bibliotheque standard. Retourne une liste d'items."""
    import xml.etree.ElementTree as ET
    if isinstance(donnees, str):
        donnees = donnees.encode("utf-8", "ignore")
        # neutralise une eventuelle declaration d'encodage divergente
        donnees = re.sub(rb'encoding="[^"]+"', b'encoding="utf-8"', donnees, count=1)
    root = ET.fromstring(donnees)
    items = []

    def t(el, balise):
        e = el.find(balise)
        return (e.text or "").strip() if e is not None and e.text else ""

    # RSS 2.0
    for it in root.iter("item"):
        items.append({
            "titre": t(it, "title"),
            "lien": t(it, "link"),
            "desc": t(it, "description"),
            "date": t(it, "pubDate") or t(it, "{http://purl.org/dc/elements/1.1/}date"),
            "cats": [(c.text or "").strip() for c in it.findall("category")],
        })
    if items:
        return items
    # Atom
    NS = "{http://www.w3.org/2005/Atom}"
    for it in root.iter(NS + "entry"):
        lien = ""
        for l in it.findall(NS + "link"):
            if l.get("rel") in (None, "alternate"):
                lien = l.get("href") or lien
        items.append({
            "titre": t(it, NS + "title"),
            "lien": lien,
            "desc": t(it, NS + "summary") or t(it, NS + "content"),
            "date": t(it, NS + "updated") or t(it, NS + "published"),
            "cats": [(c.get("term") or "").strip() for c in it.findall(NS + "category")],
        })
    return items


def map_rss(donnees, source, pays_cibles):
    items = parser_flux(donnees)
    fenetre = int(source.get("fenetre_jours", 21))
    exp_defaut = (datetime.date.today() + datetime.timedelta(days=fenetre)).isoformat()
    offres = []
    for it in items:
        titre = nettoyer_html(it["titre"])[:140]
        lien = (it["lien"] or "").strip()
        if not titre or not lien:
            continue
        desc = nettoyer_html(it["desc"])
        texte = " ".join([titre, desc, " ".join(it["cats"])])
        pays = source.get("pays") or detecter_pays(texte, pays_cibles)
        if not pays:
            continue  # flux mondial : on ne garde que nos pays cibles
        # date limite : trouvee dans le texte, sinon fenetre automatique
        expire = date_limite_texte(texte) or exp_defaut
        if not non_expiree(expire):
            continue
        publie = date_rss(it["date"]) or today()
        description = (desc[:2500] + "…") if len(desc) > 2500 else (
            desc or "Offre publiée sur la source. Détails et candidature sur la page officielle.")
        offres.append(_offre(
            source, id_stable(source["id"], lien),
            detecter_type(titre, source.get("type_offre", "emploi")),
            titre, source.get("organisation_defaut", ""), pays, "", "",
            description, lien, publie, expire))
        if len(offres) >= int(source.get("limite", 30)):
            break
    return offres


# ---------------------------------------------------------------------------
# CONNECTEUR ReliefWeb (API officielle ONU/OCHA, V2) — appname pre-approuve requis
# ---------------------------------------------------------------------------
def fetch_reliefweb(source, pays_cibles, _mock=None):
    if _mock is not None:
        return _mock
    if requests is None:
        raise RuntimeError("Le module 'requests' est requis (pip install -r requirements.txt).")
    base = source.get("api_base", "https://api.reliefweb.int/v2")
    appname = (source.get("appname") or "").strip()
    if not appname:
        raise RuntimeError(
            "appname ReliefWeb manquant. Depuis le 01/11/2025, ReliefWeb exige un appname "
            "PRE-APPROUVE. Demande-le ici : https://apidoc.reliefweb.int/parameters#appname "
            "puis colle-le dans sources.json (source 'reliefweb', champ \"appname\")."
        )
    url = "%s/jobs?appname=%s" % (base.rstrip("/"), appname)
    body = {
        "filter": {"field": "country", "value": source.get("pays_reliefweb", [])},
        "fields": {"include": ["title", "source.name", "country.name", "city.name",
                               "date.created", "date.closing", "url_alias", "type.name",
                               "career_categories.name"]},
        "limit": source.get("limite", 40),
        "sort": ["date.created:desc"],
    }
    r = requests.post(url, json=body, timeout=30)
    if r.status_code in (401, 403):
        raise RuntimeError(
            "ReliefWeb a refuse l'appname (%s). Verifie qu'il est bien approuve et actif." % r.status_code)
    if r.status_code == 410:
        raise RuntimeError(
            "Endpoint ReliefWeb supprime (410). Verifie api_base (doit etre https://api.reliefweb.int/v2).")
    r.raise_for_status()
    return r.json().get("data", [])


# ---------------------------------------------------------------------------
# CONNECTEUR UN CAREERS (careers.un.org) — API JSON publique du portail ONU.
# Le flux RSS officiel ne donne presque aucun texte ; l'API que lit la page web
# elle-meme fournit TOUTES les offres avec description complete et lieu d'affectation.
# ---------------------------------------------------------------------------
def fetch_un_careers(source, _mock=None):
    if _mock is not None:
        return _mock
    if requests is None:
        raise RuntimeError("Le module 'requests' est requis.")
    base = source.get("api_base", "https://careers.un.org/api/public/opening/jo")
    par_page = int(source.get("par_page", 100))
    pages_max = int(source.get("pages_max", 6))
    tous = []
    for page in range(pages_max):
        corps = {"filterConfig": {"jle": [], "jc": []},
                 "pagination": {"page": page, "itemPerPage": par_page,
                                "sortBy": "startDate", "sortDirection": -1}}
        r = requests.post(base + "/list/filteredV2/en", json=corps,
                          timeout=int(source.get("timeout", 40)),
                          headers={**UA, "Accept": "application/json",
                                   "Content-Type": "application/json"})
        r.raise_for_status()
        data = (r.json() or {}).get("data") or {}
        liste = data.get("list") or []
        tous += liste
        if len(liste) < par_page or len(tous) >= int(data.get("count") or 0):
            break
    return tous


def _un_texte(v):
    """Aplatit une valeur de l'API ONU (chaine, dict {Description/name}, liste) en texte lisible."""
    if v is None:
        return ""
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, dict):
        for k in ("Description", "description", "name", "Name", "label", "value"):
            if isinstance(v.get(k), str) and v[k].strip():
                return v[k].strip()
        return ""
    if isinstance(v, (list, tuple)):
        return ", ".join(t for t in (_un_texte(x) for x in v) if t)
    return str(v).strip()


def _un_villes(duty, pays_cibles):
    """Liste des lieux d'affectation -> (pays detecte, libelle de ville lisible)."""
    villes = [v for v in (_un_texte(x) for x in (duty if isinstance(duty, list) else [duty])) if v]
    # l'API renvoie souvent les villes EN MAJUSCULES : on remet une casse lisible + accents usuels
    villes = [v.title() if v.isupper() else v for v in villes]
    villes = [{"Yaounde": "Yaoundé", "Ndjamena": "N'Djamena", "Lome": "Lomé", "Niamey": "Niamey"}.get(v, v) for v in villes]
    chez_nous = [v for v in villes if detecter_pays(v, pays_cibles or [])]
    if chez_nous:
        pays = detecter_pays(chez_nous[0], pays_cibles or [])
        autres = len(villes) - len(chez_nous)
        ville = ", ".join(chez_nous[:3]) + (
            ((" (+ %d autres lieux)" % autres) if autres > 1 else " (+ 1 autre lieu)") if autres > 0 else "")
    else:
        pays = ""
        ville = ", ".join(villes[:3]) + ((" (+ %d autres)" % (len(villes) - 3)) if len(villes) > 3 else "")
    return pays, ville


def map_un_careers(items, source, pays_cibles=None):
    offres = []
    for it in items or []:
        jid = it.get("jobId") or it.get("id")
        titre = nettoyer_html(_un_texte(it.get("postingTitle") or it.get("jobTitle")))[:140]
        if not jid or not titre:
            continue
        pays, ville = _un_villes(it.get("dutyStation"), pays_cibles)
        if not pays:
            pays = detecter_pays(titre, pays_cibles or [])
        if not pays:
            continue  # offre hors de nos pays
        expire = jour(it.get("endDate")) or ""
        if not expire or not non_expiree(expire):
            continue
        desc = nettoyer_html(_un_texte(it.get("jobDescription")))
        niveau = _un_texte(it.get("jobLevel"))
        dept = nettoyer_html(_un_texte(it.get("dept")) or _un_texte(it.get("departmentDescr")))[:120]
        entete = " · ".join(x for x in [
            ("Lieu d'affectation : " + ville) if ville else "",
            ("Niveau : " + niveau) if niveau else "",
            ("Département : " + dept) if dept else ""] if x)
        description = ((entete + "\n\n") if entete else "") + (desc[:2500] + ("…" if len(desc) > 2500 else ""))
        if len(description) < 40:
            description = "Offre publiée sur le portail officiel des Nations Unies. Détails et candidature sur la page officielle."
        lien = "https://careers.un.org/jobSearchDescription/%s?language=en" % jid
        organisation = source.get("organisation_defaut", "Nations Unies (Secrétariat)")
        if dept and 3 < len(dept) <= 80:
            organisation = "ONU · " + dept
        offres.append(_offre(
            source, id_stable(source["id"], lien), detecter_type(titre, "emploi"),
            titre, organisation, pays, ville, "", description, lien,
            jour(it.get("startDate")) or today(), expire))
        if len(offres) >= int(source.get("limite", 40)):
            break
    return offres


# ---------------------------------------------------------------------------
# CONNECTEUR Oracle HCM « Candidate Experience » (PNUD / UNFPA « Quantum », banques, groupes)
# Methode « porte de service » : la page …/hcmUI/CandidateExperience/… est une appli
# JavaScript illisible, mais elle lit elle-meme une API REST publique. On l'utilise.
#   liste   : {host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions
#             ?onlyData=true&expand=requisitionList.secondaryLocations
#             &finder=findReqs;siteNumber={site},limit={n},offset={o},sortBy=POSTING_DATES_DESC
#   details : {host}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails
#             ?expand=all&onlyData=true&finder=ById;siteNumber={site},Id="{id}"
#   page    : {host}/hcmUI/CandidateExperience/{langue}/sites/{site}/job/{id}
# ---------------------------------------------------------------------------
def _oracle_texte(v):
    if v is None:
        return ""
    if isinstance(v, (str, int, float)):
        return str(v).strip()
    if isinstance(v, dict):
        for k in ("Name", "name", "Description", "description", "label", "value"):
            if isinstance(v.get(k), str) and v[k].strip():
                return v[k].strip()
        return ""
    if isinstance(v, (list, tuple)):
        return ", ".join(t for t in (_oracle_texte(x) for x in v) if t)
    return str(v)


def fetch_oracle_hcm(source, pays_cibles, _mock=None):
    """Lit la liste, garde les offres de nos pays, puis va chercher le detail de chacune."""
    if _mock is not None:
        return _mock
    if requests is None:
        raise RuntimeError("Le module 'requests' est requis.")
    host = source["host"].rstrip("/")
    site = source.get("site", "CX_1")
    par_page = int(source.get("par_page", 100))
    pages_max = int(source.get("pages_max", 3))
    entetes = {**UA, "Accept": "application/json"}
    gardes = []
    for page in range(pages_max):
        url = ("%s/hcmRestApi/resources/latest/recruitingCEJobRequisitions?onlyData=true"
               "&expand=requisitionList.secondaryLocations"
               "&finder=findReqs;siteNumber=%s,limit=%d,offset=%d,sortBy=POSTING_DATES_DESC"
               % (host, site, par_page, page * par_page))
        r = requests.get(url, headers=entetes, timeout=int(source.get("timeout", 40)))
        r.raise_for_status()
        items = (r.json() or {}).get("items") or []
        reqs = (items[0].get("requisitionList") if items else None) or []
        for it in reqs:
            lieu = " ".join(_oracle_texte(it.get(k)) for k in
                            ("PrimaryLocation", "PrimaryLocationCountry", "secondaryLocations", "Title"))
            if detecter_pays(lieu, pays_cibles):
                gardes.append(it)
        if len(reqs) < par_page or len(gardes) >= int(source.get("limite", 40)):
            break
    # details (texte complet) pour chaque offre gardee
    resultats = []
    for it in gardes[: int(source.get("limite", 40))]:
        det = {}
        try:
            url = ("%s/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
                   "?expand=all&onlyData=true&finder=ById;siteNumber=%s,Id=%%22%s%%22"
                   % (host, site, it.get("Id")))
            rd = requests.get(url, headers=entetes, timeout=int(source.get("timeout", 40)))
            if rd.ok:
                det = ((rd.json() or {}).get("items") or [{}])[0] or {}
        except Exception:
            det = {}
        resultats.append((it, det))
    return resultats


def map_oracle_hcm(resultats, source, pays_cibles=None):
    fenetre = int(source.get("fenetre_jours", 30))
    exp_def = (datetime.date.today() + datetime.timedelta(days=fenetre)).isoformat()
    langue = source.get("langue", "en")
    offres = []
    for it, det in resultats or []:
        rid = str(it.get("Id") or det.get("Id") or "").strip()
        titre = nettoyer_html(_oracle_texte(it.get("Title") or det.get("Title")))[:140]
        if not rid or not titre:
            continue
        lieu = _oracle_texte(it.get("PrimaryLocation") or det.get("PrimaryLocation"))
        autres = _oracle_texte(it.get("secondaryLocations"))
        # le lieu principal d'abord, puis les lieux secondaires et le titre
        pays = (detecter_pays(lieu + " " + _oracle_texte(it.get("PrimaryLocationCountry")), pays_cibles or [])
                or detecter_pays(autres + " " + titre, pays_cibles or []))
        if not pays:
            continue
        expire = (jour(det.get("ExternalPostedEndDate") or det.get("PostingEndDate") or det.get("ExpirationDate")
                       or it.get("ExternalPostedEndDate") or it.get("PostingEndDate"))
                  or exp_def)
        if not non_expiree(expire):
            continue
        morceaux = []
        for cle, etiquette in (("ShortDescriptionStr", ""), ("ExternalDescriptionStr", ""),
                               ("ExternalResponsibilitiesStr", "Responsabilités : "),
                               ("ExternalQualificationsStr", "Qualifications : ")):
            v = nettoyer_html(_oracle_texte(det.get(cle) or it.get(cle)))
            if v:
                morceaux.append(etiquette + v)
        corps = "\n\n".join(morceaux)
        def _champ(etiquette, *cles):
            for c in cles:
                v = _oracle_texte(det.get(c) or it.get(c))
                if v:
                    return etiquette + v
            return ""
        entete = " · ".join(x for x in [
            ("Lieu : " + lieu) if lieu else "",
            _champ("Organisation : ", "Organization"),
            _champ("Type de contrat : ", "ContractType"),
            _champ("Grade : ", "JobGrade"),
            _champ("Niveau d'études : ", "StudyLevel"),
            _champ("Famille : ", "JobFamily"),
            _champ("Postes ouverts : ", "NumberOfOpenings"),
            ("Date limite : " + expire) if expire != exp_def else ""] if x)
        description = ((entete + "\n\n") if entete else "") + corps[:3500]
        if len(description) < 40:
            description = "Offre publiée sur le portail officiel de l'organisation. Détails et candidature sur la page officielle."
        ville = lieu.split(",")[0].strip() if lieu else ""
        lien = "%s/hcmUI/CandidateExperience/%s/sites/%s/job/%s" % (
            source["host"].rstrip("/"), langue, source.get("site", "CX_1"), rid)
        offres.append(_offre(
            source, id_stable(source["id"], lien), detecter_type(titre, "emploi"),
            titre, source.get("organisation_defaut", ""), pays, ville, "", description, lien,
            jour(det.get("ExternalPostedStartDate") or it.get("PostedDate") or det.get("PostedDate")) or today(), expire))
    return offres


def map_reliefweb(jobs, source):
    offres = []
    for j in jobs:
        f = j.get("fields", {})
        pays = ""
        for c in (f.get("country") or []):
            nom = PAYS_RW.get(c.get("name", ""), c.get("name", ""))
            if nom in PAYS_RW.values():
                pays = nom
                break
        if not pays:
            continue
        expire = jour((f.get("date") or {}).get("closing"))
        if not non_expiree(expire):
            continue
        org = (f.get("source") or [{}])[0].get("name", "")
        ville = (f.get("city") or [{}])[0].get("name", "")
        domaine = (f.get("career_categories") or [{}])[0].get("name", "")
        types = [x.get("name", "") for x in (f.get("type") or [])]
        lien = f.get("url_alias") or ("https://reliefweb.int/node/%s" % j.get("id"))
        offres.append(_offre(
            source, "rw-" + str(j.get("id")), type_offre_rw(types),
            (f.get("title") or "").strip(), org.strip(), pays, ville.strip(), domaine.strip(),
            "Offre publiée via ReliefWeb (ONU/OCHA). Détails et candidature sur la page officielle.",
            lien, jour((f.get("date") or {}).get("created")), expire))
    return offres


# ---------------------------------------------------------------------------
# CONNECTEUR Jooble (API officielle, cle gratuite par formulaire)
# ---------------------------------------------------------------------------
def fetch_jooble(source, _mock=None):
    """Interroge Jooble pour chaque requete declaree. Retourne [(pays, [jobs...]), ...]."""
    if _mock is not None:
        return _mock
    if requests is None:
        raise RuntimeError("Le module 'requests' est requis (pip install -r requirements.txt).")
    cle = (source.get("api_key") or "").strip()
    if not cle:
        raise RuntimeError(
            "cle API Jooble manquante. Demande-la (gratuite) via le formulaire "
            "https://jooble.org/api/about — recue par e-mail — puis colle-la dans "
            "sources.json (source 'jooble', champ \"api_key\").")
    resultats = []
    for req in source.get("requetes", []):
        host = (req.get("host") or "https://jooble.org").rstrip("/")
        r = requests.post("%s/api/%s" % (host, cle),
                          json={"keywords": req.get("mots_cles", ""),
                                "location": req.get("localisation", "")},
                          timeout=30, headers=UA)
        r.raise_for_status()
        resultats.append((req.get("pays", ""), r.json().get("jobs", [])))
    return resultats


def map_jooble(resultats, source):
    fenetre = int(source.get("fenetre_jours", 14))
    exp = (datetime.date.today() + datetime.timedelta(days=fenetre)).isoformat()
    cap = int(source.get("limite", 25))
    offres = []
    for pays, jobs in resultats:
        n_pays = 0
        for jb in jobs:
            if n_pays >= cap:
                break  # limite par pays/requete
            titre = nettoyer_html(jb.get("title", ""))[:140]
            lien = (jb.get("link") or "").strip()
            if not titre or not lien:
                continue
            desc = nettoyer_html(jb.get("snippet", ""))
            description = (desc[:2500] + "…") if len(desc) > 2500 else (
                desc or "Offre agrégée par Jooble. Détails et candidature sur l'annonce d'origine.")
            offres.append(_offre(
                source, id_stable("jb", lien), detecter_type(titre, "emploi"),
                titre, nettoyer_html(jb.get("company", "")), pays,
                nettoyer_html(jb.get("location", "")), "",
                description, lien, jour(jb.get("updated")) or today(), exp))
            n_pays += 1
    return offres


# ---------------------------------------------------------------------------
# CONNECTEUR Workable (portails type apply.workable.com/giz-kamerun)
# API JSON publique du widget : /api/v1/widget/accounts/<compte>?details=true
# ---------------------------------------------------------------------------
def fetch_workable(source, _mock=None):
    if _mock is not None:
        return _mock
    if requests is None:
        raise RuntimeError("Le module 'requests' est requis.")
    url = "https://apply.workable.com/api/v1/widget/accounts/%s?details=true" % source["compte"]
    r = _get(url, source)
    r.raise_for_status()
    return r.json().get("jobs", [])


def map_workable(jobs, source, pays_cibles):
    fenetre = int(source.get("fenetre_jours", 21))
    exp = (datetime.date.today() + datetime.timedelta(days=fenetre)).isoformat()
    offres = []
    for jb in jobs:
        titre = nettoyer_html(jb.get("title", ""))[:140]
        lien = (jb.get("url") or jb.get("application_url") or "").strip()
        if not titre or not lien:
            continue
        lieu = " ".join(str(jb.get(k, "") or "") for k in ("city", "country", "state"))
        pays = source.get("pays") or detecter_pays(titre + " " + lieu, pays_cibles)
        if not pays:
            continue
        desc = nettoyer_html(jb.get("description", ""))
        description = (desc[:2500] + "…") if len(desc) > 2500 else (
            desc or "Offre publiée sur le portail officiel de recrutement.")
        offres.append(_offre(
            source, id_stable(source["id"], lien), detecter_type(titre, "emploi"),
            titre, source.get("organisation_defaut", source.get("libelle", "")), pays,
            nettoyer_html(str(jb.get("city", "") or "")), "",
            description, lien, jour(jb.get("created_at")) or today(), exp))
        if len(offres) >= int(source.get("limite", 25)):
            break
    return offres


# ---------------------------------------------------------------------------
# CONNECTEUR Workday (portails type worldvision.wd1.myworkdayjobs.com)
# API JSON publique des sites carrieres : POST /wday/cxs/<tenant>/<site>/jobs
# ---------------------------------------------------------------------------
def fetch_workday(source, _mock=None):
    if _mock is not None:
        return _mock
    if requests is None:
        raise RuntimeError("Le module 'requests' est requis.")
    hote = source["tenant"]                       # ex: worldvision.wd1
    tenant = hote.split(".")[0]
    site = source["site"]                         # ex: WorldVisionInternational
    url = "https://%s.myworkdayjobs.com/wday/cxs/%s/%s/jobs" % (hote, tenant, site)
    # Workday CXS : limite MAX 20 par requete -> on pagine jusqu'a limite_totale
    cap = min(int(source.get("limite_api", 20)), 20)
    total = int(source.get("limite_totale", 60))
    import time as _time
    recherches = source.get("recherches") or [source.get("recherche", "")]
    pause = float(source.get("pause", 3.0))  # Workday renvoie 429 si l'on enchaîne trop vite
    posts, vus = [], set()
    for recherche in recherches:  # une recherche par pays pour les portails mondiaux (PAM, HCR…)
        offset = 0
        while offset < total:
            _time.sleep(pause)
            corps = {"limit": cap, "offset": offset, "searchText": recherche, "appliedFacets": {}}
            r = requests.post(url, json=corps, timeout=int(source.get("timeout", 30)),
                              headers={**UA, "Accept": "application/json",
                                       "Content-Type": "application/json"},
                              verify=source.get("verify_ssl", True))
            r.raise_for_status()
            lot = r.json().get("jobPostings", [])
            for p in lot:
                if p.get("externalPath") not in vus:
                    vus.add(p.get("externalPath"))
                    posts.append(p)
            if len(lot) < cap:
                break
            offset += cap
    return posts


def map_workday(posts, source, pays_cibles):
    fenetre = int(source.get("fenetre_jours", 21))
    exp = (datetime.date.today() + datetime.timedelta(days=fenetre)).isoformat()
    base = "https://%s.myworkdayjobs.com/%s" % (source["tenant"], source["site"])
    offres = []
    for p in posts:
        titre = nettoyer_html(p.get("title", ""))[:140]
        chemin = p.get("externalPath", "")
        if not titre or not chemin:
            continue
        lieu = nettoyer_html(str(p.get("locationsText", "") or ""))
        pays = source.get("pays") or detecter_pays(titre + " " + lieu, pays_cibles)
        if not pays:
            continue
        lien = base + chemin
        offres.append(_offre(
            source, id_stable(source["id"], lien), detecter_type(titre, "emploi"),
            titre, source.get("organisation_defaut", source.get("libelle", "")), pays,
            lieu, "", "Offre publiée sur le portail officiel de recrutement. "
            "Détails et candidature sur la page officielle.",
            lien, today(), exp))
        if len(offres) >= int(source.get("limite", 25)):
            break
    return offres


# ---------------------------------------------------------------------------
# CONNECTEUR SuccessFactors (portails carrières « Career Site Builder » :
# careers.unesco.org, careers.icrc.org, jobs.plan-international.org, jobs.enabel.be…)
#   Liste : /search/?q=&sortColumn=referencedate&sortDirection=desc&startrow=N (25 par page),
#   lignes <tr class="data-row"> avec a.jobTitle-link et span.jobLocation.
#   Le PAYS se lit dans la colonne lieu (règle pays : jamais imposé par la source).
#   Détail : la page /job/…/ porte un JSON-LD JobPosting (description HTML, datePosted,
#   validThrough, employmentType) -> description structurée + vraie date limite.
# ---------------------------------------------------------------------------
def fetch_successfactors(source, _mock=None):
    if _mock is not None:
        return _mock
    if requests is None:
        raise RuntimeError("Le module 'requests' est requis.")
    base = source["url"].rstrip("/")
    if source.get("sitemap"):
        # Portail dont la page de recherche est construite en JavaScript (CICR) : on lit le
        # sitemap.xml, qui liste toutes les offres /job/<Ville-(CODE)-Intitulé>/<id>/.
        r = _get(base + "/sitemap.xml", source)
        r.raise_for_status()
        return {"sitemap": r.text}
    chemin = source.get("chemin_recherche", "/search/?q=&sortColumn=referencedate&sortDirection=desc&startrow=%d")
    pas = int(source.get("par_page", 25))
    pages = []
    for i in range(int(source.get("pages_max", 4))):
        r = _get(base + (chemin % (i * pas)), source)
        r.raise_for_status()
        pages.append(r.text)
        if ("startrow=%d" % ((i + 1) * pas)) not in r.text:
            break
    return pages


def _sf_jsonld(html_src):
    """Premier bloc JSON-LD de type JobPosting d'une page, ou {}."""
    for m in re.finditer(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', html_src, re.S | re.I):
        try:
            d = json.loads(htmllib.unescape(m.group(1).strip()))
        except Exception:
            continue
        for it in (d if isinstance(d, list) else [d]):
            if isinstance(it, dict) and str(it.get("@type", "")).lower() == "jobposting":
                return it
    return {}


def _sf_date(v):
    """Date SuccessFactors -> AAAA-MM-JJ : ISO, ou « Thu Dec 03 00:00:00 UTC 2026 » (microdonnées)."""
    v = str(v or "").strip()
    if not v:
        return ""
    d = jour(v)
    if d:
        return d
    for fmt in ("%a %b %d %H:%M:%S %Z %Y", "%a %b %d %H:%M:%S %Y", "%d %b %Y", "%b %d, %Y"):
        try:
            return datetime.datetime.strptime(v, fmt).date().isoformat()
        except ValueError:
            continue
    return ""


def _sf_microdonnees(html_src):
    """<meta itemprop="datePosted|validThrough|employmentType" content="…"> (pages sans JSON-LD)."""
    out = {}
    for m in re.finditer(r'<meta\s+itemprop="(datePosted|validThrough|employmentType)"\s+content="([^"]*)"', html_src, re.I):
        out[m.group(1)] = htmllib.unescape(m.group(2))
    return out


def _sf_detail(url, source):
    """Lit la page d'une offre SuccessFactors : (description structurée, publie_le, expire_le, type_emploi)."""
    try:
        r = _get(url, source)
        r.raise_for_status()
    except Exception:
        return "", "", "", ""
    html_src = r.text
    jp = _sf_jsonld(html_src) or _sf_microdonnees(html_src)
    desc = nettoyer_html(jp.get("description", "")) if jp else ""
    if not desc and BeautifulSoup is not None:
        soup = BeautifulSoup(html_src, "html.parser")
        el = soup.select_one(".jobdescription, .job-description, #content .joblayouttoken")
        if el:
            desc = nettoyer_html(str(el))
    publie = _sf_date(jp.get("datePosted", "")) if jp else ""
    expire = _sf_date(jp.get("validThrough", "")) if jp else ""
    if not expire:
        expire = date_limite_texte(desc) or ""
    typ = jp.get("employmentType", "") if jp else ""
    if isinstance(typ, list):
        typ = " ".join(str(x) for x in typ)
    return desc, publie, expire, str(typ or "")


def _sf_titre_page(html_src):
    """Titre d'une page d'offre SuccessFactors : <h1 class=jobTitle>, sinon <title> sans « Job Details | X »."""
    if BeautifulSoup is not None:
        soup = BeautifulSoup(html_src, "html.parser")
        h = soup.select_one("h1.jobTitle, .jobTitle h1, h1[itemprop='title'], span[itemprop='title']")
        if h and h.get_text(strip=True):
            return re.sub(r"\s+", " ", h.get_text(" ", strip=True))[:140]
    m = re.search(r"<title>(.*?)</title>", html_src, re.S | re.I)
    t = htmllib.unescape(m.group(1)).strip() if m else ""
    t = re.sub(r"\s*(Job Details|Détails du poste|Détails de l'offre)\s*\|.*$", "", t, flags=re.I)
    return re.sub(r"\s+", " ", t.split(" | ")[0])[:140]


def map_successfactors_sitemap(xml_txt, source, pays_cibles=None):
    """Offres SuccessFactors depuis le sitemap : ville lue dans l'adresse, le reste dans la page."""
    from urllib.parse import unquote
    fenetre = int(source.get("fenetre_jours", 21))
    exp_def = (datetime.date.today() + datetime.timedelta(days=fenetre)).isoformat()
    organisation = source.get("organisation_defaut", source.get("libelle", ""))
    details_max = int(source.get("details_max", 20))
    offres, lus = [], 0
    for lien in sorted(set(re.findall(r"<loc>\s*(https?://[^<\s]+/job/[^<\s]+)\s*</loc>", xml_txt))):
        slug = unquote(lien.split("/job/", 1)[1]).replace("-", " ")
        pays = detecter_pays(slug, pays_cibles or [])
        if not pays:
            continue
        if lus >= details_max:
            break
        lus += 1
        try:
            r = _get(lien, source)
            r.raise_for_status()
        except Exception:
            continue
        html_src = r.text
        titre = _sf_titre_page(html_src)
        if not titre:
            continue
        jp = _sf_jsonld(html_src) or _sf_microdonnees(html_src)
        desc = nettoyer_html(jp.get("description", "")) if jp else ""
        if not desc and BeautifulSoup is not None:
            el = BeautifulSoup(html_src, "html.parser").select_one(".jobdescription, .job-description")
            if el:
                desc = nettoyer_html(str(el))
        if not desc:
            desc = ("Offre publiée sur le portail officiel de recrutement de %s. "
                    "Détails et candidature sur la page officielle." % organisation)
        desc = (desc[:3500] + "…") if len(desc) > 3500 else desc
        publie = (_sf_date(jp.get("datePosted", "")) if jp else "") or today()
        expire = (_sf_date(jp.get("validThrough", "")) if jp else "") or date_limite_texte(desc) or exp_def
        if not non_expiree(expire):
            continue
        typ = str(jp.get("employmentType", "") if jp else "").lower()
        type_o = "stage" if "intern" in typ else ("volontariat" if "volunt" in typ else detecter_type(titre, "emploi"))
        ville = re.split(r"\s*\(", slug, 1)[0].strip()[:40]
        offres.append(_offre(source, id_stable(source["id"], lien), type_o, titre, organisation,
                             pays, ville, "", desc, lien, publie, expire))
        if len(offres) >= int(source.get("limite", 30)):
            break
    return offres


def map_successfactors(pages, source, pays_cibles=None):
    if isinstance(pages, dict) and "sitemap" in pages:
        return map_successfactors_sitemap(pages["sitemap"], source, pays_cibles)
    if BeautifulSoup is None:
        raise RuntimeError("Le module 'beautifulsoup4' est requis.")
    from urllib.parse import urljoin
    if isinstance(pages, str):
        pages = [pages]
    base = source["url"].rstrip("/")
    fenetre = int(source.get("fenetre_jours", 21))
    exp_def = (datetime.date.today() + datetime.timedelta(days=fenetre)).isoformat()
    details_max = int(source.get("details_max", 20))
    organisation = source.get("organisation_defaut", source.get("libelle", ""))
    vus, offres, lus = set(), [], 0
    for html_src in pages:
        soup = BeautifulSoup(html_src, "html.parser")
        for tr in soup.select("tr.data-row"):
            a = tr.select_one("a.jobTitle-link") or tr.select_one("a[href*='/job/']")
            if a is None:
                continue
            titre = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).strip()[:140]
            href = a.get("href") or ""
            if not titre or not href:
                continue
            lien = urljoin(base + "/", htmllib.unescape(href))
            if lien in vus:
                continue
            vus.add(lien)
            loc = tr.select_one(".jobLocation")
            lieu = re.sub(r"\s+", " ", loc.get_text(" ", strip=True)).strip() if loc else ""
            ligne = re.sub(r"\s+", " ", tr.get_text(" ", strip=True))
            # Pays : lu dans le lieu, sinon dans le titre ou le reste de la ligne (portails sans
            # colonne jobLocation, ex. Plan International). Rien de connu -> on passe.
            pays = detecter_pays(" ".join([lieu, titre, ligne]), pays_cibles or [])
            if not pays:
                continue
            if not lieu:
                mv = re.search(r"(Yaound[ée]|Douala|Garoua|Maroua|Bamenda|Buea|Bertoua|Dakar|Thi[èe]s|Saint-Louis|Ziguinchor|Abidjan|Bouak[ée]|Yamoussoukro|San[- ]P[ée]dro)", ligne, re.I)
                lieu = mv.group(1) if mv else ""
            m = re.search(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b", ligne)  # colonne « date limite » J/M/AAAA
            expire = "%s-%02d-%02d" % (m.group(3), int(m.group(2)), int(m.group(1))) if m else ""
            desc = ("Offre publiée sur le portail officiel de recrutement de %s. "
                    "Détails et candidature sur la page officielle." % organisation)
            publie, typ_emploi = today(), ""
            if lus < details_max:
                lus += 1
                d_desc, d_pub, d_exp, typ_emploi = _sf_detail(lien, source)
                if d_desc:
                    desc = (d_desc[:3500] + "…") if len(d_desc) > 3500 else d_desc
                if d_pub:
                    publie = d_pub
                if not expire and d_exp:
                    expire = d_exp
            if not expire:
                expire = exp_def
            if not non_expiree(expire):
                continue
            t = typ_emploi.lower()
            type_o = "stage" if "intern" in t else ("volontariat" if "volunt" in t else detecter_type(titre, "emploi"))
            ville = lieu.split(",")[0].strip() if lieu else ""
            offres.append(_offre(source, id_stable(source["id"], lien), type_o, titre, organisation,
                                 pays, ville, "", desc, lien, publie, expire))
            if len(offres) >= int(source.get("limite", 30)):
                return offres
    return offres


# ---------------------------------------------------------------------------
# CONNECTEUR WordPress REST API (type Coordination Sud : /wp-json/wp/v2/<endpoint>)
# API JSON ouverte, filtrable par taxonomie pays. Champs riches (acf).
# ---------------------------------------------------------------------------
def date_souple(v):
    """Normalise une date ISO, DD/MM/YYYY ou AAAAMMJJ (ACF) -> AAAA-MM-JJ."""
    if not v:
        return ""
    v = str(v).strip()
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", v)
    if m:
        return m.group(0)
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})$", v)
    if m:
        return "%s-%02d-%02d" % (m.group(3), int(m.group(2)), int(m.group(1)))
    m = re.match(r"^(\d{4})(\d{2})(\d{2})$", v)
    if m:
        return "%s-%s-%s" % (m.group(1), m.group(2), m.group(3))
    return jour(v)


def fetch_wp_rest(source, _mock=None):
    if _mock is not None:
        return _mock
    if requests is None:
        raise RuntimeError("Le module 'requests' est requis.")
    base = source["api_base"].rstrip("/")
    endpoint = source.get("endpoint", "posts")
    tax = source.get("taxonomie", "")
    per = int(source.get("per_page", 100))
    resultats = []
    for pays, tid in source.get("pays_ids", {}).items():
        params = "per_page=%d&page=1" % per
        if tax and tid:
            params += "&%s=%s" % (tax, tid)
        url = "%s/%s?%s" % (base, endpoint, params)
        try:
            r = _get(url, source)
            r.raise_for_status()
            resultats.append((pays, r.json()))
        except Exception as e:
            print("  ! %s (%s) wp_rest: %s" % (source["id"], pays, e), file=sys.stderr)
    return resultats


def map_wp_rest(resultats, source):
    fenetre = int(source.get("fenetre_jours", 30))
    exp_def = (datetime.date.today() + datetime.timedelta(days=fenetre)).isoformat()
    offres = []
    for pays, posts in resultats:
        if not isinstance(posts, list):
            continue
        for p in posts:
            t = p.get("title", {})
            titre = nettoyer_html(t.get("rendered", "") if isinstance(t, dict) else str(t))[:140]
            acf = p.get("acf", {}) or {}
            lien_postuler = (acf.get("lien-postuler") or "").strip()
            lien = lien_postuler or (p.get("link") or "").strip()
            if not titre or not lien:
                continue
            expire = date_souple(acf.get("date-fin-validite")) or exp_def
            if not non_expiree(expire):
                continue
            mode, val = "lien", lien
            email = (acf.get("email_contact") or "").strip()
            if email and "@" in email and not lien_postuler:
                mode, val = "email", email
            ville = nettoyer_html(str(acf.get("ville", "") or ""))
            # Le VRAI texte de l'annonce (l'API WordPress le fournit) : il sert de texte de
            # secours à l'usine quand la page de candidature (ATS externe) bloque les robots.
            contenu = p.get("content", {}) or {}
            corps = nettoyer_html(contenu.get("rendered", "") if isinstance(contenu, dict) else "")
            if len(corps) < 200:
                extrait = p.get("excerpt", {}) or {}
                corps = nettoyer_html(extrait.get("rendered", "") if isinstance(extrait, dict) else "")
            desc = corps[:4000].strip() or source.get(
                "description_defaut",
                "Offre relayée par un agrégateur de confiance. Détails et "
                "candidature sur la page de l'organisme recruteur.")
            o = _offre(source, id_stable(source["id"], lien), detecter_type(titre, "emploi"),
                       titre, source.get("organisation_defaut", ""), pays, ville, "",
                       desc, lien, jour(p.get("date")) or today(), expire)
            o["comment_postuler"] = {"mode": mode, "valeur": val}
            offres.append(o)
            if len(offres) >= int(source.get("limite", 60)):
                break
    return offres


# ---------------------------------------------------------------------------
# CONNECTEUR VEILLE E-MAIL — pour ce qu'aucun robot ne lit directement :
# recrutements annonces par presse/e-mail (CAMTEL, Ecobank...), PDF scannes, reseaux.
# Principe : une boite dediee recoit Google Alerts + newsletters OFFICIELLES ;
# le moteur la lit (IMAP) et produit des CANDIDATS "a_valider.json" —
# JAMAIS publies directement (anti-arnaque : validation humaine obligatoire).
# ---------------------------------------------------------------------------
def fetch_veille_email(source, _mock=None):
    if _mock is not None:
        return _mock
    import imaplib
    import email as email_mod
    from email.header import decode_header
    hote = source.get("imap_hote", "imap.gmail.com")
    utilisateur = (source.get("imap_utilisateur") or "").strip()
    var = source.get("imap_mdp_env", "SWIMPE_IMAP_MDP")
    mdp = os.environ.get(var, "")
    if not utilisateur or not mdp:
        raise RuntimeError(
            "boite de veille non configuree : renseigne \"imap_utilisateur\" dans sources.json "
            "et exporte le mot de passe d'application : export %s='xxxx xxxx xxxx xxxx' "
            "(Gmail > comptes > mots de passe d'application, necessite la validation en 2 etapes)." % var)

    def dec(s):
        out = ""
        for part, enc in decode_header(s or ""):
            out += part.decode(enc or "utf-8", "ignore") if isinstance(part, bytes) else part
        return out

    M = imaplib.IMAP4_SSL(hote)
    try:
        M.login(utilisateur, mdp)
        M.select(source.get("dossier", "INBOX"))
        typ, donnees = M.search(None, "UNSEEN")
        ids = (donnees[0].split() if donnees and donnees[0] else [])
        ids = ids[-int(source.get("max_messages", 30)):]
        messages = []
        for mid in ids:
            typ, brut = M.fetch(mid, "(RFC822)")
            if typ != "OK" or not brut or not brut[0]:
                continue
            msg = email_mod.message_from_bytes(brut[0][1])
            corps = ""
            for part in msg.walk():
                if part.get_content_type() in ("text/html", "text/plain"):
                    try:
                        corps += part.get_payload(decode=True).decode(
                            part.get_content_charset() or "utf-8", "ignore")
                    except Exception:
                        pass
            messages.append((dec(msg.get("Subject")), dec(msg.get("From")),
                             msg.get("Date", ""), corps))
        return messages
    finally:
        try:
            M.logout()
        except Exception:
            pass


def map_veille_email(messages, source):
    """E-mails de veille -> CANDIDATS a valider (titre, liens depouilles des redirections Google)."""
    from urllib.parse import urlparse, parse_qs, unquote
    candidats = []
    for sujet, de, date_m, corps in messages:
        liens = re.findall(r'https?://[^\s"\'<>()\]]+', corps or "")
        propres, doms = [], set()
        for l in liens:
            if "google." in l and "url?" in l:
                q = parse_qs(urlparse(l).query)
                cible = (q.get("url") or q.get("q") or [""])[0]
                if cible:
                    l = unquote(cible)
            l = l.split("&utm")[0].split("?utm")[0].rstrip(".,;")
            dom = urlparse(l).netloc.lower().replace("www.", "")
            if (not dom or "google." in dom or "gstatic" in dom or "doubleclick" in dom
                    or "unsubscribe" in l.lower() or dom in doms):
                continue
            doms.add(dom)
            propres.append({"lien": l, "domaine": dom})
            if len(propres) >= 8:
                break
        if not propres:
            continue
        candidats.append({
            "sujet": nettoyer_html(sujet)[:160],
            "expediteur": (de or "")[:120],
            "recu_le": date_rss(date_m) or today(),
            "liens": propres,
            "statut": "a_valider",
            "_rappel": "Verifier sur le site OFFICIEL de l'organisme, puis recopier l'offre "
                       "dans offres_manuelles.json si elle est reelle (jamais de publication directe).",
        })
    return candidats


# ---------------------------------------------------------------------------
# CONNECTEUR Google Alertes (flux RSS/Atom) — la « boîte de veille » sans e-mail
# Google Alertes indexe TOUT le web : jamais de publication directe.
# Chaque lien trouvé devient un CANDIDAT qui passe par le validateur anti-sosie
# (trier_candidats) : domaine officiel -> publié ; sosie -> 🔴 alerte ; inconnu -> 🟡 file.
# ---------------------------------------------------------------------------
def _depouiller_google(l):
    """Déballe un lien Google (redirection /url?url=...) -> (lien_propre, domaine) ou None si parasite."""
    from urllib.parse import urlparse, parse_qs, unquote
    l = (l or "").strip()
    if not l:
        return None
    if "google." in l and "url?" in l:
        q = parse_qs(urlparse(l).query)
        cible = (q.get("url") or q.get("q") or [""])[0]
        if cible:
            l = unquote(cible)
    l = l.split("&utm")[0].split("?utm")[0].rstrip(".,;")
    dom = urlparse(l).netloc.lower().replace("www.", "")
    if (not dom or "google." in dom or "gstatic" in dom or "doubleclick" in dom
            or "youtube." in dom or "unsubscribe" in l.lower()):
        return None
    return (l, dom)


def fetch_alertes(source, _mock=None):
    """Lit les flux RSS Google Alertes déclarés (champ 'urls'). Retourne la liste des items parsés."""
    if _mock is not None:
        return _mock
    if requests is None:
        raise RuntimeError("Le module 'requests' est requis (pip install -r requirements.txt).")
    urls = source.get("urls") or ([source["url"]] if source.get("url") else [])
    if not urls:
        raise RuntimeError("aucune URL de flux Google Alertes déclarée (champ 'urls').")
    items, erreurs = [], []
    for u in urls:
        try:
            r = _get(u, source)
            r.raise_for_status()
            debut = r.content[:2000].lower()
            if not (b"<feed" in debut or b"<rss" in debut or b"<?xml" in debut):
                raise RuntimeError("réponse non-XML")
            items.extend(parser_flux(r.content))
        except Exception as e:
            erreurs.append("…%s : %s" % (u[-12:], e))
    if not items and erreurs:
        raise RuntimeError("aucun flux lisible (%s)" % " | ".join(erreurs))
    return items


def map_alertes(items, source):
    """Flux Google Alertes -> CANDIDATS à valider (jamais publiés tels quels)."""
    candidats, vus = [], set()
    for it in items:
        titre = nettoyer_html(it.get("titre", ""))[:160]
        propre = _depouiller_google(it.get("lien", ""))
        if not titre or not propre:
            continue
        lien, dom = propre
        if lien in vus:
            continue
        vus.add(lien)
        candidats.append({
            "sujet": titre,
            "expediteur": "Google Alertes — %s" % source.get("libelle", source.get("id", "")),
            "recu_le": date_rss(it.get("date", "")) or today(),
            "liens": [{"lien": lien, "domaine": dom}],
            "statut": "a_valider",
            "_rappel": "Lien remonté par Google Alertes : vérifier sur le site OFFICIEL de "
                       "l'organisme avant toute diffusion (jamais de publication automatique "
                       "hors domaine de confiance).",
        })
        if len(candidats) >= int(source.get("max_messages", 120)):
            break
    return candidats


# ---------------------------------------------------------------------------
# CONNECTEUR Recruitee (portails type medecinssansfrontiereswaca.recruitee.com)
# API JSON publique, sans cle : <host>/api/offers/
# ---------------------------------------------------------------------------
def fetch_recruitee(source, _mock=None):
    if _mock is not None:
        return _mock
    if requests is None:
        raise RuntimeError("Le module 'requests' est requis.")
    host = source["host"].rstrip("/")
    r = _get(host + "/api/offers/", source)
    r.raise_for_status()
    return r.json().get("offers", [])


def map_recruitee(offers, source, pays_cibles):
    host = source.get("host", "").rstrip("/")
    fenetre = int(source.get("fenetre_jours", 21))
    exp_defaut = (datetime.date.today() + datetime.timedelta(days=fenetre)).isoformat()
    offres = []
    for o in offers:
        titre = nettoyer_html(o.get("title", ""))[:140]
        lien = (o.get("careers_url") or (host + "/o/" + str(o.get("slug", "")))).strip()
        if not titre or not lien:
            continue
        lieu = " ".join(x for x in [o.get("city", ""), o.get("country", ""),
                                    nettoyer_html(str(o.get("location", "")))] if x)
        pays = source.get("pays") or detecter_pays(titre + " " + lieu, pays_cibles)
        if not pays:
            continue
        expire = jour(o.get("close_at")) or exp_defaut
        if not non_expiree(expire):
            continue
        desc = nettoyer_html(o.get("description", ""))
        description = (desc[:2500] + "…") if len(desc) > 2500 else (
            desc or "Offre publiée sur le portail officiel de recrutement.")
        offres.append(_offre(
            source, id_stable(source["id"], lien), detecter_type(titre, "emploi"),
            titre, source.get("organisation_defaut", source.get("libelle", "")), pays,
            o.get("city", "") or "", "", description, lien,
            jour(o.get("published_at") or o.get("created_at")) or today(), expire))
        if len(offres) >= int(source.get("limite", 25)):
            break
    return offres


# ---------------------------------------------------------------------------
# CONNECTEUR HTML generique (sites officiels lisibles, ex. pnvcameroun.cm)
# ---------------------------------------------------------------------------
def fetch_html(source, _mock=None):
    if _mock is not None:
        return _mock
    if requests is None:
        raise RuntimeError("Le module 'requests' est requis.")
    r = _get(source["url"], source)
    r.raise_for_status()
    return r.text


def map_html(htmltext, source):
    if BeautifulSoup is None:
        raise RuntimeError("Le module 'beautifulsoup4' est requis pour les sources HTML.")
    sel = source.get("selecteurs", {})
    soup = BeautifulSoup(htmltext, "html.parser")
    offres = []
    for i, carte in enumerate(soup.select(sel.get("carte", "article"))):
        def txt(css):
            el = carte.select_one(css) if css else None
            return re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip() if el else ""
        titre = txt(sel.get("titre"))
        if not titre:
            continue
        expire = jour(txt(sel.get("expire_le")))
        if not non_expiree(expire):
            continue
        a = carte.select_one(sel.get("lien", "a"))
        lien = a.get("href") if a and a.has_attr("href") else source["url"]
        if lien.startswith("/"):
            from urllib.parse import urljoin
            lien = urljoin(source["url"], lien)
        offres.append(_offre(
            source, id_stable(source["id"], lien + "#" + str(i)),
            source.get("type_offre", "emploi"), titre, txt(sel.get("organisation")),
            source.get("pays", ""), txt(sel.get("ville")), "",
            "Offre publiée sur la source officielle. Détails et candidature sur la page officielle.",
            lien, today(), expire))
    return offres


# ---------------------------------------------------------------------------
# CONNECTEUR CONCOURS (sites officiels + médias d'État : articles/avis)
# ---------------------------------------------------------------------------
CONCOURS_MOTS = ["concours", "recrutement", "avis de concours", "appel à candidature", "formation"]

# Liens de navigation/pied de page frequents a ECARTER (bruit des pages d'accueil)
NOISE = ["votre avis compte", "concours en ligne", "plateforme de recrutement", "carte de",
         "en savoir plus", "lire la suite", "accueil", "connexion", "se connecter",
         "mot de passe", "s'inscrire", "inscrivez-vous", "newsletter", "cookies",
         "mentions légales", "nous contacter", "contactez", "plan du site", "espace candidat",
         "espace membre", "télécharger", "voir plus", "toutes les offres", "tous les concours",
         "qui sommes", "à propos", "foire aux questions"]


def est_bruit(titre):
    t = titre.lower().strip(" |·-—:")
    if t in [n.strip() for n in NOISE]:
        return True
    return any(n in t for n in NOISE)


# Liens tournés vers le PASSÉ / l'admin (jamais un avis ouvert) — à écarter même avec un mot-clé
# Avis destinés aux ENTREPRISES (appels d'offres, prestataires, firmes…) : pas pour nos candidats.
# Exception : les avis pour « consultant individuel » restent (ce sont des personnes).
RE_POUR_ENTREPRISES = re.compile(
    r"(?:recrutement|s[ée]lection|choix|engagement)\s+d(?:'|e\s+l[a']\s*|'une\s+|'un\s+)?\s*"
    r"(?:une\s+)?(?:entreprise|cabinet|firme|prestataire|soci[ée]t[ée]|bureau\s+d['e]|agence)"
    r"|appel\s+d'offres|\bfirmes?\b|fourniture\s+de|acquisition\s+de|externalisation"
    r"|pr[ée]qualification|\bdao\b|consultation\s+de\s+prestataires|travaux\s+de\s+construction"
    r"|bons?\s+du\s+tr[ée]sor|obligations?\s+du\s+tr[ée]sor|adjudication|[ée]mission\s+(?:des?\s+)?bons"
    r"|titres?\s+publics?|communiqu[ée]\s+d'annonce|souscription\s+des?\s+titres"
    r"|avis\s+d'attribution|attribution\s+(?:du|de)\s+march[ée]|march[ée]\s+public"
    r"|manifestation\s+d'int[ée]r[êe]t|demande\s+de\s+propositions|demande\s+de\s+cotation|sollicitation\s+de\s+prix"
    r"|services\s+de\s+consultants|ma[îi]trise\s+d'ouvrage|\bamoa\b|assistance\s+[àa]\s+ma[îi]trise|entreprise\s+sp[ée]cialis[ée]e"
    r"|candidats?\s+pr[ée]s[ée]lectionn[ée]s|pr[ée]s[ée]lectionn[ée]s|liste\s+des\s+candidats|proc[èe]s[-\s]verbal",
    re.I)


def pour_entreprises(titre):
    t = titre or ""
    if re.search(r"individuel", t, re.I):
        return False
    return bool(RE_POUR_ENTREPRISES.search(t))


EXCLUDE_CONCOURS = re.compile(
    r"(r[ée]sultat|liste\s+des\s+admis|\badmis\b|proclamation|corrig[ée]|annales|"
    r"palmar[èe]s|statistiques|archives|calendrier\s+des|anciens\s+sujets|d[ée]lib[ée]ration)",
    re.I)
# Signaux FORTS d'un vrai avis ouvert (titre d'un arrêté / appel / avis daté)
STRONG_CONCOURS = re.compile(
    r"(avis\b|appel\s+[àa]\s+cand|ouverture|arr[êe]t[ée]|communiqu[ée]|"
    r"recrutement\s+(de|d'|d’|des|du)|concours\s+d|admission|session\s+20\d{2}|"
    r"\b20\d{2}\b|\d{1,2}\s*(janvier|f[ée]vrier|mars|avril|mai|juin|juillet|"
    r"ao[ûu]t|septembre|octobre|novembre|d[ée]cembre))", re.I)


def concours_pertinent(titre, href):
    """Vrai seulement si le lien ressemble à un AVIS ouvert : un PDF, ou un titre
    portant un signal fort (avis / appel / arrêté / une date ou une année)."""
    if ".pdf" in (href or "").lower():
        return True
    return bool(STRONG_CONCOURS.search(titre or ""))


def fetch_concours(source, _mock=None):
    """Recupere la page de liste + (option) ses pages de pagination (pages_max)."""
    if _mock is not None:
        return _mock
    if requests is None:
        raise RuntimeError("Le module 'requests' est requis.")
    r = _get(source["url"], source)
    r.raise_for_status()
    pages = [r.text]
    pmax = int(source.get("pages_max", 1))
    if pmax > 1:
        from urllib.parse import urljoin
        hrefs = re.findall(r'href=["\']([^"\']*(?:[?&]page=|/page/)\d+[^"\']*)["\']', r.text)
        vues, suivantes = set(), []
        for h in hrefs:
            u = urljoin(source["url"], htmllib.unescape(h))
            if u not in vues and u != source["url"]:
                vues.add(u)
                suivantes.append(u)
        for u in suivantes[:pmax - 1]:
            try:
                r2 = _get(u, source)
                r2.raise_for_status()
                pages.append(r2.text)
            except Exception:
                pass
    return pages


def extraire_pdf_de_article(url, source):
    """Ouvre la page d'article officiel et renvoie l'URL du PDF de l'avis (ou None).
    Priorité aux documents (wp-content/uploads, 'avis', 'concours')."""
    try:
        r = _get(url, source)
        r.raise_for_status()
    except Exception:
        return None
    from urllib.parse import urljoin
    hrefs = re.findall(r'href=["\']([^"\']+\.pdf[^"\'#?]*)["\']', r.text, re.I)
    if not hrefs:
        return None
    liens = []
    for h in hrefs:
        u = urljoin(url, htmllib.unescape(h))
        if u not in liens:
            liens.append(u)
    prioritaires = [u for u in liens
                    if any(k in u.lower() for k in ("upload", "/avis", "concours", "recrutement"))]
    return (prioritaires or liens)[0]


def map_concours(htmltexts, source, pays_cibles=None):
    """Repere les liens d'offres/avis sur une page officielle :
    - par MOTS-CLES dans le titre du lien (mots_cles), et/ou
    - par MOTIF D'URL (motif_href, regex sur le href — ex. "/offre/" pour fnecm.org)."""
    if BeautifulSoup is None:
        raise RuntimeError("Le module 'beautifulsoup4' est requis.")
    from urllib.parse import urljoin
    if isinstance(htmltexts, str):
        htmltexts = [htmltexts]
    mots = [m.lower() for m in source.get("mots_cles", CONCOURS_MOTS)]
    motif = source.get("motif_href", "")
    type_o = source.get("type_offre", "concours")
    long_min = int(source.get("longueur_min_titre", 12 if not motif else 6))
    fenetre = int(source.get("fenetre_jours", 30))
    exp = (datetime.date.today() + datetime.timedelta(days=fenetre)).isoformat()
    if type_o == "concours":
        desc = ("Avis repéré sur une source officielle. Vérifie les pièces à fournir et la "
                "date limite directement sur l'avis officiel.")
        domaine_txt = "Concours / recrutement"
    else:
        desc = "Offre publiée sur le site officiel. Détails et candidature sur la page officielle."
        domaine_txt = ""
    vus, offres, pdfs_lus, arts_suivis = set(), [], 0, 0
    liens_a = []
    for htmltext in htmltexts:
        soup = BeautifulSoup(htmltext, "html.parser")
        liens_a += soup.select(source.get("selecteur_lien", "a"))
    for a in liens_a:
        titre = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).strip()
        href = a.get("href") if a.has_attr("href") else ""
        if not titre or not href or len(titre) < long_min:
            continue
        # Titre de RUBRIQUE (« Ouvertures Concours », « Résultats »…) = une page-liste, pas une offre.
        if re.match(r"^(ouvertures?\s+(des\s+)?concours|concours|avis|r[ée]sultats?(\s+(des\s+)?concours)?|actualit[ée]s?|communiqu[ée]s?)\s*\.{0,3}$", titre, re.I):
            continue
        if href.strip() in ("", "#") or href.strip().startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        # bruit de menu/pied de page — sauf si c'est clairement un avis (PDF ou titre fort)
        if est_bruit(titre) and not concours_pertinent(titre, href):
            continue
        retenu = bool(motif and re.search(motif, href))
        if not retenu and any(m in titre.lower() for m in mots):
            # mode mots-clés : écarter les liens « résultats/admis… » et exiger un vrai avis
            if EXCLUDE_CONCOURS.search(titre):
                continue
            retenu = concours_pertinent(titre, href) if source.get("concours_strict", True) else True
        if not retenu:
            continue
        lien = urljoin(source["url"], href)
        if lien in vus:
            continue
        vus.add(lien)
        # --- suivre l'article officiel pour pointer DIRECTEMENT vers le PDF de l'avis ---
        if (source.get("suivre_article") and ".pdf" not in lien.lower()
                and arts_suivis < int(source.get("articles_max", 15))):
            arts_suivis += 1
            pdf = extraire_pdf_de_article(lien, source)
            if pdf:
                lien = pdf  # on remplace la page d'article par le document officiel
        # --- lecture de l'avis PDF officiel (date limite reelle + extrait) ---
        expire_item, desc_item = exp, desc
        if source.get("lire_pdf") and ".pdf" in lien.lower() and pdfs_lus < int(source.get("pdf_max", 5)):
            pdfs_lus += 1
            txt = texte_pdf(lien, source)
            if txt:
                dl = date_limite_texte(titre + " " + txt)
                if dl:
                    expire_item = dl
                extrait = txt[:240].strip()
                if len(extrait) > 60:
                    desc_item = extrait + "… (extrait de l'avis officiel PDF)"
        if not non_expiree(expire_item):
            continue  # l'avis PDF porte une date limite deja passee
        # pays : fixe par la source, sinon detecte dans le titre (sources multi-pays)
        pays = source.get("pays") or detecter_pays(titre, pays_cibles or [])
        if not pays:
            continue
        offres.append(_offre(
            source, id_stable(source["id"], lien),
            detecter_type(titre, type_o), titre[:140],
            source.get("libelle", source.get("domaine", "")), pays, "",
            domaine_txt, desc_item, lien, today(), expire_item))
        if len(offres) >= int(source.get("limite", 15)):
            break
    return offres


# ---------------------------------------------------------------------------
# ORCHESTRATION
# ---------------------------------------------------------------------------
def charger_config(chemin):
    with open(chemin, encoding="utf-8") as fh:
        return json.load(fh)


def _poster_site_configure(base, headers, domaine, source_json, statut, note):
    try:
        requests.post(base, headers=headers, timeout=20,
                      data=json.dumps({"action": "site_configure", "domaine": domaine,
                                       "source_json": source_json, "statut": statut,
                                       "note": (note or "")[:400]}))
    except Exception:
        pass


def charger_sites_suivis(config):
    """Sites ajoutes depuis l'app admin (option « Suivre ce site »), lus via la fonction Supabase.
    Chaque site est passe au detecteur pour trouver son connecteur, puis ajoute aux sources du
    passage en cours. Ne fait RIEN si les variables d'environnement ne sont pas la (tests, local)."""
    base = os.environ.get("SWIMPE_USINE_URL")       # .../functions/v1/usine-fiches
    cle = os.environ.get("SWIMPE_IMPORT_KEY")
    anon = os.environ.get("SWIMPE_ANON_KEY")
    if not base or not cle:
        return 0
    try:
        import detecter_source as det
    except Exception as e:
        print("  ! detecteur indisponible: %s" % e, file=sys.stderr)
        return 0
    headers = {"x-import-key": cle, "Content-Type": "application/json"}
    if anon:
        headers["Authorization"] = "Bearer " + anon
        headers["apikey"] = anon
    try:
        r = requests.get(base + "?action=sites", headers=headers, timeout=30)
        sites = r.json().get("sites", []) if r.ok else []
    except Exception as e:
        print("  ! file des sites a scraper illisible: %s" % e, file=sys.stderr)
        return 0
    ajoutes = 0
    ids = {s.get("id") for s in config["sources"]}
    for st in sites:
        dom = st.get("domaine")
        if not dom:
            continue
        src = st.get("source_json")
        if not src:  # pas encore configure : on detecte, et on memorise le resultat
            entry, pourquoi = det.detecter(
                st.get("url_exemple") or ("https://" + dom),
                st.get("pays_indice"), st.get("type_indice"))
            if not entry:
                _poster_site_configure(base, headers, dom, None, "echec", pourquoi)
                continue
            src = entry
            _poster_site_configure(base, headers, dom, src, "configure", pourquoi)
        src = dict(src)
        src["actif"] = True
        base_id = src.get("id") or det._id_depuis(dom)
        src["id"] = base_id
        i = 2
        while src["id"] in ids:
            src["id"] = "%s_%d" % (base_id, i)
            i += 1
        ids.add(src["id"])
        config["sources"].append(src)
        ajoutes += 1
    if ajoutes:
        print("  + %d site(s) suivi(s) ajoute(s) au scraping (option « Suivre ce site »)." % ajoutes)
    return ajoutes


# --- File « à traiter » depuis Google Alertes -------------------------------
# Les alertes Google remontent beaucoup de bruit (presse, blogs, agregateurs).
# On ne met dans la file QUE des liens de sites officiels (ATS de recrutement,
# organisations internationales/ONU/ONG, sites .gouv). L'usine des 3 IA sur le
# Mac lit ensuite cette file, verifie chaque page, et publie ce qui est bon.
_G_ATS = ("workable.com", "recruitee.com", "myworkdayjobs.com", "smartrecruiters.com",
          "lever.co", "greenhouse.io", "taleo.net", "successfactors.com", "oraclecloud",
          "brassring.com", "icims.com", "workday.com")
_G_ORG = ("undp.org", "unicef.org", "who.int", "unhcr.org", "wfp.org", "iom.int", "unv.org",
          "giz.de", "worldbank.org", "afdb.org", "oif.org", "reliefweb.int", "msf.org",
          "oxfam", "care.org", "savethechildren", "plan-international", "unesco.org",
          "unfpa.org", "ilo.org", "fao.org", "developmentaid.org", "coordinationsud.org",
          "expertisefrance", "cirad.fr", "afd.fr", "ird.fr", "beac.int", "uemoa.int",
          "ecowas.int", "au.int",
          # volontariat (plateformes officielles ; pages lues par les 3 IA via navigateur)
          "unv.org", "france-volontaires", "pnvcameroun", "service-civique", "impactpool.org")
_G_SIGNAL = ("recrut", "carriere", "fonctionpublique", "fonction-publique", "emploi-public")
# Agregateurs / job boards / blogs : exclus meme s'ils contiennent un mot « signal ».
_G_AGREGATEURS = ("optioncarriere", "educarriere", "infosconcours", "afri-carrieres",
                  "actuconcours", "concours-scolaire", "minajobs", "jobrapide", "louma-jobs",
                  "dreamjob", "afriqueemplois", "emploiscameroun", "jobincamer", "projobivoire",
                  "expat-dakar", "coinafrique", "camerbiz", "jooble", "indeed", "meteojob",
                  "jobijoba", "glassdoor", "bebee", "randstad", "apec.fr", "cdiscussion",
                  "doopinet", "cari.africa", "socialnetlink", "journaluniversitaire")


def _google_credible(dm):
    dm = (dm or "").lower().replace("www.", "")
    if not dm or any(a in dm for a in _G_AGREGATEURS):
        return None
    if any(a in dm for a in _G_ATS):
        return "ATS"
    if any(o in dm for o in _G_ORG):
        return "ORG"
    if dm.endswith(".int"):
        return "INT"
    if ".gouv." in dm or ".gov." in dm:
        return "GOUV"
    if any(s in dm for s in _G_SIGNAL):
        return "SIGNAL"
    return None


def enfiler_liens_google(chemin_av, limite_nouveaux=25, scan_max=150):
    """Lit a_valider.json, garde les liens officiels, et les met dans la file « à traiter »
    (action queue_lien). L'edge refuse les doublons. No-op si secrets absents (tests, local)."""
    base = os.environ.get("SWIMPE_USINE_URL")
    cle = os.environ.get("SWIMPE_IMPORT_KEY")
    if not base or not cle or requests is None:
        return 0
    try:
        with open(chemin_av, encoding="utf-8") as fh:
            cands = json.load(fh).get("candidats", [])
    except Exception:
        return 0
    headers = {"x-import-key": cle, "Content-Type": "application/json"}
    anon = os.environ.get("SWIMPE_ANON_KEY")
    if anon:
        headers["Authorization"] = "Bearer " + anon
        headers["apikey"] = anon
    # plus recents d'abord
    cands = sorted(cands, key=lambda c: c.get("recu_le") or "", reverse=True)
    vus, nouveaux, scannes = set(), 0, 0
    for cand in cands:
        if cand.get("alerte_arnaque_probable"):
            continue
        for l in cand.get("liens", []):
            url = (l.get("lien") or "").strip()
            if not url or not url.startswith("https://") or url in vus:
                continue
            if not _google_credible(l.get("domaine")):
                continue
            vus.add(url)
            scannes += 1
            try:
                r = requests.post(base, headers=headers, timeout=20, data=json.dumps({
                    "action": "queue_lien", "url": url,
                    "pays_indice": cand.get("pays"), "type_indice": cand.get("type")}))
                if r.ok and r.json().get("ajoute"):
                    nouveaux += 1
            except Exception:
                pass
            if nouveaux >= limite_nouveaux or scannes >= scan_max:
                break
        if nouveaux >= limite_nouveaux or scannes >= scan_max:
            break
    if nouveaux:
        print("  + %d lien(s) officiel(s) de Google Alertes mis dans la file « à traiter » "
              "(les 3 IA les valideront)." % nouveaux)
    return nouveaux


def charger_ecartees():
    """Adresses des offres écartées à la main par l'admin (bouton « Écarter » de l'app).
    Lues via la fonction Supabase ; jeu vide si les secrets manquent ou si l'action n'existe pas."""
    base = os.environ.get("SWIMPE_USINE_URL")
    cle = os.environ.get("SWIMPE_IMPORT_KEY")
    if not base or not cle or requests is None:
        return set()
    headers = {"x-import-key": cle}
    anon = os.environ.get("SWIMPE_ANON_KEY")
    if anon:
        headers["Authorization"] = "Bearer " + anon
        headers["apikey"] = anon
    try:
        r = requests.get(base + "?action=ecartees", headers=headers, timeout=20)
        lignes = r.json().get("ecartees", []) if r.ok else []
    except Exception:
        return set()
    s = set()
    for l in lignes:
        for v in (l.get("source_url"), l.get("postuler_valeur")):
            if v:
                s.add(v)
    return s


def charger_offres_manuelles(chemin):
    """Offres ajoutees A LA MAIN (validees par un humain) : fusionnees en priorite."""
    if not chemin:
        return []
    try:
        with open(chemin, encoding="utf-8") as fh:
            data = json.load(fh)
        return [o for o in data.get("offres", []) if non_expiree(o.get("expire_le", ""))]
    except FileNotFoundError:
        return []
    except Exception as e:
        print("  ! offres_manuelles.json illisible: %s" % e, file=sys.stderr)
        return []


def ecrire_a_valider(chemin, nouveaux):
    """Fusionne les candidats de veille avec l'existant (dedup, purge > 45 jours)."""
    anciens = []
    try:
        with open(chemin, encoding="utf-8") as fh:
            anciens = json.load(fh).get("candidats", [])
    except Exception:
        pass
    limite = (datetime.date.today() - datetime.timedelta(days=45)).isoformat()
    vus, fusion = set(), []
    for c in list(nouveaux) + list(anciens):
        premier = c.get("liens", [{}])[0].get("lien", "") if c.get("liens") else ""
        cle = (c.get("sujet", ""), premier)
        if cle in vus or (c.get("recu_le", "") and c["recu_le"] < limite):
            continue
        vus.add(cle)
        fusion.append(c)
    with open(chemin, "w", encoding="utf-8") as fh:
        json.dump({"maj": today(), "candidats": fusion}, fh, ensure_ascii=False, indent=2)
    return len(fusion)


# ---------------------------------------------------------------------------
# VALIDATEUR AUTOMATIQUE DES CANDIDATS DE VEILLE
# Principe : l'humain valide les DOMAINES (une fois, liste domaines_confiance.json),
# le robot valide les OFFRES (a chaque passage). Trois bacs :
#   ok      -> domaine deja verifie : on lit la page OFFICIELLE et on publie
#   sosie   -> domaine qui IMITE un officiel : alerte arnaque, jamais publie
#   inconnu -> reste dans a_valider.json (une validation humaine du domaine suffit
#              pour que tout son flux devienne automatique ensuite)
# ---------------------------------------------------------------------------
def charger_domaines_confiance(chemin):
    try:
        with open(chemin, encoding="utf-8") as fh:
            return json.load(fh).get("domaines", {})
    except Exception:
        return {}


def _lev(a, b):
    """Distance d'edition simple (bornee) pour reperer les quasi-copies de domaines."""
    if abs(len(a) - len(b)) > 2:
        return 99
    prec = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cour = [i]
        for j, cb in enumerate(b, 1):
            cour.append(min(prec[j] + 1, cour[-1] + 1, prec[j - 1] + (ca != cb)))
        prec = cour
    return prec[-1]


# Portails de candidature (ATS) utilisés par les employeurs : c'est LÀ qu'on postule
# vraiment (Hilton -> Oracle, Orange Cameroun -> Taleo, Mastercard Foundation -> Workday).
# Un lien vers l'un d'eux est une source officielle de candidature, pas un relais.
ATS_CONFIANCE = (
    "oraclecloud.com", "taleo.net", "myworkdayjobs.com", "successfactors.eu", "successfactors.com",
    "apply.workable.com", "candidate.hr-manager.net", "app.beetween.com", "jobs.lever.co",
    "boards.greenhouse.io", "jobs.brassring.com", "applytojob.com", "careers.flatchr.io",
    "api.occupop.com", "recruitee.com", "luccasoftware.com", "jobs.smartrecruiters.com",
    "bamboohr.com", "teamtailor.com", "gestmax.fr", "jobvite.com", "icims.com", "ashbyhq.com",
)


def verifier_domaine(dom, confiance):
    """-> ("ok", domaine_officiel) | ("sosie", officiel_imite) | ("inconnu", "")."""
    dom = (dom or "").lower().strip(". ")
    if not dom:
        return ("inconnu", "")
    if est_relais(dom):
        return ("inconnu", "")                      # un relais n'est jamais « officiel »
    for t in confiance:
        if dom == t or dom.endswith("." + t):
            return ("ok", t)
    # domaine PARENT d'un domaine de confiance : unicef.org pour jobs.unicef.org -> officiel
    for t in confiance:
        if t.endswith("." + dom) and dom.count(".") >= 1:
            return ("ok", t)
    # portail de candidature connu (ATS)
    for a in ATS_CONFIANCE:
        if dom == a or dom.endswith("." + a):
            return ("ok", dom)
    parts = dom.split(".")
    sld = parts[-2] if len(parts) >= 2 else parts[0]
    if sld in ("www", "mail", "web"):
        return ("inconnu", "")
    for t in confiance:
        tp = t.split(".")
        tsld = tp[-2] if len(tp) >= 2 else tp[0]
        if len(tsld) < 4:
            continue
        if sld == tsld:
            return ("sosie", t)                     # meme nom, autre extension (.cm vs .com)
        if len(tsld) >= 5 and _lev(sld, tsld) == 1:
            return ("sosie", t)                     # quasi-copie (fnecn.org ~ fnecm.org)
        if tsld in sld and sld != tsld:
            return ("sosie", t)                     # nom etendu (camtel-recrutement.cm)
    return ("inconnu", "")


def trier_candidats(candidats, confiance, pays_cibles, mock_pages=None):
    """Trie les candidats de veille : (offres auto-validees, candidats restants annotes)."""
    pseudo = {"timeout": 30}
    fen = (datetime.date.today() + datetime.timedelta(days=21)).isoformat()
    offres_auto, restants = [], []
    for c in candidats:
        verdicts, publie = [], False
        hc = etiquette_hors_cible(c.get("etiquettes"))
        if hc:
            c2 = dict(c)
            c2["diagnostic"] = ["⛔ étiquette « %s » sur l'article du relais : hors pays cible" % hc]
            c2["hors_cible"] = True
            restants.append(c2)
            continue
        for item in c.get("liens", []):
            dom = item.get("domaine", "")
            statut, officiel = verifier_domaine(dom, confiance)
            if statut == "sosie":
                verdicts.append("🔴 %s ressemble au domaine officiel %s — sosie probable, NE PAS diffuser" % (dom, officiel))
                continue
            if statut != "ok":
                verdicts.append("🟡 domaine inconnu : %s — à vérifier UNE fois puis ajouter à domaines_confiance.json" % dom)
                continue
            lien = item["lien"]
            try:
                if mock_pages is not None:
                    page = mock_pages.get(lien, "")
                elif ".pdf" in lien.lower():
                    page = texte_pdf(lien, pseudo)
                else:
                    r = _get(lien, pseudo)
                    r.raise_for_status()
                    page = r.text
            except Exception as e:
                verdicts.append("🟡 %s est officiel mais la page n'a pas répondu (%s)" % (dom, e))
                continue
            m = re.search(r"<title[^>]*>(.*?)</title>", page or "", re.I | re.S)
            titre = nettoyer_html(m.group(1)) if m else ""
            if not titre:
                titre = re.sub(r"^(alerte google|google alerte?)\s*[:\-]\s*", "",
                               c.get("sujet", ""), flags=re.I).strip()
            # scripts/styles retirés : un portail (Oracle, Workday…) est une application JS,
            # son HTML brut n'est pas l'offre
            texte = nettoyer_html(re.sub(r"<(script|style|noscript|svg)\b.*?</\1\s*>", " ", page or "", flags=re.S | re.I))
            if re.search(r"(function\s*\(|=>|window\.|document\.|const |var |\{\s*\}|;\s*\})", texte[:3000]):
                texte = ""   # il reste du code : la page ne se lit pas sans navigateur
            texte_relais = c.get("texte_relais") or ""   # texte de l'article du relais (contexte)
            pays = detecter_pays(" ".join([c.get("sujet", ""), titre, texte[:4000], texte_relais[:3000]]), pays_cibles)
            if pays_hors_cible(" ".join([c.get("sujet", ""), titre, texte_relais[:3000]])) and not pays:
                verdicts.append("🟡 %s : l'annonce vise un pays hors cible — non publiée" % dom)
                continue
            if not pays or not titre:
                verdicts.append("🟡 %s officiel, mais titre/pays cible non détectés sur la page — à confirmer" % dom)
                continue
            expire = date_limite_texte(titre + " " + texte) or date_limite_texte(texte_relais) \
                or c.get("expire") or fen
            if not non_expiree(expire):
                verdicts.append("🟡 %s : la date limite trouvée est déjà passée" % dom)
                continue
            # e-mail de candidature accepte UNIQUEMENT s'il est sur un domaine de confiance
            mode, valeur = "lien", lien
            for em in re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", texte[:6000]) \
                    + list(c.get("emails") or []):
                dm = em.split("@")[1].lower()
                if verifier_domaine(dm, confiance)[0] == "ok":
                    mode, valeur = "email", em
                    break
            # la page officielle fait foi ; si elle est trop courte (portail ATS), le texte
            # de l'article relais sert de secours — mais le LIEN reste la page officielle
            base = texte if len(texte) >= 300 else (texte_relais or texte)
            desc = (base[:2500] + "…") if len(base) > 2500 else (
                base or "Offre publiée sur le site officiel.")
            organisation = (confiance.get(officiel, "") or "").split("—")[0].strip()[:90] \
                or (c.get("organisation") or "")[:90]
            o = _offre({"domaine": dom}, id_stable("veille", lien),
                       detecter_type(titre, c.get("type") or "emploi"), titre[:140], organisation,
                       pays, "", "", desc, lien, c.get("recu_le", today()), expire)
            o["comment_postuler"] = {"mode": mode, "valeur": valeur}
            o["ajoute_par"] = "veille-auto"
            if c.get("lien_relais"):
                o["lien_relais"] = c["lien_relais"]   # memoire du relais, jamais affiche en officiel
            offres_auto.append(o)
            publie = True
            break  # un lien officiel publié suffit pour ce candidat
        if not publie and c.get("emails"):
            # RÈGLE E-MAIL OFFICIEL (Yvan, 06/12/2026) : pas de page officielle, mais une adresse
            # de candidature sur le domaine VÉRIFIÉ de l'organisme (jamais Gmail/Yahoo, jamais un
            # sosie) -> source valable : canal e-mail, site officiel = celui de l'organisme.
            texte_relais = c.get("texte_relais") or ""
            for em in c.get("emails", []):
                dm = em.split("@")[1].lower()
                statut, officiel = verifier_domaine(dm, confiance)
                if statut == "sosie":
                    verdicts.append("🔴 e-mail %s : %s ressemble au domaine officiel %s — sosie probable, NE PAS diffuser" % (em, dm, officiel))
                    continue
                if dm in _EMAILS_GENERIQUES:
                    verdicts.append("🟡 e-mail %s : adresse gratuite (Gmail, Yahoo…), un organisme officiel écrit depuis son propre domaine" % em)
                    continue
                if statut != "ok" or any(dm == a or dm.endswith("." + a) for a in ATS_CONFIANCE):
                    verdicts.append("🟡 e-mail sur domaine inconnu : %s — à vérifier UNE fois puis ajouter à domaines_confiance.json" % dm)
                    continue
                titre = (c.get("sujet") or "")[:140]
                pays = detecter_pays(" ".join([titre, texte_relais[:4000]]), pays_cibles)
                if not pays or (pays_hors_cible(titre + " " + texte_relais[:3000]) and not pays):
                    verdicts.append("🟡 e-mail officiel %s, mais pays cible non détecté — à confirmer" % dm)
                    continue
                expire = c.get("expire") or date_limite_texte(titre + " " + texte_relais) or fen
                if not non_expiree(expire):
                    verdicts.append("🟡 e-mail officiel %s : la date limite est déjà passée" % dm)
                    continue
                organisation = (confiance.get(officiel, "") or "").split("—")[0].strip()[:90] \
                    or (c.get("organisation") or "")[:90]
                site = "https://" + dm
                desc = "Candidature par e-mail officiel : %s. " % em + texte_relais
                desc = (desc[:3500] + "…") if len(desc) > 3500 else desc
                o = _offre({"domaine": dm}, c.get("id_origine") or id_stable("email", em + titre),
                           detecter_type(titre, c.get("type") or "emploi"), titre, organisation,
                           pays, "", "", desc, site, c.get("recu_le", today()), expire)
                o["comment_postuler"] = {"mode": "email", "valeur": em}
                o["ajoute_par"] = "email-officiel"
                if c.get("lien_relais"):
                    o["lien_relais"] = c["lien_relais"]
                offres_auto.append(o)
                publie = True
                break
        if not publie and c.get("lien_relais") and mock_pages is None:
            # RÈGLE DOCUMENT OFFICIEL : pas de page officielle, mais peut-être un
            # communiqué scanné dans l'article du relais -> on l'archive et on publie
            try:
                od = publier_depuis_document(c, confiance, pays_cibles)
            except Exception as e:
                od, verdicts = None, verdicts + ["🟡 document officiel : erreur (%s)" % e]
            if od:
                offres_auto.append(od)
                publie = True
                print("  · document officiel archivé : %s -> %s" % (od["titre"][:50], od["document_officiel"]), file=sys.stderr)
        if not publie:
            c2 = dict(c)
            c2["diagnostic"] = verdicts or ["aucun lien exploitable"]
            if any(v.startswith("🔴") for v in verdicts):
                c2["alerte_arnaque_probable"] = True
            restants.append(c2)
    return offres_auto, restants


def lire_source(src, pays_cibles, mock=None):
    """Lit UNE source et retourne ses offres mappees (leve une exception en cas d'echec)."""
    m = (mock or {}).get(src["id"])
    t = src["type"]
    if t == "rss":
        return map_rss(fetch_rss(src, _mock=m), src, pays_cibles)
    if t == "un_careers_api":
        return map_un_careers(fetch_un_careers(src, _mock=m), src, pays_cibles)
    if t == "reliefweb_api":
        return map_reliefweb(fetch_reliefweb(src, pays_cibles, _mock=m), src)
    if t == "oracle_hcm_api":
        return map_oracle_hcm(fetch_oracle_hcm(src, pays_cibles, _mock=m), src, pays_cibles)
    if t == "jooble_api":
        return map_jooble(fetch_jooble(src, _mock=m), src)
    if t == "recruitee_api":
        return map_recruitee(fetch_recruitee(src, _mock=m), src, pays_cibles)
    if t == "html":
        return map_html(fetch_html(src, _mock=m), src)
    if t == "concours_html":
        return map_concours(fetch_concours(src, _mock=m), src, pays_cibles)
    if t == "workable_api":
        return map_workable(fetch_workable(src, _mock=m), src, pays_cibles)
    if t == "workday_api":
        return map_workday(fetch_workday(src, _mock=m), src, pays_cibles)
    if t == "wp_rest":
        return map_wp_rest(fetch_wp_rest(src, _mock=m), src)
    if t == "successfactors":
        return map_successfactors(fetch_successfactors(src, _mock=m), src, pays_cibles)
    raise RuntimeError("type de source inconnu : %s" % t)


def _cle_dedup(o):
    return re.sub(r"\W+", " ", (o["titre"] + " " + o.get("organisation", "")).lower()).strip()


def _cle_url(o):
    """Cle de dedup par page officielle : seulement les liens qui visent UNE offre precise
    (un numero dans le chemin). Les pages-listes (…/jobs, …/vacancies) ne comptent pas."""
    u = (o.get("source_url") or (o.get("comment_postuler") or {}).get("valeur") or "").strip().lower()
    if not u.startswith("http"):
        return ""
    u = re.sub(r"[?#].*$", "", u).rstrip("/")
    u = re.sub(r"^https?://(www\.)?", "", u)
    chemin = u.split("/", 1)[1] if "/" in u else ""
    return u if re.search(r"\d", chemin) else ""


def executer(config, mock=None):
    pays_cibles = config.get("pays_cibles", [])
    confiance_glob = charger_domaines_confiance(config.get("_chemin_domaines_confiance", "")) or {}
    # offres validees a la main : prioritaires (gagnent le dedup)
    manuelles = charger_offres_manuelles(config.get("_chemin_offres_manuelles", ""))
    if manuelles:
        print("  · offres manuelles : %d offre(s)" % len(manuelles), file=sys.stderr)
    toutes = list(manuelles)
    a_valider = []
    for src in config.get("sources", []):
        if not src.get("actif"):
            continue
        try:
            if src["type"] in ("veille_email", "veille_alertes"):
                mid = (mock or {}).get(src["id"])
                if src["type"] == "veille_alertes":
                    cand = map_alertes(fetch_alertes(src, _mock=mid), src)
                else:
                    cand = map_veille_email(fetch_veille_email(src, _mock=mid), src)
                a_valider += cand
                print("  · %s : %d candidat(s) de veille (a valider, non publies)"
                      % (src["id"], len(cand)), file=sys.stderr)
                continue
            offres = lire_source(src, pays_cibles, mock)
            # RÈGLE FIXE (voir DOMAINES_RELAIS) : une offre lue sur un RELAIS n'est JAMAIS
            # publiee telle quelle. Elle devient un candidat ; le trieur ira lire la page
            # officielle de l'organisme et publiera depuis cette page, ou laissera a valider.
            if (src.get("relais") or est_relais(src.get("domaine", ""))) and not mock:
                cand = [offre_vers_candidat(o, src.get("domaine", ""), confiance_glob) for o in offres]
                a_valider += cand
                print("  · %s : %d offre(s) de RELAIS -> candidats (publication uniquement depuis la source officielle)"
                      % (src["id"], len(cand)), file=sys.stderr)
                continue
            for o in offres:
                o["_src"] = src["id"]   # pour le bilan par source (retiré avant écriture)
            toutes += offres
            print("  · %s : %d offre(s)" % (src["id"], len(offres)), file=sys.stderr)
        except Exception as e:
            # une source en panne ne casse pas tout le moteur
            print("  ! source %s en erreur: %s" % (src.get("id"), e), file=sys.stderr)
    # GARDE-FOU 1 (règle relais) : quelle que soit la source (sites suivis depuis l'admin,
    # veille, manuelles…), une offre qui pointe vers un RELAIS n'est jamais publiee telle
    # quelle -> elle devient un candidat, publie uniquement depuis sa page officielle.
    if not mock:
        toutes, cands_relais = appliquer_regle_relais(toutes, config.get("sources", []), confiance_glob)
        if cands_relais:
            a_valider += cands_relais
            print("  · garde-fou relais : %d offre(s) retirée(s) de la publication -> candidats"
                  % len(cands_relais), file=sys.stderr)
    # tri automatique des candidats de veille : domaine officiel -> publie ;
    # sosie -> alerte ; inconnu -> reste a valider (une validation humaine par domaine)
    if a_valider:
        confiance = charger_domaines_confiance(config.get("_chemin_domaines_confiance", ""))
        if confiance:
            autos, a_valider = trier_candidats(a_valider, confiance, pays_cibles,
                                               mock_pages=(mock or {}).get("_pages"))
            if autos:
                print("  · veille → %d offre(s) AUTO-validée(s) (domaine officiel confirmé)"
                      % len(autos), file=sys.stderr)
            toutes += autos
    # GARDE-FOU 2 (règle pays) : le pays se lit dans le texte ; hors Cameroun / Sénégal /
    # Côte d'Ivoire (ex. Ouagadougou), l'offre est jetée même si la source disait « Cameroun ».
    toutes, journal_pays = appliquer_regle_pays(toutes, pays_cibles)
    for ligne in journal_pays:
        print("  · garde-fou pays : %s" % ligne, file=sys.stderr)
    # dedup par id PUIS par (titre+organisation) — l'ordre des sources = priorite ;
    # PUIS par page officielle (meme lien d'offre) : la fiche la plus complete gagne
    vus_id, vus_cle, vus_url, uniques = set(), set(), {}, []
    n_doublons, journal_liens = 0, []
    bilan = {}   # source -> {lues, doublon, hors_pays, b2b, gardees}
    def _compte(o, cle):
        b = bilan.setdefault(o.get("_src") or "manuelles/veille", {"lues": 0, "doublon": 0, "hors_pays": 0, "b2b": 0, "gardees": 0})
        b[cle] += 1
    for o in toutes:
        _compte(o, "lues")
        c = _cle_dedup(o)
        if o["id"] in vus_id or (c and c in vus_cle):
            n_doublons += 1
            _compte(o, "doublon")
            continue
        cu = _cle_url(o)
        if cu and cu in vus_url:
            i = vus_url[cu]
            if len(o.get("description") or "") > len(uniques[i].get("description") or "") + 200:
                journal_liens.append("remplacé « %s » (%s) par « %s » (%s), fiche plus complète"
                                     % (uniques[i]["titre"][:40], uniques[i]["id"], o["titre"][:40], o["id"]))
                # On garde le titre le plus propre : celui du connecteur dédié (sans « Détails du poste | X »)
                t_avant, t_apres = uniques[i].get("titre", ""), o.get("titre", "")
                if t_avant and (" | " in t_apres or "Détails du poste" in t_apres or len(t_apres) > len(t_avant) + 15):
                    o = dict(o, titre=t_avant)
                uniques[i] = o
            else:
                journal_liens.append("gardé « %s » (%s), doublon de lien : %s"
                                     % (uniques[i]["titre"][:40], uniques[i]["id"], o["id"]))
            _compte(o, "doublon")
            continue
        vus_id.add(o["id"])
        vus_cle.add(c)
        if cu:
            vus_url[cu] = len(uniques)
        uniques.append(o)
    if n_doublons or journal_liens:
        print("  − dédoublonnage : %d doublon(s) par id/titre, %d par lien d'offre"
              % (n_doublons, len(journal_liens)), file=sys.stderr)
        for ligne in journal_liens[:12]:
            print("      · " + ligne, file=sys.stderr)
    # on ne garde que les pays cibles
    hors_pays = [o for o in uniques if pays_cibles and o["pays"] not in pays_cibles]
    if hors_pays:
        print("  − %d offre(s) hors pays cibles écartée(s) : %s" % (len(hors_pays),
              ", ".join(sorted(set(o["pays"] or "?" for o in hors_pays))[:8])), file=sys.stderr)
    for o in hors_pays:
        _compte(o, "hors_pays")
    uniques = [o for o in uniques if not pays_cibles or o["pays"] in pays_cibles]
    # on écarte les avis destinés aux entreprises (appels d'offres, prestataires…)
    b2b = [o for o in uniques if pour_entreprises(o.get("titre", ""))]
    if b2b:
        print("  − %d avis « pour entreprises » écarté(s) (appels d'offres, prestataires…)" % len(b2b),
              file=sys.stderr)
    for o in b2b[:6]:
        print("      · « %s »" % o["titre"][:70], file=sys.stderr)
    for o in b2b:
        _compte(o, "b2b")
    uniques = [o for o in uniques if not pour_entreprises(o.get("titre", ""))]
    for o in uniques:
        _compte(o, "gardees")
    pertes = {k: v for k, v in bilan.items() if v["gardees"] < v["lues"]}
    if pertes:
        print("  = bilan par source (lues → gardées) :", file=sys.stderr)
        for k, v in sorted(pertes.items()):
            detail = ", ".join("%s %d" % (n, v[n]) for n in ("doublon", "hors_pays", "b2b") if v[n])
            print("      · %s : %d → %d (%s)" % (k, v["lues"], v["gardees"], detail or "?"), file=sys.stderr)
    for o in uniques:
        o.pop("_src", None)
    return {"maj": today(), "schema": SCHEMA_VERSION, "offres": uniques,
            "_a_valider": a_valider}


def probe(config):
    """Teste TOUTES les sources (meme inactives) sans rien ecrire. A lancer sur le Mac."""
    pays_cibles = config.get("pays_cibles", [])
    print("=== SONDE DES SOURCES (rien n'est écrit) ===")
    ok = []
    for src in config.get("sources", []):
        etat = "ACTIVE" if src.get("actif") else "inactive"
        try:
            if src["type"] in ("veille_email", "veille_alertes"):
                if src["type"] == "veille_alertes":
                    cand = map_alertes(fetch_alertes(src), src)
                else:
                    cand = map_veille_email(fetch_veille_email(src), src)
                print("  ✓ %-24s [%s] %d candidat(s) de veille (a valider)"
                      % (src["id"], etat, len(cand)))
                if cand:
                    ok.append(src["id"])
                continue
            offres = lire_source(src, pays_cibles)
            exemple = (' — ex: "%s"' % offres[0]["titre"][:60]) if offres else ""
            print("  ✓ %-24s [%s] %d offre(s) pour nos pays%s" % (src["id"], etat, len(offres), exemple))
            if offres:
                ok.append(src["id"])
        except Exception as e:
            print("  ✗ %-24s [%s] %s" % (src["id"], etat, e))
    print("\nSources qui marchent : %s" % (", ".join(ok) if ok else "aucune pour l'instant"))
    print("→ Mets \"actif\": true sur celles qui marchent dans sources.json, puis relance :")
    print("  python3 moteur.py --out offres.json")


# ---------------------------------------------------------------------------
# SELF-TEST (hors-ligne)
# ---------------------------------------------------------------------------
RSS_MOCK = """<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0"><channel><title>Test</title>
<item><title>Chargé(e) de suivi-évaluation — Cameroun</title>
<link>https://exemple.org/jobs/1</link>
<description>Poste basé à Yaoundé, Cameroun. Closing date: 31 Dec 2099</description>
<pubDate>Mon, 13 Oct 2026 08:00:00 +0000</pubDate></item>
<item><title>Logistics Officer — Kenya</title>
<link>https://exemple.org/jobs/2</link>
<description>Based in Nairobi, Kenya.</description>
<pubDate>Mon, 13 Oct 2026 08:00:00 +0000</pubDate></item>
<item><title>Stage communication (EXPIRÉE — doit être écartée)</title>
<link>https://exemple.org/jobs/3</link>
<description>Dakar, Sénégal. Date limite : 30/09/2026</description>
<pubDate>Mon, 01 Sep 2026 08:00:00 +0000</pubDate></item>
<item><title>Volontaire alphabétisation</title>
<link>https://exemple.org/jobs/4</link>
<description>Mission à Thiès, Sénégal, 6 mois.</description>
<pubDate>Wed, 14 Oct 2026 08:00:00 +0000</pubDate></item>
</channel></rss>"""

FNE_MOCK = """<html><body>
<a href="/offres">Voir toutes les offres</a>
<a href="/offre/REF123">R&eacute;ceptionniste</a>
<a href="/offre/REF124">Stagiaire assistant RH</a>
<nav><a href="/contact-nous">Contact</a></nav>
</body></html>"""

VEILLE_MOCK = [
    ("Alerte Google : recrutement CAMTEL",
     "Google Alerts <googlealerts-noreply@google.com>",
     "Mon, 19 Oct 2026 08:00:00 +0000",
     '<a href="https://www.google.com/url?url=https://www.camtel.cm/avis-recrutement-2026&ct=ga">'
     "CAMTEL lance un avis de recrutement de 25 techniciens</a>"),
    ("Newsletter emplois de la semaine",
     "Un relais <info@exemple-relais.org>",
     "Mon, 19 Oct 2026 09:00:00 +0000",
     '<a href="https://jobs-exemple-inconnu.org/offre-123">Offre intéressante</a>'),
    ("Alerte Google : CAMTEL recrute (urgent)",
     "Google Alerts <googlealerts-noreply@google.com>",
     "Mon, 19 Oct 2026 10:00:00 +0000",
     '<a href="https://camtel-recrutement.cm/postuler">Déposez votre dossier ici</a>'),
]

PAGES_MOCK = {
    "https://www.camtel.cm/avis-recrutement-2026":
        "<html><head><title>Avis de recrutement de 25 techniciens réseau — CAMTEL</title></head>"
        "<body>CAMTEL recrute 25 techniciens réseau à Yaoundé (Cameroun). "
        "Dossiers à envoyer à emplois@camtel.cm. Date limite : 31/12/2099.</body></html>",
    "https://giz.de/emploi/cm-2026":
        "<html><head><title>Conseiller technique junior (H/F) — GIZ Cameroun</title></head>"
        "<body>La GIZ recrute un conseiller technique junior basé à Yaoundé, Cameroun. "
        "Candidatures à recrutement@giz.de. Date limite : 30/11/2099.</body></html>",
}

# Flux Google Alertes simulé : 1 domaine officiel (publié) + 1 sosie (🔴) + 1 inconnu (🟡)
ALERTES_MOCK = [
    {"titre": "GIZ : <b>conseiller</b> technique junior à Yaoundé",
     "lien": "https://www.google.com/url?rct=j&sa=t&url=https://giz.de/emploi/cm-2026&ct=ga",
     "desc": "Offre relayée", "date": "Mon, 19 Oct 2026 07:00:00 +0000", "cats": []},
    {"titre": "CAMTEL recrute — déposez vite votre dossier",
     "lien": "https://www.google.com/url?url=https://camtel-emploi.cm/postuler&ct=ga",
     "desc": "", "date": "Mon, 19 Oct 2026 07:30:00 +0000", "cats": []},
    {"titre": "100 emplois au Cameroun cette semaine",
     "lien": "https://offres-emploi-afrique-inconnu.net/job/42",
     "desc": "", "date": "Mon, 19 Oct 2026 08:00:00 +0000", "cats": []},
]

CS_MOCK = [
    ("Cameroun", [
        {"title": {"rendered": "Charg&#233;&#8217;e de projet jeunesse"},
         "link": "https://www.coordinationsud.org/annonce/1",
         "date": "2026-10-15T00:00:00",
         "acf": {"date-fin-validite": "2099-11-30", "ville": "Yaoundé",
                 "lien-postuler": "https://ong-exemple.org/postuler/1", "email_contact": ""}},
        {"title": {"rendered": "Mission EXPIRÉE (doit être écartée)"},
         "link": "https://www.coordinationsud.org/annonce/2",
         "date": "2026-09-01T00:00:00",
         "acf": {"date-fin-validite": "30/09/2026", "ville": "Douala"}},
    ]),
]

SELF_TEST_MOCK = {
    "coordination_sud": CS_MOCK,
    "boite_veille": VEILLE_MOCK,
    "veille_google": ALERTES_MOCK,
    "_pages": PAGES_MOCK,
    "fne_cameroun": FNE_MOCK,
    "reliefweb_rss": RSS_MOCK,
    "reliefweb": [
        {"id": "111", "fields": {
            "title": "Chargé(e) de projet jeunesse",
            "source": [{"name": "UNICEF"}],
            "country": [{"name": "Cameroon"}],
            "city": [{"name": "Yaoundé"}],
            "date": {"created": "2026-10-10T00:00:00+00:00", "closing": "2099-12-31T00:00:00+00:00"},
            "url_alias": "https://reliefweb.int/job/111/charge-projet-jeunesse",
            "type": [{"name": "Job"}],
            "career_categories": [{"name": "Program/Project Management"}]}},
    ],
    "jooble": [
        ("Côte d'Ivoire", [
            {"title": "Assistant comptable", "location": "Abidjan", "company": "PME Exemple",
             "snippet": "Tenue de la comptabilité...", "link": "https://jooble.org/d/1",
             "updated": "2026-10-15T00:00:00"},
        ]),
    ],
}


def self_test(config):
    # on force : reliefweb_rss ACTIF + jooble ACTIF pour tester les mappers, le reste inchange
    cfg = json.loads(json.dumps(config))
    cfg["_chemin_offres_manuelles"] = ""   # le test ne compte que les données simulées
    for s in cfg.get("sources", []):
        if s["id"] in SELF_TEST_MOCK:
            s["actif"] = True
        else:
            s["actif"] = False
    res = executer(cfg, mock=SELF_TEST_MOCK)
    a_valider = res.pop("_a_valider", [])
    print("=== SELF-TEST (données simulées, rien n'est écrit) ===")
    print(json.dumps(res, ensure_ascii=False, indent=2))
    noms = [o["titre"] for o in res["offres"]]
    assert all("EXPIR" not in n for n in noms), "ÉCHEC : une offre expirée est passée !"
    assert all(o["pays"] in ("Cameroun", "Côte d'Ivoire", "Sénégal") for o in res["offres"]), \
        "ÉCHEC : une offre hors pays cibles est passée !"
    assert any(o["type"] == "volontariat" for o in res["offres"]), \
        "ÉCHEC : la détection de type (volontariat) n'a pas fonctionné"
    assert any(o["type"] == "stage" and o["source_domaine"] == "fnecm.org" for o in res["offres"]), \
        "ÉCHEC : le repérage par motif_href (FNE) n'a pas fonctionné"
    assert not any("contact" in o["titre"].lower() or "voir toutes" in o["titre"].lower()
                   for o in res["offres"]), "ÉCHEC : un lien de navigation est passé pour une offre !"
    autos = [o for o in res["offres"] if o.get("ajoute_par") == "veille-auto"]
    camtel = [o for o in autos if o["source_domaine"] == "camtel.cm"]
    assert len(camtel) == 1 and camtel[0]["pays"] == "Cameroun" \
        and camtel[0]["comment_postuler"]["mode"] == "email" \
        and camtel[0]["comment_postuler"]["valeur"] == "emplois@camtel.cm", \
        "ÉCHEC : le candidat CAMTEL (domaine officiel) n'a pas été AUTO-validé correctement"
    cs = [o for o in res["offres"] if o["source_domaine"] == "coordinationsud.org"]
    assert len(cs) == 1 and cs[0]["comment_postuler"]["valeur"] == "https://ong-exemple.org/postuler/1", \
        "ÉCHEC : le connecteur Coordination Sud (wp_rest) n'a pas publié la bonne offre (ou l'expirée est passée)"
    # --- Google Alertes : le domaine officiel (giz.de) est publié, pas les autres ---
    giz = [o for o in res["offres"] if o["source_domaine"] == "giz.de"]
    assert len(giz) == 1 and giz[0]["pays"] == "Cameroun" and giz[0]["ajoute_par"] == "veille-auto", \
        "ÉCHEC : l'alerte Google vers un domaine officiel (giz.de) n'a pas été AUTO-validée"
    assert not any(o["source_domaine"] in ("camtel-emploi.cm", "offres-emploi-afrique-inconnu.net")
                   for o in res["offres"]), \
        "ÉCHEC : une alerte Google vers un domaine non vérifié a été publiée (faille anti-arnaque !)"
    assert len(res["offres"]) == 9, "ÉCHEC : total attendu 9, obtenu %d" % len(res["offres"])
    assert len(a_valider) == 4, "ÉCHEC : 4 candidats devaient rester à valider, obtenu %d" % len(a_valider)
    sosies = [c for c in a_valider if c.get("alerte_arnaque_probable")]
    assert len(sosies) >= 2, \
        "ÉCHEC : les domaines sosies (camtel-recrutement.cm, camtel-emploi.cm) n'ont pas déclenché l'alerte"
    assert any("inconnu" in " ".join(c.get("diagnostic", [])) for c in a_valider), \
        "ÉCHEC : le domaine inconnu n'a pas été diagnostiqué"
    print("\nOK : %d offres valides — expirée écartée, hors-pays écartée, types détectés, motif_href OK."
          % len(res["offres"]))
    print("OK veille e-mail + Google Alertes : domaines officiels (CAMTEL, GIZ) AUTO-publiés · "
          "sosies → 🔴 alerte · domaines inconnus → 🟡 à valider (jamais publiés).")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=os.path.join(os.path.dirname(__file__), "sources.json"))
    ap.add_argument("--out", default="offres.json")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--probe", action="store_true",
                    help="teste toutes les sources (meme inactives) sans rien ecrire")
    args = ap.parse_args()

    config = charger_config(args.config)
    config["_chemin_offres_manuelles"] = os.path.join(
        os.path.dirname(os.path.abspath(args.config)), "offres_manuelles.json")
    config["_chemin_domaines_confiance"] = os.path.join(
        os.path.dirname(os.path.abspath(args.config)), "domaines_confiance.json")

    if args.self_test:
        self_test(config)
        return
    if args.probe:
        probe(config)
        return

    charger_sites_suivis(config)  # ajoute les sites « Suivre ce site » de l'app (si secret présent)
    res = executer(config)
    a_valider = res.pop("_a_valider", [])
    # Pages qui ne sont pas des offres d'emploi (revues de presse, commentaires,
    # récapitulatifs multi-offres, articles d'info) : jamais publiées.
    re_pas_offre = RE_PAS_OFFRE
    avant_po = len(res["offres"])
    res["offres"] = [o for o in res["offres"] if not re_pas_offre.search((o.get("titre") or "").strip())]
    if avant_po != len(res["offres"]):
        print("  − %d page(s) qui ne sont pas des offres (revue de presse, récapitulatif…) retirée(s)."
              % (avant_po - len(res["offres"])))
    # offres écartées à la main par l'admin : on ne les publie plus jamais
    ecartees = charger_ecartees()
    if ecartees:
        avant = len(res["offres"])
        res["offres"] = [o for o in res["offres"]
                         if o.get("source_url") not in ecartees and o.get("postuler_valeur") not in ecartees]
        if avant != len(res["offres"]):
            print("  − %d offre(s) écartée(s) par l'admin retirée(s) du flux." % (avant - len(res["offres"])))
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(res, fh, ensure_ascii=False, indent=2)
    print("%d offres valides écrites dans %s (maj %s)." % (len(res["offres"]), args.out, res["maj"]))
    if a_valider:
        chemin_av = os.path.join(os.path.dirname(os.path.abspath(args.out)), "a_valider.json")
        total = ecrire_a_valider(chemin_av, a_valider)
        print("%d candidat(s) de veille en attente dans %s — à vérifier à la main "
              "puis recopier dans offres_manuelles.json." % (total, chemin_av))
        # Les liens OFFICIELS repérés par Google Alertes partent dans la file « à traiter »
        # pour que les 3 IA du Mac les valident et les publient automatiquement.
        enfiler_liens_google(chemin_av)


if __name__ == "__main__":
    main()
