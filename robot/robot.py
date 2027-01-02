#!/usr/bin/env python3
"""Compare le catalogue à des sources publiques et signale ce qui mérite une vérification.

Le robot ne modifie jamais catalog.json. Sans option, il affiche son rapport.
Avec --publier, il ouvre une « issue » GitHub, seulement s'il y a du nouveau.
"""
import argparse, collections, concurrent.futures, datetime, html, http.client, json, os, pathlib, re, subprocess, sys, time
import unicodedata, urllib.error, urllib.parse, urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
AGENT = "CatalogueMarques/1.0"
OFF_PAGES, MISSING_SHOWN = 10, 25
MAX_AGE_DAYS = 300
LABEL = "robot"
BOT = "github-actions[bot]"
SALE = re.compile(
    r"\b(rach[eè]t\w*|rachat\w*|c[eéè]d(?:e|é|ée|ées|er|ent)\b|cession\w*|vente|vendue?s?|revend\w*|acqui(?:ert|s|se|sition\w*|re\w*)\b"
    r"|sold|divest\w*|demerge\w*|spin-?off|takeover|scission\w*|venta|vende|adquir\w*)", re.I)

SECTIONS = {
    "echeance": "Échéances à vérifier",
    "page": "Sources à revoir",
    "proprietaire": "Propriétaire différent sur Wikidata",
    "rachat": "Articles où un rachat ou une vente a pu être ajouté",
    "age": "Vérifications trop anciennes",
    "marque": "Marques souvent scannées, absentes du catalogue",
}

Item = collections.namedtuple("Item", "kind key text")


class Unavailable(Exception):
    pass


# --- Outils

def key(name):
    """Même règle que l'app : sans casse, accents ni ponctuation."""
    return "".join(c for c in unicodedata.normalize("NFD", name.casefold()) if c.isalnum())


def safe(text, limit=80):
    """Les textes viennent d'Internet : pas de mise en forme, de lien ni de mention dans le rapport."""
    text = " ".join("".join(c if c.isprintable() else " " for c in str(text)).replace("`", "'").split())
    return f"`{text[:limit] or '?'}`"


def link(label, url):
    return f"[{label}](<{urllib.parse.quote(url, safe=':/?&=%#,;+@!~*()$' + chr(39)).replace('<', '').replace('>', '')}>)"


def get(url, data=None, tries=4, agent=AGENT):
    for attempt in range(tries):
        try:
            request = urllib.request.Request(url, data=data, headers={"User-Agent": agent})
            with urllib.request.urlopen(request, timeout=60) as reply:
                return reply.read(20_000_000)
        except urllib.error.HTTPError as error:
            if error.code not in (429, 500, 502, 503, 504) or attempt == tries - 1:
                raise
            retry = error.headers.get("Retry-After") or ""
            time.sleep(max(min(int(retry), 60) if retry.isdigit() else 0, 10 * 2 ** attempt))
        except (OSError, http.client.HTTPException) as error:
            if attempt == tries - 1:
                raise OSError(f"lecture impossible : {error!r}") from error
            time.sleep(5 * 2 ** attempt)


class Wikimedia:
    """Limite de Wikimedia : 10 requêtes par minute, ou 200 quand le robot donne un contact."""
    agent, pause, last = AGENT, 7.5, 0.0

    @classmethod
    def identify(cls, contact):
        if contact:
            cls.agent, cls.pause = f"{AGENT} ({contact})", 1.0

    @classmethod
    def wait(cls):
        time.sleep(max(0.0, cls.last + cls.pause - time.monotonic()))
        cls.last = time.monotonic()


def wiki(host, **query):
    """API de Wikipédia et Wikidata, une requête à la fois."""
    query.update(format="json", formatversion=2)
    Wikimedia.wait()
    reply = json.loads(get(f"https://{host}/w/api.php", urllib.parse.urlencode(query).encode(), agent=Wikimedia.agent))
    if "error" in reply:
        raise Unavailable(f"{host} : {reply['error'].get('code')}")
    return reply


def chunks(items, size):
    items = list(items)
    return [items[i:i + size] for i in range(0, len(items), size)]


def article(url):
    """(hôte, titre) pour une page Wikipédia, sinon None."""
    parts = urllib.parse.urlparse(url)
    if parts.netloc.endswith(".wikipedia.org") and parts.path.startswith("/wiki/"):
        return parts.netloc, urllib.parse.unquote(parts.path[6:]).replace("_", " ")


