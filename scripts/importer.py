#!/usr/bin/env python3
"""Robot d'import de recettes.

Usage :
    python scripts/importer.py URL [URL ...]   importe les recettes de ces pages
    python scripts/importer.py --build         reconstruit seulement recettes.json

Une URL peut être une page de recette ou une page qui liste des recettes :
dans ce cas le robot suit les liens qui ressemblent à des recettes.

Ordre d'extraction pour chaque page :
  1. données schema.org Recipe en JSON-LD (la plupart des sites) ;
  2. microdonnées schema.org (itemprop="recipeIngredient"...) ;
  3. repli : listes qui suivent les titres « Ingrédients » et « Préparation ».
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import unicodedata
from pathlib import Path
from urllib.parse import urljoin, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent.parent
RECIPES_DIR = ROOT / "recipes"
OUTPUT = ROOT / "recettes.json"
REPORT = ROOT / "import-report.md"

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Safari/537.36")
CATS = ["entrée", "salade", "soupe", "plat", "accompagnement", "dessert", "petit-déjeuner", "boisson"]
MAX_FOLLOW = int(os.environ.get("MAX_FOLLOW", "60"))  # liens suivis au maximum depuis une page de liste
MAX_SITE = int(os.environ.get("MAX_SITE", "800"))  # pages lues au maximum quand on parcourt un site entier
RECIPE_PATH = re.compile(r"recett|recipe|/r/|cuisine|plat|dessert", re.I)

session = requests.Session()
session.headers.update({"User-Agent": UA, "Accept-Language": "fr-FR,fr;q=0.9"})


# ---------------------------------------------------------------- utilitaires
def clean_url(url: str) -> str:
    """Retire les paramètres de suivi (utm_...) et le fragment."""
    p = urlparse(url.strip())
    query = "&".join(q for q in p.query.split("&") if q and not q.lower().startswith(("utm_", "fbclid", "gclid")))
    return urlunparse((p.scheme, p.netloc, p.path, "", query, ""))


def host_of(url: str) -> str:
    return urlparse(url).netloc.removeprefix("www.")


def slugify(text: str) -> str:
    t = text.lower().replace("œ", "oe").replace("æ", "ae")
    t = unicodedata.normalize("NFD", t)
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    t = re.sub(r"[^a-z0-9]+", "-", t).strip("-")
    return t[:60] or "recette"


def text_of(html_fragment) -> str:
    s = str(html_fragment or "")
    s = re.sub(r"<[^>]+>", " ", s)
    s = s.replace("&nbsp;", " ").replace("&amp;", "&").replace("&#39;", "'").replace("&quot;", '"')
    return re.sub(r"\s+", " ", s).strip()


def iso_minutes(value) -> int | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    s = str(value)
    m = re.search(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?", s, re.I)
    if m and any(m.groups()):
        d, hh, mm = (int(g) if g else 0 for g in m.groups())
        return d * 1440 + hh * 60 + mm
    m = re.search(r"(?:(\d+)\s*h)?\s*(\d+)?\s*(?:min|mn)?", s, re.I)
    if m and (m.group(1) or m.group(2)):
        return int(m.group(1) or 0) * 60 + int(m.group(2) or 0)
    return None


# -------------------------------------------------------------- ingrédients
UNITS = [
    (r"kg|kilos?|kilogrammes?", "kg"), (r"g|gr|grammes?", "g"), (r"mg", "mg"),
    (r"l|litres?", "l"), (r"cl", "cl"), (r"dl", "dl"), (r"ml", "ml"),
    (r"c\.\s?s\.?|c\.?\s?à\.?\s?s\.?|cas|càs|cs|cuill?[èe]res?\s+à\s+soupe|c\.\s?à\s?soupe|cuil\.?\s?à\s?soupe", "c. à soupe"),
    (r"c\.\s?c\.?|c\.?\s?à\.?\s?c\.?|cac|càc|cc|cuill?[èe]res?\s+à\s+caf[ée]|c\.\s?à\s?caf[ée]|cuil\.?\s?à\s?caf[ée]", "c. à café"),
    (r"pinc[ée]es?", "pincée"), (r"gousses?", "gousse"), (r"tranches?", "tranche"), (r"bo[îi]tes?", "boîte"),
    (r"sachets?", "sachet"), (r"bottes?", "botte"), (r"brins?", "brin"), (r"branches?", "branche"),
    (r"feuilles?", "feuille"), (r"pots?", "pot"), (r"verres?", "verre"), (r"tasses?", "tasse"),
    (r"poign[ée]es?", "poignée"), (r"morceaux?", "morceau"), (r"tiges?", "tige"), (r"pi[èe]ces?", "pièce"), (r"traits?", "trait"),
]
UNIT_RX = re.compile(r"^(" + "|".join(p for p, _ in UNITS) + r")(?=\s|$|\.)\.?\s*", re.I)
LOOKS_LIKE_INGREDIENT = re.compile(r"^\s*[\d½¼¾⅓⅔]|\b(g|kg|ml|cl|l|c\.|cuill|pinc|gousse|tranche|sachet)\b", re.I)
FRAC = {"½": 0.5, "¼": 0.25, "¾": 0.75, "⅓": 1 / 3, "⅔": 2 / 3}
QTY_RX = re.compile(r"^(\d+\s?[½¼¾⅓⅔]|[½¼¾⅓⅔]|\d+/\d+|\d+(?:[.,]\d+)?)(?:\s?(?:à|-)\s?\d+(?:[.,]\d+)?)?\s*")


def norm_unit(u: str) -> str:
    for pattern, name in UNITS:
        if re.fullmatch(pattern, u.strip().rstrip("."), re.I):
            return name
    return u.strip()


def parse_ingredient(raw: str) -> dict:
    s = re.sub(r"\s+", " ", text_of(raw)).strip()
    qty = None
    m = QTY_RX.match(s)
    if m:
        t = m.group(1).replace(" ", "")
        if "/" in t:
            a, b = t.split("/")
            qty = int(a) / int(b) if int(b) else None
        elif t[-1] in FRAC:
            qty = (int(t[:-1]) if t[:-1] else 0) + FRAC[t[-1]]
        else:
            qty = float(t.replace(",", "."))
        s = s[m.end():]
    unit = ""
    u = UNIT_RX.match(s)
    if u and (qty is not None or re.match(r"(pinc|gousse)", u.group(1), re.I)):
        unit = norm_unit(u.group(1))
        s = s[u.end():]
    s = re.sub(r"^(de |d'|d’|du |des )", "", s.strip(), flags=re.I).strip()
    if qty is not None and qty == int(qty):
        qty = int(qty)
    s = re.sub(r"\s*\([^)]*\)", "", s).strip(" ,")
    return {"qty": qty, "unit": unit, "name": (s or text_of(raw)).lower()}


def clean_title(title: str) -> str:
    t = re.sub(r"^(recette\s*[-:–]\s*|recette de\s+)", "", text_of(title), flags=re.I).strip()
    t = re.sub(r"\s*[:–-]\s*(la )?(meilleure|vraie|bonne) recette.*$|\s*[:–-]\s*recette (facile|rapide|inratable).*$", "", t, flags=re.I).strip()
    t = re.sub(r"\s*\((?:[^()]*\b(?:recette|version|vegan|v[ée]g[ée]|express|facile|simple|z[ée]ro d[ée]chet|anti-gaspi|sans gluten)\b[^()]*)\)\s*$", "", t, flags=re.I).strip()
    return t[:1].upper() + t[1:]


DESSERT_TITLE = (r"g[aâ]teau|tiramisu|brownie|crumble|cookie|mousse au chocolat|glac[ée]s?\b|cr[eê]pes?\b|muffin|panna cotta|"
                 r"fondant|moelleux|compote|madeleine|financier|biscuit|sabl[ée]s?\b|clafoutis|\bflan\b|\bcake\b|cheesecake|"
                 r"macaron|b[uû]che|galette des rois|pudding|riz au lait|[iî]le flottante|profiterole|[ée]clairs?\b|"
                 r"cr[eè]me (br[uû]l[ée]e|dessert|cuite|catalane|anglaise|p[aâ]tissi[eè]re)|truffes? (au|en|de|v)|confiture|"
                 r"tartelettes? (aux|au|à la) (fraise|framboise|citron|chocolat|pomme|poire|fruits)|tarte (tatin|aux|au|à la) ?"
                 r"(pommes?|fraises?|framboises?|citron|chocolat|poires?|abricots?|prunes?|myrtilles?|fruits|sucre|noix|amandine)|"
                 r"tatin|fraisier|charlotte|bavarois|entremets?|cupcakes?|donuts?|beignets? (sucr|aux pommes|au chocolat)|"
                 r"sorbet|granit[ée]|mousse (au|aux) (chocolat|citron|fruits|fraises|framboises|mangue)|carrot cake|banana bread|"
                 r"pain d'[ée]pices?|kouign|far breton|cannel[ée]s?|meringue|pavlova|nougat|caramel|chocolat chaud")
SAVORY_TITLE = r"sal[ée]e?s?\b|fromage|ch[eè]vre|jambon|lardons?|thon|saumon|l[ée]gumes|courgettes?|tomates?|olives?|poulet|oignons?|chorizo|feta|parmesan|ap[ée]ritif|poivrons?|carottes?|tofu|patates?|brie|burrata|balsamique|[ée]chalotes?|tomato|\bpains?\b(?! d['’][ée]pices| perdu)|\bpitas?\b|\bbao\b"


def refine_category(r: dict) -> str:
    """Corrige le type au moment de reconstruire la liste (titre + ingrédients)."""
    cat = r.get("category") or "plat"
    title = (r.get("title") or "").lower()
    if cat not in ("plat", "accompagnement"):
        return cat
    if re.search(r"caf[ée] (frapp|glac|latte)|\blatte\b|chocolat chaud|smoothie|milkshake|limonade|cocktail|th[ée] glac", title):
        return "boisson"
    if re.search(DESSERT_TITLE, title) and not re.search(SAVORY_TITLE, title):
        return "dessert"
    names = " | ".join(_norm(i.get("name", "")) for i in r.get("ingredients") or [])
    if re.search(SAVORY_TITLE, title):
        return cat
    sweet = re.search(r"\bsucre|cassonade|chocolat|sirop d'erable|vergeoise|miel\b", names)
    savory = re.search(r"\boignon|\bail\b|echalote|poivre|moutarde|bouillon|soja|curry|cumin|paprika|tomate|poireau|epinard|courgette|champignon|\bolives\b|lardon|parmesan|gruyere|emmental|comte|chevre|feta|mozzarella|burrata|\bbrie\b|balsamique|poivron|tofu", names)
    if sweet and not savory and not MEAT_FISH.search(names):
        return "dessert"
    return cat


def guess_category(text: str, title: str = "") -> str:
    """Devine le type. `text` peut contenir la catégorie du site ; `title` est le nom de la recette."""
    t = (text or "").lower()
    name = (title or text or "").lower()
    direct = [(r"\bdessert", "dessert"), (r"\bentr[ée]e|ap[ée]ritif", "entrée"), (r"\bsoupe|velout", "soupe"),
              (r"accompagnement", "accompagnement"), (r"petit[- ]d[ée]j|brunch", "petit-déjeuner"),
              (r"plat principal|plat\b", "plat")]
    for rx, cat in direct:
        if re.search(rx, t.replace(name, "")):
            return cat
    rules = [
        (r"cocktail|smoothie|limonade|mojito|sangria|punch\b", "boisson"),
        (r"soupe|velout|potage|gaspacho", "soupe"),
        (r"verrine|carpaccio|foie gras|pickles|tartinade|rillettes|toast", "entrée"),
        (DESSERT_TITLE, "dessert"),
        (r"^salade", "salade"),
        (r"petit[- ]d[ée]j|granola|pancake|porridge", "petit-déjeuner"),
        (r"cocktail|smoothie|limonade", "boisson"),
    ]
    for rx, cat in rules:
        if re.search(rx, name):
            return cat
    return "plat"


# ------------------------------------------------------------ végé / vegan
def _norm(t: str) -> str:
    t = (t or "").lower().replace("œ", "oe").replace("æ", "ae").replace("’", "'")
    t = unicodedata.normalize("NFD", t)
    return "".join(c for c in t if unicodedata.category(c) != "Mn")


MEAT_FISH = re.compile(r"\b(" + "|".join([
    r"poulets?", r"volailles?", r"b(oe)?ufs?", r"porcs?", r"veaux?", r"agneaux?", r"moutons?", r"canards?", r"dindes?",
    r"lapins?", r"chapons?", r"pintades?", r"cailles?", r"jambons?", r"lardons?", r"lards?", r"bacon", r"pancetta",
    r"coppa", r"speck", r"saucisses?", r"saucissons?", r"chorizos?", r"merguez", r"diots?", r"andouilles?", r"boudins?",
    r"viandes?", r"steaks?", r"escalopes?", r"magrets?", r"foie gras", r"gesiers?", r"rillettes", r"pates? de campagne",
    r"chair a saucisse", r"egrene", r"kefta", r"cordon bleu", r"filet mignon", r"salami", r"pepperoni", r"knacks?",
    r"poissons?", r"saumons?", r"thons?", r"cabillauds?", r"truites?", r"lottes?", r"colins?", r"merlus?", r"sardines?",
    r"anchois", r"crevettes?", r"gambas", r"moules?", r"saint[- ]jacques", r"noix de st", r"poulpes?", r"calamars?",
    r"encornets?", r"seiches?", r"crabes?", r"homards?", r"langoustines?", r"mulets?", r"dorades?", r"maquereaux?",
    r"harengs?", r"surimi", r"bars?", r"haddock", r"eglefin", r"lieu", r"tilapia", r"huitres?", r"bulots?", r"coques?",
    r"nuoc[- ]?mam", r"sauce (de )?poisson", r"gelatine", r"fond de veau", r"bouillon de (volaille|poule|boeuf|viande)",
    r"bisque", r"oeufs? de lump", r"tarama",
]) + r")\b")
VEGAN_OK = re.compile(r"(lait|creme|beurre|yaourt|fromage)s? (de |d'|vegeta|végéta|de soja|d'amande|d'avoine|de coco|de riz|de cacahuete|de cajou)|lait de coco|creme de coco|beurre de cacahuete|creme de marrons?|beurre vegetal|creme vegetale|lait vegetal")
ANIMAL = re.compile(r"\b(" + "|".join([
    r"oeufs?", r"jaunes? d'oeufs?", r"blancs? d'oeufs?", r"lait", r"laits", r"beurre", r"creme", r"cremes", r"chantilly",
    r"fromages?", r"emmental", r"comte", r"parmesan", r"parmigiano", r"grana padano", r"mozzarella", r"burrata", r"feta",
    r"chevre", r"reblochon", r"cheddar", r"ricotta", r"mascarpone", r"gruyere", r"raclette", r"camembert", r"brie",
    r"roquefort", r"gorgonzola", r"tomme", r"cantal", r"halloumi", r"pecorino", r"st moret", r"boursin", r"kiri",
    r"yaourts?", r"skyr", r"faisselle", r"petits? suisses?", r"miel", r"ghee", r"glace", r"mayonnaise", r"brioches?",
    r"biscuits? a la cuillere", r"crepes?", r"pesto", r"lait concentre", r"sauce beurre blanc", r"bechamel", r"quenelles?",
]) + r")\b")


def diet_of(recipe: dict) -> str:
    """'vegan', 'vegetarien' ou '' d'après les ingrédients (et les indications du site)."""
    names = [_norm(i.get("name", "")) for i in recipe.get("ingredients") or []]
    if not names:
        return ""
    text = " | ".join(names) + " | " + _norm(recipe.get("title", ""))
    if MEAT_FISH.search(text):
        return ""
    if re.search(r"\bvegan|\bvegane?s?\b|\bvegetalien", _norm(recipe.get("title", "")) + " " + " ".join(recipe.get("tags") or [])):
        return "vegan"  # le site l'annonce, et aucune viande ni poisson

    def animal(n: str) -> bool:
        if re.search(r"vegeta|vegan|\bsoja\b", n):
            return False
        parts = re.split(r"\s+ou\s+", n)  # « yaourt grec ou yaourt végétal » : une option végétale suffit
        return all(ANIMAL.search(VEGAN_OK.sub(" ", x)) for x in parts)

    return "vegetarien" if any(animal(n) for n in names) else "vegan"


