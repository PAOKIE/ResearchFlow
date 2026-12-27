"""Multi-source paper search, normalization, safe deduplication and abstract enrichment.

Only public metadata endpoints (OpenAlex / Crossref) are used. Never downloads full text
or PDFs. API keys are read from the environment and never logged or embedded in errors.
"""

from __future__ import annotations

from datetime import datetime, timezone
import html
import http.client
import json
import os
import re
import socket
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from uuid import uuid4

from workbench.services.tasks import ApiError


OPENALEX_BASE = "https://api.openalex.org"
CROSSREF_BASE = "https://api.crossref.org"
USER_AGENT = "ResearchFlow/1.0"
MAX_RETRIES = 2
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
SOURCES = ("openalex", "crossref", "ris")
_DOI_PATTERN = re.compile(r"10\.\d{4,9}/[^\s?#]+")
_DOI_PREFIX = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", re.IGNORECASE)
_RIS_FIELD = re.compile(r"^([A-Z][A-Z0-9])\s{1,3}-\s?(.*)$")
_TAG_PATTERN = re.compile(r"<[^>]*>")


class SearchSourceError(Exception):
    def __init__(self, code, message, retryable=False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def doi_key(identifier):
    """Lowercase DOI core; strips doi.org/dx.doi.org/doi: prefixes and trailing punctuation."""
    if not isinstance(identifier, str):
        return ""
    text = _DOI_PREFIX.sub("", identifier.strip().lower())
    # A publisher's PDF path can embed a DOI. Preserve literal DOI suffixes
    # (including doi.org links), and ignore any signed URL query parameters.
    if text.startswith(("http://", "https://")):
        text = re.split(r"[?#]", text, maxsplit=1)[0].removesuffix(".pdf")
    match = _DOI_PATTERN.search(text)
    return match.group(0).rstrip(".,;)]}") if match else ""


def reference_key(title, year):
    text = unicodedata.normalize("NFKC", title or "").strip().lower()
    return re.sub(r"\s+", " ", text) + "|" + str(year or "").strip()


def reconstruct_openalex_abstract(inverted_index):
    if not isinstance(inverted_index, dict) or not inverted_index:
        return ""
    positions = {}
    for word, indexes in inverted_index.items():
        if not isinstance(word, str) or not isinstance(indexes, list):
            return ""
        for index in indexes:
            if type(index) is not int or index < 0:
                return ""
            positions.setdefault(index, word)
    if not positions:
        return ""
    return " ".join(positions[index] for index in sorted(positions))


def strip_jats(text):
    if not isinstance(text, str) or not text:
        return ""
    return " ".join(html.unescape(_TAG_PATTERN.sub(" ", text)).split())


def _new_candidate(*, title, authors="", year="", doi="", abstract_text="", journal="",
                   source, external_id="", url="", batch_id="", raw_query="", retrieved_at=None):
    title = (title or "").strip()
    abstract_text = " ".join((abstract_text or "").split())
    doi = doi_key(doi)
    year = str(year or "").strip()
    source_url = url or (f"https://doi.org/{doi}" if doi else "")
    retrieved_at = retrieved_at or now()
    has_abstract = bool(abstract_text)
    return {
        "candidateId": uuid4().hex,
        "title": title, "authors": authors or "", "year": year, "doi": doi,
        "abstractText": abstract_text, "journal": journal or "",
        "sourceDatabase": source, "sources": [source], "sourceUrl": source_url,
        "retrievedAt": retrieved_at, "batchId": batch_id, "rawQuery": raw_query,
        "sourceMap": {source: {"externalId": external_id or "", "url": source_url,
                               "batchId": batch_id, "query": raw_query, "retrievedAt": retrieved_at}},
        "fulltextStatus": "待获取",
        "hasAbstract": has_abstract, "abstractEnriched": False,
        "abstractStatus": "available" if has_abstract else "needs_abstract",
        "dedupeStatus": "new", "dedupeKey": doi or reference_key(title, year),
        "matchedRecordId": None, "matchedReportId": None,
        "selected": True, "imported": False,
    }


def parse_ris(text, batch_label="Zotero-RIS", raw_query="", batch_id=None, retrieved_at=None):
    """RIS parser compatible with workbench/dist/app.js parseRis (TY/TI/T1/CT/AU/A1/PY/Y1/DA/DO/UR/AB/N2/JO/T2/JF/ER)."""
    if not isinstance(text, str):
        raise ApiError(400, "RIS 内容须为文本。")
    records, entry, field_name = [], {}, ""

    def finish():
        nonlocal entry, field_name
        title = entry.get("TI") or entry.get("T1") or entry.get("CT")
        if title:
            authors = "; ".join(entry.get("_authors", []))
            year_match = re.search(r"\b\d{4}\b", entry.get("PY") or entry.get("Y1") or entry.get("DA") or "")
            records.append(_new_candidate(
                title=title, authors=authors, year=year_match.group(0) if year_match else "",
                doi=entry.get("DO", ""), abstract_text=entry.get("AB") or entry.get("N2") or "",
                journal=entry.get("JO") or entry.get("T2") or entry.get("JF") or "",
                source="ris", external_id="", url=entry.get("UR", ""),
                batch_id=batch_id or "", raw_query=raw_query or batch_label,
                retrieved_at=retrieved_at,
            ))
        entry, field_name = {}, ""

    for line in text.splitlines():
        match = _RIS_FIELD.match(line)
        if match:
            tag, value = match.group(1), match.group(2).strip()
            if tag in ("TY", "ER"):
                finish()
            elif tag in ("AU", "A1"):
                entry.setdefault("_authors", []).append(value)
                field_name = tag
            else:
                field_name = tag
                entry[tag] = value
        elif field_name and re.match(r"^\s+\S", line):
            if field_name in ("AU", "A1") and entry.get("_authors"):
                entry["_authors"][-1] += " " + line.strip()
            else:
                entry[field_name] = entry.get(field_name, "") + " " + line.strip()
    finish()
    return records


def _header(headers, name):
    if headers is None:
        return None
    getter = getattr(headers, "get", None)
    if getter is None:
        return None
    for key in (name, name.lower(), name.upper()):
        value = getter(key)
        if value is not None:
            try:
                return int(value)
            except (TypeError, ValueError):
                return None
    return None


def _http_get_json(url, *, source, opener=None, timeout=15, headers=None,
                   max_retries=MAX_RETRIES, sleeper=time.sleep):
    """GET JSON with bounded exponential backoff. Error messages never contain the URL or keys."""
    opener = opener if opener is not None else urllib.request.build_opener()
    request_headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    request_headers.update(headers or {})
    for attempt in range(max_retries + 1):
        request = urllib.request.Request(url, headers=request_headers, method="GET")
        try:
            with opener.open(request, timeout=timeout) as response:
                body = response.read(MAX_RESPONSE_BYTES + 1)
                if len(body) > MAX_RESPONSE_BYTES:
                    raise SearchSourceError("INVALID_RESPONSE", f"{source} 响应超过大小限制。")
                try:
                    payload = json.loads(body.decode("utf-8"))
                except (ValueError, UnicodeDecodeError, RecursionError):
                    raise SearchSourceError("INVALID_RESPONSE", f"{source} 响应不是有效 JSON。") from None
                if not isinstance(payload, dict):
                    raise SearchSourceError("INVALID_RESPONSE", f"{source} 响应格式不正确。")
                return payload, response.headers
        except urllib.error.HTTPError as error:
            error.close()
            code = error.code
            if code == 429:
                failure = SearchSourceError("RATE_LIMITED", f"{source} 请求被限流（HTTP 429）。", retryable=True)
            elif 500 <= code < 600:
                failure = SearchSourceError("SOURCE_UNAVAILABLE", f"{source} 服务暂不可用（HTTP {code}）。", retryable=True)
            elif code == 404:
                failure = SearchSourceError("NOT_FOUND", f"{source} 未找到该记录（HTTP 404）。")
            else:
                failure = SearchSourceError("HTTP_ERROR", f"{source} 拒绝请求（HTTP {code}）。")
        except (TimeoutError, socket.timeout):
            failure = SearchSourceError("TIMEOUT", f"{source} 请求超时。", retryable=True)
        except urllib.error.URLError as error:
            if isinstance(error.reason, (TimeoutError, socket.timeout)):
                failure = SearchSourceError("TIMEOUT", f"{source} 请求超时。", retryable=True)
            else:
                failure = SearchSourceError("NETWORK_ERROR", f"{source} 网络连接失败。", retryable=True)
        except (OSError, http.client.HTTPException):
            failure = SearchSourceError("NETWORK_ERROR", f"{source} 网络连接失败。", retryable=True)
        if not failure.retryable or attempt == max_retries:
            raise failure
        sleeper(min(0.5 * 2 ** attempt, 4.0))


def _clamp_limit(limit):
    if type(limit) is not int:
        raise ApiError(400, "limitPerSource 须为整数。")
    return max(1, min(50, limit))


def _year_filter(year_from, year_to):
    for value in (year_from, year_to):
        if value is not None and (type(value) is not int or not 1000 <= value <= 2100):
            raise ApiError(400, "年份筛选须为 1000–2100 的整数。")
    if year_from is not None and year_to is not None and year_from > year_to:
        raise ApiError(400, "起始年份不能晚于结束年份。")


def _normalize_openalex_work(work, raw_query, retrieved_at):
    if not isinstance(work, dict):
        return None
    authors = "; ".join(
        (authorship.get("author") or {}).get("display_name") or ""
        for authorship in work.get("authorships") or []
        if isinstance(authorship, dict)
    )
    location = work.get("primary_location") or {}
    journal = ((location.get("source") or {}).get("display_name")
               if isinstance(location, dict) else "") or ""
    url = ""
    if isinstance(location, dict):
        url = location.get("landing_page_url") or ""
    return _new_candidate(
        title=work.get("display_name") or work.get("title") or "",
        authors=authors, year=work.get("publication_year") or "",
        doi=work.get("doi") or (work.get("ids") or {}).get("doi") or "",
        abstract_text=reconstruct_openalex_abstract(work.get("abstract_inverted_index")),
        journal=journal, source="openalex", external_id=work.get("id") or "",
        url=url, raw_query=raw_query, retrieved_at=retrieved_at,
    )


def search_openalex(query, limit=10, offset=0, year_from=None, year_to=None, timeout=15,
                    opener=None, base_url=None, api_key=None, sleeper=time.sleep):
    limit = _clamp_limit(limit)
    _year_filter(year_from, year_to)
    if not isinstance(query, str) or not query.strip():
        raise ApiError(400, "请提供检索式。")
    params = {"search": query.strip(), "per_page": limit, "page": offset // limit + 1}
    if year_from is not None or year_to is not None:
        params["filter"] = f"publication_year:{year_from or ''}-{year_to or ''}"
    key = api_key if api_key is not None else os.getenv("OPENALEX_API_KEY", "")
    if key:
        params["api_key"] = key
    base = (base_url or OPENALEX_BASE).rstrip("/")
    url = f"{base}/works?{urllib.parse.urlencode(params)}"
    retrieved_at = now()
    payload, headers = _http_get_json(url, source="OpenAlex", opener=opener, timeout=timeout, sleeper=sleeper)
    meta = payload.get("meta") or {}
    records = []
    for work in payload.get("results") or []:
        record = _normalize_openalex_work(work, query.strip(), retrieved_at)
        if record is not None and record["title"]:
            records.append(record)
    total_hits = meta.get("count")
    source_meta = {
        "source": "openalex", "query": query.strip(), "limit": limit, "offset": offset,
        "totalHits": total_hits if type(total_hits) is int else len(records),
        "fetchedCount": len(records), "status": "completed", "errorCode": None, "error": None,
        "nextCursor": meta.get("next_cursor"),
        "rateLimitLimit": _header(headers, "X-RateLimit-Limit"),
        "rateLimitRemaining": _header(headers, "X-RateLimit-Remaining"),
        "retrievedAt": retrieved_at,
    }
    return records, source_meta


def _crossref_year(item):
    for key in ("published-print", "issued", "published-online", "created"):
        entry = item.get(key) or {}
        if not isinstance(entry, dict):
            continue
        parts = entry.get("date-parts") or []
        if parts and isinstance(parts[0], list) and parts[0] and type(parts[0][0]) is int:
            return str(parts[0][0])
        date_time = entry.get("date-time")
        if isinstance(date_time, str):
            match = re.match(r"(\d{4})", date_time.strip())
            if match:
                return match.group(1)
    return ""


def _normalize_crossref_item(item, raw_query, retrieved_at):
    if not isinstance(item, dict):
        return None
    titles = item.get("title") or []
    containers = item.get("container-title") or []
    authors = "; ".join(
        " ".join(part for part in (author.get("given", ""), author.get("family", "")) if part)
        for author in item.get("author") or []
        if isinstance(author, dict)
    )
    return _new_candidate(
        title=titles[0] if titles and isinstance(titles[0], str) else "",
        authors=authors, year=_crossref_year(item), doi=item.get("DOI") or "",
        abstract_text=strip_jats(item.get("abstract") or ""),
        journal=containers[0] if containers and isinstance(containers[0], str) else "",
        source="crossref", external_id=item.get("DOI") or "",
        url=item.get("URL") or "", raw_query=raw_query, retrieved_at=retrieved_at,
    )


def search_crossref(query, limit=10, offset=0, year_from=None, year_to=None, timeout=15,
                    opener=None, base_url=None, mailto=None, sleeper=time.sleep):
    limit = _clamp_limit(limit)
    _year_filter(year_from, year_to)
    if not isinstance(query, str) or not query.strip():
        raise ApiError(400, "请提供检索式。")
    params = {"query.bibliographic": query.strip(), "rows": limit, "offset": max(0, offset)}
    filters = []
    if year_from is not None:
        filters.append(f"from-pub-date:{year_from}")
    if year_to is not None:
        filters.append(f"until-pub-date:{year_to}")
    if filters:
        params["filter"] = ",".join(filters)
    address = mailto if mailto is not None else os.getenv("CROSSREF_MAILTO", "")
    if address:
        params["mailto"] = address
    base = (base_url or CROSSREF_BASE).rstrip("/")
    url = f"{base}/works?{urllib.parse.urlencode(params)}"
    retrieved_at = now()
    payload, headers = _http_get_json(url, source="Crossref", opener=opener, timeout=timeout, sleeper=sleeper)
    message = payload.get("message") or {}
    records = []
    for item in message.get("items") or []:
        record = _normalize_crossref_item(item, query.strip(), retrieved_at)
        if record is not None and record["title"]:
            records.append(record)
    total_hits = message.get("total-results")
    source_meta = {
        "source": "crossref", "query": query.strip(), "limit": limit, "offset": offset,
        "totalHits": total_hits if type(total_hits) is int else len(records),
        "fetchedCount": len(records), "status": "completed", "errorCode": None, "error": None,
        "nextCursor": message.get("next-cursor"),
        "rateLimitLimit": _header(headers, "X-RateLimit-Limit"),
        "rateLimitRemaining": _header(headers, "X-RateLimit-Remaining"),
        "retrievedAt": retrieved_at,
    }
    return records, source_meta


def fetch_openalex_by_doi(doi, timeout=10, opener=None, base_url=None, api_key=None, sleeper=time.sleep):
    key = doi_key(doi)
    if not key:
        return None
    params = {}
    secret = api_key if api_key is not None else os.getenv("OPENALEX_API_KEY", "")
    if secret:
        params["api_key"] = secret
    base = (base_url or OPENALEX_BASE).rstrip("/")
    url = f"{base}/works/https://doi.org/{urllib.parse.quote(key, safe='/')}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    try:
        payload, _ = _http_get_json(url, source="OpenAlex", opener=opener, timeout=timeout, sleeper=sleeper)
    except SearchSourceError as error:
        if error.code == "NOT_FOUND":
            return None
        raise
    return _normalize_openalex_work(payload, f"doi:{key}", now())


def fetch_crossref_by_doi(doi, timeout=10, opener=None, base_url=None, mailto=None, sleeper=time.sleep):
    key = doi_key(doi)
    if not key:
        return None
    params = {}
    address = mailto if mailto is not None else os.getenv("CROSSREF_MAILTO", "")
    if address:
        params["mailto"] = address
    base = (base_url or CROSSREF_BASE).rstrip("/")
    url = f"{base}/works/{urllib.parse.quote(key, safe='/')}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    try:
        payload, _ = _http_get_json(url, source="Crossref", opener=opener, timeout=timeout, sleeper=sleeper)
    except SearchSourceError as error:
        if error.code == "NOT_FOUND":
            return None
        raise
    return _normalize_crossref_item(payload.get("message") or {}, f"doi:{key}", now())


def enrich_missing_abstracts(candidates, timeout=10, opener=None, openalex_base=None,
                             crossref_base=None, max_lookups=10, sleeper=time.sleep):
    """Fill missing abstracts via public DOI metadata only. Returns enriched count."""
    enriched = lookups = 0
    for record in candidates:
        if lookups >= max_lookups:
            break
        if record.get("abstractStatus") != "needs_abstract" or not record.get("doi"):
            continue
        lookups += 1
        abstract = ""
        for fetch in (
            lambda: fetch_openalex_by_doi(record["doi"], timeout=timeout, opener=opener,
                                          base_url=openalex_base, sleeper=sleeper),
            lambda: fetch_crossref_by_doi(record["doi"], timeout=timeout, opener=opener,
                                          base_url=crossref_base, sleeper=sleeper),
        ):
            try:
                found = fetch()
            except SearchSourceError:
                continue
            if found and found.get("abstractText"):
                abstract = found["abstractText"]
                break
        if abstract:
            record["abstractText"] = abstract
            record["abstractStatus"] = "enriched"
            record["abstractEnriched"] = True
            record["hasAbstract"] = True
            enriched += 1
    return enriched


def _merge_candidate(target, incoming):
    for source in incoming.get("sources") or []:
        if source not in target["sources"]:
            target["sources"].append(source)
    for source, info in (incoming.get("sourceMap") or {}).items():
        target["sourceMap"].setdefault(source, info)
    for field in ("abstractText", "doi", "authors", "journal", "sourceUrl"):
        if not target.get(field) and incoming.get(field):
            target[field] = incoming[field]
    if target["abstractText"] and not target["hasAbstract"]:
        target["hasAbstract"] = True
        target["abstractStatus"] = "available"
    if target["doi"]:
        target["dedupeKey"] = target["doi"]
    if target["dedupeStatus"] == "new":
        target["dedupeStatus"] = "merged_in_batch"


def screening_row_matches(candidate_doi, candidate_ref, row):
    """Shared dedupe rule: conflicting non-empty DOIs must NEVER match, even with equal titles."""
    row_doi = doi_key(row.get("identifier", ""))
    if candidate_doi and row_doi:
        return candidate_doi == row_doi
    if not candidate_ref or not (row.get("title") or "").strip():
        return False
    return candidate_ref == reference_key(row.get("title", ""), row.get("year", ""))


def deduplicate_candidates(raw_records, existing_screening=()):
    raw_records = list(raw_records)
    candidates, by_doi, by_ref = [], {}, {}
    merged = conflicts = 0
    for record in raw_records:
        rec = {**record, "sources": list(record.get("sources") or []),
               "sourceMap": dict(record.get("sourceMap") or {})}
        doi = rec.get("doi") or ""
        title = (rec.get("title") or "").strip()
        ref = reference_key(title, rec.get("year", "")) if title else ""
        target = by_doi.get(doi) if doi else None
        if target is None and ref:
            ref_target = by_ref.get(ref)
            if ref_target is not None:
                if doi and ref_target.get("doi") and ref_target["doi"] != doi:
                    # Both have non-empty, different DOIs: never merge.
                    rec["dedupeStatus"] = "doi_conflict_kept"
                    conflicts += 1
                else:
                    target = ref_target
        if target is not None:
            _merge_candidate(target, rec)
            merged += 1
            if target.get("doi"):
                by_doi.setdefault(target["doi"], target)
            continue
        candidates.append(rec)
        if doi:
            by_doi.setdefault(doi, rec)
        if ref:
            by_ref.setdefault(ref, rec)

    existing = list(existing_screening or ())
    existing_match_count = 0
    for rec in candidates:
        doi = rec.get("doi") or ""
        title = (rec.get("title") or "").strip()
        ref = reference_key(title, rec.get("year", "")) if title else ""
        matched, conflict = None, False
        for row in existing:
            if screening_row_matches(doi, ref, row):
                matched = row
                break
            row_doi = doi_key(row.get("identifier", ""))
            if (doi and row_doi and doi != row_doi and ref
                    and ref == reference_key(row.get("title", ""), row.get("year", ""))):
                conflict = True
        if matched is not None:
            rec["dedupeStatus"] = "existing_project_match"
            rec["matchedRecordId"] = matched.get("id")
            rec["matchedReportId"] = matched.get("reportId")
            rec["fulltextStatus"] = matched.get("retrieval") or "待获取"
            rec["selected"] = False
            existing_match_count += 1
        elif conflict and rec["dedupeStatus"] != "doi_conflict_kept":
            rec["dedupeStatus"] = "doi_conflict_kept"
            conflicts += 1

    stats = {
        "rawCount": len(raw_records),
        "dedupedCount": merged,
        "uniqueCount": len(candidates),
        "newCount": sum(1 for rec in candidates if rec["dedupeStatus"] != "existing_project_match"),
        "existingMatchCount": existing_match_count,
        "doiConflictCount": conflicts,
    }
    return candidates, stats


def run_paper_search(query, *, query_zh=None, sources=("openalex", "crossref"), limit_per_source=10,
                     year_from=None, year_to=None, enrich=False, ris_text=None,
                     ris_batch_label="Zotero-RIS", batch_id=None, existing_screening=(),
                     opener=None, openalex_base=None, crossref_base=None,
                     openalex_api_key=None, crossref_mailto=None, timeout=15, sleeper=time.sleep):
    if (not isinstance(sources, (list, tuple)) or not sources
            or any(not isinstance(s, str) or s not in SOURCES for s in sources)):
        raise ApiError(400, "sources 须为 openalex / crossref / ris 的非空数组。")
    if query is not None and not isinstance(query, str):
        raise ApiError(400, "query 须为文本。")
    if query_zh is not None and not isinstance(query_zh, str):
        raise ApiError(400, "queryZh 须为文本。")
    if ris_text is not None and not isinstance(ris_text, str):
        raise ApiError(400, "risText 须为文本。")
    if not isinstance(ris_batch_label, str) or not ris_batch_label.strip():
        raise ApiError(400, "risBatchLabel 须为非空文本。")
    query = (query or "").strip()
    query_zh = (query_zh or "").strip()
    effective_query = query or query_zh
    wants_online = any(s in ("openalex", "crossref") for s in sources)
    has_ris = "ris" in sources or bool(ris_text)
    if wants_online and not effective_query:
        raise ApiError(400, "请提供检索式（query 或 queryZh）。")
    if not wants_online and not has_ris:
        raise ApiError(400, "请至少选择一个检索来源。")
    if has_ris and not ris_text:
        raise ApiError(400, "选择 ris 来源时必须提供 risText。")
    limit = _clamp_limit(limit_per_source)
    _year_filter(year_from, year_to)
    if batch_id is None:
        batch_id = f"S{datetime.now(timezone.utc):%Y%m%d}-{uuid4().hex[:6]}"
    if not isinstance(batch_id, str) or not batch_id.strip() or len(batch_id) > 64:
        raise ApiError(400, "batchId 须为 1–64 字文本。")
    batch_id = batch_id.strip()

    source_metas, raw_records = [], []
    for source in dict.fromkeys(sources):
        if source == "ris":
            continue
        try:
            if source == "openalex":
                records, meta = search_openalex(
                    effective_query, limit=limit, year_from=year_from, year_to=year_to,
                    timeout=timeout, opener=opener, base_url=openalex_base,
                    api_key=openalex_api_key, sleeper=sleeper,
                )
            else:
                records, meta = search_crossref(
                    effective_query, limit=limit, year_from=year_from, year_to=year_to,
                    timeout=timeout, opener=opener, base_url=crossref_base,
                    mailto=crossref_mailto, sleeper=sleeper,
                )
            raw_records.extend(records)
            source_metas.append(meta)
        except SearchSourceError as error:
            source_metas.append({
                "source": source, "query": effective_query, "limit": limit, "offset": 0,
                "totalHits": 0, "fetchedCount": 0, "status": "failed",
                "errorCode": error.code, "error": error.message, "nextCursor": None,
                "rateLimitLimit": None, "rateLimitRemaining": None, "retrievedAt": now(),
            })
        except Exception:
            # A single source failure must not abort the other sources; never echo internals.
            source_metas.append({
                "source": source, "query": effective_query, "limit": limit, "offset": 0,
                "totalHits": 0, "fetchedCount": 0, "status": "failed",
                "errorCode": "INTERNAL_ERROR", "error": f"{source} 检索处理失败。", "nextCursor": None,
                "rateLimitLimit": None, "rateLimitRemaining": None, "retrievedAt": now(),
            })
    if has_ris:
        try:
            records = parse_ris(ris_text, batch_label=ris_batch_label, raw_query=query, batch_id=batch_id)
            raw_records.extend(records)
            source_metas.append({
                "source": "ris", "query": ris_batch_label, "limit": len(records), "offset": 0,
                "totalHits": len(records), "fetchedCount": len(records), "status": "completed",
                "errorCode": None, "error": None, "nextCursor": None,
                "rateLimitLimit": None, "rateLimitRemaining": None, "retrievedAt": now(),
            })
        except ApiError as error:
            source_metas.append({
                "source": "ris", "query": ris_batch_label, "limit": 0, "offset": 0,
                "totalHits": 0, "fetchedCount": 0, "status": "failed",
                "errorCode": error.code, "error": str(error), "nextCursor": None,
                "rateLimitLimit": None, "rateLimitRemaining": None, "retrievedAt": now(),
            })

    for record in raw_records:
        record["batchId"] = batch_id
        for info in record["sourceMap"].values():
            info["batchId"] = batch_id

    candidates, dedupe_stats = deduplicate_candidates(raw_records, existing_screening)
    enriched_count = 0
    if enrich:
        enriched_count = enrich_missing_abstracts(
            candidates, timeout=min(timeout, 10), opener=opener,
            openalex_base=openalex_base, crossref_base=crossref_base, sleeper=sleeper,
        )

    completed = sum(1 for meta in source_metas if meta["status"] == "completed")
    status = "completed" if completed == len(source_metas) else ("partial" if completed else "failed")
    stats = {
        "totalHits": sum(meta["totalHits"] for meta in source_metas),
        "fetchedCount": len(raw_records),
        "dedupedCount": dedupe_stats["dedupedCount"],
        "uniqueCount": dedupe_stats["uniqueCount"],
        "newCount": dedupe_stats["newCount"],
        "existingMatchCount": dedupe_stats["existingMatchCount"],
        "doiConflictCount": dedupe_stats["doiConflictCount"],
        "missingAbstractCount": sum(1 for rec in candidates if rec["abstractStatus"] == "needs_abstract"),
        "enrichedAbstractCount": enriched_count,
        "screenableCount": sum(1 for rec in candidates
                               if rec["hasAbstract"] and rec["dedupeStatus"] != "existing_project_match"),
    }
    return {"batchId": batch_id, "status": status, "stats": stats,
            "sources": source_metas, "candidates": candidates}
