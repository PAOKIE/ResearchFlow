"""Deterministic matching between the screening ledger and Zotero collections.

Reuses ``paper_search.doi_key`` and ``paper_search.reference_key`` so the P1
search deduplication rules and the P4 Zotero matching rules stay consistent.
The matcher is pure: it never writes to SQLite, never downloads files and never
performs network requests.  Ambiguous cases always resolve to ``conflict`` so
a researcher can confirm them manually rather than silently binding the wrong
paper.
"""

from __future__ import annotations

from functools import lru_cache
import html
import re
import unicodedata

try:  # Package import (normal path)
    from workbench.services.paper_search import doi_key, reference_key
except ImportError:  # pragma: no cover - direct script use fallback
    from paper_search import doi_key, reference_key


ZOTERO_SELECT_RE = re.compile(
    r"zotero://select/(?:library|groups/\d+)/(?:items|collections)/([A-Za-z0-9]+)",
    re.IGNORECASE,
)
_ZOTERO_ITEM_URI_RE = re.compile(
    r"zotero://select/(?:library|groups/\d+)/items/([A-Za-z0-9]+)",
    re.IGNORECASE,
)
_TAG_RE = re.compile(r"<[^>]*>")
_YEAR_RE = re.compile(r"\b(1[5-9]\d{2}|20\d{2})\b")
_WORD_RE = re.compile(r"[a-z0-9]+")
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")

_SUPPLEMENTARY_PATTERNS = (
    re.compile(r"(?:^|[^a-z0-9])si(?:[^a-z0-9]|$)", re.IGNORECASE),
    re.compile(r"\bsupplement(?:ary|al|ation|s)?\b", re.IGNORECASE),
    re.compile(r"\bsuppl?\.?\b", re.IGNORECASE),
    re.compile(r"\bsupporting\s+(?:info|information|material|materials|data|document)\b",
               re.IGNORECASE),
    re.compile(r"\bsupporting\b", re.IGNORECASE),
    re.compile(r"\bappendi(?:x|ces)\b", re.IGNORECASE),
    re.compile(r"\belectronic\s+supplementary\b", re.IGNORECASE),
    re.compile(r"\b(?:data\s?set|dataset|source\s+data|raw\s+data)\b", re.IGNORECASE),
    re.compile(r"\btable\s*s\d+\b", re.IGNORECASE),
    re.compile(r"\bfig(?:ure)?\.?\s*s\d+\b", re.IGNORECASE),
    re.compile(r"\besm\b", re.IGNORECASE),
    re.compile(r"补充材料|补充信息|补充数据|补充资料|补充说明|支撑材料|附件说明|附录|附图|附表"),
    re.compile(r"[图表]\s*S\d+", re.IGNORECASE),
)

_PDF_TITLE_HINTS = (
    "full text pdf", "fulltext pdf", "full-text pdf", "full text", "全文",
    "manuscript", "accepted version", "author manuscript", "preprint",
)


# ---------------------------------------------------------------------------
# Basic normalization helpers
# ---------------------------------------------------------------------------

def _clean_text(value):
    if value is None:
        return ""
    if not isinstance(value, str):
        value = str(value)
    value = html.unescape(_TAG_RE.sub(" ", value))
    return " ".join(value.split())


def _item_payload(item):
    if not isinstance(item, dict):
        return {}
    data = item.get("data")
    return data if isinstance(data, dict) else {}


def _field(item, *keys, default=""):
    if not isinstance(item, dict):
        return default
    data = _item_payload(item)
    for key in keys:
        if key in item and item[key] not in (None, ""):
            return item[key]
        if key in data and data[key] not in (None, ""):
            return data[key]
    return default


def _item_key(item):
    key = _field(item, "itemKey", "key", "item_key", default="")
    if not key and isinstance(item, dict):
        raw = item.get("raw")
        if isinstance(raw, dict):
            key = _field(raw, "itemKey", "key", default="")
    return str(key or "").strip()


def _attachment_key(attachment):
    if not isinstance(attachment, dict):
        return ""
    key = _field(attachment, "attachmentKey", "itemKey", "key", "attachment_key",
                 default="")
    return str(key or "").strip()


def _item_type(item):
    return str(_field(item, "itemType", "item_type", default="") or "").strip().lower()


def _item_title(item):
    return _clean_text(_field(item, "title", "shortTitle", default=""))


def _item_year(item):
    raw = _field(item, "year", "date", "parsedDate", default="")
    if isinstance(raw, int):
        return str(raw)
    text = _clean_text(raw)
    match = _YEAR_RE.search(text)
    return match.group(1) if match else text[:4]