# ---------------------------------------------------------------- extraction
def find_jsonld_recipe(soup: BeautifulSoup) -> dict | None:
    found = []

    def walk(node):
        if isinstance(node, list):
            for n in node:
                walk(n)
        elif isinstance(node, dict):
            t = node.get("@type")
            if t == "Recipe" or (isinstance(t, list) and "Recipe" in t):
                found.append(node)
            for key in ("@graph", "mainEntity", "itemListElement"):
                if key in node:
                    walk(node[key])

    for tag in soup.find_all("script", type=re.compile("ld\\+json", re.I)):
        raw = tag.string or tag.get_text() or ""
        try:
            walk(json.loads(raw.strip()))
        except json.JSONDecodeError:
            try:  # certains sites laissent des retours à la ligne invalides
                walk(json.loads(re.sub(r"[\r\n\t]+", " ", raw)))
            except json.JSONDecodeError:
                continue
    return found[0] if found else None


def steps_from(instructions) -> list[str]:
    out: list[str] = []

    def walk(n):
        if not n:
            return
        if isinstance(n, str):
            out.extend(p.strip() for p in re.split(r"\n+|<br\s*/?>|</p>", n) if text_of(p))
        elif isinstance(n, list):
            for x in n:
                walk(x)
        elif isinstance(n, dict):
            if n.get("itemListElement"):
                walk(n["itemListElement"])
            elif n.get("text"):
                out.append(str(n["text"]))
            elif n.get("name"):
                out.append(str(n["name"]))

    walk(instructions)
    return [text_of(s) for s in out if text_of(s)]


