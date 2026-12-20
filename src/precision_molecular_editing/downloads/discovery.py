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


def _dedup_urls(urls):
    seen, out = set(), []
    for u in urls:
        if isinstance(u, str) and u.strip().startswith(("http://", "https://")):
            clean = u.strip()
            if clean not in seen:
                seen.add(clean)
                out.append(clean)
    return out


def metadata(source, row):
    title = first(row.get("title"))
    abstract = row.get("abstract") or row.get("abstractText")
    if row.get("abstract_inverted_index"):
        words = [(i, w) for w, positions in row["abstract_inverted_index"].items() for i in positions]
        abstract = " ".join(w for _, w in sorted(words))
    if abstract:
        abstract = BeautifulSoup(abstract, "html.parser").get_text(" ", strip=True)
    ext_ids = row.get("externalIds") or {}
    identifier = doi(row.get("doi") or row.get("DOI") or ext_ids.get("DOI") or "")
    location = row.get("primary_location") or {}
    best_oa = row.get("best_oa_location") or {}
    oa_info = row.get("open_access") or {}
    pmcid = row.get("pmcid") or ext_ids.get("PMCID")
    types = (row.get("pubTypeList") or {}).get("pubType") or row.get("publicationTypes") or row.get("type") or []
    raw_links = [l["URL"] for l in row.get("link", []) if isinstance(l, dict) and l.get("URL") and l.get("content-type") == "application/pdf"]
    for candidate in (
        best_oa.get("pdf_url"),
        best_oa.get("url_for_pdf"),
        location.get("pdf_url"),
        oa_info.get("oa_url"),
        (row.get("openAccessPdf") or {}).get("url"),
    ):
        if candidate:
            raw_links.append(candidate)
    for loc in row.get("locations") or row.get("oa_locations") or []:
        if isinstance(loc, dict):
            for key in ("pdf_url", "url_for_pdf"):
                if loc.get(key):
                    raw_links.append(loc[key])
    if pmcid:
        raw_links.append(f"https://europepmc.org/articles/{pmcid}?pdf=render")
    links = _dedup_urls(raw_links)
    url = (row.get("URL") or row.get("url") or location.get("landing_page_url")
           or best_oa.get("landing_page_url") or best_oa.get("url_for_landing_page")
           or (f"https://europepmc.org/articles/{pmcid}" if pmcid else None)
           or (f"https://doi.org/{identifier}" if identifier else None))
    extra_urls = _dedup_urls([
        url,
        location.get("landing_page_url"),
        best_oa.get("landing_page_url"),
        best_oa.get("url_for_landing_page"),
    ])
    authors = row.get("author") or row.get("authors") or []
    return {"doi": identifier, "title": title, "abstract": abstract or None,
            "types": types if isinstance(types, list) else [types],
            "venue": first(row.get("container-title")) or row.get("journalTitle") or row.get("venue")
                     or (location.get("source") or {}).get("display_name"),
            "year": row.get("publication_year") or row.get("pubYear") or row.get("year"),
            "authors": authors, "pmcid": pmcid,
            "primary_location": location, "open_access": oa_info or None,
            "url": url, "urls": extra_urls, "discovery_sources": [source],
            "metadata_links": [{"url": link, "binding": source + "_oa_link", "role": "paper"} for link in links]}


OA_ENRICH_SOURCES = ("openalex", "unpaywall", "europepmc", "semanticscholar")


