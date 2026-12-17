# -*- coding: utf-8 -*-
"""
Connecteur « relais locaux » — publie en NON VÉRIFIÉ les offres d'emploi du jour
trouvées sur des sites relais LISIBLES (louma-jobs.com, jobinfocamer.com), c.-à-d.
les mêmes offres locales que celles visibles sur Google. Chaque offre est lue via
son JSON-LD JobPosting (le format même que Google lit), puis déposée par l'edge
function `creer_offre` avec verifie=false. L'edge refuse les doublons.

Règles :
  - PAYS : Cameroun / Côte d'Ivoire / Sénégal (lu DANS l'offre, jamais imposé).
  - emploi.cm est EXCLU volontairement (protection anti-robots Cloudflare : illisible).
  - « non vérifié » => le badge anti-arnaque et le contact d'origine s'affichent côté site.

Lancement : python3 swimpe_moteur/relais_locaux.py   (GitHub Actions « Relais locaux »).
No-op si SWIMPE_IMPORT_KEY absent (exécution locale / tests).
"""
import datetime
import html as htmllib
import json
import os
import re
import sys

import requests

ICI = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ICI)
import moteur as M  # réutilise _sf_jsonld, _sf_date

BASE = os.environ.get("SWIMPE_USINE_URL")        # .../functions/v1/usine-fiches
CLE = os.environ.get("SWIMPE_IMPORT_KEY")
ANON = os.environ.get("SWIMPE_ANON_KEY")
LIMITE = int(os.environ.get("RELAIS_LIMITE", "30") or 30)   # max offres lues par site
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")

PAYS_OK = {"CM": "Cameroun", "CMR": "Cameroun", "CAMEROON": "Cameroun", "CAMEROUN": "Cameroun",
           "CI": "Côte d'Ivoire", "CIV": "Côte d'Ivoire", "COTE D'IVOIRE": "Côte d'Ivoire",
           "SN": "Sénégal", "SEN": "Sénégal", "SENEGAL": "Sénégal"}

SITES = [
    {"domaine": "louma-jobs.com", "base": "https://louma-jobs.com",
     "liste": ["https://louma-jobs.com/cameroun/"],
     "motif": r'/cameroun/[\w\-/]*?louma-\d+[\w\-]*/'},
    {"domaine": "jobinfocamer.com", "base": "https://www.jobinfocamer.com",
     "liste": ["https://www.jobinfocamer.com/"],
     "motif": r'/job/\d+/[\w\-]+'},
]


def get(url):
    return requests.get(url, headers={"User-Agent": UA, "Accept-Language": "fr,en;q=0.8"}, timeout=30)