def _item_authors(item):
    raw = _field(item, "authors", "creators", default="")
    if isinstance(raw, str):
        cleaned = _clean_text(raw)
        if not cleaned:
            return ""
        return cleaned
    if isinstance(raw, list):
        names = []
        for author in raw:
            if isinstance(author, dict):
                name = author.get("name") or " ".join(
                    part for part in (
                        author.get("firstName") or author.get("given"),
                        author.get("lastName") or author.get("family"),
                    ) if part
                )
                if name:
                    names.append(_clean_text(name))
            elif author:
                names.append(_clean_text(author))
        return "; ".join(names)
    return ""


def _item_doi(item):
    return _clean_text(_field(item, "doi", "DOI", default=""))


def _item_doi_norm(item):
    return doi_key(_item_doi(item))


def _item_url(item):
    return _clean_text(_field(item, "url", "URL", default=""))


def _item_attachments(item):
    raw = _field(item, "attachments", "children", default=[])
    if isinstance(raw, dict):
        raw = raw.get("items") or raw.get("attachments") or []
    if not isinstance(raw, list):
        return []
    result = []
    for attachment in raw:
        if not isinstance(attachment, dict):
            continue
        item_type = str(attachment.get("itemType") or attachment.get("item_type") or "").lower()
        # Some clients nest non-attachment child notes; ignore those.
        if item_type in ("note", "annotation"):
            continue
        result.append(attachment)
    return result


def _item_local_pdf_status(item, attachments=None):
    explicit = _field(item, "localPdfStatus", "local_pdf_status", default="")
    if explicit:
        return str(explicit)
    statuses = []
    for attachment in attachments if attachments is not None else _item_attachments(item):
        if not isinstance(attachment, dict):
            continue
        status = _field(attachment, "localPdfStatus", "local_pdf_status", default="")
        if status:
            statuses.append(str(status))
    if "available" in statuses or "local" in statuses:
        return "available"
    if "linked_external" in statuses or "linked" in statuses:
        return "linked_external"
    if statuses:
        return statuses[0]
    attachments = attachments if attachments is not None else _item_attachments(item)
    for attachment in attachments:
        if isinstance(attachment, dict) and _is_pdf_attachment(attachment):
            return "missing_local"
    return "none"


def _authors_share(row_authors, item_authors):
    row_text = _clean_text(row_authors).lower()
    item_text = _clean_text(item_authors).lower()
    if not row_text or not item_text:
        return False
    row_tokens = set(_WORD_RE.findall(row_text))
    item_tokens = set(_WORD_RE.findall(item_text))
    # CJK author names are not whitespace-separated; fall back to substring checks.
    if (row_tokens & item_tokens) - {"and", "et", "al"}:
        return True
    if _CJK_RE.search(row_text) or _CJK_RE.search(item_text):
        return any(
            name and name in item_text
            for name in re.split(r"[;；,，、\s]+", row_text) if len(name) >= 2
        ) or row_text in item_text or item_text in row_text
    return False


def _title_key(title):
    # Reuse the shared P1 normalizer for consistency (lowercase + NFKC + whitespace).
    return reference_key(_clean_text(title), "").rstrip("|")


@lru_cache(maxsize=4096)
def _title_tokens(title_key_text):
    tokens = set(_WORD_RE.findall(title_key_text))
    cjk = _CJK_RE.findall(title_key_text)
    for index in range(len(cjk) - 1):
        tokens.add("".join(cjk[index:index + 2]))
    return frozenset(tokens)


def _title_similarity(left, right):
    left_key = _title_key(left)
    right_key = _title_key(right)
    if not left_key or not right_key:
        return 0.0
    if left_key == right_key:
        return 1.0
    shorter, longer = sorted((left_key, right_key), key=len)
    if len(shorter) >= 8 and shorter in longer:
        return 0.92
    left_tokens = _title_tokens(left_key)
    right_tokens = _title_tokens(right_key)
    if not left_tokens or not right_tokens:
        return 0.0
    intersection = len(left_tokens & right_tokens)
    union = len(left_tokens | right_tokens)
    return intersection / union if union else 0.0


def _titles_conflict(row_title, item_title):
    if not _clean_text(row_title) or not _clean_text(item_title):
        return False
    return _title_similarity(row_title, item_title) < 0.35


def _identity_conflict(row, item):
    """Return a concise conflict reason when reliable identifiers disagree."""
    row_doi = doi_key(row.get("doi") or row.get("DOI") or row.get("identifier") or "")
    item_doi = _item_doi_norm(item)
    if row_doi and item_doi and row_doi != item_doi:
        return "DOI 不一致"
    if _titles_conflict(row.get("title"), _item_title(item)):
        row_key = _title_key(row.get("title"))
        item_key_text = _title_key(_item_title(item))
        if row_key and item_key_text:
            return "题名明显矛盾"
    return None


