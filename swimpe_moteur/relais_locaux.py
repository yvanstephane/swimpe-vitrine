# -*- coding: utf-8 -*-
"""
Connecteur « relais locaux » — publie en NON VÉRIFIÉ les offres d'emploi locales
trouvées sur des sites relais LISIBLES (louma-jobs.com, jobinfocamer.com), c.-à-d.
les mêmes offres que celles visibles sur Google. Dépôt via l'edge function
`creer_offre` (verifie=false). L'edge refuse les doublons.

Ces sites n'exposent pas de JSON-LD dans le HTML brut (injecté en JavaScript), donc
on lit directement la page listing (titre, employeur, lien) avec BeautifulSoup.

Règles :
  - PAYS : Cameroun par défaut (sites .cm). emploi.cm EXCLU (anti-robots Cloudflare).
  - « non vérifié » => badge anti-arnaque + contact d'origine affichés côté site.

Lancement : python3 swimpe_moteur/relais_locaux.py   (GitHub Actions « Relais locaux »).
No-op si SWIMPE_IMPORT_KEY absent (local / tests).
"""
import datetime
import html as htmllib
import json
import os
import re
import sys

import requests
from bs4 import BeautifulSoup

BASE = os.environ.get("SWIMPE_USINE_URL")        # .../functions/v1/usine-fiches
CLE = os.environ.get("SWIMPE_IMPORT_KEY")
ANON = os.environ.get("SWIMPE_ANON_KEY")
LIMITE = int(os.environ.get("RELAIS_LIMITE", "30") or 30)   # max offres par site
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")

MOIS_DEFAUT = 30   # durée de validité par défaut (jours) si pas de date de clôture


def get(url):
    return requests.get(url, headers={"User-Agent": UA, "Accept-Language": "fr,en;q=0.8"}, timeout=30)


def net(s):
    return re.sub(r"\s+", " ", htmllib.unescape(str(s or ""))).strip()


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


def defaut_expire():
    return (datetime.date.today() + datetime.timedelta(days=MOIS_DEFAUT)).isoformat()


# ---- louma-jobs.com : cartes listing <… data-href aria-label class>, employeur dans <title> détail
def offres_louma():
    out = []
    try:
        html_src = get("https://louma-jobs.com/cameroun/").text
    except Exception as e:
        print("  ! louma-jobs : listing illisible (%s)" % str(e)[:80], file=sys.stderr)
        return out
    soup = BeautifulSoup(html_src, "html.parser")
    vus = set()
    for c in soup.select("[data-href]"):
        url = c.get("data-href", "")
        if "/louma-" not in url or url in vus:
            continue
        vus.add(url)
        titre = net(c.get("aria-label"))
        cls = " ".join(c.get("class", []))
        typ = "stage" if "stage" in cls.lower() else "emploi"
        out.append({"url": url, "titre": titre, "type": typ, "organisation": "", "ville": "",
                    "expire_le": "", "source_domaine": "louma-jobs.com", "_detail": True})
        if len(out) >= LIMITE:
            break
    # employeur + date de clôture depuis la page détail
    for o in out:
        try:
            d = get(o["url"]).text
        except Exception:
            continue
        mt = re.search(r"<title[^>]*>(.*?)</title>", d, re.S | re.I)
        titre_page = net(mt.group(1)) if mt else ""
        gauche = titre_page.split("|")[0].strip()          # "EMPLOYEUR TITRE"
        if o["titre"] and gauche.endswith(o["titre"]):
            o["organisation"] = gauche[: -len(o["titre"])].strip()
        mv = re.search(r"(?:Lieu|Ville|Région)\s*[:：]\s*([A-Za-zÀ-ÿ'’\- ]{3,40})", d)
        if mv:
            o["ville"] = net(mv.group(1))
        o["expire_le"] = iso_date(d[:20000], "/") or ""
    return out


# ---- jobinfocamer.com : par regex (BeautifulSoup rate son HTML de tableaux)
#      <a href="/job/N/slug"><strong>TITRE</strong></a> + employeur/ville dans le texte voisin
_VILLES = r"(Douala|Yaound[ée]|Bafoussam|Bamenda|Buéa|Garoua|Maroua|Bertoua|Kribi|Limbe|Ebolowa|Ngaoundéré|Edéa|Kousséri)"