def jobposting(html_src):
    """JSON-LD JobPosting d'une page (gère aussi @graph). {} sinon."""
    jp = M._sf_jsonld(html_src)
    if jp:
        return jp
    for m in re.finditer(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', html_src, re.S | re.I):
        try:
            d = json.loads(htmllib.unescape(m.group(1).strip()))
        except Exception:
            continue
        noeuds = d.get("@graph", []) if isinstance(d, dict) else (d if isinstance(d, list) else [])
        for it in noeuds:
            if isinstance(it, dict) and str(it.get("@type", "")).lower() == "jobposting":
                return it
    return {}


def texte_court(html_desc, n=1500):
    t = re.sub(r'<[^>]+>', ' ', htmllib.unescape(str(html_desc or "")))
    return re.sub(r'\s+', ' ', t).strip()[:n]


def lieu_de(jp):
    """(code_pays_brut, ville) depuis jobLocation."""
    loc = jp.get("jobLocation")
    if isinstance(loc, list):
        loc = loc[0] if loc else {}
    adr = (loc or {}).get("address", {}) if isinstance(loc, dict) else {}
    pc = adr.get("addressCountry", "")
    if isinstance(pc, dict):
        pc = pc.get("name", "")
    return str(pc or "").upper().strip(), str(adr.get("addressLocality", "") or "").strip()


def type_de(jp, titre):
    et = str(jp.get("employmentType", "") or "").upper()
    t = titre.lower()
    if "INTERN" in et or "stage" in t or "stagiaire" in t:
        return "stage"
    return "emploi"


def expire_de(jp):
    v = M._sf_date(jp.get("validThrough"))
    if v:
        return v
    dp = M._sf_date(jp.get("datePosted"))
    base = None
    try:
        base = datetime.date.fromisoformat(dp) if dp else None
    except Exception:
        base = None
    base = base or datetime.date.today()
    return (base + datetime.timedelta(days=30)).isoformat()


def deposer(offre):
    headers = {"x-import-key": CLE, "Content-Type": "application/json"}
    if ANON:
        headers["Authorization"] = "Bearer " + ANON
        headers["apikey"] = ANON
    try:
        r = requests.post(BASE, headers=headers, timeout=25,
                          data=json.dumps({"action": "creer_offre", "offre": offre, "verifie": False}))
        return r.json()
    except Exception as e:
        return {"ok": False, "erreur": str(e)[:120]}


def main():
    if not BASE or not CLE:
        print("SWIMPE_IMPORT_KEY/URL absents : no-op (local).", file=sys.stderr)
        return
    ok = dup = skip = 0
    for site in SITES:
        dom, racine = site["domaine"], site["base"]
        liens = []
        for url in site["liste"]:
            try:
                r = get(url)
                if not r.ok:
                    print("  ! %s : liste -> HTTP %s" % (dom, r.status_code), file=sys.stderr)
                    continue
                for chemin in re.findall(site["motif"], r.text):
                    u = racine + chemin
                    if u not in liens:
                        liens.append(u)
            except Exception as e:
                print("  ! %s : liste illisible (%s)" % (dom, str(e)[:80]), file=sys.stderr)
        liens = liens[:LIMITE]
        print("· %s : %d offre(s) repérée(s)" % (dom, len(liens)), file=sys.stderr)
        if os.environ.get("RELAIS_DEBUG") and liens:
            try:
                hs = get(site["liste"][0]).text
                mm = re.search(site["motif"], hs)
                i = hs.find(mm.group(0)) if mm else -1
                print("### %s LISTING ###\n%s\n### fin ###" % (dom, hs[max(0, i - 700):i + 200]), file=sys.stderr)
                d0 = get(liens[0]).text
                mt = re.search(r'<title[^>]*>(.*?)</title>', d0, re.S | re.I)
                h1 = re.search(r'<h1[^>]*>(.*?)</h1>', d0, re.S | re.I)
                og = re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\'](.*?)["\']', d0, re.S | re.I)
                print("### %s DETAIL title=%r | h1=%r | og=%r ###" % (
                    dom, (mt.group(1).strip()[:140] if mt else None),
                    (re.sub(r'<[^>]+>', ' ', h1.group(1)).strip()[:140] if h1 else None),
                    (og.group(1).strip()[:140] if og else None)), file=sys.stderr)
            except Exception as e:
                print("debug err: %s" % e, file=sys.stderr)
        for n, lien in enumerate(liens):
            try:
                rd = get(lien)
                if not rd.ok:
                    skip += 1
                    if n < 2:
                        print("  ! %s : HTTP %s" % (dom, rd.status_code), file=sys.stderr)
                    continue
                jp = jobposting(rd.text)
                titre = str(jp.get("title", "") or "").strip()
                if not titre:
                    skip += 1
                    if n < 2:
                        ld = re.search(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', rd.text, re.S | re.I)
                        print("  ! %s : sans titre JSON-LD (taille=%d, ld+json=%s) %s"
                              % (dom, len(rd.text), bool(ld), (ld.group(1).strip()[:160] if ld else "")), file=sys.stderr)
                    continue
                code, ville = lieu_de(jp)
                if code and code not in PAYS_OK:   # pays explicite hors cible -> on écarte
                    skip += 1
                    if n < 2:
                        print("  ! %s : pays hors cible (%s)" % (dom, code), file=sys.stderr)
                    continue
                pays = PAYS_OK.get(code, "Cameroun")   # .cm : défaut Cameroun si lieu absent
                org = jp.get("hiringOrganization", {})
                org = (org.get("name", "") if isinstance(org, dict) else "") or ""
                offre = {
                    "titre": titre[:300],
                    "organisation": str(org)[:200],
                    "pays": pays,
                    "ville": ville[:120],
                    "type": type_de(jp, titre),
                    "description": texte_court(jp.get("description")) or
                                   ("Annonce relayée depuis %s — détails et candidature sur l'annonce d'origine." % dom),
                    "canal": "lien",
                    "postuler_valeur": lien,
                    "source_url": lien,
                    "source_domaine": dom,
                    "expire_le": expire_de(jp),
                }
                res = deposer(offre)
                if res.get("ecartee"):
                    skip += 1
                elif res.get("existante"):
                    dup += 1
                elif res.get("ok"):
                    ok += 1
                else:
                    skip += 1
                    print("  ! dépôt refusé: %s (%s)" % (res.get("erreur"), titre[:40]), file=sys.stderr)
            except Exception as e:
                skip += 1
                print("  ! %s : offre illisible (%s)" % (dom, str(e)[:80]), file=sys.stderr)
    print("Relais locaux — publiées: %d · doublons: %d · ignorées: %d" % (ok, dup, skip), file=sys.stderr)


if __name__ == "__main__":
    main()