def pages(host, titles, **query):
    """{titre demandé: page}, en suivant les redirections."""
    found = {}
    for group in chunks(sorted(set(titles)), 50):
        more = {}
        result, aliases = {}, {}
        while True:
            reply = wiki(host, action="query", redirects=1, titles="|".join(group), **query, **more)
            for step in ("normalized", "redirects"):
                aliases.update({x["from"]: x["to"] for x in reply["query"].get(step, [])})
            for page in reply["query"]["pages"]:
                result.setdefault(page["title"], {}).update(page)
            if "continue" not in reply:
                break
            more = reply["continue"]
        for title in group:
            final, seen = title, set()
            while final in aliases and final not in seen:
                seen.add(final)
                final = aliases[final]
            found[title] = result.get(final, {"missing": True})
    return found


def names(group):
    yield from [group["name"], *group.get("aliases", [])]
    for brand in group["brands"]:
        yield from [brand["name"], *brand.get("aliases", [])]


def each_brand(catalog):
    return [(group, brand) for group in catalog["groups"] for brand in group["brands"]]


# --- Contrôles sans réseau

def check_deadlines(today, deadlines):
    return [Item("echeance", f"{d['date']}:{key(d['verifier'])}", f"{d['verifier']} (prévu le {d['date']})")
            for d in deadlines if d["date"] <= today.isoformat()]


def check_age(today, catalog):
    limit = (today - datetime.timedelta(days=MAX_AGE_DAYS)).isoformat()
    old = collections.defaultdict(list)
    for group, brand in each_brand(catalog):
        if brand["verifiedOn"] < limit:
            old[group["id"], group["name"]].append(brand["name"])
    return [Item("age", f"{gid}:{today:%Y-%m}", f"**{name}** : {len(b)} marques, dont {', '.join(b[:5])}")
            for (gid, name), b in old.items()]


# --- Open Food Facts

def rank_missing(products, known):
    """Marques dont aucun produit n'est reconnu par le catalogue, les plus scannées d'abord."""
    scans, labels, counts = collections.Counter(), {}, collections.Counter()
    for product in products:
        brands = product.get("brands") or ""
        brands = [b.strip() for b in (brands if isinstance(brands, list) else brands.split(",")) if b.strip()]
        if not brands or any(key(b) in known for b in brands) or not key(brands[0]):
            continue
        k = key(brands[0])
        labels.setdefault(k, brands[0])
        counts[k] += 1
        scans[k] += product.get("unique_scans_n") or 1
    return [(k, labels[k], counts[k]) for k, _ in scans.most_common()]


def off_products():
    products, failures = [], 0
    for page in range(1, OFF_PAGES + 1):
        query = urllib.parse.urlencode({
            "countries_tags_en": "france", "sort_by": "unique_scans_n", "page_size": 100, "page": page,
            "fields": "code,brands,unique_scans_n"})
        try:
            products += json.loads(get(f"https://world.openfoodfacts.org/api/v2/search?{query}", tries=3))["products"]
        except (OSError, ValueError, KeyError):
            failures += 1
        if page < OFF_PAGES:
            time.sleep(7)  # Open Food Facts demande moins de 10 recherches par minute.
    if failures > OFF_PAGES // 2:
        raise Unavailable("Open Food Facts ne répond pas")
    return products


# --- Wikidata

def claim_ids(entity, *properties):
    """Valeurs actuelles : ni dépréciées, ni terminées."""
    ids = []
    for prop in properties:
        claims = [c for c in entity.get("claims", {}).get(prop, [])
                  if c["rank"] != "deprecated" and "P582" not in c.get("qualifiers", {})]
        best = [c for c in claims if c["rank"] == "preferred"] or claims
        for claim in best:
            value = claim["mainsnak"].get("datavalue", {}).get("value", {})
            if isinstance(value, dict) and value.get("id"):
                ids.append(value["id"])
    return ids


class Wikidata:
    def __init__(self):
        self.cache = {}

    def load(self, ids):
        for group in chunks(sorted({i for i in ids if i and i not in self.cache}), 50):
            reply = wiki("www.wikidata.org", action="wbgetentities", ids="|".join(group),
                         props="labels|claims", languages="fr|en|mul")
            for asked in group:
                self.cache[asked] = reply["entities"].get(asked, {})

    def label(self, i):
        labels = self.cache.get(i, {}).get("labels", {})
        return next((labels[l]["value"] for l in ("fr", "mul", "en") if l in labels), i)

    def owners(self, i):
        return claim_ids(self.cache.get(i, {}), "P127", "P749")

    def ancestors(self, ids, depth=4):
        """{fiche: elle-même et ses propriétaires successifs}"""
        result = {i: {i} for i in ids}
        frontier = {i: {i} for i in ids}
        for _ in range(depth):
            self.load(set().union(*frontier.values()) if frontier else [])
            for i, level in frontier.items():
                frontier[i] = {o for x in level for o in self.owners(x)} - result[i]
                result[i] |= frontier[i]
        self.load(set().union(*result.values()) if result else [])
        return result