def offres_jobinfocamer():
    out = []
    racine = "https://www.jobinfocamer.com"
    try:
        html_src = get(racine + "/").text
    except Exception as e:
        print("  ! jobinfocamer : listing illisible (%s)" % str(e)[:80], file=sys.stderr)
        return out
    vus = set()
    motif = re.compile(
        r'<a[^>]+href="(/job/\d+/[^"]+)"[^>]*>\s*<strong>(.*?)</strong>\s*</a>(.{0,200})',
        re.S | re.I)
    for m in motif.finditer(html_src):
        href, titre_raw, apres = m.group(1), m.group(2), m.group(3)
        if href in vus:
            continue
        vus.add(href)
        titre = net(titre_raw)
        if not titre:
            continue
        apres_txt = net(re.sub(r"<[^>]+>", " ", apres))
        org = re.split(
            r"\s*(?:·|\||" + _VILLES + r"|Publié|Postuler|Nouveau|CDI|CDD|Stage|STAGE|\d)",
            apres_txt, 1)[0].strip()
        mv = re.search(_VILLES, apres_txt)
        ville = net(mv.group(1)) if mv else ""
        typ = "stage" if re.search(r"stage|stagiaire", titre, re.I) else "emploi"
        out.append({"url": racine + href, "titre": titre, "type": typ,
                    "organisation": org[:200], "ville": ville, "expire_le": "",
                    "source_domaine": "jobinfocamer.com", "_detail": False})
        if len(out) >= LIMITE:
            break
    return out



# ---- Diagnostic (RELAIS_DEBUG=1) : ce que répondent les sources quand on s'identifie franchement
UA_HONNETE = "SwimpeBot/1.0 (+https://swimpe.com)"
FLUX_CANDIDATS = [
    "https://emploi.cm/robots.txt",
    "https://emploi.cm/rss.xml",
    "https://www.emploi.cm/rss.xml",
    "https://emploi.ci/rss.xml",
    "https://emploi.sn/rss.xml",
    "https://www.offre-emploi.cm/feed/",
    "https://louma-jobs.com/cameroun/",
    "https://www.jobinfocamer.com/",
]


def diag_flux():
    for u in FLUX_CANDIDATS:
        try:
            r = requests.get(u, headers={"User-Agent": UA_HONNETE}, timeout=30)
            corps = r.text
            print("### FLUX %s -> HTTP %s | type=%s | taille=%d | items=%d" % (
                u, r.status_code, r.headers.get("content-type", ""), len(corps), corps.count("<item")), file=sys.stderr)
            i = corps.find("<item")
            extrait = corps[i:i + 1500] if i >= 0 else corps[:500]
            print(extrait.replace("\n", " ").replace("\r", " "), file=sys.stderr)
            print("### fin flux ###", file=sys.stderr)
        except Exception as e:
            print("### FLUX %s -> erreur %s" % (u, str(e)[:100]), file=sys.stderr)


def deposer(offre):
    headers = {"x-import-key": CLE, "Content-Type": "application/json"}
    if ANON:
        headers["Authorization"] = "Bearer " + ANON
        headers["apikey"] = ANON
    payload = {
        "titre": offre["titre"][:300],
        "organisation": (offre.get("organisation") or "")[:200],
        "pays": "Cameroun",
        "ville": (offre.get("ville") or "")[:120],
        "type": offre.get("type", "emploi"),
        "description": "Annonce relayée depuis %s — détails et candidature sur l'annonce d'origine."
                       % offre["source_domaine"],
        "canal": "lien",
        "postuler_valeur": offre["url"],
        "source_url": offre["url"],
        "source_domaine": offre["source_domaine"],
        "expire_le": offre.get("expire_le") or defaut_expire(),
    }
    try:
        r = requests.post(BASE, headers=headers, timeout=25,
                          data=json.dumps({"action": "creer_offre", "offre": payload, "verifie": False}))
        return r.json()
    except Exception as e:
        return {"ok": False, "erreur": str(e)[:120]}


def main():
    if not BASE or not CLE:
        print("SWIMPE_IMPORT_KEY/URL absents : no-op (local).", file=sys.stderr)
        return
    if os.environ.get("RELAIS_DEBUG"):
        diag_flux()
    ok = dup = skip = 0
    for lot in (offres_louma(), offres_jobinfocamer()):
        dom = lot[0]["source_domaine"] if lot else "?"
        print("· %s : %d offre(s) repérée(s)" % (dom, len(lot)), file=sys.stderr)
        for o in lot:
            if not o.get("titre"):
                skip += 1
                continue
            res = deposer(o)
            if res.get("ecartee"):
                skip += 1
            elif res.get("existante"):
                dup += 1
            elif res.get("ok"):
                ok += 1
            else:
                skip += 1
                print("  ! dépôt refusé: %s (%s)" % (res.get("erreur"), o["titre"][:40]), file=sys.stderr)
    print("Relais locaux — publiées: %d · doublons: %d · ignorées: %d" % (ok, dup, skip), file=sys.stderr)


if __name__ == "__main__":
    main()
