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
MAX_FOLLOW = 40  # liens suivis au maximum depuis une page de liste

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
    t = unicodedata.normalize("NFD", text.lower())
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
    (r"c\.?\s?à\.?\s?s\.?|cas|càs|cs|cuill?[èe]res?\s+à\s+soupe|c\.\s?à\s?soupe|cuil\.?\s?à\s?soupe", "c. à soupe"),
    (r"c\.?\s?à\.?\s?c\.?|cac|càc|cc|cuill?[èe]res?\s+à\s+caf[ée]|c\.\s?à\s?caf[ée]|cuil\.?\s?à\s?caf[ée]", "c. à café"),
    (r"pinc[ée]es?", "pincée"), (r"gousses?", "gousse"), (r"tranches?", "tranche"), (r"bo[îi]tes?", "boîte"),
    (r"sachets?", "sachet"), (r"bottes?", "botte"), (r"brins?", "brin"), (r"branches?", "branche"),
    (r"feuilles?", "feuille"), (r"pots?", "pot"), (r"verres?", "verre"), (r"tasses?", "tasse"),
    (r"poign[ée]es?", "poignée"), (r"morceaux?", "morceau"), (r"tiges?", "tige"),
]
UNIT_RX = re.compile(r"^(" + "|".join(p for p, _ in UNITS) + r")(?=\s|$|\.)\.?\s*", re.I)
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
    return {"qty": qty, "unit": unit, "name": (s or text_of(raw)).lower()}


def guess_category(text: str) -> str:
    t = (text or "").lower()
    rules = [
        (r"dessert|g[aâ]teau|tarte (aux|au) (pomme|fraise|citron|chocolat|poire)|cookie|mousse au|tiramisu|brownie|crumble|sucr", "dessert"),
        (r"salade", "salade"),
        (r"soupe|velout|potage|gaspacho", "soupe"),
        (r"entr[ée]e|ap[ée]ritif|verrine|starter", "entrée"),
        (r"accompagnement|garniture", "accompagnement"),
        (r"petit[- ]d[ée]j|brunch|breakfast|granola|pancake", "petit-déjeuner"),
        (r"boisson|cocktail|smoothie", "boisson"),
    ]
    for rx, cat in rules:
        if re.search(rx, t):
            return cat
    return "plat"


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
    cat_text = " ".join(str(x) for x in [ld.get("recipeCategory"), ld.get("name"), ld.get("keywords")] if x)
    return {
        "title": text_of(ld.get("name")),
        "prepTime": iso_minutes(ld.get("prepTime")),
        "cookTime": iso_minutes(ld.get("cookTime")),
        "totalTime": iso_minutes(ld.get("totalTime")),
        "servings": servings,
        "image": image_from(ld.get("image")),
        "category": guess_category(cat_text),
        "ingredients": [parse_ingredient(i) for i in (ld.get("recipeIngredient") or ld.get("ingredients") or []) if text_of(i)],
        "steps": steps_from(ld.get("recipeInstructions")),
        "tags": tags,
    }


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
        "category": guess_category(" ".join(filter(None, [prop("recipeCategory"), title]))),
        "ingredients": [parse_ingredient(i) for i in ingredients if text_of(i)],
        "steps": [s for s in steps if s], "tags": [],
    }


def list_after_heading(soup: BeautifulSoup, pattern: str) -> list[str]:
    rx = re.compile(pattern, re.I)
    for heading in soup.find_all(["h1", "h2", "h3", "h4", "strong", "p", "div", "span"]):
        if heading.find(["ul", "ol"]):
            continue
        txt = heading.get_text(" ", strip=True)
        if not txt or len(txt) > 40 or not rx.search(txt):
            continue
        nxt = heading.find_next(["ul", "ol"])
        if nxt:
            items = [li.get_text(" ", strip=True) for li in nxt.find_all("li")]
            items = [i for i in items if 1 < len(i) < 400]
            if len(items) >= 2:
                return items
    return []


