import csv
import json
import mimetypes
import re
import ssl
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit

import httpx
import pymupdf
import truststore
from bs4 import BeautifulSoup


ROOT_URL = "https://rguk.ru/applicant/admission-rules/"
ROOT_PATH = urlsplit(ROOT_URL).path
DATA = Path(__file__).resolve().parents[1] / ".rag"
FORMATS = {".pdf", ".docx", ".doc", ".xlsx", ".xls", ".pptx", ".csv", ".txt",
           ".zip", ".rtf", ".odt", ".ods"}
CHUNK_WORDS = 105
OVERLAP_WORDS = 20
MAX_FILE_BYTES = 90 * 1024 * 1024
EXTRACTION_VERSION = 4
TESSDATA = DATA / "tessdata"


def canonical(url):
    p = urlsplit(url)
    if p.hostname == "rguk.ru" and p.path.startswith(ROOT_PATH) and "/rguk.ru/" in p.path:
        p = p._replace(path="/" + p.path.split("/rguk.ru/", 1)[1])
    path = quote(p.path, safe="/%:@!$&'()*+,;=-._~")
    if path.endswith("/index.php"):
        path = path.removesuffix("index.php")
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), path, p.query, ""))


def official(url):
    host = urlsplit(url).hostname or ""
    return host == "rguk.ru" or host.endswith(".rguk.ru")


def suffix(url):
    return Path(unquote(urlsplit(url).path)).suffix.lower()


def is_section(url):
    p = urlsplit(url)
    return (p.hostname == "rguk.ru" and p.path.startswith(ROOT_PATH) and
            not p.query and suffix(url) in {"", ".php", ".html"})


def is_linked_section(url):
    p = urlsplit(url)
    if not official(url) or p.query or suffix(url) not in {"", ".php", ".html"}:
        return False
    return (
        p.path.startswith(("/university/magistratura/directions/", "/university/aspir/",
                           "/university/assist/", "/applicant/conducting-entrance-tests-"))
        or (p.hostname in {"tver.rguk.ru", "nti.rguk.ru"} and
            any(part in p.path.casefold() for part in ("naprav", "admission", "abitur", "priem")))
    )


def clean(text):
    text = text.replace("\u00a0", " ").replace("\u00ad", "")
    return "\n".join(line for line in (" ".join(line.split()) for line in text.splitlines()) if line)


