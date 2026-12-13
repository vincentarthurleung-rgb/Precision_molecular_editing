"""Untrusted metadata is normalized here. All requests use the acquisition network."""
import json
import re
from urllib.parse import quote, urljoin

from bs4 import BeautifulSoup

DOI = re.compile(r"10\.\d{4,9}/[^\s<>\"?#]+", re.I)


def doi(text):
    from urllib.parse import unquote
    m = DOI.search(unquote(text))
    if not m:
        return None
    value = m[0].rstrip(".,;")
    while value.endswith(")") and value.count(")") > value.count("("):
        value = value[:-1]
    return value.lower()



def first(value):
    return (value[0] if value else "") if isinstance(value, list) else value or ""


def metadata(source, row):
    title = first(row.get("title"))
    abstract = row.get("abstract") or row.get("abstractText")
    if row.get("abstract_inverted_index"):
        words = [(i, w) for w, positions in row["abstract_inverted_index"].items() for i in positions]
        abstract = " ".join(w for _, w in sorted(words))
    if abstract:
        abstract = BeautifulSoup(abstract, "html.parser").get_text(" ", strip=True)
    identifier = doi(row.get("doi") or row.get("DOI") or "")
    location = row.get("primary_location") or {}
    pmcid = row.get("pmcid")
    types = (row.get("pubTypeList") or {}).get("pubType") or row.get("type") or []
    links = [l["URL"] for l in row.get("link", []) if l.get("URL") and l.get("content-type") == "application/pdf"]
    pdf = location.get("pdf_url")
    if pdf:
        links.append(pdf)
    if pmcid:
        links.append(f"https://europepmc.org/articles/{pmcid}?pdf=render")
    url = (row.get("URL") or row.get("url") or location.get("landing_page_url")
           or (f"https://europepmc.org/articles/{pmcid}" if pmcid else None)
           or (f"https://doi.org/{identifier}" if identifier else None))
    return {"doi": identifier, "title": title, "abstract": abstract or None,
            "types": types if isinstance(types, list) else [types],
            "venue": first(row.get("container-title")) or row.get("journalTitle")
                     or (location.get("source") or {}).get("display_name"),
            "year": row.get("publication_year") or row.get("pubYear"),
            "authors": row.get("author") or [], "pmcid": pmcid,
            "primary_location": location, "open_access": row.get("open_access"),
            "url": url, "urls": [url] if url else [], "discovery_sources": [source],
            "metadata_links": [{"url": link, "binding": source + "_link", "role": "paper"} for link in links]}


def merge(rows):
    # A title-only record may supplement a DOI, never bridge two different DOIs.
    results, titles, identifiers = [], {}, {}
    for row in rows:
        title = " ".join(re.findall(r"\w+", (row.get("title") or "").casefold()))
        key = row.get("doi")
        if not title and not key:
            continue
        target = identifiers.get(key) if key else None
        if target is None:
            candidates = [r for r in titles.get(title, []) if not key or not r.get("doi")]
            if len(candidates) == 1:
                target = candidates[0]
        if target is None:
            target = dict(row)
            results.append(target)
        else:
            for field, value in row.items():
                if not target.get(field):
                    target[field] = value
                elif field in ("types", "urls", "discovery_sources", "metadata_links"):
                    target[field].extend(v for v in value if v not in target[field])
                elif field == "abstract" and value and value not in target[field]:
                    target[field] += "\n" + value
        if key:
            identifiers[key] = target
        if title and target not in titles.setdefault(title, []):
            titles[title].append(target)
    return results


def scholar(browser, query, limit):
    url = "https://scholar.google.com/scholar?q=" + quote(query)
    page = browser.snapshot(url)
    soup = BeautifulSoup(browser.page.content(), "html.parser")
    for card in soup.select(".gs_r.gs_or.gs_scl")[:limit]:
        link = card.select_one(".gs_rt a[href]")
        if link:
            address = urljoin(page.url, link["href"])
            yield metadata("scholar", {"title": link.get_text(" ", strip=True),
                                       "url": address, "doi": doi(address)})


def discover(query, limit, net, browser, event, checkpoint):
    q = quote(query, safe="")
    endpoints = [
        ("openalex", f"https://api.openalex.org/works?search={q}&per_page={limit}", lambda d: d["results"]),
        ("crossref", f"https://api.crossref.org/works?query.bibliographic={q}&filter=type:journal-article&rows={limit}", lambda d: d["message"]["items"]),
        ("europepmc", f"https://www.ebi.ac.uk/europepmc/webservices/rest/search?query={q}&format=json&resultType=core&pageSize={limit}",
         lambda d: d["resultList"]["result"]),
    ]
    groups = []
    for source, url, extract in endpoints:
        checkpoint()
        group = []
        try:
            raw, _, _ = net.get(url)
            for item in extract(json.loads(raw))[:limit]:
                group.append(metadata(source, item))
        except Exception as exc:
            event("discovery_failed", {"source": source, "reason": getattr(exc, "reason", type(exc).__name__)})
        groups.append(group)
    rows = [group[i] for i in range(limit) for group in groups if i < len(group)]
    results = merge(rows)
    if len(results) < limit:
        checkpoint()
        try:
            results = merge([*results, *scholar(browser, query, limit)])
        except Exception as exc:
            event("discovery_failed", {"source": "scholar", "reason": getattr(exc, "reason", type(exc).__name__)})
    if not results:
        raise ValueError("所有检索源均无可用结果，请检查检索词或来源记录")
    return results[:limit]