# ---------------------------------------------------------------------------
# Public matching helpers
# ---------------------------------------------------------------------------

def extract_zotero_item_key(identifier_or_text):
    """Extract the Zotero item key from ``zotero://select/library/items/<KEY>``."""
    if identifier_or_text is None:
        return None
    if isinstance(identifier_or_text, dict):
        candidates = []
        for field in ("identifier", "zoteroUri", "zotero_uri", "url", "notes",
                      "itemKey", "zoteroItemKey", "key"):
            value = identifier_or_text.get(field)
            if isinstance(value, str):
                candidates.append(value)
        for value in candidates:
            key = extract_zotero_item_key(value)
            if key:
                return key
        return None
    if not isinstance(identifier_or_text, str):
        return None
    match = _ZOTERO_ITEM_URI_RE.search(identifier_or_text.strip())
    if not match:
        return None
    return match.group(1).strip()


def _uri_keys_in_text(text):
    if not isinstance(text, str):
        return []
    return [match.group(1).strip() for match in _ZOTERO_ITEM_URI_RE.finditer(text)]


def is_supplementary_attachment(attachment):
    """Return True for SI / supplement / appendix / dataset style attachments."""
    if attachment is None:
        return False
    if isinstance(attachment, str):
        attachment = {"title": attachment}
    if not isinstance(attachment, dict):
        return False
    for flag in ("isSupplementary", "supplementary", "is_supplementary"):
        if flag in attachment and isinstance(attachment.get(flag), bool):
            if attachment.get(flag):
                return True
    parts = []
    for key in ("title", "filename", "fileName", "name", "path", "filePath", "url",
                "note", "attachmentTitle", "label", "mimeType", "contentType",
                "itemType"):
        value = attachment.get(key)
        if isinstance(value, str) and value.strip() and key not in ("mimeType", "contentType"):
            parts.append(value)
    tags = attachment.get("tags")
    if isinstance(tags, list):
        for tag in tags:
            if isinstance(tag, dict):
                tag = tag.get("tag") or tag.get("name") or ""
            if tag:
                parts.append(str(tag))
    elif isinstance(tags, str):
        parts.append(tags)
    text = " ".join(parts)
    if not text:
        return False
    lowered = text.lower()
    for pattern in _SUPPLEMENTARY_PATTERNS:
        if pattern.search(text) or pattern.search(lowered):
            return True
    return False


def _is_pdf_attachment(attachment):
    if not isinstance(attachment, dict):
        return False
    content_type = str(
        _field(attachment, "contentType", "mimeType", "content_type", "mime_type",
               default="") or ""
    ).strip().lower()
    filename = str(_field(attachment, "filename", "fileName", "path", "filePath",
                          default="") or "").strip().lower()
    title = str(_field(attachment, "title", "name", default="") or "").strip().lower()
    url = str(_field(attachment, "url", default="") or "").strip().lower()
    if content_type:
        if "pdf" in content_type:
            return True
        # A non-PDF MIME type is authoritative even if the title says "PDF".
        return False
    for text in (filename, title, url):
        if text.endswith(".pdf") or ".pdf?" in text or ".pdf#" in text:
            return True
    if any(hint in title for hint in _PDF_TITLE_HINTS) and "pdf" in title:
        return True
    if title in ("full text pdf", "pdf", "全文", "全文 pdf", "全文pdf"):
        return True
    return False


def choose_primary_pdf_attachment(attachments):
    """Choose the single main-text PDF attachment.

    Returns ``(chosen, status, candidates)`` where ``status`` is one of
    ``"unique"``, ``"ambiguous"`` or ``"none"``.  Supplementary and non-PDF
    attachments are excluded from ``candidates``.
    """
    if isinstance(attachments, dict):
        attachments = attachments.get("items") or attachments.get("attachments") or []
    if not isinstance(attachments, list):
        attachments = []
    candidates = [
        attachment for attachment in attachments
        if isinstance(attachment, dict)
        and _is_pdf_attachment(attachment)
        and not is_supplementary_attachment(attachment)
    ]
    if not candidates:
        return None, "none", []
    if len(candidates) == 1:
        return candidates[0], "unique", candidates
    explicit = [
        attachment for attachment in candidates
        if attachment.get("isPrimary") is True or attachment.get("primary") is True
    ]
    if len(explicit) == 1:
        return explicit[0], "unique", candidates
    return None, "ambiguous", candidates


def _candidate_item_view(info):
    return {
        "itemKey": info["key"],
        "title": info["title"],
        "year": info["year"],
        "doi": info["doi"],
        "doiNorm": info["doiNorm"],
        "authors": info["authors"],
        "itemType": info["itemType"],
        "localPdfStatus": info["localPdfStatus"],
    }