def first(v):
    if isinstance(v, list):
        return v[0] if v else None
    return v


def image_from(v) -> str:
    v = first(v)
    if isinstance(v, dict):
        v = v.get("url") or v.get("contentUrl")
    return v if isinstance(v, str) and v.startswith("https://") else ""


def from_jsonld(ld: dict, url: str) -> dict:
    servings = None
    m = re.search(r"\d+", str(first(ld.get("recipeYield")) or ""))
    if m:
        servings = int(m.group())
    keywords = ld.get("keywords") or []
    if isinstance(keywords, str):
        keywords = keywords.split(",")
    tags = [k.strip().lower() for k in keywords if isinstance(k, str) and 0 < len(k.strip()) < 24][:6]
    cat_text = " ".join(str(x) for x in [ld.get("recipeCategory"), ld.get("name")] if x)
    return {
        "title": text_of(ld.get("name")),
        "prepTime": iso_minutes(ld.get("prepTime")),
        "cookTime": iso_minutes(ld.get("cookTime")),
        "totalTime": iso_minutes(ld.get("totalTime")),
        "servings": servings,
        "image": image_from(ld.get("image")),
        "category": guess_category(cat_text, clean_title(ld.get("name"))),
        "ingredients": [parse_ingredient(i) for i in (ld.get("recipeIngredient") or ld.get("ingredients") or []) if text_of(i)],
        "steps": steps_from(ld.get("recipeInstructions")),
        "tags": tags,
        "rating": rating_from(ld.get("aggregateRating")),
        "comments": reviews_from(ld.get("review")),
    }