def enrich_oa_links(identifier, net, *, sources=None, email="open-access@precision-molecular-editing.local"):
    """Query popular OA engines by DOI, returning (links, urls, extra_meta, statuses)."""
    from .net import AccessBlocked

    if not identifier:
        return [], [], {}, {}
    target_sources = tuple(s for s in (sources or OA_ENRICH_SOURCES) if s in OA_ENRICH_SOURCES)
    links, urls, extra_meta, statuses = [], [], {}, {}
    seen_links = set()

    def add_link(u, binding):
        if isinstance(u, str) and u.strip().startswith(("http://", "https://")):
            clean = u.strip()
            if clean not in seen_links:
                seen_links.add(clean)
                links.append({"url": clean, "role": "paper", "binding": binding})
            return True
        return False

    def _is_error_payload(obj) -> bool:
        if not isinstance(obj, dict):
            return True
        if obj.get("error") or obj.get("errors"):
            return True
        if str(obj.get("status", "")).strip().lower() in ("error", "fail", "failed"):
            return True
        if obj.get("message") and not any(k in obj for k in ("doi", "DOI", "resultList", "externalIds", "openAccessPdf", "paperId")):
            return True
        return False

    if "openalex" in target_sources:
        try:
            raw, _, _ = net.get("https://api.openalex.org/works/https://doi.org/" + quote(identifier, safe="/"))
            work = json.loads(raw)
            if _is_error_payload(work) or not work.get("doi") or doi(work.get("doi") or "") != identifier:
                statuses["openalex"] = "failed"
            else:
                parsed = metadata("openalex", work)
                added = sum(add_link(item["url"], item["binding"]) for item in parsed["metadata_links"])
                urls.extend(parsed["urls"])
                for k in ("abstract", "venue", "types"):
                    if parsed.get(k) and not extra_meta.get(k):
                        extra_meta[k] = parsed[k]
                statuses["openalex"] = "ok" if added else "no_oa"
        except AccessBlocked:
            statuses["openalex"] = "blocked"
        except Exception:
            statuses["openalex"] = "failed"

    if "unpaywall" in target_sources:
        try:
            raw, _, _ = net.get(f"https://api.unpaywall.org/v2/{quote(identifier, safe='')}?email={quote(email, safe='@.')}")
            upw = json.loads(raw)
            if _is_error_payload(upw) or not upw.get("doi") or doi(upw.get("doi") or "") != identifier:
                statuses["unpaywall"] = "failed"
            else:
                parsed = metadata("unpaywall", upw)
                added = sum(add_link(item["url"], item["binding"]) for item in parsed["metadata_links"])
                urls.extend(parsed["urls"])
                statuses["unpaywall"] = "ok" if added else "no_oa"
        except AccessBlocked:
            statuses["unpaywall"] = "blocked"
        except Exception:
            statuses["unpaywall"] = "failed"

    if "europepmc" in target_sources:
        try:
            raw, _, _ = net.get(
                f"https://www.ebi.ac.uk/europepmc/webservices/rest/search?query=DOI:%22{quote(identifier, safe='')}%22&format=json&resultType=core&pageSize=1"
            )
            epmc = json.loads(raw)
            result_list = epmc.get("resultList") if isinstance(epmc, dict) else None
            results = result_list.get("result") if isinstance(result_list, dict) else None
            if _is_error_payload(epmc) or not isinstance(results, list):
                statuses["europepmc"] = "failed"
            elif not results:
                statuses["europepmc"] = "no_oa"
            elif not isinstance(results[0], dict) or doi(results[0].get("doi") or "") != identifier:
                statuses["europepmc"] = "failed"
            else:
                parsed = metadata("europepmc", results[0])
                added = sum(add_link(item["url"], item["binding"]) for item in parsed["metadata_links"])
                urls.extend(parsed["urls"])
                statuses["europepmc"] = "ok" if added else "no_oa"
        except AccessBlocked:
            statuses["europepmc"] = "blocked"
        except Exception:
            statuses["europepmc"] = "failed"

    if "semanticscholar" in target_sources:
        try:
            raw, _, _ = net.get(
                f"https://api.semanticscholar.org/graph/v1/paper/DOI:{quote(identifier, safe='/')}?fields=openAccessPdf,url,externalIds"
            )
            s2 = json.loads(raw)
            ext_doi = doi((s2.get("externalIds") or {}).get("DOI") or "") if isinstance(s2, dict) else None
            has_expected = isinstance(s2, dict) and any(k in s2 for k in ("openAccessPdf", "externalIds", "paperId", "url"))
            if _is_error_payload(s2) or not has_expected or (ext_doi is not None and ext_doi != identifier):
                statuses["semanticscholar"] = "failed"
            else:
                oa_pdf = (s2.get("openAccessPdf") or {}).get("url")
                added = int(add_link(oa_pdf, "semanticscholar_oa_link")) if oa_pdf else 0
                if s2.get("url"):
                    urls.append(s2["url"])
                statuses["semanticscholar"] = "ok" if added else "no_oa"
        except AccessBlocked:
            statuses["semanticscholar"] = "blocked"
        except Exception:
            statuses["semanticscholar"] = "failed"

    return links, _dedup_urls(urls), extra_meta, statuses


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
    cards = soup.select(".gs_r.gs_or.gs_scl")
    if limit is not None and limit > 0:
        cards = cards[:limit]
    for card in cards:
        link = card.select_one(".gs_rt a[href]")
        if link:
            address = urljoin(page.url, link["href"])
            yield metadata("scholar", {"title": link.get_text(" ", strip=True),
                                       "url": address, "doi": doi(address)})


def discover(query, limit, net, browser, event, checkpoint):
    q = quote(query, safe="")
    unlimited = limit is None or limit <= 0
    oa_limit = 200 if unlimited else min(limit, 200)
    cr_limit = 1000 if unlimited else min(limit, 1000)
    epmc_limit = 1000 if unlimited else min(limit, 1000)
    s2_limit = 100 if unlimited else min(limit, 100)
    endpoints = [
        ("openalex", f"https://api.openalex.org/works?search={q}&per_page={oa_limit}", lambda d: d["results"]),
        ("crossref", f"https://api.crossref.org/works?query.bibliographic={q}&filter=type:journal-article&rows={cr_limit}", lambda d: d["message"]["items"]),
        ("europepmc", f"https://www.ebi.ac.uk/europepmc/webservices/rest/search?query={q}&format=json&resultType=core&pageSize={epmc_limit}",
         lambda d: d["resultList"]["result"]),
        ("semanticscholar", f"https://api.semanticscholar.org/graph/v1/paper/search?query={q}&limit={s2_limit}&fields=title,abstract,year,venue,authors,externalIds,openAccessPdf,url,publicationTypes",
         lambda d: d.get("data") or []),
    ]
    groups = []
    for source, url, extract in endpoints:
        checkpoint()
        group = []
        try:
            raw, _, _ = net.get(url)
            items = extract(json.loads(raw))
            if not unlimited:
                items = items[:limit]
            for item in items:
                group.append(metadata(source, item))
        except Exception as exc:
            event("discovery_failed", {"source": source, "reason": getattr(exc, "reason", type(exc).__name__)})
        groups.append(group)
    max_len = max((len(g) for g in groups), default=0)
    rows = [group[i] for i in range(max_len) for group in groups if i < len(group)]
    results = merge(rows)
    if unlimited or len(results) < limit:
        checkpoint()
        try:
            results = merge([*results, *scholar(browser, query, None if unlimited else limit)])
        except Exception as exc:
            event("discovery_failed", {"source": "scholar", "reason": getattr(exc, "reason", type(exc).__name__)})
    if not results:
        raise ValueError("所有检索源均无可用结果，请检查检索词或来源记录")
    return results if unlimited else results[:limit]