def html_content(raw, url, linked_page=False):
    soup = BeautifulSoup(raw, "html.parser")
    content = soup.select_one("#contentmain, main, [role=main], #content")
    if content is None and linked_page:
        content = soup.body
    if content is None:
        raise ValueError("Основная область страницы отсутствует")
    for element in content.select("script, style, form, iframe, nav, header, footer, noscript"):
        element.decompose()
    heading = content.find("h1") or soup.title
    title = clean(heading.get_text(" ", strip=True)) if heading else ""
    anchors = []
    for anchor in content.select("a[href]"):
        href = anchor["href"].strip()
        if not href or href.startswith("#"):
            continue
        label = clean(anchor.get_text(" ", strip=True)) or anchor.get("title", "")
        # A catalogue entry can contain several URLs mistakenly put in one href.
        for value in re.split(r"(?:\s|%20)+(?=(?:https?://|rguk\.ru/))", href):
            if value.startswith("rguk.ru/"):
                value = "https://" + value
            target = canonical(urljoin(url, value))
            if urlsplit(target).scheme == "http" and official(target):
                target = "https://" + target.removeprefix("http://")
            if urlsplit(target).scheme == "https":
                anchors.append((target, label))
    for row in content.select("tr"):
        cells = row.find_all(["td", "th"], recursive=False)
        row.replace_with("\n" + " | ".join(cell.get_text(" ", strip=True) for cell in cells) + "\n")
    for block in content.select("br, h1, h2, h3, h4, p, li, div"):
        block.insert_after("\n")
    return title, clean(content.get_text(" ", strip=False)), anchors


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def fetch(client, url, refresh):
    cache = DATA / "raw" / sha256(url.encode()).hexdigest()
    info_path = cache.with_suffix(".json")
    cached = None
    headers = {}
    if info_path.exists() and cache.exists():
        cached = json.loads(info_path.read_text(encoding="utf-8"))
        if not refresh:
            return cache.read_bytes(), cached
        if cached.get("etag"):
            headers["If-None-Match"] = cached["etag"]
        if cached.get("last_modified"):
            headers["If-Modified-Since"] = cached["last_modified"]
    elif not refresh:
        raise ValueError("Исходник отсутствует в локальном кеше.")
    for attempt in range(3):
        try:
            with client.stream("GET", url, headers=headers) as response:
                if response.status_code == 304 and cached:
                    return cache.read_bytes(), cached
                response.raise_for_status()
                content = bytearray()
                for block in response.iter_bytes():
                    content.extend(block)
                    if len(content) > MAX_FILE_BYTES:
                        raise ValueError("файл превышает лимит 90 МиБ")
                info = {
                    "final_url": str(response.url),
                    "mime": response.headers.get("content-type", "").split(";")[0],
                    "downloaded_at": datetime.now(timezone.utc).isoformat(),
                    "cache": cache.relative_to(DATA).as_posix(),
                    "etag": response.headers.get("etag"),
                    "last_modified": response.headers.get("last-modified"),
                }
            cache.parent.mkdir(parents=True, exist_ok=True)
            temporary = cache.with_suffix(".part")
            temporary.write_bytes(content)
            temporary.replace(cache)
            write_json(info_path, info)
            return bytes(content), info
        except httpx.HTTPStatusError as error:
            if error.response.status_code < 429 or attempt == 2:
                raise
        except httpx.TransportError:
            if attempt == 2:
                raise
        time.sleep(2 ** attempt)


def format_for(url, raw, mime):
    if raw.startswith(b"%PDF-"):
        return ".pdf"
    if "html" in mime or raw.lstrip()[:15].lower().startswith((b"<!doctype html", b"<html")):
        return ".html"
    return suffix(url) or mimetypes.guess_extension(mime, strict=False) or ""


def ocr_available():
    return all((TESSDATA / f"{language}.traineddata").is_file() for language in ("rus", "eng"))


def readable(text):
    letters = sum(char.isalpha() for char in text)
    return letters >= 20 and text.count("\ufffd") < max(3, letters / 10)


def empty_or_rule(page):
    preview = page.get_pixmap(dpi=60, colorspace=pymupdf.csGRAY)
    samples = preview.samples
    active_rows = [row for row in range(preview.height)
                   if min(samples[row * preview.width:(row + 1) * preview.width]) < 100]
    return not active_rows or active_rows[-1] - active_rows[0] <= 2


def pdf_units(raw):
    units, gaps, ocr_pages, blank_pages = [], [], [], []
    with pymupdf.open(stream=raw, filetype="pdf") as doc:
        for page in doc:
            text = clean(page.get_text(sort=True))
            number = page.number + 1
            images = page.get_image_info()
            image_area = sum(pymupdf.Rect(image["bbox"]).get_area() for image in images)
            raster_scan = bool(images) and image_area >= 0.25 * page.rect.get_area()
            unreadable = "\ufffd" in text or raster_scan or (not text and bool(page.get_drawings()))
            if not text and (not unreadable or empty_or_rule(page)):
                blank_pages.append(number)
            elif unreadable and not readable(text):
                if ocr_available():
                    recognized = clean(page.get_text(
                        textpage=page.get_textpage_ocr(language="rus+eng", dpi=200, full=True,
                                                      tessdata=str(TESSDATA)), sort=True))
                    if len(recognized) > len(text) or readable(recognized):
                        text = recognized
                    if not text:
                        gaps.append(number)
                    ocr_pages.append(number)
                else:
                    gaps.append(number)
            elif not raster_scan:
                # The text layer may flatten columns. Add detected table rows with their column labels.
                for table in page.find_tables().tables:
                    columns = [clean(name or "") for name in table.header.names]
                    rows = table.extract()
                    if not table.header.external:
                        rows = rows[1:]
                    if not rows or len(columns) < 2:
                        continue
                    table_lines = []
                    for row in rows:
                        cells = []
                        for label, value in zip(columns, row):
                            if value and value.strip():
                                cells.append(f"{label}: {clean(value)}" if label else clean(value))
                        if cells:
                            table_lines.append(" | ".join(cells))
                    if table_lines:
                        text += "\n" + "\n".join(table_lines)
            units.append((str(number), text))
    return units, {"unreadable_pages": gaps, "ocr_pages": ocr_pages, "blank_pages": blank_pages}