def _num(v) -> float | None:
    try:
        return float(str(v).replace(",", "."))
    except (TypeError, ValueError):
        return None


def rating_from(agg) -> dict | None:
    agg = first(agg) if isinstance(agg, list) else agg
    if not isinstance(agg, dict):
        return None
    value, best = _num(agg.get("ratingValue")), _num(agg.get("bestRating")) or 5
    count = _num(agg.get("ratingCount")) or _num(agg.get("reviewCount")) or 0
    if value is None or value <= 0 or count <= 0:
        return None
    if best and best != 5:
        value = value * 5 / best
    return {"value": round(value, 1), "count": int(count)}


def short(t: str, n: int = 600) -> str:
    t = text_of(t)
    return t if len(t) <= n else t[:n].rsplit(" ", 1)[0] + "…"


def reviews_from(reviews) -> list[dict]:
    out = []
    for rv in reviews if isinstance(reviews, list) else [reviews] if isinstance(reviews, dict) else []:
        if not isinstance(rv, dict):
            continue
        body = short(rv.get("reviewBody") or rv.get("description") or "")
        if not body:
            continue
        author = rv.get("author")
        if isinstance(author, list):
            author = first(author)
        author = text_of(author.get("name") if isinstance(author, dict) else author)
        rr = rv.get("reviewRating")
        stars = _num(rr.get("ratingValue")) if isinstance(rr, dict) else None
        out.append({"author": author[:60], "text": body, "rating": stars, "date": str(rv.get("datePublished") or "")[:10]})
    return out[:8]


