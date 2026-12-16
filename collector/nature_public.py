"""Public copies of Nature papers. Discovery metadata never grants a journal license."""

import asyncio
import json
import re
from hashlib import sha256
from urllib.parse import urlencode, urlsplit

from bs4 import BeautifulSoup
from lxml import etree
from yarl import URL

from . import europe_pmc, nature, network, transport

BY = nature.LICENSES["cc-by"]
EP = europe_pmc.BASE
PACER = transport.RequestPacer(3.2, shared=True)
VERSIONS = {"publishedVersion": "complete", "acceptedVersion": "accepted_manuscript",
            "submittedVersion": "preprint"}
REPOSITORIES = {"dash.harvard.edu", "dspace.mit.edu", "deepblue.lib.umich.edu", "diposit.ub.edu",
                "digital.csic.es", "repositori.irta.cat", "repository.cam.ac.uk", "ora.ox.ac.uk",
                "discovery.ucl.ac.uk", "eprints.whiterose.ac.uk", "pure.mpg.de", "zenodo.org"}
# Reviewed editorial links only. No implied reuse rights, no press copy in article content.
READING = {
    "10.1038/s41586-026-11383-w": ("University of Michigan",
        "https://medresearch.umich.edu/health-lab/popular-modern-dog-breeds-emerged-europe-around-1000-years-ago"),
    "10.1038/s41586-026-11404-8": ("Broad Institute",
        "https://www.broadinstitute.org/news/blocking-gene-pair-may-boost-cancer-immunotherapy-responses"),
}
NOTES = {("10.1038/s41586-026-11364-z", "2612.23162v1"):
         "作者投稿稿件统计了 33 个超级泡，Nature 正式摘要为 30 个。引用正式研究结果请以出版版为准。"}
ARXIV = re.compile(r"https?://arxiv\.org/abs/([0-9]{4}\.[0-9]{4,5}v[1-9][0-9]*)")
PREPRINT = re.compile(r"10\.(?:(?:1101|64898)/[0-9.]+|21203/rs\.3\.rs-[0-9]+/v[0-9]+)")


def by4(value):
    return isinstance(value, str) and value.replace("http://", "https://", 1).rstrip("/") == BY


def addressed(base, **params):
    return str(URL(base + "?" + urlencode(params)))


async def fetch(url, *, pdf=False, timeout=18):
    if url.startswith(EP) and not pdf:
        return await europe_pmc.fetch(url)
    with network.board_policy(network.Policy(client="curl_cffi" if pdf else "aiohttp",
                                             route="direct", retries=0)):
        return await transport.fetch(url, allowed=lambda target: target == url, retries=0,
                                     stage="public_pdf" if pdf else "public_metadata",
                                     max_bytes=(64 if pdf else 8) << 20, timeout=50 if pdf else timeout,
                                     types={"application/pdf"} if pdf else transport.DEFAULT_TYPES)


def xml(raw):
    if b"<!ENTITY" in raw:
        raise ValueError
    return etree.fromstring(raw, etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True))


def words(text):
    return {w for w in re.findall(r"[^\W_]{4,}", text.lower()) if w not in {"from", "with", "that", "this"}}


def similar(row, title, abstract, authors):
    # Fuzzy matches are leads for review, never permission to import the manuscript.
    first = row.get("article_credit", "").split(",")[0].split()
    if not first or nature.normalize(first[-1]) not in nature.normalize(authors):
        return False
    a, b = words(row["hot_label"]), words(title)
    summary = words(row.get("summary", ""))
    return bool(a and len(a & b) / len(a) >= .6 or
                len(summary) >= 20 and len(summary & words(abstract)) / len(summary) >= .55)


def result(source, version, url, title, identifier, evidence, **body):
    return {**body, "fulltext_source": source, "fulltext_version": version, "fulltext_url": url,
            "fulltext_title": title, "fulltext_id": identifier, "fulltext_evidence": evidence,
            "fulltext_license": "cc-by", "fulltext_license_url": BY, "license_scope": url,
            "fulltext_status": VERSIONS[version]}