def _normalize_zotero_items(zotero_items):
    items = []
    if isinstance(zotero_items, dict):
        zotero_items = zotero_items.get("items") or zotero_items.get("results") or []
    if not isinstance(zotero_items, list):
        return items
    for raw in zotero_items:
        if not isinstance(raw, dict):
            continue
        item_type = _item_type(raw)
        if item_type in ("attachment", "note", "annotation"):
            continue
        key = _item_key(raw)
        if not key:
            continue
        attachments = _item_attachments(raw)
        info = {
            "raw": raw,
            "key": key,
            "title": _item_title(raw),
            "year": _item_year(raw),
            "doi": str(_field(raw, "doi", "DOI", default="") or "").strip(),
            "doiNorm": _item_doi_norm(raw),
            "authors": _item_authors(raw),
            "itemType": item_type,
            "url": _item_url(raw),
            "attachments": attachments,
            "localPdfStatus": _item_local_pdf_status(raw, attachments),
        }
        items.append(info)
    return items


def _normalize_linked_docs(linked_docs_by_row):
    linked = {}
    if isinstance(linked_docs_by_row, dict):
        for row_id, value in linked_docs_by_row.items():
            doc = None
            if isinstance(value, list):
                doc = next((entry for entry in value if isinstance(entry, dict)), None)
            elif isinstance(value, dict):
                doc = value
            elif isinstance(value, str) and value:
                doc = {"documentId": value}
            if isinstance(doc, dict):
                linked[str(row_id)] = doc
    elif isinstance(linked_docs_by_row, list):
        for doc in linked_docs_by_row:
            if not isinstance(doc, dict):
                continue
            document_id = doc.get("documentId") or doc.get("document_id") or doc.get("id")
            links = doc.get("links") or []
            if isinstance(links, list):
                for link in links:
                    if not isinstance(link, dict):
                        continue
                    row_id = link.get("screeningRowId") or link.get("screening_row_id")
                    if row_id and row_id not in linked:
                        linked[str(row_id)] = {
                            **doc, "documentId": document_id,
                        }
    return linked


def _normalize_existing_mappings(existing_mappings):
    mappings = {}
    keyed_entries = []
    if isinstance(existing_mappings, dict):
        if any(key in existing_mappings for key in (
            "screeningRowId", "screening_row_id", "itemKey", "item_key", "mappingId", "mapping_id"
        )):
            entries = [existing_mappings]
        else:
            entries = []
            for mapping_key, mapping in existing_mappings.items():
                entries.append(mapping)
                keyed_entries.append((len(entries) - 1, mapping_key))
    elif isinstance(existing_mappings, list):
        entries = existing_mappings
    else:
        entries = []
    keyed_by_index = dict(keyed_entries)
    for index, mapping in enumerate(entries):
        if not isinstance(mapping, dict):
            continue
        if mapping.get("matchStatus") == "detached" or mapping.get("match_status") == "detached":
            continue
        row_id = (mapping.get("screeningRowId") or mapping.get("screening_row_id")
                  or keyed_by_index.get(index))
        if not row_id:
            continue
        manual = bool(mapping.get("manualConfirmed") or mapping.get("manual_confirmed"))
        status = mapping.get("matchStatus") or mapping.get("match_status") or "matched"
        current = mappings.get(str(row_id))
        rank = (2 if manual else 1 if status == "confirmed" else 0)
        if current is None or rank > current[0]:
            mappings[str(row_id)] = (rank, mapping)
    return {
        row_id: entry[1] for row_id, entry in mappings.items()
        if entry[0] >= 1 or (entry[1].get("matchStatus") or entry[1].get("match_status")) == "confirmed"
    }


def _attachment_result(info, *, prefer_key="", mapping=None):
    """Resolve attachment status for a matched item."""
    attachments = info["attachments"] if info else []
    candidates = [
        attachment for attachment in attachments
        if isinstance(attachment, dict)
        and _is_pdf_attachment(attachment)
        and not is_supplementary_attachment(attachment)
    ]
    if prefer_key:
        for attachment in attachments:
            if not isinstance(attachment, dict):
                continue
            if _attachment_key(attachment) == prefer_key and not is_supplementary_attachment(attachment):
                return (
                    "unique", attachment, candidates,
                    str(_field(attachment, "localPdfStatus", "local_pdf_status",
                               default=info["localPdfStatus"] if info else "unknown")),
                )
    if not info:
        return "none", None, [], "unknown"
    chosen, status, candidates = choose_primary_pdf_attachment(attachments)
    if status == "unique" and chosen is not None:
        local_status = str(
            _field(chosen, "localPdfStatus", "local_pdf_status", default="") or info["localPdfStatus"]
        )
        return status, chosen, candidates, local_status
    return status, chosen, candidates, info["localPdfStatus"]