def allowed_owners(group, brand, groups):
    """Fiches Wikidata acceptées : le groupe et ceux qui ont un lien partiel."""
    stakes = [s["groupID"] for s in brand.get("stakes", []) + group.get("stakes", [])]
    return {q for gid in [group["id"], *stakes] for q in groups[gid]["wikidata"]}


def check_owners(catalog, groups, wikidata):
    by_article = collections.defaultdict(list)
    for group, brand in each_brand(catalog):
        where = article(brand["source"])
        if where:
            by_article[where].append((group, brand))
    # Un article cité pour plusieurs marques parle du groupe, pas de la marque.
    own = {where: uses[0] for where, uses in by_article.items() if len(uses) == 1}
    items = {}
    for host in sorted({h for h, _ in own}):
        found = pages(host, [t for h, t in own if h == host], prop="pageprops", ppprop="wikibase_item")
        for title, page in found.items():
            q = page.get("pageprops", {}).get("wikibase_item")
            if q:
                items[q] = own[host, title]
    group_ids = {q for g in groups.values() for q in g["wikidata"]}
    tree = wikidata.ancestors([q for q in items if q not in group_ids])
    result = []
    for q, chain in tree.items():
        group, brand = items[q]
        allowed, direct = allowed_owners(group, brand, groups), wikidata.owners(q)
        if direct and allowed and not chain & allowed:
            shown = ", ".join(safe(wikidata.label(o)) for o in direct[:3])
            result.append(Item("proprietaire", f"{q}:{'+'.join(sorted(direct))}",
                               f"**{brand['name']}** : {group['name']} dans le catalogue, {shown} sur "
                               f"{link('Wikidata', 'https://www.wikidata.org/wiki/' + q)}"))
    return result, len(tree)


def suggest_groups(missing, catalog, groups, wikidata):
    """{marque: groupe du catalogue}, quand Wikidata en donne un seul pour ce nom exact."""
    by_id = {q: gid for gid, g in groups.items() for q in g["wikidata"]}
    hits = {}
    for k, name, _ in missing:
        found = wiki("www.wikidata.org", action="wbsearchentities", search=name[:100], language="fr",
                     uselang="fr", type="item", limit=7)["search"]
        hits[k] = [x["id"] for x in found if key(x.get("match", {}).get("text", "")) == k]
    tree = wikidata.ancestors({q for ids in hits.values() for q in ids})
    group_names = {g["id"]: g["name"] for g in catalog["groups"]}
    result = {}
    for k, ids in hits.items():
        owners = {(q, by_id[o]) for q in ids for o in tree[q] if o in by_id}
        if len({gid for _, gid in owners}) == 1:
            q, gid = min(owners)
            result[k] = f"piste : {group_names[gid]}, d'après {link('Wikidata', 'https://www.wikidata.org/wiki/' + q)}"
    return result


# --- Pages citées comme sources

def missing_from(text, brands):
    folded = key(text)
    return [(g, b) for g, b in brands if not any(key(n) in folded for n in [b["name"], *b.get("aliases", []), *b.get("nonFoodNames", [])])]


def page_item(url, reason, uses):
    shown = ", ".join(b["name"] for _, b in uses[:6]) + (f" et {len(uses) - 6} autres" if len(uses) > 6 else "")
    return Item("page", f"{url}:{reason}:{'+'.join(sorted(key(b['name']) for _, b in uses))}",
                f"{link('Page', url)} {reason} : {shown}")


def check_wikipedia_sources(catalog):
    uses, urls = collections.defaultdict(list), {}
    for group, brand in each_brand(catalog):
        where = article(brand["source"])
        if where:
            uses[where].append((group, brand))
            urls[where] = brand["source"]
    result = []
    for host in sorted({h for h, _ in uses}):
        found = pages(host, [t for h, t in uses if h == host], prop="revisions", rvprop="content", rvslots="main")
        for title, page in found.items():
            where = host, title
            if page.get("missing"):
                result.append(page_item(urls[where], "introuvable", uses[where]))
            elif "revisions" in page:
                text = html.unescape(page["revisions"][0]["slots"]["main"]["content"]) + " " + page["title"]
                gone = missing_from(text, uses[where])
                if gone:
                    result.append(page_item(urls[where], "qui ne cite plus", gone))
    return result