def document_units(raw, kind):
    if kind == ".pdf":
        return pdf_units(raw)
    if kind == ".doc":
        from .word_binary import extract_doc

        return [("", clean(extract_doc(raw)))], {}
    if kind == ".docx":
        from docx import Document

        doc = Document(BytesIO(raw))
        from docx.table import Table

        parts = []
        for block in doc.iter_inner_content():
            if isinstance(block, Table):
                parts.extend(" | ".join(cell.text for cell in row.cells) for row in block.rows)
            else:
                parts.append(block.text)
        return [("", clean("\n".join(parts)))], {}
    if kind in {".xlsx", ".xls"}:
        if kind == ".xlsx":
            import openpyxl

            book = openpyxl.load_workbook(BytesIO(raw), read_only=True, data_only=True)
            try:
                parts = [(sheet.title, spreadsheet_text(sheet.values)) for sheet in book]
            finally:
                book.close()
        else:
            import xlrd

            book = xlrd.open_workbook(file_contents=raw)
            parts = [(s.name, spreadsheet_text(s.get_rows(), cells=True)) for s in book.sheets()]
        return parts, {}
    if kind == ".pptx":
        from pptx import Presentation

        slides = Presentation(BytesIO(raw)).slides
        return [(str(n), clean("\n".join(s.text for s in slide.shapes if s.has_text_frame)))
                for n, slide in enumerate(slides, 1)], {}
    if kind in {".csv", ".txt"}:
        try:
            value = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            value = raw.decode("cp1251")
        if kind == ".csv":
            rows = csv.reader(value.splitlines(), csv.Sniffer().sniff(value[:8192]))
            value = spreadsheet_text(rows)
        return [("", clean(value))], {}
    raise ValueError(f"извлечение для формата {kind or 'без расширения'} не реализовано")


def spreadsheet_text(rows, cells=False):
    lines = []
    for row in rows:
        values = [cell.value for cell in row] if cells else row
        line = " | ".join(str(value) if value is not None else "" for value in values).strip(" |")
        if line:
            lines.append(line)
    return clean("\n".join(lines))


def chunks_for(source, units):
    chunks = []
    for location, value in units:
        # Preserve internal line breaks and avoid crossing page or sheet boundaries.
        matches = list(re.finditer(r"\S+", value))
        for start in range(0, len(matches), CHUNK_WORDS - OVERLAP_WORDS):
            end = min(start + CHUNK_WORDS, len(matches))
            chunks.append({
                "source": source["url"], "title": source["title"], "kind": source["kind"],
                "location": location, "text": value[matches[start].start():matches[end - 1].end()],
            })
            if end == len(matches):
                break
    return chunks


def extract_cached(raw, digest, kind, extraction_key):
    ext = kind.lstrip(".") or "unknown"
    path = DATA / "extracted" / f"{digest}-{ext}-{extraction_key}.json"
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        return data["units"], data["details"]
    units, details = document_units(raw, kind)
    write_json(path, {"units": units, "details": details})
    return units, details