async def arxiv(row, audit, previous=None):
    doi = row["doi"]
    first = row.get("article_credit", "").split(",")[0].split()
    query = f'doi:"{doi}"'
    if first and re.fullmatch(r"[\w-]+", first[-1]):
        terms = sorted(words(row["hot_label"]), key=lambda w: (-len(w), w))[:2]
        if len(terms) == 2:
            query += f' OR (au:"{first[-1]}" AND all:"{terms[0]}" AND all:"{terms[1]}")'
    await PACER()
    feed = xml((await fetch(addressed("https://export.arxiv.org/api/query", search_query=query,
                                      max_results=12, sortBy="submittedDate"))).body)
    if etree.QName(feed).localname != "feed":
        raise ValueError
    for item in feed.findall("{*}entry"):
        match = ARXIV.fullmatch(item.findtext("{*}id", ""))
        if not match:
            continue
        key = match[1]
        title = " ".join(item.findtext("{*}title", "").split())
        authors = [a.text for a in item.findall("{*}author/{*}name") if a.text]
        if not title or not authors:
            continue
        url = "https://arxiv.org/abs/" + key
        if item.findtext("{*}doi") != doi:
            if similar(row, title, item.findtext("{*}summary", ""), " ".join(authors)):
                audit["candidates"].append(url)
            continue
        page = BeautifulSoup((await fetch(url)).body, "lxml")
        meta = {m.get("name"): m.get("content") for m in page.select('meta[name^="citation_"]')}
        licenses = page.select(".abs-license a.has_license[href]")
        if (meta.get("citation_doi") != doi or meta.get("citation_arxiv_id") != key.split("v")[0]
                or nature.normalize(meta.get("citation_title", "")) != nature.normalize(title)
                or len(licenses) != 1 or not by4(licenses[0]["href"])
                or re.search(r"\b(withdrawn|retracted)\b", page.get_text(" ", strip=True), re.I)):
            audit["candidates"].append(url)
            continue
        pdf_url = "https://arxiv.org/pdf/" + key
        if (previous and previous.get("fulltext_source") == "arXiv"
                and previous.get("fulltext_id") == key and previous.get("fulltext_title") == title
                and previous.get("pdf_url") == pdf_url):
            audit["reused"] = key
            return previous
        raw = (await fetch(pdf_url, pdf=True)).body

        def verify(front, _text):
            return (re.search(r"arXiv:\s*" + re.escape(key) + r"\b", front)
                    and nature.normalize(title) in nature.normalize(front)
                    and nature.normalize(authors[0]) in nature.normalize(front))

        pdf = await nature.extract(raw, row, verify=verify)
        return result("arXiv", "submittedVersion", url, title, key, "arXiv DOI + versioned record",
                      pdf_url=pdf_url, fulltext_authors=authors, version_note=NOTES.get((doi, key),
                      "作者公开稿，未核实同行评审状态，引用前请对照出版版。"), **pdf)