def comments_from_html(soup: BeautifulSoup) -> list[dict]:
    """Commentaires visibles sur la page (WordPress et thèmes proches)."""
    out = []
    for c in soup.select("li.comment, article.comment-body, div.comment-body, .wprm-comment")[:30]:
        body = c.select_one(".comment-content, .comment-text, .wprm-comment-text")
        if not body:
            continue
        text = short(body.get_text(" ", strip=True))
        if not text or any(o["text"] == text for o in out):
            continue
        a = c.select_one(".fn, .comment-author, .wprm-comment-author")
        d = c.select_one("time")
        out.append({"author": text_of(a.get_text(" ", strip=True) if a else "")[:60], "text": text, "rating": None,
                    "date": (d.get("datetime") or "")[:10] if d else ""})
    return out[:8]


def from_microdata(soup: BeautifulSoup) -> dict | None:
    scope = soup.find(attrs={"itemtype": re.compile(r"schema\.org/Recipe", re.I)})
    if not scope:
        return None

    def prop(name):
        el = scope.find(attrs={"itemprop": name})
        if not el:
            return None
        return el.get("content") or el.get("datetime") or el.get_text(" ", strip=True)

    ingredients = [el.get("content") or el.get_text(" ", strip=True)
                   for el in scope.find_all(attrs={"itemprop": re.compile(r"^(recipeIngredient|ingredients)$")})]
    steps = [el.get_text(" ", strip=True) for el in scope.find_all(attrs={"itemprop": "recipeInstructions"})]
    title = prop("name") or (soup.title.get_text(strip=True) if soup.title else "")
    if not ingredients:
        return None
    m = re.search(r"\d+", prop("recipeYield") or "")
    return {
        "title": text_of(title), "prepTime": iso_minutes(prop("prepTime")), "cookTime": iso_minutes(prop("cookTime")),
        "totalTime": iso_minutes(prop("totalTime")), "servings": int(m.group()) if m else None, "image": "",
        "category": guess_category(" ".join(filter(None, [prop("recipeCategory"), title])), clean_title(title)),
        "ingredients": [parse_ingredient(i) for i in ingredients if text_of(i)],
        "steps": [s for s in steps if s], "tags": [],
    }


HEADING_TAGS = ["h1", "h2", "h3", "h4", "h5"]


def clean_heading(txt: str) -> str:
    return re.sub(r"^[^A-Za-zÀ-ÿ]+", "", txt or "").strip()