def from_headings(soup: BeautifulSoup) -> dict | None:
    ingredients = list_after_heading(soup, r"^ingr[ée]dients?\b")
    if len(ingredients) < 2:
        return None
    steps = list_after_heading(soup, r"^(pr[ée]paration|[ée]tapes?|instructions?|recette)\b")
    h1 = soup.find("h1")
    og = soup.find("meta", property="og:title")
    title = (h1.get_text(" ", strip=True) if h1 else "") or (og.get("content") if og else "")
    img = soup.find("meta", property="og:image")
    page_text = soup.get_text(" ", strip=True)[:4000]
    total = None
    m = re.search(r"(\d+\s*h\s*\d*|\d+\s*min)", page_text, re.I)
    if m:
        total = iso_minutes(m.group(1))
    return {
        "title": text_of(title), "prepTime": None, "cookTime": None, "totalTime": total, "servings": None,
        "image": (img.get("content") if img and str(img.get("content", "")).startswith("https://") else ""),
        "category": guess_category(title), "ingredients": [parse_ingredient(i) for i in ingredients],
        "steps": steps, "tags": ["à vérifier"],
    }


def extract(html: str) -> dict | None:
    soup = BeautifulSoup(html, "html.parser")
    ld = find_jsonld_recipe(soup)
    if ld:
        r = from_jsonld(ld, "")
        if r["title"] and r["ingredients"]:
            r["_method"] = "JSON-LD"
            return r
    for fn, label in ((from_microdata, "microdonnées"), (from_headings, "titres de la page")):
        r = fn(soup)
        if r and r["title"]:
            r["_method"] = label
            return r
    return None


def recipe_links(html: str, base: str) -> list[str]:
    soup = BeautifulSoup(html, "html.parser")
    host = urlparse(base).netloc
    seen, out = set(), []
    for a in soup.find_all("a", href=True):
        u = clean_url(urljoin(base, a["href"]))
        p = urlparse(u)
        if p.netloc != host or u == clean_url(base) or u in seen:
            continue
        if not re.search(r"recett|recipe|/posts?/", p.path, re.I):
            continue
        if re.search(r"/(categor|tag|page|auteur|author|search|recherche)", p.path, re.I) or p.path.rstrip("/").endswith(("recettes", "recipes")):
            continue
        seen.add(u)
        out.append(u)
    return out


def fetch(url: str) -> str | None:
    try:
        r = session.get(url, timeout=25)
        if r.status_code != 200:
            print(f"  ! {url} : HTTP {r.status_code}")
            return None
        r.encoding = r.apparent_encoding if not r.encoding or r.encoding.lower() == "iso-8859-1" else r.encoding
        return r.text
    except requests.RequestException as e:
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
    data = {"id": rid, "title": recipe["title"], "url": url, "source": host_of(url), **{k: v for k, v in recipe.items() if k != "title"}}
    data["category"] = data.get("category") if data.get("category") in CATS else "plat"
    if created:
        data["addedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    else:
        data["addedAt"] = known[rid].get("addedAt")
        data["category"] = known[rid].get("category", data["category"])  # garde une correction manuelle
    (RECIPES_DIR / f"{rid}.json").write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    known[rid] = data
    print(f"  ✓ {data['title']} ({method})")
    return rid, created


def build() -> int:
    recipes = sorted(existing().values(), key=lambda r: r.get("title", "").lower())
    recipes = [r for r in recipes if r.get("title")]
    OUTPUT.write_text(json.dumps(recipes, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    return len(recipes)


# --------------------------------------------------------------------- main
def run(urls: list[str]) -> list[str]:
    known = existing()
    lines: list[str] = []
    for start in urls:
        start = clean_url(start)
        print(f"→ {start}")
        html = fetch(start)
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
        got = 0
        for link in links:
            time.sleep(0.5)
            sub = fetch(link)
            r = extract(sub) if sub else None
            if r:
                _, created = save(r, link, known)
                got += 1
                lines.append(f"- {'✅' if created else '🔄'} [{r['title']}]({link})")
        if not got:
            lines.append(f"- ⚠️ {start} : aucune recette reconnue sur cette page ni dans ses liens")
    return lines


def main(argv: list[str]) -> int:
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