def jats(raw, row, accession, manuscript_doi):
    doc = xml(raw)
    if doc.tag == "pmc-articleset" and len(doc) == 1:
        doc = doc[0]
    meta = doc.find("front/article-meta")
    if meta is None or doc.get("article-type") not in ("research-article", "article", "preprint"):
        return None
    ids = {i.get("pub-id-type"): i.text for i in meta.findall("article-id")}
    title = " ".join("".join(meta.find("title-group/article-title").itertext()).split())
    links = [e.get("{http://www.w3.org/1999/xlink}href") for e in meta.findall("permissions/license")]
    if not title or ids.get("doi") != manuscript_doi or not links or not all(map(by4, links)):
        return None
    if accession.startswith("PMC"):
        if (str(ids.get("pmc") or ids.get("pmcid")).removeprefix("PMC") != accession[3:]
                or nature.normalize(title) != nature.normalize(row["hot_label"])):
            return None
        version = "acceptedVersion" if ids.get("manuscript") else "publishedVersion"
        source = "PubMed Central"
        url = f"https://pmc.ncbi.nlm.nih.gov/articles/{accession}/"
    else:
        version, source = "submittedVersion", "Europe PMC"
        url = "https://europepmc.org/article/PPR/" + accession
    blocks = doc.xpath("./body//title | ./body//p[not(ancestor::p)]")
    text = "\n\n".join(" ".join("".join(p.itertext()).split()) for p in blocks)
    if len(blocks) < 5 or not 5000 <= len(text) <= 2_000_000:
        return None
    return result(source, version, url, title, manuscript_doi, "Europe PMC DOI + JATS license",
                  content=text, text_sha256=sha256(text.encode()).hexdigest())


async def pmc(row, audit):
    doi = row["doi"]
    url = addressed("https://pmc.ncbi.nlm.nih.gov/tools/idconv/api/v1/articles/", ids=doi, format="json",
                    tool="HotDay")
    data = json.loads((await fetch(url)).text)
    for item in data["records"]:
        acc = item.get("pmcid", "")
        if item.get("doi") == doi and re.fullmatch(r"PMC[0-9]+", acc):
            audit["pmcid"] = acc
            endpoint = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
            raw = (await fetch(addressed(endpoint, db="pmc", id=acc[3:], retmode="xml"))).body
            return jats(raw, row, acc, doi)


async def rxiv(row, audit, server):
    url = f"https://api.biorxiv.org/pubs/{server}/" + row["doi"]
    data = json.loads((await fetch(url)).text)
    for link in (data.get("collection") or [])[:3]:
        doi = link.get("preprint_doi", "")
        if link.get("published_doi") != row["doi"] or not PREPRINT.fullmatch(doi):
            continue
        audit["linked"].append(doi)
        details = json.loads((await fetch(f"https://api.biorxiv.org/details/{server}/{doi}")).text)
        items = [r for r in details["collection"] if r.get("doi") == doi and str(r.get("version")).isdigit()]
        if not items:
            continue
        item = max(items, key=lambda rec: int(rec["version"]))
        title = item["title"]
        if (item.get("license") != "cc_by" or not title or item.get("published") != row["doi"]
                or re.search("withdrawn|retracted", title, re.I)):
            continue
        url = f"https://www.{server}.org/content/{doi}v{int(item['version'])}"
        pdf_url = url + ".full.pdf"
        raw = (await fetch(pdf_url, pdf=True)).body
        pdf = await verified_pdf(raw, row, doi, title)
        return result(server, "submittedVersion", url, title, doi, "publisher DOI + preprint API",
                      pdf_url=pdf_url, fulltext_authors=[item["authors"]], **pdf)


async def crossref(row, audit):
    doi = row["doi"]
    url = addressed("https://api.crossref.org/works", rows=8, select="DOI,title,relation",
                    filter="type:posted-content,relation.type:is-preprint-of,relation.object:" + doi)
    for rec in json.loads((await fetch(url)).text)["message"]["items"]:
        if PREPRINT.fullmatch(rec["DOI"]) and any(
                r.get("id-type") == "doi" and r.get("id") == doi
                for r in rec.get("relation", {}).get("is-preprint-of", [])):
            audit["linked"].append(rec["DOI"])