def crawl(destination, refresh=True, notify=lambda detail: None):
    seen, visited, chunks = {}, [], []
    exclusions, documents = {}, {}
    pending = {ROOT_URL: ("Информация для поступления", "", False)}
    by_content = {}
    extraction_key = f"v{EXTRACTION_VERSION}"
    if ocr_available():
        ocr_hash = sha256()
        for language in ("rus", "eng"):
            ocr_hash.update((TESSDATA / f"{language}.traineddata").read_bytes())
        extraction_key += "-" + ocr_hash.hexdigest()[:12]
    with httpx.Client(timeout=25, follow_redirects=True, max_redirects=6,
                      verify=truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT),
                      headers={"User-Agent": "RGUK admissions coursework corpus/1.0"}) as client:
        with ThreadPoolExecutor(max_workers=5) as pool:
            while pending:
                current, pending = pending, {}
                seen.update(current)
                page_jobs = {url: pool.submit(fetch, client, url, refresh) for url in current}
                for url, (label, parent, linked_page) in current.items():
                    source = {"url": url, "parent": parent, "title": label, "kind": ".html"}
                    try:
                        raw, info = page_jobs[url].result()
                        source.update(info)
                        title, content, links = html_content(raw, info["final_url"], linked_page)
                        source["sha256"] = sha256(content.encode("utf-8")).hexdigest()
                        source["title"] = title or label
                        page_chunks = chunks_for(source, [("", content)])
                        chunks.extend(page_chunks)
                        source.update(status="indexed" if page_chunks else "empty", chunks=len(page_chunks))
                        for target, name in links:
                            if target == url:
                                continue
                            if suffix(target) in FORMATS and official(target):
                                documents.setdefault(target, (name, url))
                            elif is_section(target) and target not in seen:
                                pending.setdefault(target, (name, url, False))
                            elif not linked_page and is_linked_section(target):
                                if target not in seen:
                                    pending.setdefault(target, (name, url, True))
                            elif not is_section(target):
                                exclusions.setdefault(target, {"url": target, "label": name, "parent": url})
                    except (httpx.HTTPError, ValueError, OSError) as error:
                        source.update(status="error", error=str(error))
                    visited.append(source)
                    notify({"phase": "html", "processed": len(visited), "last": url})

            jobs = {url: pool.submit(fetch, client, url, refresh) for url in documents}
            for url, (label, parent) in documents.items():
                source = {"url": url, "parent": parent, "title": label or unquote(urlsplit(url).path.rsplit("/", 1)[-1]),
                          "kind": suffix(url)}
                try:
                    raw, info = jobs[url].result()
                    source.update(info)
                    digest = sha256(raw).hexdigest()
                    source["sha256"] = digest
                    if digest in by_content:
                        source.update(status="duplicate", duplicate_of=by_content[digest])
                    else:
                        source["kind"] = format_for(url, raw, info["mime"])
                        units, details = extract_cached(raw, digest, source["kind"], extraction_key)
                        file_chunks = chunks_for(source, units)
                        chunks.extend(file_chunks)
                        source.update(status=("partial" if details.get("unreadable_pages") else "indexed")
                                             if file_chunks else "empty",
                                      units=len(units), chunks=len(file_chunks), **details)
                        if file_chunks:
                            by_content[digest] = url
                except Exception as error:
                    # Preserve a per-file audit record even when a third-party parser rejects an attachment.
                    source.update(status="error", error=f"{type(error).__name__}: {error}")
                visited.append(source)
                notify({"phase": "documents", "processed": len(visited),
                        "total": len(seen) + len(documents), "last": url})

    for index, chunk in enumerate(chunks):
        chunk["id"] = index
    write_json(destination / "chunks.json", chunks)
    manifest = {
        "root": ROOT_URL,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "online_check": refresh,
        "statuses": dict(Counter(source["status"] for source in visited)),
        "chunks": len(chunks),
        "sources": visited,
        "out_of_scope_links": [item for url, item in exclusions.items() if url not in seen and url not in documents],
    }
    write_json(destination / "manifest.json", manifest)
    return manifest
