"""Keep table context and official release attachments, without fetching arbitrary links."""

import re
from datetime import datetime
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup


def text(node):
    return " ".join(node.get_text().split()) if node else ""


def tables_from(body, url):
    """Keep physical rows and spans instead of inventing a flat header or numeric units."""
    tables = []
    labels = {n["id"]: n for n in body.select("[id]")}
    for table in body.select("table"):
        rows, spans = [], []
        for tr in table.select("tr"):
            cells = tr.find_all(["th", "td"], recursive=False)
            if not cells:
                continue
            for j, cell in enumerate(cells):
                if cell.has_attr("rowspan") or cell.has_attr("colspan"):
                    spans.append([len(rows), j, cell.get("rowspan", "1"), cell.get("colspan", "1")])
            rows.append([text(cell) for cell in cells])
        if not rows:
            continue
        titles, units = [], []
        for key in table.get("aria-labelledby", "").split():
            node = labels.get(key)
            if node:
                (units if "tableunit" in node.get("class", []) else titles).append(text(node))
        if not titles:
            caption = table.caption or table.find_previous_sibling(["h4", "h5", "p"], string=True)
            if caption is None:
                caption = next((p for p in table.find_previous_siblings("p", limit=4) if text(p)), None)
            titles = [text(caption)]
        notes = table.find_next_sibling(class_="footnotes")
        item = {"url": url, "caption": " / ".join(titles), "rows": rows}
        if units:
            item["units"] = " ".join(units)
        if notes:
            item["footnotes"] = text(notes)
        if spans:
            item["spans"] = spans
        tables.append(item)
    return tables


def fed_fields(soup, url):
    filename = urlsplit(url).path.rsplit("/", 1)[-1]
    match = re.fullmatch(r"([a-z]+)([0-9]{8})([a-z])\.htm", filename)
    if not match:
        return {}
    section, day, _ = match.groups()
    attachments = {}
    for a in soup.select("#article > .col-sm-8 a[href]"):
        try:
            link = urlsplit(urljoin(url, a["href"]))
        except ValueError:
            continue
        if link.scheme != "https" or link.netloc != "www.federalreserve.gov":
            continue
        path = link.path
        if re.fullmatch(r"/(?:newsevents/pressreleases|monetarypolicy|supervisionreg|orders)/"
                        r"(?:files/)?[A-Za-z0-9_-]+\.(?:pdf|xlsx?|csv)", path, re.IGNORECASE):
            kind = path.rsplit(".", 1)[1].lower()
        elif section == "other" and re.fullmatch(
                r"/data/sfos/files/senior-financial-officer-survey-20[0-9]{2}(?:0[1-9]|1[0-2])\.pdf", path):
            kind = "pdf"
        elif section == "monetary" and path == f"/monetarypolicy/fomcprojtabl{day}.htm":
            kind = "html_table"
        elif section == "monetary" and path == "/newsevents/pressreleases/" + filename[:-4] + "1.htm":
            kind = "implementation_note"
        else:
            continue
        address = f"https://{link.netloc}{path}"
        attachments[address] = {"url": address, "label": text(a), "type": kind}
    return {"release_type": section, "attachments": list(attachments.values())}


def fed_supplement(kind, markup, url):
    soup = BeautifulSoup(markup, "lxml")
    root = soup.select_one("#content")
    if not root:
        return {}
    for node in root.select("script, style, nav, aside, [hidden], .breadcrumb, [aria-hidden=true]"):
        node.decompose()
    if kind == "html_table":
        tables = tables_from(root, url)
        return {"tables": tables} if tables else {}
    if kind != "implementation_note":
        return {}
    prose = "\n\n".join(text(p) for p in root.select("p, li") if text(p) and not p.find_parent("li"))
    dates = []
    for value in re.findall(r"\beffective\s+([A-Za-z]+ [0-9]{1,2}, [0-9]{4})", prose, re.IGNORECASE):
        try:
            dates.append(datetime.strptime(value, "%B %d, %Y").date().isoformat())
        except ValueError:
            continue
    if not prose:
        return {}
    result = {"implementation_note": prose}
    if dates:
        result["effective_dates"] = list(dict.fromkeys(dates))
    return result