async def europe(row, audit, work):
    doi = row["doi"]
    linked = set(audit["linked"])
    terms = [f'DOI:"{d}"' for d in sorted(linked)]
    tokens = sorted(words(row["hot_label"]), key=lambda w: (-len(w), w))[:2]
    author = row.get("article_credit", "").split(",")[0].split()
    if not terms and author and re.fullmatch(r"[\w-]+", author[-1]) and len(tokens) == 2:
        terms.append(f'(SRC:PPR AND AUTH:"{author[-1]}" AND TITLE_ABS:"{tokens[0]}" AND TITLE_ABS:"{tokens[1]}")')
    if not terms:
        terms = [f'DOI:"{doi}"']
    url = addressed(EP + "search", query=" OR ".join(terms), resultType="core", format="json", pageSize=12)
    try:
        data = json.loads((await fetch(url)).text)
    except transport.FetchError as exc:
        if exc.reason not in europe_pmc.TRANSIENT or exc.retry_after:
            raise
        pmid = (work.get("ids") or {}).get("pmid") or ""
        if not re.fullmatch(r"https://pubmed\.ncbi\.nlm\.nih\.gov/[0-9]+/?", pmid):
            raise
        audit["checks"]["Europe PMC discovery"] = exc.reason
        term = "EXT_ID:" + pmid.rstrip("/").split("/")[-1] + " AND SRC:MED"
        url = addressed(EP + "search", query=term, format="json", pageSize=8)
        data = json.loads((await fetch(url)).text)
    rows = data["resultList"]["result"]
    for rec in rows:
        if rec.get("doi") == doi and rec.get("source") == "MED":
            if rec.get("isRetracted") == "Y":
                audit["retracted"] = True
                return
            acc = rec.get("pmcid") or ""
            if re.fullmatch(r"PMC[0-9]+", acc) and rec.get("isOpenAccess") == "Y":
                raw = (await fetch(EP + acc + "/fullTextXML")).body
                if copy := jats(raw, row, acc, doi):
                    return copy
    for rec in rows:
        acc, key = rec.get("id", ""), rec.get("doi", "")
        if (rec.get("source") != "PPR" or not re.fullmatch(r"PPR[0-9]+", acc)
                or not PREPRINT.fullmatch(key) or rec.get("isRetracted") == "Y"):
            continue
        if key not in linked:
            if similar(row, rec.get("title", ""), rec.get("abstractText", ""), rec.get("authorString", "")):
                audit["candidates"].append("https://doi.org/" + key)
            continue
        if rec.get("isOpenAccess") == "Y":
            raw = (await fetch(EP + acc + "/fullTextXML")).body
            if copy := jats(raw, row, acc, key):
                return copy


async def verified_pdf(raw, row, doi, title):
    def verify(front, text):
        return (re.search(re.escape(doi) + r"(?![\w-])", front, re.I)
                and nature.normalize(title) in nature.normalize(front)
                and BY.removeprefix("https://") in "".join(text.split()))
    return await nature.extract(raw, row, verify=verify)


def trusted(url):
    p = urlsplit(url)
    return (p.scheme == "https" and p.netloc in REPOSITORIES and not p.query and not p.fragment
            and p.path.startswith("/") and len(url) < 1024)


async def repositories(row, audit, work):
    if work.get("doi") != "https://doi.org/" + row["doi"]:
        raise ValueError
    for loc in work.get("locations", [])[:20]:
        url = loc.get("pdf_url") or ""
        version = loc.get("version")
        if not trusted(url) or (loc.get("source") or {}).get("type") != "repository":
            continue
        audit["candidates"].append(url)
        if loc.get("license") != "cc-by" or loc.get("is_oa") is not True or version not in VERSIONS:
            continue
        pdf = await verified_pdf((await fetch(url, pdf=True)).body, row, row["doi"], row["hot_label"])
        return result(urlsplit(url).hostname, version, url, row["hot_label"], row["doi"],
                      "OpenAlex DOI + repository PDF", pdf_url=url, **pdf)


