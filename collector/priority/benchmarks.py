"""Machine-readable evaluation data. Keep releases and confidence intervals together."""

import json
import math
import re
from base64 import b64decode
from hashlib import sha256
from io import BytesIO
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

import yaml
from lxml.etree import XMLSyntaxError
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from .common import clean, html, links, published

METR = "https://metr.org/time-horizons/"
ML = "https://mlcommons.org/benchmarks/inference-datacenter/"
ML_ROUTE = (r"(?:mlcommons\.org/benchmarks/inference-datacenter/?|"
            r"(?:github\.com/mlcommons/inference_results_v\d+\.\d+/raw|"
            r"raw\.githubusercontent\.com/mlcommons/inference_results_v\d+\.\d+)"
            r"/(?:refs/heads/)?main/summary\.xlsx)")
YAML_TYPES = {"application/yaml", "application/x-yaml", "text/plain", "text/yaml", "text/x-yaml",
              "application/octet-stream"}
XLSX_TYPES = {"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
              "application/octet-stream"}


def _valid(value):
    return type(value) in (float, int) and math.isfinite(value)


def _metr_rows(text):
    if any(isinstance(token, yaml.tokens.AliasToken) for token in yaml.scan(text)):
        raise ValueError("unexpected YAML aliases")
    data = yaml.safe_load(text)
    version = data["benchmark_name"]
    revision = data["long_tasks_version"]
    if not isinstance(version, str) or not isinstance(revision, str):
        raise TypeError("unknown data version")
    rows = []
    for model, record in data["results"].items():
        for threshold in (50, 80):
            measurement = record["metrics"].get(f"p{threshold}_horizon_length")
            if not measurement:
                continue
            if not all(_valid(measurement.get(k)) for k in ("estimate", "ci_low", "ci_high")):
                continue
            rows.append({"model": str(model), "success_percent": threshold, "unit": "minutes",
                         "release_date": str(record.get("release_date", "")),
                         "scaffolds": [str(s) for s in record.get("scaffolds", [])],
                         **{k: measurement[k] for k in ("estimate", "ci_low", "ci_high")}})
    if not rows:
        raise ValueError("no horizon rows")
    return version, revision, rows


async def metr(run, url):
    run.stats["attempted"] += 1
    method = await run.fetch(METR, "index", allowed=lambda u: u.rstrip("/") == METR.rstrip("/"))
    fields = {}
    if method:
        doc = html(method.text)
        fields.update(published(clean(doc.select_one(".post-date"))))
        fields["archived"] = "no longer actively updated" in clean(doc).lower()
        fields["task_scope"] = next((clean(p) for p in doc.select("p")
                                    if clean(p).startswith("Task distribution:")), "")
        if not url or not url.endswith(".yaml"):
            url = next((a["url"] for a in links(doc, METR)
                        if run.allowed(a["url"]) and a["url"].endswith(".yaml")), None)
    if not url or not url.endswith(".yaml"):
        if method:
            run.error("index", "missing_yaml", METR)
        return
    if not run.details:
        run.add(METR, "METR time horizons", kind="lead", credit="METR", **fields)
        return
    data = await run.fetch(url, "dataset", max_bytes=512 * 1024, types=YAML_TYPES,
                           allowed=lambda u: u == url)
    if not data:
        return
    try:
        version, revision, rows = _metr_rows(data.text)
    except (yaml.YAMLError, TypeError, ValueError, KeyError, RecursionError, AttributeError, OverflowError):
        run.error("dataset", "invalid_yaml", data.url)
        return
    lines = [f"{version} | long_tasks_version {revision}", fields.get("task_scope", "")]
    lines += [f"{r['model']} | {r['success_percent']}% success | human task duration "
              f"{r['estimate']} minutes (CI {r['ci_low']}–{r['ci_high']} minutes)" for r in rows]
    run.add(METR, version, "\n".join(filter(None, lines)), kind="dataset", credit="METR",
            event_key=version, version=version, long_tasks_version=revision,
            date_basis="method_page_last_updated", tables=[{"caption": version, "rows": rows}],
            attachments=[{"url": data.url, "type": "yaml", "sha256": sha256(data.body).hexdigest()}],
            **fields)


def _sheet(sheet, version):
    # Multi-level headers have merged model names and a variable number of metadata columns.
    records = sheet.iter_rows(max_row=min(sheet.max_row or 5000, 5000),
                              max_col=min(sheet.max_column or 256, 256), values_only=True)
    headers = {}
    for row in records:
        for label in ("Model", "Scenario", "Units"):
            if label in row:
                headers[label] = row
        if "Submitter" in row and "System" in row:
            columns = {name: i for i, name in enumerate(row) if name}
            break
    else:
        return
    if set(headers) != {"Model", "Scenario", "Units"}:
        return
    metrics = {}
    model = ""
    for i in range(headers["Model"].index("Model") + 1, len(row)):
        model = headers["Model"][i] or model
        scenario, unit = headers["Scenario"][i], headers["Units"][i]
        if model and scenario and unit:
            metrics[i] = str(model), str(scenario), str(unit)
    system = {}
    for data in records:
        values = {k: data[v] for k, v in columns.items()}
        if values.get("ID"):
            system = {k: values.get(k) for k in (
                "ID", "Submitter", "System", "Nodes", "Processor", "Accelerator",
                "Total Accelerators", "Software", "Availability", "UsedModel", "Notes")}
        if not system.get("Submitter") or not system.get("System"):
            continue
        for i, (model, scenario, unit) in metrics.items():
            if not _valid(data[i]):
                continue
            tier = re.search(r"-(99(?:\.9)?|95)$", model)
            kind = ("latency" if "latency" in unit.lower() else "power"
                    if unit.lower() in ("w", "watts", "power (w)") else "throughput")
            yield {**system, "round": version, "division": sheet.title, "model": model,
                   "accuracy_tier": tier[1] if tier else None, "accuracy": values.get("Accuracy"),
                   "scenario": scenario, "metric": kind, "unit": unit, "value": data[i]}