def _make_entry(row, *, status, method, confidence, reason, item=None, attachment=None,
                attachment_status="none", attachment_candidates=None, candidates=None,
                document_id=None, manual_confirmed=False, local_pdf_status="none"):
    row_id = row.get("id") or row.get("screeningRowId") or row.get("screening_row_id") or ""
    entry = {
        "screeningRowId": str(row_id),
        "reportId": str(row.get("reportId") or row.get("report_id") or ""),
        "title": _clean_text(row.get("title")),
        "year": str(row.get("year") or "").strip(),
        "doi": doi_key(row.get("doi") or row.get("DOI") or ""),
        "matchStatus": status,
        "matchMethod": method,
        "confidence": round(float(confidence), 3),
        "reason": reason,
        "itemKey": item["key"] if item else None,
        "zoteroItemKey": item["key"] if item else None,
        "attachmentKey": _attachment_key(attachment) if attachment else None,
        "documentId": document_id,
        "manualConfirmed": bool(manual_confirmed),
        "needsConfirm": status == "conflict",
        "needsManual": status == "conflict",
        "attachmentStatus": attachment_status,
        "localPdfStatus": local_pdf_status,
        "attachment": attachment,
        "attachmentCandidates": list(attachment_candidates or []),
        "candidates": list(candidates or []),
        "zoteroItem": _candidate_item_view(item) if item else None,
    }
    return entry