def check_other_sources(catalog):
    """Une page supprimée est signalée. Un site qui refuse les robots est seulement compté."""
    uses = collections.defaultdict(list)
    for group, brand in each_brand(catalog):
        if not article(brand["source"]):
            uses[brand["source"]].append((group, brand))
    result, unread = [], []
    for url, brands in sorted(uses.items()):
        try:
            get(url, tries=2)
        except urllib.error.HTTPError as error:
            if error.code in (404, 410):
                result.append(page_item(url, "introuvable", brands))
            else:
                unread.append(url)
        except (OSError, ValueError):
            unread.append(url)
        time.sleep(0.5)
    return result, unread, len(uses)


# --- Articles modifiés

def sale_words_added(before, after):
    """Mots de vente ou de rachat présents dans les seuls passages ajoutés."""
    split = lambda text: {s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", re.sub(r"(?s)<ref.*?(?:/>|</ref>)", "", text))}
    return sorted({m.group(0).lower() for s in split(after) - split(before) for m in SALE.finditer(s)})


def check_changes(groups, since):
    result, stamp = [], since.strftime("%Y-%m-%dT%H:%M:%SZ")
    titles = collections.defaultdict(dict)
    for gid, group in groups.items():
        for where in group["articles"]:
            lang, title = where.split(":", 1)
            titles[lang][title] = gid
    for lang, wanted in titles.items():
        host = f"{lang}.wikipedia.org"
        for title, page in pages(host, wanted, prop="revisions", rvprop="ids|timestamp").items():
            if "revisions" not in page or page["revisions"][0]["timestamp"] <= stamp:
                continue
            old = wiki(host, action="query", prop="revisions", titles=page["title"], rvlimit=1, rvdir="older",
                       rvstart=stamp, rvprop="ids")["query"]["pages"][0].get("revisions")
            if not old:
                continue
            ids = old[0]["revid"], page["revisions"][0]["revid"]
            both = wiki(host, action="query", prop="revisions", revids="|".join(map(str, ids)),
                        rvprop="ids|content", rvslots="main")["query"]["pages"][0].get("revisions", [])
            text = {r["revid"]: r["slots"]["main"].get("content", "") for r in both}
            words = sale_words_added(text[ids[0]], text[ids[1]]) if len(text) == 2 else []
            if words:
                diff = f"https://{host}/w/index.php?diff={ids[1]}&oldid={ids[0]}"
                result.append(Item("rachat", f"{wanted[title]}:{ids[1]}",
                                   f"**{title}** ({lang}) : {link('voir les changements', diff)}, "
                                   f"mots ajoutés : {', '.join(words[:5])}"))
    return result


# --- Rapport

def build_report(today, items, previous, notes):
    new = [i for i in items if f"{i.kind}:{i.key}" not in previous]
    lines = [f"Rapport du {today.isoformat()}. Ce sont des **pistes à vérifier**, pas des faits établis. "
             "Le catalogue n'a pas été modifié.", ""]
    for title, selection, folded in (("Nouveau", new, False), ("Déjà signalé", [i for i in items if i not in new], True)):
        if not selection:
            continue
        lines += [f"<details><summary>{title} ({len(selection)})</summary>", ""] if folded else [f"## {title}", ""]
        for kind, heading in SECTIONS.items():
            chosen = [i for i in selection if i.kind == kind]
            if chosen:
                lines += [f"### {heading}", "", *(f"- {i.text}" for i in chosen[:40])]
                if len(chosen) > 40:
                    lines.append(f"- et {len(chosen) - 40} autres")
                lines.append("")
        if folded:
            lines += ["</details>", ""]
    lines += ["---", "", *(f"- {n}" for n in notes)]
    return "\n".join(lines), new


def with_state(body, state):
    data = json.dumps(state, ensure_ascii=True, separators=(",", ":")).replace("--", "-\\u002d")
    return f"{body}\n\n<!-- etat:{data} -->\n"


def read_state(body):
    """La dernière ligne seulement : un nom de marque venu d'Internet peut imiter cette marque au milieu du rapport."""
    found = re.search(r"(?:^|\n)<!-- etat:(\{.*\}) -->\s*\Z", body or "")
    return json.loads(found.group(1)) if found else {}


def gh(*arguments, text=None):
    return subprocess.run(["gh", *arguments], input=text, check=True, capture_output=True, text=True).stdout


def last_issue():
    repo = os.environ["GITHUB_REPOSITORY"]
    issues = json.loads(gh("api", f"repos/{repo}/issues?labels={LABEL}&state=all&per_page=20&sort=created&direction=desc"))
    # N'importe qui peut ouvrir une issue : seules celles du robot comptent.
    return next((i for i in issues if i["user"]["login"] == BOT and read_state(i["body"])), None)


def publish(today, body, previous_issue):
    gh("label", "create", LABEL, "--force", "--color", "6B6B6B", "--description", "Rapport automatique")
    url = gh("issue", "create", "--title", f"Marques à vérifier, {today.isoformat()}", "--label", LABEL,
             "--body-file", "-", text=body).strip()
    if previous_issue and previous_issue["state"] == "open":
        gh("issue", "close", str(previous_issue["number"]), "--comment", f"Remplacé par {url}")
    return url


# --- Exécution

def collect(catalog, config, today, since):
    """Chaque service est interrogé une requête à la fois ; les services entre eux, en parallèle."""
    groups, ignored = config["groupes"], {key(n) for n in config["marques_ignorees"]}
    known = {key(n) for g in catalog["groups"] for n in names(g)} | ignored
    items = check_deadlines(today, config["echeances"]) + check_age(today, catalog)
    notes, failed = [], []

    def wikimedia():
        wikidata, found = Wikidata(), []
        for kind, label, run in (("page", "Sources Wikipédia", lambda: check_wikipedia_sources(catalog)),
                                 ("rachat", "Articles des groupes", lambda: check_changes(groups, since)),
                                 ("proprietaire", "Propriétaires Wikidata", lambda: check_owners(catalog, groups, wikidata))):
            try:
                result = run()
                if kind == "proprietaire":
                    result, count = result
                    notes.append(f"{count} marques comparées à leur fiche Wikidata.")
                found += result
            except (OSError, ValueError, KeyError, Unavailable) as error:
                print(f"{label} : {error!r}", file=sys.stderr)
                failed.append((kind, label))
        return found, wikidata

    with concurrent.futures.ThreadPoolExecutor(3) as pool:
        wiki_job, off_job = pool.submit(wikimedia), pool.submit(off_products)
        other_job = pool.submit(check_other_sources, catalog)
        found, wikidata = wiki_job.result()
        items += found
        result, unread, total = other_job.result()
        items += result
        notes.append(f"{len(unread)} sites sur {total} refusent la lecture automatique : à vérifier à la main.")
        try:
            products = off_job.result()
        except Unavailable as error:
            print(error, file=sys.stderr)
            failed.append(("marque", "Open Food Facts"))
            products = []
    if products:
        missing = rank_missing(products, known)[:MISSING_SHOWN]
        try:
            hints = suggest_groups(missing, catalog, groups, wikidata)
        except (OSError, ValueError, KeyError, Unavailable) as error:
            print(f"Pistes Wikidata : {error!r}", file=sys.stderr)
            hints = {}
        for k, name, count in missing:
            extra = f", {hints[k]}" if k in hints else ""
            items.append(Item("marque", k, f"{safe(name)} : {count} produit{'s' * (count > 1)}{extra}"))
        notes.append(f"{len(products)} produits parmi les plus scannés en France, "
                     "données © Open Food Facts contributors (ODbL).")
    for _, label in failed:
        notes.append(f"**{label} : contrôle impossible cette fois.**")
    return items, notes, failed


def next_state(now, items, previous, failed):
    """Les contrôles en panne et les marques déjà vues gardent leur mémoire."""
    kept = {kind for kind, _ in failed} | {"marque"}
    keys = {f"{i.kind}:{i.key}" for i in items} | {k for k in previous if k.split(":", 1)[0] in kept}
    return {"date": now.isoformat(timespec="seconds"), "cles": sorted(keys)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publier", action="store_true", help="ouvre une issue GitHub s'il y a du nouveau")
    options = parser.parse_args()
    catalog = json.loads((ROOT / "catalog.json").read_text(encoding="utf-8"))
    config = json.loads((ROOT / "robot/config.json").read_text(encoding="utf-8"))
    Wikimedia.identify(config["contact"])
    now = datetime.datetime.now(datetime.timezone.utc)
    issue = last_issue() if options.publier else None
    state = read_state(issue["body"]) if issue else {}
    previous = set(state.get("cles", []))
    since = now - datetime.timedelta(days=7)
    if "date" in state:
        since = max(min(since, datetime.datetime.fromisoformat(state["date"])), now - datetime.timedelta(days=60))

    items, notes, failed = collect(catalog, config, now.date(), since)
    body, new = build_report(now.date(), items, previous, notes)
    print(body)
    if options.publier and new:
        print(publish(now.date(), with_state(body, next_state(now, items, previous, failed)), issue))
    elif options.publier:
        print("Rien de nouveau : aucune issue ouverte.")
    if failed:
        sys.exit("Certains contrôles ont échoué : " + ", ".join(label for _, label in failed))


if __name__ == "__main__":
    main()