def _ml_tables(body, version):
    with ZipFile(BytesIO(body)) as zipdata:
        if len(zipdata.infolist()) > 300 or sum(x.file_size for x in zipdata.infolist()) > 32 * 1024**2:
            raise ValueError("Oversized XLSX")
    book = load_workbook(BytesIO(body), read_only=True, data_only=True, keep_links=False)
    try:
        tables = []
        for sheet in book.worksheets:
            if not sheet.title.lower().startswith("datacenter"):
                continue
            rows = list(_sheet(sheet, version))
            if rows:
                tables.append({"caption": sheet.title, "rows": rows})
        if not tables:
            raise ValueError("No datacenter results")
        json.dumps(tables, allow_nan=False)
        return tables
    finally:
        book.close()


async def _workbook(run, url, version):
    data = await run.fetch(url, "dataset", types=XLSX_TYPES, max_bytes=4 * 1024**2, timeout=30, retries=0,
                           allowed=lambda u: run.allowed(u) and f"inference_results_v{version}/" in u)
    if data:
        return data.body
    # GitHub sometimes times out when redirecting to its raw download host. Only
    # retry a transport failure, never an HTTP denial or a rejected redirect.
    if run.errors[-1]["reason"] not in ("timeout", "network"):
        return None
    api = (f"https://api.github.com/repos/mlcommons/inference_results_v{version}"
           "/contents/summary.xlsx?ref=main")
    data = await run.fetch(api, "dataset", allowed=lambda u: u == api, types={"application/json"},
                           max_bytes=6 * 1024**2, timeout=12)
    if not data:
        return None
    try:
        file = json.loads(data.text)
        if (file["path"] != "summary.xlsx" or file["type"] != "file"
                or file["encoding"] != "base64" or not isinstance(file["content"], str)):
            raise ValueError("Unexpected GitHub contents response")
        body = b64decode("".join(file["content"].split()), validate=True)
        if len(body) != file["size"] or not 0 < len(body) <= 4 * 1024**2:
            raise ValueError("Invalid workbook size")
    except (KeyError, ValueError, TypeError, RecursionError):
        run.error("dataset", "invalid_workbook_response", api)
        return None
    run.stats["workbook_fallback"] += 1
    return body


async def mlperf(run, url):
    run.stats["attempted"] += 1
    attachments = []
    if not url or not url.endswith(".xlsx"):
        page = await run.fetch(ML, "index", allowed=lambda u: u.rstrip("/") == ML.rstrip("/"))
        if not page:
            return
        refs = list(links(html(page.text), ML))
        url = next((a["url"] for a in refs if run.allowed(a["url"]) and a["url"].endswith(".xlsx")), None)
        if not url:
            run.error("index", "missing_workbook", ML)
            return
        attachments += [{**r, "type": "pdf"} for r in refs if r["url"].lower().endswith(".pdf")
                        and "supplemental" in r["label"].lower()]
    version = re.search(r"inference_results_v(\d+\.\d+)/", url)[1]
    title = f"MLPerf Inference Datacenter v{version}"
    if not run.details:
        run.add(ML, title, kind="lead", credit="MLCommons", event_key=version)
        return
    body = await _workbook(run, url, version)
    if body is None:
        return
    try:
        tables = _ml_tables(body, version)
    except (BadZipFile, InvalidFileException, KeyError, TypeError, ValueError, AttributeError,
            ParseError, XMLSyntaxError, IndexError, OverflowError, OSError, RuntimeError):
        run.error("dataset", "invalid_workbook", url)
        return
    attachments.append({"url": url, "type": "xlsx", "sha256": sha256(body).hexdigest()})
    # The date of the public workbook revision, not a guessed launch day for the benchmark.
    history = (f"https://api.github.com/repos/mlcommons/inference_results_v{version}/commits"
               "?path=summary.xlsx&per_page=1")
    meta = await run.fetch(history, "metadata", allowed=lambda u: u == history)
    stamp = {}
    if meta:
        try:
            commit = json.loads(meta.text)[0]
            stamp.update(published(commit["commit"]["committer"]["date"]))
            stamp["revision"] = commit["sha"]
        except (ValueError, TypeError, KeyError, IndexError):
            run.error("metadata", "invalid_revision", history)
    lines = [title + " | Submitter-provided results, not an independent retest."]
    for table in tables:
        lines.append(table["caption"])
        lines += [f"{r['ID']} | {r['Submitter']} | {r['System']} | {r['Total Accelerators']} × "
                  f"{r['Accelerator']} | {r['model']} | {r['scenario']} | {r['value']} {r['unit']}"
                  for r in table["rows"]]
    run.add(ML, title, "\n".join(lines), kind="dataset", credit="MLCommons",
            event_key=version, version=version, independent_retest=False, tables=tables,
            date_basis="workbook_commit", attachments=attachments, **stamp)
