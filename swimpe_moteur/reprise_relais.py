# -*- coding: utf-8 -*-
"""
Reprise des offres déjà en base qui venaient d'un site RELAIS (CameroonDesks, AfriqueEmplois,
Concoursn, LesOpportunités…). Applique les règles fixes du moteur (06/12/2026) :

  1. RELAIS  : on va chercher la source — lien officiel dans l'article, sinon document
               officiel scanné (OCR + archive dans documents/), sinon l'offre reste à valider.
  2. PAYS    : hors Cameroun / Sénégal / Côte d'Ivoire -> écartée.
  3. NON-OFFRE (revue de presse, récapitulatif…) -> écartée.

Entrée  : reprise/entree.json (export de offres_locales, fiche_statut = a_valider)
Sorties : reprise/resultat.json  (publiées / restantes / écartées + diagnostic)
          reprise/reprise.sql    (à coller dans Supabase : l'import ne modifie jamais une offre)
          reprise/domaines_a_valider.txt (domaines inconnus rencontrés, à ajouter si officiels)
          documents/<slug>/      (communiqués archivés)

Lancement : python3 swimpe_moteur/reprise_relais.py   (GitHub Actions « Reprise relais »)
"""
import json
import os
import re
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import moteur as M  # noqa: E402

ICI = os.path.dirname(os.path.abspath(__file__))
DOSSIER = os.path.join(ICI, "reprise")
PAYS_CIBLES = ["Cameroun", "Côte d'Ivoire", "Sénégal"]


def sql_txt(s):
    return "'" + str(s or "").replace("'", "''") + "'"


def domaine_relais(row, sources):
    import urllib.parse as _up
    for u in (row.get("source_url") or "", row.get("postuler_valeur") or ""):
        if str(u).startswith("http"):
            d = (_up.urlparse(u).hostname or "").replace("www.", "").lower()
            if M.est_relais(d, sources):
                return d
    return ""