def match_rows_to_zotero(screening_rows, zotero_items, existing_mappings=None,
                         linked_docs_by_row=None, *, include_excluded=False):
    """Match screening rows to Zotero items with conflict-safe priority rules."""
    rows = screening_rows if isinstance(screening_rows, list) else []
    items = _normalize_zotero_items(zotero_items)
    linked = _normalize_linked_docs(linked_docs_by_row)
    mappings = _normalize_existing_mappings(existing_mappings)

    by_key = {}
    by_key_upper = {}
    by_doi = {}
    for info in items:
        by_key[info["key"]] = info
        by_key_upper[info["key"].upper()] = info
        if info["doiNorm"]:
            by_doi.setdefault(info["doiNorm"], []).append(info)

    entries = []
    excluded_entries = []

    for row in rows:
        if not isinstance(row, dict):
            continue
        row_id = str(row.get("id") or row.get("screeningRowId") or row.get("screening_row_id") or "")
        if not row_id:
            continue
        excluded = (row.get("abstractDecision") == "排除" or row.get("fullDecision") == "排除")
        if excluded and not include_excluded:
            excluded_entries.append({
                "screeningRowId": row_id,
                "reportId": str(row.get("reportId") or row.get("report_id") or ""),
                "title": _clean_text(row.get("title")),
                "reason": "已排除记录默认跳过",
                "abstractDecision": row.get("abstractDecision") or "",
                "fullDecision": row.get("fullDecision") or "",
            })
            continue

        # 1) Existing local document link.
        doc = linked.get(row_id)
        row_doc_id = row.get("documentId") or row.get("document_id") or row.get("linkedDocumentId")
        if doc is None and row_doc_id:
            doc = {"documentId": row_doc_id}
        if doc is not None:
            document_id = doc.get("documentId") or doc.get("document_id") or doc.get("id")
            entries.append(_make_entry(
                row, status="matched", method="existing_doc", confidence=1.0,
                reason="已关联本地全文文档，直接复用",
                document_id=document_id, local_pdf_status="available",
            ))
            continue

        # 2) Saved human-confirmed mapping.
        mapping = mappings.get(row_id)
        if mapping is not None:
            mapping_item_key = str(mapping.get("itemKey") or mapping.get("item_key") or "").strip()
            info = by_key.get(mapping_item_key) or by_key_upper.get(mapping_item_key.upper())
            mapping_document_id = mapping.get("documentId") or mapping.get("document_id")
            mapping_attachment_key = str(
                mapping.get("attachmentKey") or mapping.get("attachment_key") or ""
            ).strip()
            mapping_method = mapping.get("matchMethod") or mapping.get("match_method") or "manual"
            if mapping_method not in ("binding_key", "zotero_uri", "doi", "title_year", "manual"):
                mapping_method = "manual"
            if info is not None:
                attachment_status, attachment, attachment_candidates, local_status = _attachment_result(
                    info, prefer_key=mapping_attachment_key, mapping=mapping,
                )
                # The human confirmed the parent item; still surface ambiguous
                # main-text PDFs instead of guessing an attachment.
                if attachment_status == "ambiguous":
                    entries.append(_make_entry(
                        row, status="conflict", method=mapping_method, confidence=1.0,
                        reason="人工确认的条目存在多份正文 PDF 附件，需确认附件",
                        item=info, attachment_status="ambiguous",
                        attachment_candidates=attachment_candidates,
                        candidates=[_candidate_item_view(info)],
                        document_id=mapping_document_id, manual_confirmed=True,
                        local_pdf_status=local_status,
                    ))
                    continue
                entries.append(_make_entry(
                    row, status="confirmed", method=mapping_method, confidence=1.0,
                    reason=mapping.get("reason") or "采用已保存的人工确认映射",
                    item=info, attachment=attachment,
                    attachment_status=attachment_status,
                    attachment_candidates=attachment_candidates,
                    document_id=mapping_document_id, manual_confirmed=True,
                    local_pdf_status=local_status,
                ))
            else:
                entries.append(_make_entry(
                    row, status="confirmed", method=mapping_method, confidence=1.0,
                    reason=mapping.get("reason") or "采用已保存的人工确认映射（条目不在当前收藏夹缓存）",
                    attachment=({"itemKey": mapping_attachment_key} if mapping_attachment_key else None),
                    attachment_status="unique" if mapping_attachment_key else "none",
                    document_id=mapping_document_id, manual_confirmed=True,
                    local_pdf_status="available" if mapping_attachment_key else "unknown",
                ))
            continue

        # 3) Explicit bound item key or zotero://select URI.
        explicit_key = ""
        for field in ("zoteroItemKey", "zotero_item_key", "itemKey", "item_key", "zoteroKey"):
            value = row.get(field)
            if isinstance(value, str) and value.strip():
                explicit_key = value.strip()
                break
        uri_keys = []
        for field in ("identifier", "notes", "note", "url", "zoteroUri", "zotero_uri"):
            value = row.get(field)
            if isinstance(value, str):
                uri_keys.extend(_uri_keys_in_text(value))
        keys = []
        if explicit_key:
            keys.append(explicit_key)
        for key in uri_keys:
            if key not in keys:
                keys.append(key)
        if keys:
            method = "binding_key" if explicit_key and (
                not uri_keys or keys[0] == explicit_key
            ) else "zotero_uri"
            if len(keys) > 1:
                candidate_infos = [
                    by_key.get(key) or by_key_upper.get(key.upper()) for key in keys
                ]
                candidate_infos = [info for info in candidate_infos if info is not None]
                entries.append(_make_entry(
                    row, status="conflict", method=method, confidence=0.4,
                    reason="检测到多条 Zotero 条目引用，需人工确认",
                    item=candidate_infos[0] if len(candidate_infos) == 1 else None,
                    candidates=[_candidate_item_view(info) for info in candidate_infos],
                    attachment_status="unknown", local_pdf_status="unknown",
                ))
                continue
            referenced_key = keys[0]
            info = by_key.get(referenced_key) or by_key_upper.get(referenced_key.upper())
            if info is None:
                entries.append(_make_entry(
                    row, status="conflict", method=method, confidence=0.35,
                    reason="引用的 Zotero 条目不在已绑定收藏夹中，需人工确认",
                    attachment_status="none", local_pdf_status="none",
                ))
                entries[-1]["itemKey"] = referenced_key
                entries[-1]["zoteroItemKey"] = referenced_key
                continue
            conflict_reason = _identity_conflict(row, info["raw"])
            if conflict_reason:
                entries.append(_make_entry(
                    row, status="conflict", method=method, confidence=0.5,
                    reason=f"绑定条目与台账信息冲突：{conflict_reason}",
                    item=info, candidates=[_candidate_item_view(info)],
                    attachment_status="unknown", local_pdf_status=info["localPdfStatus"],
                ))
                continue
            attachment_status, attachment, attachment_candidates, local_status = _attachment_result(info)
            if attachment_status == "ambiguous":
                entries.append(_make_entry(
                    row, status="conflict", method=method, confidence=0.8,
                    reason="多条正文 PDF 附件无法判定，需人工确认",
                    item=info, attachment_status="ambiguous",
                    attachment_candidates=attachment_candidates,
                    candidates=[_candidate_item_view(info)],
                    local_pdf_status=local_status,
                ))
                continue
            entries.append(_make_entry(
                row, status="matched", method=method, confidence=0.98,
                reason=("按已绑定条目键匹配" if method == "binding_key"
                        else "按 zotero://select 引用匹配"),
                item=info, attachment=attachment, attachment_status=attachment_status,
                attachment_candidates=attachment_candidates,
                local_pdf_status=local_status,
            ))
            continue

        # 4) Normalized DOI unique match.
        row_doi = doi_key(
            row.get("doi") or row.get("DOI") or row.get("identifier") or ""
        )
        if row_doi:
            hits = by_doi.get(row_doi, [])
            if len(hits) == 1:
                info = hits[0]
                if _titles_conflict(row.get("title"), info["title"]):
                    entries.append(_make_entry(
                        row, status="conflict", method="doi", confidence=0.6,
                        reason="DOI 命中但题名明显矛盾，需人工确认",
                        item=info, candidates=[_candidate_item_view(info)],
                        attachment_status="unknown", local_pdf_status=info["localPdfStatus"],
                    ))
                    continue
                attachment_status, attachment, attachment_candidates, local_status = _attachment_result(info)
                if attachment_status == "ambiguous":
                    entries.append(_make_entry(
                        row, status="conflict", method="doi", confidence=0.8,
                        reason="DOI 匹配可靠但存在多份正文 PDF 附件，需人工确认",
                        item=info, candidates=[_candidate_item_view(info)],
                        attachment_status="ambiguous",
                        attachment_candidates=attachment_candidates,
                        local_pdf_status=local_status,
                    ))
                    continue
                entries.append(_make_entry(
                    row, status="matched", method="doi", confidence=0.95,
                    reason="规范化 DOI 唯一匹配",
                    item=info, attachment=attachment, attachment_status=attachment_status,
                    attachment_candidates=attachment_candidates,
                    local_pdf_status=local_status,
                ))
                continue
            if len(hits) > 1:
                entries.append(_make_entry(
                    row, status="conflict", method="doi", confidence=0.5,
                    reason="多条 Zotero 条目命中同一 DOI，需人工确认",
                    candidates=[_candidate_item_view(info) for info in hits],
                    attachment_status="unknown", local_pdf_status="unknown",
                ))
                continue

        # 5) Title + year/author candidate suggestions only (never silent binding).
        row_title = _clean_text(row.get("title"))
        row_year = str(row.get("year") or "").strip()
        row_authors = row.get("authors") or ""
        title_candidates = []
        if row_title:
            row_ref = reference_key(row_title, row_year)
            for info in items:
                if not info["title"]:
                    continue
                item_ref = reference_key(info["title"], info["year"])
                similarity = _title_similarity(row_title, info["title"])
                exact_ref = (row_ref == item_ref)
                if exact_ref:
                    title_candidates.append((info, 1.0, "题名与年份完全一致"))
                    continue
                year_ok = (not row_year or not info["year"] or row_year == info["year"])
                authors_ok = _authors_share(row_authors, info["authors"])
                if similarity == 1.0:
                    title_candidates.append((
                        info, 1.0,
                        "题名一致但年份不同" if not year_ok else "题名一致",
                    ))
                    continue
                if similarity >= 0.86:
                    if year_ok or authors_ok:
                        title_candidates.append((
                            info, similarity, "题名高度相似" + ("，年份一致" if year_ok else "")
                        ))
        if title_candidates:
            title_candidates.sort(
                key=lambda entry: (-entry[1], entry[0]["key"])
            )
            if len(title_candidates) > 1:
                entries.append(_make_entry(
                    row, status="conflict", method="title_year", confidence=0.5,
                    reason="多条题名/年份候选，需人工确认",
                    candidates=[_candidate_item_view(entry[0]) for entry in title_candidates],
                    attachment_status="unknown", local_pdf_status="unknown",
                ))
            else:
                info, similarity, why = title_candidates[0]
                if row_doi and info["doiNorm"] and row_doi != info["doiNorm"]:
                    why = f"{why}，但 DOI 不一致（{row_doi} ≠ {info['doiNorm']}）"
                entries.append(_make_entry(
                    row, status="conflict", method="title_year",
                    confidence=min(0.85, max(0.55, similarity * 0.8)),
                    reason=f"{why}（仅候选建议，需人工确认）",
                    item=info, candidates=[_candidate_item_view(info)],
                    attachment_status="unknown", local_pdf_status=info["localPdfStatus"],
                ))
                entries[-1]["needsConfirm"] = True
                entries[-1]["needsManual"] = True
            continue

        entries.append(_make_entry(
            row, status="unmatched", method="doi" if row_doi else "title_year",
            confidence=0.0, reason="未在收藏夹中找到可靠匹配",
            attachment_status="none", local_pdf_status="none",
        ))

    summary = {
        "totalRows": len([
            row for row in rows
            if isinstance(row, dict) and (row.get("id") or row.get("screeningRowId")
                                          or row.get("screening_row_id"))
        ]),
        "processedRows": len(entries),
        "excludedRows": len(excluded_entries),
        "matchedCount": 0,
        "confirmedCount": 0,
        "conflictCount": 0,
        "unmatchedCount": 0,
        "needsManualCount": 0,
        "needsConfirmCount": 0,
        "existingDocumentCount": 0,
        "zoteroMatchedCount": 0,
        "withAttachmentCount": 0,
        "missingAttachmentCount": 0,
        "ambiguousAttachmentCount": 0,
    }
    for entry in entries:
        status = entry["matchStatus"]
        if status == "matched":
            summary["matchedCount"] += 1
            if entry["matchMethod"] == "existing_doc":
                summary["existingDocumentCount"] += 1
            else:
                summary["zoteroMatchedCount"] += 1
        elif status == "confirmed":
            summary["confirmedCount"] += 1
            summary["zoteroMatchedCount"] += 1
        elif status == "conflict":
            summary["conflictCount"] += 1
        elif status == "unmatched":
            summary["unmatchedCount"] += 1
        if entry["needsManual"]:
            summary["needsManualCount"] += 1
        if entry["needsConfirm"]:
            summary["needsConfirmCount"] += 1
        if entry["attachmentStatus"] == "unique" and entry["attachmentKey"]:
            summary["withAttachmentCount"] += 1
        elif entry["attachmentStatus"] == "ambiguous":
            summary["ambiguousAttachmentCount"] += 1
        elif entry["matchStatus"] in ("matched", "confirmed"):
            summary["missingAttachmentCount"] += 1

    return {
        "items": entries,
        "matches": entries,
        "excluded": excluded_entries,
        "conflicts": [entry for entry in entries if entry["matchStatus"] == "conflict"],
        "unmatched": [entry for entry in entries if entry["matchStatus"] == "unmatched"],
        "summary": summary,
        "counts": summary,
        "total": len(entries),
    }