async def openaire(row, audit):
    url = addressed("https://api.openaire.eu/search/publications", doi=row["doi"], format="json")
    data = json.loads((await fetch(url)).text)["response"]
    # OpenAIRE indexes copies and supplementary material together. Discovery only.
    def urls(obj):
        if isinstance(obj, dict):
            for value in obj.values():
                yield from urls(value)
        elif isinstance(obj, list):
            for value in obj:
                yield from urls(value)
        elif isinstance(obj, str) and obj.startswith("https://") and trusted(obj):
            yield obj
    audit["candidates"].extend(sorted(set(urls(data.get("results"))))[:6])


async def discover(row, work, audit, previous=None):
    audit.update(candidates=[], linked=[], checks={})

    async def attempt(label, fn, *args):
        try:
            found = await fn(row, audit, *args)
            audit["checks"][label] = "verified" if found else "checked"
            return found
        except Exception as error:  # Isolate each provider. Never log untrusted URLs or document content.
            if label == "Europe PMC" and isinstance(error, transport.FetchError) and error.retry_after:
                audit["epmc_retry_after"] = min(error.retry_after, 10**10)
            audit["checks"][label] = getattr(error, "reason", type(error).__name__)

    async def related():
        await attempt("Crossref", crossref)
        for server in ("biorxiv", "medrxiv"):
            if item := await attempt(server, rxiv, server):
                return item
        # Bound the whole chain (discovery, PMID fallback and XML), not just each attempt.
        try:
            async with asyncio.timeout(105):
                return await attempt("Europe PMC", europe, work)
        except TimeoutError:
            audit["checks"]["Europe PMC"] = "timeout"

    results = await asyncio.gather(attempt("PMC", pmc), attempt("OpenAlex", repositories, work),
                                   attempt("arXiv", arxiv, previous), related(), attempt("OpenAIRE", openaire))
    audit["candidates"] = sorted(set(audit["candidates"]))[:12]
    audit["linked"] = sorted(set(audit["linked"]))[:10]
    if not audit.get("retracted"):
        priority = list(VERSIONS)
        return min((item for item in results if item),
                   key=lambda x: priority.index(x["fulltext_version"]), default=None)


def restore(row, previous):
    if (previous.get("fulltext_status") in ("accepted_manuscript", "preprint", "complete")
            and previous.get("fulltext_license_url") == BY and previous.get("content")
            and previous.get("doi") == row["doi"] and previous.get("hot_label") == row["hot_label"]):
        return {k: v for k, v in previous.items() if k.startswith(("fulltext_", "pdf_"))
                or k in ("content", "license_scope", "version_note", "text_sha256")}


async def supplement(row, work, old, run, stats):
    doi = row["doi"]
    if doi in READING:
        name, url = READING[doi]
        row["related_reading"] = [{"kind": "institution_summary", "source": name, "url": url}]
    if row["fulltext_status"] in ("complete", "noncommercial_only"):
        row.update(fulltext_version="publishedVersion", fulltext_source="Nature",
                   fulltext_title=row["hot_label"], fulltext_url=row["hot_url"], fulltext_id=doi,
                   fulltext_license=row["license"], fulltext_license_url=row["license_url"],
                   license_scope=row["hot_url"])
        return
    if work.get("is_retracted") is True:
        row.update(fulltext_status="retracted", lead_reason="restricted")
        return
    previous = restore(row, old)
    copy = None
    if run["url"]:
        audit = stats["public_lookup"] = {}
        copy = await discover(row, work, audit, previous)
        if audit.get("reused"):
            stats["public_reused"] = 1
        elif copy and copy.get("pdf_url"):
            stats["public_pdf_downloaded"] = 1
        if audit.get("retracted"):
            row.update(fulltext_status="retracted", lead_reason="restricted")
            return
    if previous and (not copy or list(VERSIONS).index(previous["fulltext_version"]) <
                     list(VERSIONS).index(copy["fulltext_version"])):
        copy = previous
        stats["public_reused"] = stats.get("public_reused", 0) + 1
    if copy:
        for key in ("license", "license_url", "pdf_url", "lead_reason"):
            row.pop(key, None)
        row.update(copy, article_kind="article")