def section_lines(heading) -> list[str]:
    """Lignes (li, ou paragraphes coupés aux <br> et puces) jusqu'au titre suivant."""
    import copy
    lines: list[str] = []
    level = heading.name if heading.name in HEADING_TAGS else None
    for n, el in enumerate(heading.find_all_next()):
        if n > 3000 or len(lines) > 80:
            break
        if el.name in HEADING_TAGS and clean_heading(el.get_text(" ", strip=True)):
            if level is None or el.name <= level or el.name in ("h1", "h2", "h3"):
                break
        if el.find_parent(["nav", "header", "footer"]):
            continue
        if el.name == "li":
            lines.append(el.get_text(" ", strip=True))
        elif el.name == "p" and not el.find_parent("li"):
            c = copy.copy(el)
            for br in c.find_all("br"):
                br.replace_with("\n")
            for part in re.split(r"\n|•", c.get_text("")):
                lines.append(part)
    merged: list[str] = []
    for line in lines:
        line = re.sub(r"\s+", " ", line).strip(" -–*·•\t")
        if merged and line[:1].islower() and not LOOKS_LIKE_INGREDIENT.search(line):
            merged[-1] += " " + line  # suite d'une phrase coupée par un <br>
        else:
            merged.append(line)
    out, seen = [], set()
    for line in merged:
        line = re.sub(r"\s+", " ", line).strip(" -–*·•\t")
        if not line or line.startswith(">") or len(line) > 600 or line in seen:
            continue
        seen.add(line)
        out.append(line)
    return out


def section_after(soup: BeautifulSoup, pattern: str, need_qty: bool = False) -> list[str]:
    rx = re.compile(pattern, re.I)
    for heading in soup.find_all(HEADING_TAGS + ["strong", "p", "div", "span"]):
        if heading.find(["ul", "ol", "p", "div"]):
            continue
        txt = clean_heading(heading.get_text(" ", strip=True))
        if not txt or len(txt) > 40 or not rx.match(txt) or heading.find_parent(["nav", "header", "footer"]):
            continue
        items = [i for i in section_lines(heading) if 1 < len(i)]
        if len(items) < 2:
            continue
        if need_qty and sum(bool(LOOKS_LIKE_INGREDIENT.search(i)) for i in items) < len(items) * 0.4:
            continue
        return items
    return []


def find_minutes(text: str, word: str) -> int | None:
    dur = r"(\d+\s*h(?:eures?)?\s*\d*|\d+)\s*(?:min\w*)?"
    for rx in (dur + r"\.?\s*(?:de\s+)?" + word, word + r"\s*:?\s*" + dur):
        m = re.search(rx, text, re.I)
        if m:
            v = iso_minutes(m.group(1) + ("" if "h" in m.group(1).lower() else " min"))
            if v and 0 < v <= 24 * 60:
                return v
    return None


def from_headings(soup: BeautifulSoup) -> dict | None:
    ingredients = section_after(soup, r"ingr[ée]dients?\b", need_qty=True)
    if len(ingredients) < 2:
        return None
    steps = section_after(soup, r"(pr[ée]paration|[ée]tapes?|instructions?|d[ée]roul[ée])\b")
    h1 = soup.find("h1")
    og = soup.find("meta", property="og:title")
    title = (og.get("content") if og else "") or (h1.get_text(" ", strip=True) if h1 else "")
    img = soup.find("meta", property="og:image")
    alts = " ".join(i.get("alt", "") for i in soup.find_all("img") if i.get("alt"))
    page = text_of(soup.get_text(" ", strip=True)[:20000] + " " + alts)
    serv = re.search(r"(\d+)\s*(?:pers\b|personnes?|portions?|parts?)", page, re.I)
    return {
        "title": text_of(title),
        "prepTime": find_minutes(page, r"pr[ée]paration"),
        "cookTime": find_minutes(page, r"cuisson"),
        "totalTime": find_minutes(page, r"(?:temps total|total)"),
        "servings": int(serv.group(1)) if serv and 0 < int(serv.group(1)) < 30 else None,
        "image": (img.get("content") if img and str(img.get("content", "")).startswith("https://") else ""),
        "category": guess_category(clean_title(title), clean_title(title)), "ingredients": [parse_ingredient(i) for i in ingredients],
        "steps": steps, "tags": [],
    }


def extract(html: str) -> dict | None:
    soup = BeautifulSoup(html, "html.parser")
    ld = find_jsonld_recipe(soup)
    found = None
    if ld:
        r = from_jsonld(ld, "")
        if r["title"] and r["ingredients"]:
            r["_method"] = "JSON-LD"
            found = r
    if not found:
        for fn, label in ((from_microdata, "microdonnées"), (from_headings, "titres de la page")):
            r = fn(soup)
            if r and r["title"]:
                r["_method"] = label
                found = r
                break
    if not found:
        return None
    if not found.get("steps"):  # étapes absentes des données : on les cherche dans la page
        found["steps"] = section_after(soup, r"(pr[ée]paration|[ée]tapes?|instructions?|d[ée]roul[ée]|r[ée]alisation|la recette)\b")
    if not found.get("comments"):
        found["comments"] = comments_from_html(soup)
    found.setdefault("rating", None)
    return found


