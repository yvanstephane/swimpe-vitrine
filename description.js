/* Swimpe — mise en forme des descriptions d'offres.
   Les textes récupérés sur les sites officiels arrivent souvent « à plat » (sauts de ligne perdus).
   Ce module redonne une structure lisible d'offre d'emploi : faits clés (contrat, lieu, date limite…),
   titres de sections, listes à puces, paragraphes courts. Aucune donnée inventée : on ne fait que découper.
   Utilisation : SwimpeDesc.rendre(texte) -> DocumentFragment ; SwimpeDesc.analyser(texte) -> {faits, blocs}. */
(function (global) {
  "use strict";

  var MAJ = "A-ZÀ-ÖØ-Þ";          // majuscules latines (avec accents)
  var LET = "A-Za-zÀ-ÖØ-öø-ÿ";
  var AP = "’'’";                  // apostrophes

  // Libellés « Label : valeur » remontés en faits clés (ordre d'affichage).
  var LABELS = [
    ["poste", /^(poste|intitul[ée] du poste|titre du poste|job title|position)$/i],
    ["organisation", /^(entreprise|organisation|employeur|soci[ée]t[ée]|structure|company|organization)$/i],
    ["lieu", /^(lieu|lieux|localisation|lieu d[’'’]affectation|lieu de travail|duty station|location|job location|ville|zone)$/i],
    ["contrat", /^(contrat|type de contrat|type d[’'’]emploi|nature du contrat|employment status|contract type|contract)$/i],
    ["duree", /^(dur[ée]e|dur[ée]e de la mission|dur[ée]e du contrat|p[ée]riode d[’'’]emploi|duration)$/i],
    ["debut", /^(date de d[ée]but( souhait[ée]e)?|prise de poste|d[ée]but|start date|date de prise de fonction)$/i],
    ["limite", /^(date limite|date limite de candidature|date limite de d[ée]p[ôo]t|deadline|cl[ôo]ture|closing date|date de cl[ôo]ture|application deadline)$/i],
    ["niveau", /^(niveau|niveau d[’'’][ée]tudes|niveau requis|grade|career level|level)$/i],
    ["experience", /^(exp[ée]rience|exp[ée]rience requise|ann[ée]es d[’'’]exp[ée]rience|experience)$/i],
    ["diplome", /^(dipl[ôo]me|dipl[ôo]me requis|formation|qualification|qualifications requises|education)$/i],
    ["salaire", /^(salaire|r[ée]mun[ée]ration|salaire et avantages sociaux|salary|compensation)$/i],
    ["secteur", /^(secteur|domaine|industry|d[ée]partement|department)$/i],
    ["postes", /^(nombre de postes|postes|vacancy|vacancies|nombre de places)$/i],
    ["reference", /^(r[ée]f[ée]rence|r[ée]f|ref|reference|job id|avis n[°o]|n[°o] de l[’'’]offre)$/i]
  ];
  var TITRES_FAITS = {
    poste: "Poste", organisation: "Organisation", lieu: "Lieu", contrat: "Contrat", duree: "Durée", debut: "Début",
    limite: "Date limite", niveau: "Niveau", experience: "Expérience", diplome: "Diplôme", salaire: "Rémunération",
    secteur: "Secteur", postes: "Postes", reference: "Référence"
  };

  // Titres de sections. LIBRES : assez spécifiques pour être reconnus au milieu d'un texte à plat.
  // STRICTS : mots courants, reconnus seulement en début de ligne ou juste après une fin de phrase.
  var LIBRES = [
    "à propos de l[’'’]organisation", "a propos de l[’'’]organisation", "à propos de la mission", "a propos de la mission", "à propos du job", "a propos du job",
    "à propos de nous", "a propos de nous", "à propos de l[’'’]entreprise", "a propos de l[’'’]entreprise", "qui sommes[- ]nous",
    "pr[ée]sentation de l[’'’]organisation", "pr[ée]sentation de l[’'’]entreprise", "contexte et enjeux du poste", "contexte du poste", "contexte de la mission",
    "description du poste", "description de poste", "r[ée]sum[ée] du poste", "objectif du poste", "objectif g[ée]n[ée]ral", "finalit[ée] du poste", "raison d[’'’][êe]tre du poste",
    "vos principales responsabilit[ée]s", "principales responsabilit[ée]s", "responsabilit[ée]s principales", "r[ôo]le et responsabilit[ée]s",
    "missions? principales?", "principales missions", "missions? et responsabilit[ée]s", "missions? du poste", "vos missions", "t[âa]ches principales", "activit[ée]s principales",
    "profil recherch[ée]", "profil du candidat", "profil souhait[ée]", "profil requis", "votre profil", "profil du poste",
    "qualifications requises", "qualifications et exp[ée]rience", "dipl[ôo]mes? et exp[ée]riences?", "formation et exp[ée]rience", "formation requise",
    "comp[ée]tences requises", "comp[ée]tences techniques", "comp[ée]tences cl[ée]s", "comp[ée]tences et aptitudes", "comp[ée]tences comportementales",
    "exp[ée]rience requise", "exp[ée]rience professionnelle", "exigences du poste", "crit[èe]res de s[ée]lection", "crit[èe]res d[’'’][ée]ligibilit[ée]", "conditions d[’'’][ée]ligibilit[ée]",
    "conditions de travail", "conditions d[’'’]emploi", "conditions d[’'’]acc[èe]s", "conditions de candidature", "conditions requises", "conditions g[ée]n[ée]rales",
    "ce que nous offrons", "nous offrons", "r[ée]mun[ée]ration et avantages", "salaire et avantages",
    "dossier de candidature", "composition du dossier", "pi[èe]ces? [àa] fournir", "documents? [àa] fournir", "documents? requis",
    "comment postuler", "modalit[ée]s de candidature", "proc[ée]dure de candidature", "pour postuler", "comment candidater", "processus de recrutement",
    "informations? compl[ée]mentaires?", "lieu de travail", "lieu d[’'’]affectation", "langues requises", "savoir[- ]?[êe]tre", "savoir[- ]?faire",
    "org\\. setting and reporting", "organizational setting and reporting", "organizational setting", "background and organizational context",
    "job description", "job summary", "job purpose", "purpose of the position", "purpose of the role", "position summary", "about us", "about the role", "about the position", "about the organization", "about the company",
    "duties and responsibilities", "key responsibilities", "key duties", "key accountabilities", "key functions", "main duties", "main responsibilities", "main tasks",
    "qualifications and experience", "required qualifications", "required skills", "required experience", "work experience", "skills and competencies", "what we offer",
    "how to apply", "application process", "application procedure", "additional information", "contact information", "special notice"
  ];
  var STRICTS = [
    "à propos", "a propos", "pr[ée]sentation", "contexte", "introduction", "mission", "missions", "responsabilit[ée]s", "t[âa]ches", "activit[ée]s", "attributions",
    "profil", "qualifications?", "formation", "comp[ée]tences", "aptitudes", "exp[ée]riences?", "exigences", "crit[èe]res", "conditions?", "avantages?", "r[ée]mun[ée]ration", "salaire",
    "candidature", "recrutement", "contact", "remarques?", "nota bene", "nb", "langues?", "localisation",
    "background", "responsibilities", "duties", "requirements", "qualifications?", "education", "experience", "skills", "competencies", "languages?", "assessment",
    "benefits", "compensation", "application", "deadline", "contact", "note"
  ];
  function parLongueur(a, b) { return b.length - a.length; }
  LIBRES.sort(parLongueur); STRICTS.sort(parLongueur);
  var ALT_TOUS = LIBRES.concat(STRICTS).sort(parLongueur).join("|");
  var RE_SECTION_LIGNE = new RegExp("^(?:\\d{1,2}[.)]\\s*|[IVX]{1,4}[.)]\\s*)?(?:" + ALT_TOUS + ")\\s*[:\\-–—]?\\s*$", "i");
  var RE_SECTION_DANS = new RegExp("(^|\\s)(" + ALT_TOUS + ")(?=\\s*[:…]|\\s|$)", "i");
  var RE_LIBRE_EXACT = new RegExp("^(?:" + LIBRES.join("|") + ")$", "i");
  // Dans un texte à plat : titre LIBRE précédé d'un espace, ou titre STRICT précédé d'une fin de phrase ; suivi de « : » ou d'une majuscule.
  var RE_SECTION_PLAT = new RegExp("(^|[.!?:…»)]|\\s)\\s*(" + ALT_TOUS + ")(\\s*:\\s*|\\s+(?=[" + MAJ + "«\"(\\d•]))", "gi");
  // Suite de ≥ 3 mots en CAPITALES (titre crié), s'arrêtant à « … », « : » ou « . ».
  var MOTMAJ = "[" + MAJ + "][" + MAJ + AP + "/&\\-]*";
  var RE_MAJ_RUN = new RegExp("(^|[^" + LET + "])((?:" + MOTMAJ + "\\s+){2,}" + MOTMAJ + ")([…:.]?)(?=\\s|$)", "g");
  var RE_MAJ_RUN_INTERNE = new RegExp("\\s((?:" + MOTMAJ + "\\s+){2,}" + MOTMAJ + ")([…:.]?)(?=\\s|$)");
  // « Label : valeur » collé au texte : les 1 à 5 mots qui précèdent un « : » ; le label commence au dernier mot capitalisé.
  var RE_LABEL_PLAT = /((?:[^\s:]+ ){0,4}[^\s:]+) ?: /g;
  var RE_NON_LETTRES = new RegExp("[^" + LET + "]", "g");

  function propre(s) {
    return String(s == null ? "" : s).replace(/\r/g, "").replace(/ /g, " ").replace(/[ \t]+/g, " ").replace(/ *\n */g, "\n").trim();
  }
  function majuscule(c) { return c && c === c.toUpperCase() && c !== c.toLowerCase(); }
  function labelConnu(str) { for (var i = 0; i < LABELS.length; i++) if (LABELS[i][1].test(str)) return true; return false; }

  // Coupe une suite en capitales autour du titre connu qu'elle contient : [avant, titre, après].
  function titreDansRun(run) {
    var m = RE_SECTION_DANS.exec(run);
    if (!m) return ["", run, ""];
    var debut = m.index + m[1].length;
    return [run.slice(0, debut).trim(), m[2], run.slice(debut + m[2].length).trim()];
  }

  // Un texte « à plat » (sans sauts de ligne) : on réinjecte des sauts là où la structure se devine.
  function segmenter(t) {
    var plat = t.split("\n").length < 4;
    // 1. puces explicites
    t = t.replace(/\s*[•▪◦●■►➢➤✓✔➔→]\s*/g, "\n• ");
    t = t.replace(/\s+·\s+/g, "\n• ");
    t = t.replace(new RegExp("(^|\\s)o\\s+(?=[" + MAJ + "])", "g"), "$1\n• ");
    // 2. tirets de liste : seulement si l'usage est manifestement une liste (≥ 3 occurrences)
    var tirets = t.match(/\s[–—-]\s/g) || [];
    if (tirets.length >= 3) t = t.replace(new RegExp("\\s[–—-]\\s(?=[" + LET + "0-9«\"(])", "g"), "\n• ");
    // 3. numérotation : « 1. Xxx », « 01) Xxx », « (a) Xxx », « a) Xxx »
    t = t.replace(new RegExp("\\s(?=(?:\\d{1,2}[.)]|\\(\\d{1,2}\\)|\\([a-h]\\)|[a-h]\\))\\s+[" + MAJ + "])", "g"), "\n");
    if (plat) {
      // 4. « Label : valeur » collés : on passe à la ligne avant le label (dernier mot capitalisé avant « : »)
      t = t.replace(RE_LABEL_PLAT, function (m, mots) {
        var w = mots.split(" "), k = -1;
        for (var j = w.length - 1; j >= 0; j--) if (majuscule(w[j].charAt(0))) { k = j; break; }
        if (k === -1) return m;
        while (k > 0 && majuscule(w[k - 1].charAt(0)) && (w[k - 1].length <= 3 || labelConnu(w.slice(k - 1).join(" ")))) k--; // « Au Cameroun : », « Employment Status : »
        var avant = w.slice(0, k).join(" ");
        if (/(^|\s)•$/.test(avant)) return avant + " " + w.slice(k).join(" ") + " : "; // puce déjà posée devant le label
        return avant + (k ? "\n" : "") + w.slice(k).join(" ") + " : ";
      });
      // 5. titres en CAPITALES (≥ 3 mots) ; un titre connu à l'intérieur de la suite en est détaché
      t = t.replace(RE_MAJ_RUN, function (m, avant, run, fin) {
        if (run.replace(RE_NON_LETTRES, "").length < 8) return m;
        var c = titreDansRun(run);
        return avant + c[0] + "\n" + c[1] + (fin === ":" ? " :" : "") + "\n" + (c[2] ? c[2] + fin : "");
      });
      // 6. titres de sections connus (les LIBRES partout, les STRICTS seulement après une fin de phrase)
      t = t.replace(RE_SECTION_PLAT, function (m, avant, titre, apres, offset, tout) {
      // « Candidature : sur la page… » (suite en minuscules) est une phrase, pas un titre de section
      if (/:/.test(apres) && /[a-zà-ÿ]/.test(tout.charAt(offset + m.length))) return m;
        if (!majuscule(titre.charAt(0))) return m;
        if (!RE_LIBRE_EXACT.test(titre) && !/^[.!?:…»)]$/.test(avant)) return m;
        return avant + "\n" + titre + (/:/.test(apres) ? " :\n" : "\n");
      });
    }
    return t.replace(/\n{3,}/g, "\n\n");
  }

  var RE_PUCE = /^(?:•|[-–—*]|\d{1,2}[.)]|\(\d{1,2}\)|\([a-h]\)|[a-h]\))\s+/;
  function estPuce(l) { return RE_PUCE.test(l); }
  function sansPuce(l) { return l.replace(RE_PUCE, "").trim(); }
  function estTitre(l) {
    if (l.length > 80 || /[.!?…]$/.test(l)) return false;
    if (RE_SECTION_LIGNE.test(l)) return true;
    var lettres = l.replace(/[^A-Za-zÀ-ÿ]/g, "");
    if (lettres.length >= 10 && lettres === lettres.toUpperCase() && l.split(/\s+/).length >= 2) return true; // TITRE EN CAPITALES
    return /:$/.test(l) && l.split(/\s+/).length <= 6;
  }
  function nettoyerTitre(l) {
    l = l.replace(/^(?:\d{1,2}[.)]|[IVX]{1,4}[.)])\s*/, "").replace(/\s*[:\-–—]\s*$/, "").trim();
    var lettres = l.replace(/[^A-Za-zÀ-ÿ]/g, "");
    if (lettres.length >= 6 && lettres === lettres.toUpperCase()) { // on calme les capitales
      l = l.toLowerCase().replace(/(^|[\s(«"'’-])([a-zà-ÿ])/g, function (m, a, c) { return a + c.toUpperCase(); })
        .replace(/(\s)(De|Du|Des|La|Le|Les|Et|Ou|À|A|En|Au|Aux|And|Of|The|For|To|In)(?=\s)/g, function (m, a, w) { return a + w.toLowerCase(); });
      l = l.charAt(0).toUpperCase() + l.slice(1);
    }
    return l;
  }
  function lireFait(l) {
    var m = /^([A-Za-zÀ-ÿ’'’.()\/ -]{2,40}?)\s*:\s+(.+)$/.exec(l);
    if (!m) return null;
    var label = m[1].trim(), valeur = m[2].trim();
    for (var i = 0; i < LABELS.length; i++) if (LABELS[i][1].test(label)) return { cle: LABELS[i][0], label: label, valeur: valeur };
    return null;
  }
  // Une valeur de fait qui déborde (texte collé derrière) : on garde le début, le reste redevient du texte.
  var RE_DATE_TETE = /^((?:\d{1,2}[\/.-]\d{1,2}[\/.-]\d{2,4}|\d{4}-\d{2}-\d{2}|\d{1,2}(?:er)?\s+[A-Za-zéû]{3,9}\.?\s+\d{4}|[A-Z][a-z]{2,8}\.?\s+\d{1,2},?\s+\d{4})(?:\s*(?:à|at|avant|before)?\s*\d{1,2}\s?[hH:]\s?\d{0,2})?)(?=\s+\S)/;
  function couperValeur(v) {
    var md = RE_DATE_TETE.exec(v); // « Dec 14, 2026 Apply Now… » : on garde la date, le reste redevient du texte
    if (md) return [md[1], v.slice(md[1].length).trim()];
    if (v.length <= 90) return [v, ""];
    var coupe = -1;
    var m = /[.!?]\s+(?=[A-ZÀ-Ö«"(])/.exec(v); if (m && m.index < 120) coupe = m.index + 1;
    var m2 = RE_MAJ_RUN_INTERNE.exec(v); if (m2 && m2.index < 120 && (coupe === -1 || m2.index < coupe)) coupe = m2.index;
    // « 2027 Vous souhaitez… » : une phrase qui démarre (Majuscule + mot en minuscules) après une valeur courte
    var m3 = /^(\S.{1,60}?)\s(?=[A-ZÀ-Ö][a-zà-ÿ]+\s[a-zà-ÿ]{2,})/.exec(v); if (m3 && (coupe === -1 || m3[1].length < coupe)) coupe = m3[1].length;
    if (coupe === -1) { var sp = v.indexOf(" ", 80); coupe = sp === -1 ? v.length : sp; }
    return [v.slice(0, coupe).trim().replace(/[,;:]$/, ""), v.slice(coupe).trim()];
  }
  function phrases(p) {
    var out = [], buf = "";
    p.replace(/([.!?…])\s+(?=[A-ZÀ-Ö«"(\d])/g, "$1\n").split("\n").forEach(function (ph) {
      if (buf && (buf + " " + ph).length > 420) { out.push(buf); buf = ph; }
      else buf = buf ? buf + " " + ph : ph;
    });
    if (buf) out.push(buf);
    return out;
  }

  function analyser(texte) {
    var t = segmenter(propre(texte));
    var lignes = t.split("\n").map(function (l) { return l.trim(); }).filter(Boolean);
    var faits = [], vus = {}, blocs = [], para = [];
    function finParagraphe() {
      if (!para.length) return;
      phrases(para.join(" ")).forEach(function (p) { blocs.push({ type: "p", texte: p }); });
      para = [];
    }
    for (var i = 0; i < lignes.length; i++) {
      var l = lignes[i];
      if (/^[•\-–—*]$/.test(l)) continue; // puce vide
      var fait = lireFait(sansPuce(l));
      if (fait && !vus[fait.cle] && faits.length < 8) {
        var cv = couperValeur(fait.valeur);
        if (cv[0]) { finParagraphe(); faits.push({ cle: fait.cle, label: TITRES_FAITS[fait.cle], valeur: cv[0] }); vus[fait.cle] = 1; }
        if (cv[1]) lignes.splice(i + 1, 0, cv[1]);
        continue;
      }
      if (estPuce(l)) {
        finParagraphe();
        var corps = sansPuce(l);
        if (!corps) continue;
        if (blocs.length && blocs[blocs.length - 1].type === "ul") blocs[blocs.length - 1].items.push(corps);
        else blocs.push({ type: "ul", items: [corps] });
        continue;
      }
      if (estTitre(l)) {
        finParagraphe();
        var titre = nettoyerTitre(l);
        if (titre && !(blocs.length && blocs[blocs.length - 1].type === "h")) blocs.push({ type: "h", texte: titre });
        else if (titre) blocs[blocs.length - 1].texte += " — " + titre;
        continue;
      }
      para.push(l);
      if (/[.!?…]$/.test(l) && i + 1 < lignes.length && (estTitre(lignes[i + 1]) || estPuce(lignes[i + 1]))) finParagraphe();
    }
    finParagraphe();
    while (blocs.length && blocs[blocs.length - 1].type === "h") blocs.pop(); // titre orphelin en fin
    return { faits: faits, blocs: blocs };
  }

  function el(tag, cls, txt) { var e = document.createElement(tag); if (cls) e.className = cls; if (txt != null) e.textContent = txt; return e; }

  function rendre(texte, options) {
    options = options || {};
    var a = analyser(texte);
    var frag = document.createDocumentFragment();
    if (a.faits.length && options.faits !== false) {
      var dl = el("dl", "of-faits");
      a.faits.forEach(function (f) { var g = el("div"); g.appendChild(el("dt", null, f.label)); g.appendChild(el("dd", null, f.valeur)); dl.appendChild(g); });
      frag.appendChild(dl);
    }
    var corps = el("div", "of-corps");
    a.blocs.forEach(function (b) {
      if (b.type === "h") corps.appendChild(el("h3", null, b.texte));
      else if (b.type === "ul") { var ul = el("ul"); b.items.forEach(function (it) { ul.appendChild(el("li", null, it)); }); corps.appendChild(ul); }
      else corps.appendChild(el("p", null, b.texte));
    });
    frag.appendChild(corps);
    return frag;
  }

  var api = { analyser: analyser, rendre: rendre, segmenter: segmenter };
  if (typeof module !== "undefined" && module.exports) module.exports = { SwimpeDesc: api };
  else global.SwimpeDesc = api;
})(typeof window !== "undefined" ? window : this);