def main():
    rows = json.load(open(os.path.join(DOSSIER, "entree.json"), encoding="utf-8"))
    config = json.load(open(os.path.join(ICI, "sources.json"), encoding="utf-8"))
    confiance = M.charger_domaines_confiance(os.path.join(ICI, "domaines_confiance.json"))
    sources = config.get("sources", [])
    limite = int(os.environ.get("REPRISE_LIMITE", "0") or 0)
    filtre = os.environ.get("REPRISE_FILTRE", "").strip()   # regex sur le titre (diagnostic)
    if filtre:
        rows = [r for r in rows if re.search(filtre, r.get("titre") or "", re.I)]
    ids = {x.strip() for x in os.environ.get("REPRISE_IDS", "").split(",") if x.strip()}   # ids précis
    if ids:
        rows = [r for r in rows if r.get("id") in ids]

    publiees, restantes, ecartees = [], [], []
    inconnus = Counter()
    n = 0
    for row in rows:
        n += 1
        if limite and n > limite:
            break
        titre = row.get("titre") or ""
        print("[%d/%d] %s" % (n, len(rows), titre[:70]), file=sys.stderr)
        # 3) non-offre
        if M.RE_PAS_OFFRE.search(titre.strip()):
            ecartees.append({"id": row["id"], "titre": titre, "raison": "non-offre (revue de presse / récapitulatif)",
                             "source_url": row.get("source_url"), "postuler_valeur": row.get("postuler_valeur")})
            continue
        # 2) pays : le texte fait foi
        texte = " ".join([titre, row.get("ville") or "", row.get("organisation") or "", row.get("description") or ""])
        autre = M.pays_hors_cible(texte)
        cible = M.detecter_pays(texte, PAYS_CIBLES)
        if autre and not cible:
            ecartees.append({"id": row["id"], "titre": titre, "raison": "hors pays cible (%s)" % autre,
                             "source_url": row.get("source_url"), "postuler_valeur": row.get("postuler_valeur")})
            continue
        # 1) relais -> aller à la source
        relais = domaine_relais(row, sources)
        if not relais:
            restantes.append({"id": row["id"], "titre": titre, "diagnostic": ["pas un relais : à vérifier à la main"]})
            continue
        o = {
            "id": row["id"], "titre": titre, "description": row.get("description") or "",
            "pays": cible or row.get("pays") or "", "expire_le": row.get("expire_le") or "",
            "type": row.get("type") or "emploi", "organisation": row.get("organisation") or "",
            "publie_le": row.get("publie_le") or M.today(),
            # l'article du relais = source_url si c'est lui, sinon le lien de dépôt
            "source_url": row.get("source_url") if relais in (row.get("source_url") or "") else row.get("postuler_valeur"),
            "comment_postuler": {"mode": row.get("canal") or "lien", "valeur": row.get("postuler_valeur") or ""},
        }
        cand = M.offre_vers_candidat(o, relais, confiance)
        try:
            autos, restes = M.trier_candidats([cand], confiance, PAYS_CIBLES)
        except Exception as e:
            autos, restes = [], [dict(cand, diagnostic=["erreur : %s" % e])]
        if autos:
            off = autos[0]
            off["id"] = row["id"]          # la version officielle REMPLACE l'offre relais
            # garde-fou pays sur le texte officiel
            gard, _j = M.appliquer_regle_pays([off], PAYS_CIBLES)
            if not gard:
                restantes.append({"id": row["id"], "titre": titre, "diagnostic": ["page officielle trouvée mais pays non confirmé"]})
                continue
            publiees.append(off)
        elif restes and restes[0].get("hors_cible"):
            ecartees.append({"id": row["id"], "titre": titre, "raison": restes[0]["diagnostic"][0],
                             "source_url": row.get("source_url"), "postuler_valeur": row.get("postuler_valeur")})
        else:
            diag = restes[0].get("diagnostic", []) if restes else ["aucun lien exploitable"]
            for d in diag:
                m = re.search(r"domaine inconnu : ([a-z0-9.\-]+)", d)
                if m:
                    inconnus[m.group(1)] += 1
            restantes.append({"id": row["id"], "titre": titre, "diagnostic": diag,
                              "liens_trouves": [l.get("domaine") for l in cand.get("liens", [])][:6]})

    # ---- sorties ----
    os.makedirs(DOSSIER, exist_ok=True)
    json.dump({"publiees": publiees, "restantes": restantes, "ecartees": ecartees,
               "domaines_inconnus": inconnus.most_common()},
              open(os.path.join(DOSSIER, "resultat.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    lignes = ["-- Reprise relais — généré le %s — %d republiées depuis la source, %d écartées, %d restent à valider"
              % (M.today(), len(publiees), len(ecartees), len(restantes)), "begin;"]
    for off in publiees:
        cp = off.get("comment_postuler") or {}
        lignes.append(
            "update offres_locales set organisation=%s, pays=%s, description=%s, canal=%s, postuler_valeur=%s, "
            "expire_le=%s, source_url=%s, source_domaine=%s, verifie=true, fiche=null, fiche_statut=null, "
            "fiche_lue_le=null, fiche_validee_le=null where id=%s;"
            % (sql_txt(off.get("organisation")), sql_txt(off.get("pays")), sql_txt((off.get("description") or "")[:4000]),
               sql_txt(cp.get("mode") or "lien"), sql_txt(cp.get("valeur")), sql_txt(off.get("expire_le")),
               sql_txt(off.get("source_url")), sql_txt(off.get("source_domaine")), sql_txt(off["id"])))
    if ecartees:
        lignes.append("insert into offres_ecartees (source_url, postuler_valeur, titre) values " + ",\n  ".join(
            "(%s,%s,%s)" % (sql_txt(e.get("source_url")), sql_txt(e.get("postuler_valeur")), sql_txt(e.get("titre")))
            for e in ecartees) + " on conflict (source_url) do nothing;")
        lignes.append("delete from offres_locales where id in (%s);" % ",".join(sql_txt(e["id"]) for e in ecartees))
    lignes.append("commit;")
    open(os.path.join(DOSSIER, "reprise.sql"), "w", encoding="utf-8").write("\n".join(lignes) + "\n")

    open(os.path.join(DOSSIER, "domaines_a_valider.txt"), "w", encoding="utf-8").write(
        "# Domaines rencontrés dans les articles relais, inconnus de domaines_confiance.json\n"
        "# (nombre d'offres concernées). Ajouter les domaines OFFICIELS, la reprise suivante les publiera.\n" +
        "\n".join("%3d  %s" % (c, d) for d, c in inconnus.most_common()) + "\n")

    print("\nBILAN : %d republiées depuis la source · %d écartées · %d restent à valider · %d domaines inconnus"
          % (len(publiees), len(ecartees), len(restantes), len(inconnus)), file=sys.stderr)


if __name__ == "__main__":
    main()