def plan_import_from_zotero(zotero_items, existing_rows):
    """Preview Zotero items that could be added to the ledger (never writes)."""
    rows = existing_rows if isinstance(existing_rows, list) else []
    existing_dois = {}
    existing_refs = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        row_id = str(row.get("id") or "")
        report_id = str(row.get("reportId") or "")
        row_doi = doi_key(row.get("doi") or row.get("DOI") or row.get("identifier") or "")
        if row_doi and row_doi not in existing_dois:
            existing_dois[row_doi] = row
        ref = reference_key(_clean_text(row.get("title")), str(row.get("year") or "").strip())
        if ref and ref != "|" and ref not in existing_refs:
            existing_refs[ref] = row

    seen_dois = set()
    seen_refs = set()
    candidates = []
    skipped = []

    for info in _normalize_zotero_items(zotero_items):
        title = info["title"]
        year = info["year"]
        doi_norm = info["doiNorm"]
        ref = reference_key(title, year)
        key = info["key"]
        skip_reason = None
        matched_row = None
        if doi_norm and doi_norm in existing_dois:
            skip_reason = "doi_duplicate"
            matched_row = existing_dois[doi_norm]
        elif ref and ref != "|" and ref in existing_refs:
            skip_reason = "reference_duplicate"
            matched_row = existing_refs[ref]
        elif doi_norm and doi_norm in seen_dois:
            skip_reason = "duplicate_within_zotero"
        elif ref and ref != "|" and ref in seen_refs:
            skip_reason = "duplicate_within_zotero"
        if skip_reason:
            skipped.append({
                "itemKey": key,
                "title": title,
                "year": year,
                "doi": info["doi"],
                "doiNorm": doi_norm,
                "reason": skip_reason,
                "matchedRowId": str(matched_row.get("id")) if isinstance(matched_row, dict) else None,
                "matchedReportId": str(matched_row.get("reportId")) if isinstance(matched_row, dict) else None,
            })
            continue
        if doi_norm:
            seen_dois.add(doi_norm)
        if ref and ref != "|":
            seen_refs.add(ref)
        candidates.append({
            "itemKey": key,
            "title": title,
            "authors": info["authors"],
            "year": year,
            "doi": info["doi"],
            "doiNorm": doi_norm,
            "url": info["url"],
            "itemType": info["itemType"],
            "referenceKey": ref,
            "localPdfStatus": info["localPdfStatus"],
            "attachments": info["attachments"],
            "suggestedAction": "add",
            "selected": True,
            "excluded": False,
        })

    summary = {
        "total": len(candidates) + len(skipped),
        "candidateCount": len(candidates),
        "duplicateCount": len(skipped),
        "existingDuplicateCount": sum(
            1 for entry in skipped if entry["reason"] in ("doi_duplicate", "reference_duplicate")
        ),
        "internalDuplicateCount": sum(
            1 for entry in skipped if entry["reason"] == "duplicate_within_zotero"
        ),
        "skippedCount": len(skipped),
    }
    return {
        "items": candidates,
        "candidates": candidates,
        "skipped": skipped,
        "duplicates": skipped,
        "summary": summary,
        "counts": summary,
        "writes": 0,
        "note": "仅预览去重结果，未写入筛选台账；需用户确认后再导入。",
    }