def recipe_links(html: str, base: str) -> list[str]:
    soup = BeautifulSoup(html, "html.parser")
    host = urlparse(base).netloc
    seen, out = set(), []
    for a in soup.find_all("a", href=True):
        u = clean_url(urljoin(base, a["href"]))
        p = urlparse(u)
        if p.netloc != host or u == clean_url(base) or u in seen:
            continue
        if not re.search(r"recett|recipe|/posts?/|-r\d+\.htm", p.path, re.I):
            continue
        if re.search(r"/(categor|tag|page|auteur|author|search|recherche)", p.path, re.I) or p.path.rstrip("/").endswith(("recettes", "recipes")):
            continue
        seen.add(u)
        out.append(u)
    # d'abord les liens qui ressemblent le plus à une fiche recette
    likely = re.compile(r"recette[-_]|/recettes?/[^/]+/?$|/recipes?/[^/]+|-r\d+\.htm", re.I)
    return sorted(out, key=lambda u: 0 if likely.search(urlparse(u).path) else 1)


def sitemap_urls(start: str) -> list[str]:
    """Toutes les pages listées dans le plan du site (sitemap), en privilégiant les recettes."""
    p = urlparse(start)
    root = f"{p.scheme}://{p.netloc}"
    maps: list[str] = []
    robots = fetch(root + "/robots.txt", quiet=True) or ""
    maps += re.findall(r"(?im)^\s*sitemap:\s*(\S+)", robots)
    maps += [root + "/sitemap.xml", root + "/sitemap_index.xml", root + "/wp-sitemap.xml"]
    pages: list[str] = []
    seen: set[str] = set()
    while maps and len(seen) < 60:
        sm = maps.pop(0)
        if sm in seen:
            continue
        seen.add(sm)
        xml = fetch(sm, quiet=True)
        if not xml:
            continue
        for loc in re.findall(r"<loc>\s*(?:<!\[CDATA\[)?([^<\]]+)", xml):
            loc = loc.strip().replace("&amp;", "&")
            if re.search(r"\.xml(\.gz)?(\?|$)", loc):
                # sous-plan : on garde ceux des recettes / articles, pas les images ni les auteurs
                if not re.search(r"image|video|author|auteur|tag|categor|taxonom|attachment", loc, re.I):
                    (maps.insert(0, loc) if re.search(r"recett|recipe", loc, re.I) else maps.append(loc))
            elif urlparse(loc).netloc == p.netloc:
                pages.append(clean_url(loc))
    pages = list(dict.fromkeys(pages))
    skip = re.compile(r"/(categor|tag|page|auteur|author|contact|a-propos|about|mentions|cgu|cgv|politique|privacy|panier|cart|compte|account|boutique|shop)\b|/$", re.I)
    pages = [u for u in pages if urlparse(u).path not in ("", "/") and not skip.search(urlparse(u).path.rstrip("/") + ("/" if False else ""))]
    likely = re.compile(r"recett|recipe", re.I)
    return sorted(pages, key=lambda u: 0 if likely.search(urlparse(u).path) else 1)


def fetch(url: str, quiet: bool = False) -> str | None:
    try:
        r = session.get(url, timeout=25)
        if r.status_code != 200:
            if not quiet:
                print(f"  ! {url} : HTTP {r.status_code}")
            return None
        r.encoding = r.apparent_encoding if not r.encoding or r.encoding.lower() == "iso-8859-1" else r.encoding
        return r.text
    except requests.RequestException as e:
        if not quiet:
            print(f"  ! {url} : {e}")
        return None


# ------------------------------------------------------------------ stockage
def existing() -> dict[str, dict]:
    RECIPES_DIR.mkdir(exist_ok=True)
    out = {}
    for f in RECIPES_DIR.glob("*.json"):
        try:
            out[f.stem] = json.loads(f.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            print(f"  ! fichier illisible ignoré : {f.name}")
    return out


def save(recipe: dict, url: str, known: dict[str, dict]) -> tuple[str, bool]:
    recipe["title"] = clean_title(recipe["title"])
    by_url = {r.get("url"): k for k, r in known.items()}
    rid = by_url.get(url)
    created = rid is None
    if created:
        rid = slugify(recipe["title"])
        n = 2
        while rid in known:
            rid = f"{slugify(recipe['title'])}-{n}"
            n += 1
    method = recipe.pop("_method", "")
    for k in ("prepTime", "cookTime", "totalTime"):
        if recipe.get(k) is not None and not (0 < recipe[k] <= 24 * 60):
            recipe[k] = None
    data = {"id": rid, "title": recipe["title"], "url": url, "source": host_of(url), **{k: v for k, v in recipe.items() if k != "title"}}
    data["category"] = data.get("category") if data.get("category") in CATS else "plat"
    if created:
        data["addedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    else:
        data["addedAt"] = known[rid].get("addedAt")
    (RECIPES_DIR / f"{rid}.json").write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    known[rid] = data
    print(f"  ✓ {data['title']} ({method})")
    return rid, created


def build() -> int:
    recipes = sorted(existing().values(), key=lambda r: r.get("title", "").lower())
    recipes = [r for r in recipes if r.get("title")]
    for r in recipes:
        r["category"] = r["categoryManual"] if r.get("categoryManual") in CATS else refine_category(r)
        r["diet"] = r["dietManual"] if r.get("dietManual") in ("vegan", "vegetarien", "") else diet_of(r)
        r["title"] = clean_title(r["title"])
    OUTPUT.write_text(json.dumps(recipes, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    return len(recipes)


# --------------------------------------------------------------------- main
def import_many(links: list[str], known: dict[str, dict], lines: list[str], skip_known: bool) -> int:
    got = 0
    have = {r.get("url") for r in known.values()}
    for n, link in enumerate(links, 1):
        if skip_known and link in have:
            continue
        time.sleep(0.4)
        sub = fetch(link)
        r = extract(sub) if sub else None
        if r:
            _, created = save(r, link, known)
            got += 1
            lines.append(f"- {'✅' if created else '🔄'} [{r['title']}]({link})")
        if n % 50 == 0:
            print(f"  … {n}/{len(links)} pages lues, {got} recettes")
    return got


def run(urls: list[str]) -> list[str]:
    known = existing()
    lines: list[str] = []
    for start in urls:
        start = clean_url(start)
        print(f"→ {start}")
        whole_site = urlparse(start).path in ("", "/")
        html = None if whole_site else fetch(start)
        if not whole_site:
            if html is None:
                lines.append(f"- ❌ {start} : page inaccessible")
                continue
            r = extract(html)
            if r:
                _, created = save(r, start, known)
                lines.append(f"- {'✅' if created else '🔄'} [{r['title']}]({start}) ({len(r['ingredients'])} ingrédients)")
                continue
            links = recipe_links(html, start)[:MAX_FOLLOW]
            print(f"  page de liste : {len(links)} liens à suivre")
            got = import_many(links, known, lines, skip_known=False)
        else:
            have = {r.get("url") for r in known.values()}
            links = [u for u in sitemap_urls(start) if u not in have][:MAX_SITE]
            if not links:
                home = fetch(start) or ""
                links = recipe_links(home, start)[:MAX_FOLLOW]
            print(f"  site entier : {len(links)} pages à lire")
            got = import_many(links, known, lines, skip_known=True)
            lines.append(f"- 🌐 {host_of(start)} : {got} recettes importées sur {len(links)} pages lues")
        if not got:
            lines.append(f"- ⚠️ {start} : aucune recette reconnue sur cette page ni dans ses liens")
    return lines


def refresh(host: str) -> list[str]:
    """Relit les pages des recettes déjà importées (toutes, ou celles d'un site) pour compléter leurs données."""
    known = existing()
    urls = [r["url"] for r in known.values() if r.get("url") and (host in ("", "tout") or host_of(r["url"]) == host)]
    print(f"→ rafraîchissement de {len(urls)} recettes")
    lines: list[str] = []
    ok = 0
    for n, u in enumerate(urls, 1):
        time.sleep(0.3)
        html = fetch(u)
        r = extract(html) if html else None
        if r:
            save(r, u, known)
            ok += 1
        if n % 100 == 0:
            print(f"  … {n}/{len(urls)}")
    lines.append(f"- 🔄 {ok} recettes mises à jour sur {len(urls)}")
    return lines


def main(argv: list[str]) -> int:
    if os.environ.get("RAFRAICHIR"):
        lines = refresh(os.environ["RAFRAICHIR"].strip().removeprefix("www."))
        total = build()
        REPORT.write_text("\n".join(lines) + f"\n\nLe site compte maintenant **{total} recettes**.\n", encoding="utf-8")
        print(REPORT.read_text(encoding="utf-8"))
        return 0
    if argv[:1] == ["--build"]:
        print(f"recettes.json : {build()} recettes")
        return 0
    raw = " ".join(argv) + " " + os.environ.get("LIENS", "")
    urls = list(dict.fromkeys(re.findall(r"https?://[^\s<>\"')\]]+", raw)))
    if not urls:
        print("Aucun lien fourni.")
        REPORT.write_text("Aucun lien trouvé dans la demande.\n", encoding="utf-8")
        return 0
    lines = run(urls)
    total = build()
    REPORT.write_text("\n".join(lines) + f"\n\nLe site compte maintenant **{total} recettes**.\n", encoding="utf-8")
    print(REPORT.read_text(encoding="utf-8"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
