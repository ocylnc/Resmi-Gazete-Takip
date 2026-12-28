#!/usr/bin/env python3
"""
Resmi Gazete Takip Sistemi - Deterministik Veri Toplama, PDF/OCR İçerik Tarama ve Filtreleme Betiği.

Sıfır halüsinasyon kuralı:
- Yalnızca resmigazete.gov.tr üzerinden gerçekte çekilen başlıkları, bağlantıları
  ve belgeleri (HTML, metin PDF ve taranmış görsel PDF'lerde OCR metni) işler.
- Hiçbir yorum, tahmin veya özet üretmez; özetleme katmanı ayrı tutulur.
- Eşleşme bulunmazsa çıktıda açıkça "Bugün ilgili düzenleme bulunamadı" yazar.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import io
import pathlib
import re
import shutil
import sys
import tempfile
import time
import urllib.parse
from typing import Any
from zoneinfo import ZoneInfo

import requests
import yaml
from bs4 import BeautifulSoup, Tag

try:
    from pypdf import PdfReader
except ImportError:  # pragma: no cover
    PdfReader = None  # type: ignore[assignment]

try:
    import pypdfium2 as pdfium
except ImportError:  # pragma: no cover
    pdfium = None  # type: ignore[assignment]

try:
    import pytesseract
except ImportError:  # pragma: no cover
    pytesseract = None  # type: ignore[assignment]

try:  # Optional macOS native Vision OCR fallback when tesseract binary is absent
    import Quartz  # type: ignore[import-not-found]
    import Vision  # type: ignore[import-not-found]
    from Foundation import NSURL  # type: ignore[import-not-found]

    HAS_MACOS_VISION = True
except Exception:  # pragma: no cover
    HAS_MACOS_VISION = False


ALLOWED_DOMAINS = {"www.resmigazete.gov.tr", "resmigazete.gov.tr"}
NO_MATCH_MESSAGE = "Bugün ilgili düzenleme bulunamadı"
_OCR_WARNED = False


@dataclasses.dataclass(frozen=True)
class GazetteItem:
    section: str
    subsection: str
    title: str
    url: str
    file_type: str  # "HTML", "PDF", "OTHER"
    title_keywords: tuple[str, ...] = ()
    content_keywords: tuple[str, ...] = ()
    match_source: str = ""
    matched_snippets: tuple[str, ...] = ()
    local_file: str | None = None
    local_text_file: str | None = None

    @property
    def matched_keywords(self) -> tuple[str, ...]:
        seen: list[str] = []
        for kw in (*self.title_keywords, *self.content_keywords):
            if kw not in seen:
                seen.append(kw)
        return tuple(seen)


@dataclasses.dataclass(frozen=True)
class DocumentExtraction:
    pages: tuple[tuple[int, str], ...]  # (1-based page_no, raw text)
    used_ocr: bool
    ocr_engine: str | None = None

    @property
    def full_text(self) -> str:
        parts: list[str] = []
        for page_no, text in self.pages:
            if not text:
                continue
            if len(self.pages) > 1 or page_no > 0:
                parts.append(f"--- Sayfa {page_no} ---\n{text}")
            else:
                parts.append(text)
        return "\n\n".join(parts)


@dataclasses.dataclass(frozen=True)
class ScrapeResult:
    scan_date: str
    scan_timestamp: str
    source_url: str
    gazette_header: str
    full_pdf_url: str | None
    total_items: int
    excluded_count: int
    content_scanned_count: int
    ocr_scanned_count: int
    matched_items: tuple[GazetteItem, ...]


def turkish_normalize(text: str) -> str:
    """Türkçe harf kurallarına (İ->i, I->ı) ve inceltme işaretlerine uygun normalizasyon."""
    if not text:
        return ""
    normalized = re.sub(r"\s+", " ", text).strip()
    normalized = normalized.replace("İ", "i").replace("I", "ı")
    normalized = normalized.lower()
    normalized = normalized.replace("i\u0307", "i")
    normalized = (
        normalized.replace("â", "a")
        .replace("î", "i")
        .replace("û", "u")
    )
    return normalized


def ocr_fold(text: str) -> str:
    """OCR çıktılarındaki Türkçe nokta/çengel kayıplarını (ş->s, ı->i, ğ->g vb.) tolere eden normalizasyon."""
    base = turkish_normalize(text)
    return (
        base.replace("ç", "c")
        .replace("ğ", "g")
        .replace("ı", "i")
        .replace("ö", "o")
        .replace("ş", "s")
        .replace("ü", "u")
    )


def clean_display_text(text: str) -> str:
    """Ekranda ve raporda gösterilecek ham metni yalnızca boşluk/tire açısından temizler."""
    cleaned = re.sub(r"\s+", " ", text or "").strip()
    cleaned = re.sub(r"^[–—\-]+\s*", "", cleaned).strip()
    return cleaned


def load_config(config_path: pathlib.Path) -> dict[str, Any]:
    if not config_path.is_file():
        raise FileNotFoundError(f"Yapılandırma dosyası bulunamadı: {config_path}")
    with config_path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ValueError("config.yaml geçerli bir YAML sözlüğü olmalıdır.")
    return data


def is_verified_rg_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    return parsed.scheme in {"http", "https"} and parsed.netloc.lower() in ALLOWED_DOMAINS


def detect_file_type(url: str) -> str:
    path = urllib.parse.urlparse(url).path.lower()
    if path.endswith(".pdf"):
        return "PDF"
    if path.endswith((".htm", ".html")):
        return "HTML"
    return "OTHER"


def decode_html_bytes(raw: bytes, content_type_header: str | None = None) -> str:
    """Resmi Gazete HTML belgelerindeki UTF-8 / Windows-1254 kodlamasını güvenilir biçimde çözer."""
    if content_type_header:
        m = re.search(r"charset=([^\s;\"']+)", content_type_header, flags=re.IGNORECASE)
        if m:
            try:
                return raw.decode(m.group(1).strip(), errors="replace")
            except LookupError:
                pass

    head_sample = raw[:4096].decode("ascii", errors="ignore")
    m = re.search(r"charset\s*=\s*['\"]?([a-zA-Z0-9_\-]+)", head_sample, flags=re.IGNORECASE)
    if m:
        charset = m.group(1).strip()
        try:
            return raw.decode(charset, errors="replace")
        except LookupError:
            pass

    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("windows-1254", errors="replace")


def http_get_with_retry(
    session: requests.Session,
    url: str,
    timeout: int,
    max_retries: int = 4,
    backoff_seconds: float = 5.0,
) -> requests.Response:
    """Geçici zaman aşımı / bağlantı hatalarında üstel bekleme ile tekrar dener."""
    last_exc: Exception | None = None
    retryable_statuses = {429, 500, 502, 503, 504}
    req_timeout = (min(15, timeout), max(timeout, 60))

    for attempt in range(1, max(1, max_retries) + 1):
        try:
            response = session.get(url, timeout=req_timeout)
            if response.status_code in retryable_statuses and attempt < max_retries:
                wait = backoff_seconds * (2 ** (attempt - 1))
                print(
                    f"[UYARI] HTTP {response.status_code} ({url}) — "
                    f"{wait:.0f}s sonra tekrar denenecek ({attempt}/{max_retries})",
                    file=sys.stderr,
                )
                time.sleep(wait)
                continue
            response.raise_for_status()
            return response
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
            last_exc = exc
            if attempt >= max_retries:
                raise
            wait = backoff_seconds * (2 ** (attempt - 1))
            print(
                f"[UYARI] Bağlantı/zaman aşımı ({url}): {exc} — "
                f"{wait:.0f}s sonra tekrar denenecek ({attempt}/{max_retries})",
                file=sys.stderr,
            )
            time.sleep(wait)

    if last_exc is not None:
        raise last_exc
    raise RuntimeError(f"İstek başarısız oldu: {url}")


def fetch_page(
    session: requests.Session,
    url: str,
    timeout: int,
    max_retries: int = 4,
) -> str:
    response = http_get_with_retry(session, url, timeout=timeout, max_retries=max_retries)
    return decode_html_bytes(response.content, response.headers.get("Content-Type"))


def parse_gazette_page(html: str, page_url: str) -> tuple[str, str | None, list[GazetteItem]]:
    """Resmi Gazete ana sayfasını veya fihrist sayfasını ayrıştırır."""
    soup = BeautifulSoup(html, "html.parser")

    header_el = soup.find(id="spanGazeteTarih")
    gazette_header = (
        re.sub(r"\s+", " ", header_el.get_text(" ", strip=True)).strip()
        if header_el
        else "Resmî Gazete Başlık Bilgisi Bulunamadı"
    )

    full_pdf_url: str | None = None
    pdf_btn = soup.find(id="btnPdfGoruntule")
    if isinstance(pdf_btn, Tag) and pdf_btn.get("href"):
        candidate_pdf = urllib.parse.urljoin(page_url, str(pdf_btn["href"]).strip())
        if is_verified_rg_url(candidate_pdf):
            full_pdf_url = candidate_pdf

    content_root = soup.find(id="html-content")
    if not isinstance(content_root, Tag):
        raise RuntimeError(
            "Sayfada beklenen '#html-content' fihrist kapsayıcısı bulunamadı. "
            "Resmî Gazete sayfa yapısı değişmiş veya erişim engellenmiş olabilir."
        )

    items: list[GazetteItem] = []
    seen_urls: set[str] = set()
    current_section = "GENEL"
    current_subsection = ""

    for child in content_root.descendants:
        if not isinstance(child, Tag):
            continue
        classes = child.get("class") or []

        if "html-title" in classes:
            current_section = clean_display_text(child.get_text(" ", strip=True)) or "GENEL"
            current_subsection = ""
            continue

        if "html-subtitle" in classes:
            current_subsection = clean_display_text(child.get_text(" ", strip=True))
            continue

        if "fihrist-item" in classes:
            link = child.find("a", href=True)
            if not isinstance(link, Tag):
                continue
            raw_href = str(link["href"]).strip()
            abs_url = urllib.parse.urljoin(page_url, raw_href)
            if not is_verified_rg_url(abs_url):
                continue
            if abs_url in seen_urls:
                continue
            seen_urls.add(abs_url)

            title = clean_display_text(link.get_text(" ", strip=True))
            if not title:
                continue

            items.append(
                GazetteItem(
                    section=current_section,
                    subsection=current_subsection,
                    title=title,
                    url=abs_url,
                    file_type=detect_file_type(abs_url),
                )
            )

    return gazette_header, full_pdf_url, items


def build_searchable_text(item: GazetteItem, match_fields: list[str]) -> str:
    parts: list[str] = []
    for field in match_fields:
        if field == "title":
            parts.append(item.title)
        elif field == "subsection":
            parts.append(item.subsection)
        elif field == "section":
            parts.append(item.section)
    return turkish_normalize(" ".join(p for p in parts if p))


def safe_filename_from_url(url: str, index: int) -> str:
    parsed = urllib.parse.urlparse(url)
    name = pathlib.Path(parsed.path).name
    name = re.sub(r"[^a-zA-Z0-9._\-]", "_", name)
    if not name or name in {".", ".."}:
        name = f"belge_{index:03d}"
    return name


def extract_text_from_html_bytes(raw: bytes, content_type: str | None) -> str:
    html_text = decode_html_bytes(raw, content_type)
    soup = BeautifulSoup(html_text, "html.parser")
    for tag in soup(["script", "style", "xml"]):
        tag.decompose()
    lines = [re.sub(r"\s+", " ", line).strip() for line in soup.get_text("\n").splitlines()]
    non_empty = [line for line in lines if line]
    return "\n".join(non_empty)


def ocr_pil_image_with_macos_vision(pil_image: Any) -> str:
    """macOS üzerinde Tesseract kurulu olmadığında yerleşik Apple Vision OCR kullanır."""
    with tempfile.NamedTemporaryFile(suffix=".png", delete=True) as tmp:
        pil_image.save(tmp.name, format="PNG")
        img_url = NSURL.fileURLWithPath_(tmp.name)
        request = Vision.VNRecognizeTextRequest.alloc().init()
        request.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
        request.setUsesLanguageCorrection_(True)
        try:
            request.setRecognitionLanguages_(["tr-TR", "en-US"])
        except Exception:
            pass
        handler = Vision.VNImageRequestHandler.alloc().initWithURL_options_(img_url, None)
        ok, err = handler.performRequests_error_([request], None)
        if not ok:
            raise RuntimeError(f"macOS Vision OCR hatası: {err}")
        lines: list[str] = []
        for obs in request.results() or []:
            candidates = obs.topCandidates_(1)
            if candidates:
                lines.append(str(candidates[0].string()))
        return "\n".join(lines).strip()


def ocr_pil_image(pil_image: Any, ocr_lang: str) -> tuple[str, str | None]:
    """PIL görüntüsünden metin okur. Öncelik Tesseract (Linux/CI), yedek macOS Vision."""
    global _OCR_WARNED

    if pytesseract is not None and shutil.which("tesseract"):
        try:
            text = pytesseract.image_to_string(pil_image, lang=ocr_lang)
            return text.strip(), f"tesseract:{ocr_lang}"
        except pytesseract.TesseractError:
            # 'tur' dil paketi yüklü değilse İngilizce/varsayılan modele düş
            if ocr_lang != "eng":
                try:
                    text = pytesseract.image_to_string(pil_image, lang="eng")
                    return text.strip(), "tesseract:eng"
                except Exception as exc:
                    print(f"[UYARI] Tesseract OCR başarısız: {exc}", file=sys.stderr)
                    return "", None

    if sys.platform == "darwin" and HAS_MACOS_VISION:
        try:
            return ocr_pil_image_with_macos_vision(pil_image), "macos-vision:tr-TR"
        except Exception as exc:
            print(f"[UYARI] macOS Vision OCR başarısız: {exc}", file=sys.stderr)
            return "", None

    if not _OCR_WARNED:
        _OCR_WARNED = True
        print(
            "[UYARI] Taranmış PDF için OCR motoru bulunamadı (tesseract kurulu değil). "
            "Yalnızca metin katmanı olan PDF'ler taranacak.",
            file=sys.stderr,
        )
    return "", None


def extract_document_content(
    raw: bytes,
    file_type: str,
    content_type: str | None,
    max_pdf_pages: int,
    enable_ocr: bool,
    ocr_lang: str,
    ocr_dpi: int,
    min_text_chars_per_page: int,
) -> DocumentExtraction:
    """HTML veya PDF belgeden ham metni çıkarır; taranmış PDF sayfalarında OCR uygular."""
    if file_type == "HTML":
        text = extract_text_from_html_bytes(raw, content_type)
        return DocumentExtraction(pages=((1, text),) if text else (), used_ocr=False)

    if file_type != "PDF" or PdfReader is None:
        return DocumentExtraction(pages=(), used_ocr=False)

    reader = PdfReader(io.BytesIO(raw))
    total_pages = len(reader.pages)
    limit = total_pages if max_pdf_pages <= 0 else min(total_pages, max_pdf_pages)

    pdfium_doc = None
    used_ocr = False
    ocr_engine: str | None = None
    pages: list[tuple[int, str]] = []

    try:
        for page_idx in range(limit):
            raw_text = (reader.pages[page_idx].extract_text() or "").strip()
            clean_len = len(re.sub(r"\s+", " ", raw_text))
            page_text = raw_text

            if enable_ocr and clean_len < min_text_chars_per_page and pdfium is not None:
                if pdfium_doc is None:
                    pdfium_doc = pdfium.PdfDocument(raw)
                page_obj = pdfium_doc[page_idx]
                scale = max(ocr_dpi, 72) / 72.0
                bitmap = page_obj.render(scale=scale)
                pil_img = bitmap.to_pil()
                ocr_text, engine = ocr_pil_image(pil_img, ocr_lang=ocr_lang)
                if ocr_text and len(ocr_text) > clean_len:
                    page_text = ocr_text
                    used_ocr = True
                    ocr_engine = engine

            if page_text:
                pages.append((page_idx + 1, page_text))
    finally:
        if pdfium_doc is not None:
            try:
                pdfium_doc.close()
            except Exception:
                pass

    return DocumentExtraction(
        pages=tuple(pages),
        used_ocr=used_ocr,
        ocr_engine=ocr_engine,
    )


def find_keyword_hits_and_snippets(
    extraction: DocumentExtraction,
    norm_keywords: list[tuple[str, str, str]],
    max_snippets: int = 2,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Belge sayfalarında anahtar kelimeleri arar ve doğrulanmış birebir kesitler döndürür."""
    found_keywords: list[str] = []
    snippets: list[str] = []

    for page_no, raw_text in extraction.pages:
        collapsed = re.sub(r"\s+", " ", raw_text).strip()
        if not collapsed:
            continue
        norm_page = ocr_fold(collapsed) if extraction.used_ocr else turkish_normalize(collapsed)
        if not norm_page:
            continue

        for orig_kw, norm_kw, folded_kw in norm_keywords:
            needle = folded_kw if extraction.used_ocr else norm_kw
            pos = norm_page.find(needle)
            if pos == -1:
                continue
            if orig_kw not in found_keywords:
                found_keywords.append(orig_kw)
            if len(snippets) < max_snippets:
                # Eşleşen kelimenin çevresinden birebir alıntı (sıfır halüsinasyon)
                start = max(0, pos - 90)
                end = min(len(collapsed), pos + len(needle) + 130)
                excerpt = collapsed[start:end].strip()
                prefix = "..." if start > 0 else ""
                suffix = "..." if end < len(collapsed) else ""
                snippet = f"Sayfa {page_no}: \"{prefix}{excerpt}{suffix}\""
                if snippet not in snippets:
                    snippets.append(snippet)

    return tuple(found_keywords), tuple(snippets)


def should_scan_section(section: str, allowed_sections: list[str]) -> bool:
    if not allowed_sections:
        return True
    norm_section = turkish_normalize(section)
    return any(turkish_normalize(s) == norm_section for s in allowed_sections if s and s.strip())


def scan_and_filter_items(
    session: requests.Session,
    items: list[GazetteItem],
    include_keywords: list[str],
    exclude_keywords: list[str],
    match_fields: list[str],
    content_cfg: dict[str, Any],
    timeout: int,
    no_content_scan: bool,
    max_retries: int = 4,
) -> tuple[list[GazetteItem], int, int, int, dict[str, tuple[bytes, str | None]], dict[str, DocumentExtraction]]:
    """Fihrist + belge içi (HTML/PDF/OCR) deterministik tarama ve filtreleme."""
    norm_excludes = [(kw, turkish_normalize(kw)) for kw in exclude_keywords if kw and kw.strip()]
    norm_includes = [(kw, turkish_normalize(kw)) for kw in include_keywords if kw and kw.strip()]

    content_enabled = bool(content_cfg.get("enabled", True)) and not no_content_scan
    allowed_sections = list(content_cfg.get("sections", ["YARGI BÖLÜMÜ", "YÜRÜTME VE İDARE BÖLÜMÜ"]))
    max_pdf_pages = int(content_cfg.get("max_pdf_pages", 5))
    enable_ocr = bool(content_cfg.get("enable_ocr", True))
    ocr_lang = str(content_cfg.get("ocr_lang", "tur"))
    ocr_dpi = int(content_cfg.get("ocr_dpi", 180))
    min_text_chars = int(content_cfg.get("min_text_chars_per_page", 250))

    raw_content_kws = list(content_cfg.get("content_keywords") or [])
    effective_content_kws = raw_content_kws if raw_content_kws else include_keywords
    norm_content_kws = [
        (kw, turkish_normalize(kw), ocr_fold(kw))
        for kw in effective_content_kws
        if kw and kw.strip()
    ]

    matched: list[GazetteItem] = []
    excluded_count = 0
    content_scanned_count = 0
    ocr_scanned_count = 0
    bytes_cache: dict[str, tuple[bytes, str | None]] = {}
    extraction_cache: dict[str, DocumentExtraction] = {}

    for item in items:
        # 1. Hariç tutma kontrolü yalnızca fihrist başlık/bölüm düzeyinde uygulanır
        full_header_norm = turkish_normalize(f"{item.section} {item.subsection} {item.title}")
        if any(ex_norm in full_header_norm for _, ex_norm in norm_excludes):
            excluded_count += 1
            continue

        # 2. Fihrist (başlık / alt bölüm) eşleştirmesi
        target_norm = build_searchable_text(item, match_fields)
        title_hits = tuple(
            orig_kw for orig_kw, inc_norm in norm_includes if inc_norm in target_norm
        )

        # 3. Belge içi (HTML / PDF / OCR) tarama
        content_hits: tuple[str, ...] = ()
        snippets: tuple[str, ...] = ()
        used_ocr = False

        can_scan_body = (
            content_enabled
            and item.file_type in {"HTML", "PDF"}
            and should_scan_section(item.section, allowed_sections)
        )

        if can_scan_body:
            try:
                resp = http_get_with_retry(
                    session, item.url, timeout=timeout, max_retries=max_retries
                )
                ctype = resp.headers.get("Content-Type")
                bytes_cache[item.url] = (resp.content, ctype)

                extraction = extract_document_content(
                    raw=resp.content,
                    file_type=item.file_type,
                    content_type=ctype,
                    max_pdf_pages=max_pdf_pages,
                    enable_ocr=enable_ocr,
                    ocr_lang=ocr_lang,
                    ocr_dpi=ocr_dpi,
                    min_text_chars_per_page=min_text_chars,
                )
                extraction_cache[item.url] = extraction
                content_scanned_count += 1
                if extraction.used_ocr:
                    ocr_scanned_count += 1
                    used_ocr = True

                content_hits, snippets = find_keyword_hits_and_snippets(
                    extraction, norm_content_kws
                )
            except Exception as exc:
                print(f"[UYARI] Belge içeriği taranamadı ({item.url}): {exc}", file=sys.stderr)

        if not title_hits and not content_hits:
            continue

        body_label = "Belge İçi (OCR)" if used_ocr else "Belge İçi (Metin)"
        if title_hits and content_hits:
            source_label = f"Başlık + {body_label}"
        elif title_hits:
            source_label = "Başlık"
        else:
            source_label = body_label

        matched.append(
            dataclasses.replace(
                item,
                title_keywords=title_hits,
                content_keywords=content_hits,
                match_source=source_label,
                matched_snippets=snippets,
            )
        )

    return (
        matched,
        excluded_count,
        content_scanned_count,
        ocr_scanned_count,
        bytes_cache,
        extraction_cache,
    )


def save_matched_items(
    session: requests.Session,
    items: list[GazetteItem],
    downloads_dir: pathlib.Path,
    scan_date: str,
    timeout: int,
    extract_text: bool,
    project_root: pathlib.Path,
    bytes_cache: dict[str, tuple[bytes, str | None]],
    extraction_cache: dict[str, DocumentExtraction],
    content_cfg: dict[str, Any],
    max_retries: int = 4,
) -> list[GazetteItem]:
    if not items:
        return []

    day_dir = downloads_dir / scan_date
    day_dir.mkdir(parents=True, exist_ok=True)
    updated: list[GazetteItem] = []

    enable_ocr = bool(content_cfg.get("enable_ocr", True))
    ocr_lang = str(content_cfg.get("ocr_lang", "tur"))
    ocr_dpi = int(content_cfg.get("ocr_dpi", 180))
    min_text_chars = int(content_cfg.get("min_text_chars_per_page", 250))

    for idx, item in enumerate(items, start=1):
        filename = safe_filename_from_url(item.url, idx)
        dest_path = day_dir / filename
        text_path: pathlib.Path | None = None

        try:
            if item.url in bytes_cache:
                raw_bytes, ctype = bytes_cache[item.url]
            else:
                resp = http_get_with_retry(
                    session, item.url, timeout=timeout, max_retries=max_retries
                )
                raw_bytes, ctype = resp.content, resp.headers.get("Content-Type")

            dest_path.write_bytes(raw_bytes)

            if extract_text:
                extraction = extraction_cache.get(item.url)
                if extraction is None:
                    extraction = extract_document_content(
                        raw=raw_bytes,
                        file_type=item.file_type,
                        content_type=ctype,
                        max_pdf_pages=int(content_cfg.get("max_pdf_pages", 5)),
                        enable_ocr=enable_ocr,
                        ocr_lang=ocr_lang,
                        ocr_dpi=ocr_dpi,
                        min_text_chars_per_page=min_text_chars,
                    )
                extracted_text = extraction.full_text.strip()
                if extracted_text:
                    text_path = dest_path.with_suffix(".txt")
                    text_path.write_text(extracted_text + "\n", encoding="utf-8")

            rel_file = (
                str(dest_path.relative_to(project_root))
                if dest_path.is_relative_to(project_root)
                else str(dest_path)
            )
            rel_txt = (
                str(text_path.relative_to(project_root))
                if text_path and text_path.is_relative_to(project_root)
                else (str(text_path) if text_path else None)
            )
            updated.append(
                dataclasses.replace(item, local_file=rel_file, local_text_file=rel_txt)
            )
        except Exception as exc:
            print(f"[UYARI] Dosya kaydedilemedi ({item.url}): {exc}", file=sys.stderr)
            updated.append(item)

    return updated


def render_markdown_report(result: ScrapeResult) -> str:
    lines: list[str] = [
        f"# Resmî Gazete Tarama Raporu — {result.scan_date}",
        "",
        f"- **Gazete Bilgisi:** {result.gazette_header}",
        f"- **Tarama Zamanı:** {result.scan_timestamp}",
        f"- **Kaynak URL:** {result.source_url}",
    ]
    if result.full_pdf_url:
        lines.append(f"- **Tam Sayı PDF:** {result.full_pdf_url}")
    lines.extend(
        [
            f"- **Taranan Toplam Başlık:** {result.total_items}",
            f"- **Hariç Tutulan Başlık:** {result.excluded_count}",
            f"- **İçeriği Taranan Belge:** {result.content_scanned_count} (OCR uygulanan PDF: {result.ocr_scanned_count})",
            f"- **Eşleşen Kayıt Sayısı:** {len(result.matched_items)}",
            "",
            "---",
            "",
        ]
    )

    if not result.matched_items:
        lines.append(NO_MATCH_MESSAGE)
        lines.append("")
        return "\n".join(lines)

    lines.append("## Eşleşen Düzenlemeler")
    lines.append("")

    for idx, item in enumerate(result.matched_items, start=1):
        lines.append(f"### {idx}. {item.title}")
        lines.append("")
        lines.append(f"- **Bölüm:** {item.section}")
        if item.subsection:
            lines.append(f"- **Alt Bölüm:** {item.subsection}")
        lines.append(f"- **Belge Türü:** {item.file_type}")
        if item.match_source:
            lines.append(f"- **Eşleşme Kaynağı:** {item.match_source}")
        lines.append(f"- **Doğrulanmış Resmî Gazete Linki:** {item.url}")
        if item.title_keywords:
            lines.append(
                f"- **Başlıkta Eşleşen Kelimeler:** {', '.join(item.title_keywords)}"
            )
        if item.content_keywords:
            lines.append(
                f"- **Belge İçinde Eşleşen Kelimeler:** {', '.join(item.content_keywords)}"
            )
        if item.matched_snippets:
            lines.append("- **Belge İçi Doğrulanmış Kesitler:**")
            for snippet in item.matched_snippets:
                lines.append(f"  - {snippet}")
        if item.local_file:
            lines.append(f"- **İndirilen Dosya:** `{item.local_file}`")
        if item.local_text_file:
            lines.append(f"- **Çıkarılan Ham Metin:** `{item.local_text_file}`")
        lines.append("")

    return "\n".join(lines)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Resmî Gazete günlük deterministik başlık + PDF/OCR tarayıcısı."
    )
    parser.add_argument(
        "--config",
        type=pathlib.Path,
        default=pathlib.Path(__file__).resolve().parent / "config.yaml",
        help="Yapılandırma YAML dosyası yolu (varsayılan: config.yaml).",
    )
    parser.add_argument(
        "--date",
        type=str,
        default=None,
        help="İsteğe bağlı tarih (YYYY-MM-DD). Verilmezse bugünün ana sayfası taranır.",
    )
    parser.add_argument(
        "--no-download",
        action="store_true",
        help="Eşleşen HTML/PDF dosyalarını yerel diske kaydetmeyi devre dışı bırakır.",
    )
    parser.add_argument(
        "--no-content-scan",
        action="store_true",
        help="Belge içi (HTML/PDF/OCR) taramayı devre dışı bırakır; yalnızca başlıkları tarar.",
    )
    parser.add_argument(
        "--output",
        type=pathlib.Path,
        default=None,
        help="Rapor çıktısı için özel dosya yolu (varsayılan: reports/YYYY-MM-DD.md).",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    project_root = pathlib.Path(__file__).resolve().parent
    config = load_config(args.config)

    source_cfg = config.get("source", {})
    output_cfg = config.get("output", {})
    filter_cfg = config.get("filtering", {})
    content_cfg = config.get("content_scan", {})

    base_url: str = source_cfg.get("base_url", "https://www.resmigazete.gov.tr/")
    timeout: int = int(source_cfg.get("timeout_seconds", 60))
    max_retries: int = int(source_cfg.get("max_retries", 4))
    user_agent: str = source_cfg.get(
        "user_agent", "Mozilla/5.0 (compatible; ResmiGazeteTakip/2.0)"
    )

    tz_name: str = output_cfg.get("timezone", "Europe/Istanbul")
    tz = ZoneInfo(tz_name)
    now = dt.datetime.now(tz)

    if args.date:
        try:
            dt.date.fromisoformat(args.date)
        except ValueError as exc:
            raise ValueError("--date parametresi YYYY-MM-DD biçiminde olmalıdır.") from exc
        scan_date = args.date
        target_url = urllib.parse.urljoin(base_url, f"fihrist?tarih={scan_date}")
    else:
        scan_date = now.strftime("%Y-%m-%d")
        target_url = base_url

    reports_dir = project_root / output_cfg.get("reports_dir", "reports")
    downloads_dir = project_root / output_cfg.get("downloads_dir", "downloads")
    should_download = bool(output_cfg.get("download_matched_files", True)) and not args.no_download
    extract_text = bool(output_cfg.get("extract_text_files", True))

    include_keywords = list(filter_cfg.get("include_keywords", []))
    exclude_keywords = list(filter_cfg.get("exclude_keywords", []))
    match_fields = list(filter_cfg.get("match_fields", ["title", "subsection"]))

    session = requests.Session()
    session.headers.update({"User-Agent": user_agent})

    html = fetch_page(session, target_url, timeout=timeout, max_retries=max_retries)
    gazette_header, full_pdf_url, all_items = parse_gazette_page(html, target_url)

    (
        matched_items,
        excluded_count,
        content_scanned_count,
        ocr_scanned_count,
        bytes_cache,
        extraction_cache,
    ) = scan_and_filter_items(
        session=session,
        items=all_items,
        include_keywords=include_keywords,
        exclude_keywords=exclude_keywords,
        match_fields=match_fields,
        content_cfg=content_cfg,
        timeout=timeout,
        no_content_scan=args.no_content_scan,
        max_retries=max_retries,
    )

    if should_download and matched_items:
        matched_items = save_matched_items(
            session=session,
            items=matched_items,
            downloads_dir=downloads_dir,
            scan_date=scan_date,
            timeout=timeout,
            extract_text=extract_text,
            project_root=project_root,
            bytes_cache=bytes_cache,
            extraction_cache=extraction_cache,
            content_cfg=content_cfg,
            max_retries=max_retries,
        )

    result = ScrapeResult(
        scan_date=scan_date,
        scan_timestamp=now.strftime("%Y-%m-%d %H:%M:%S %Z"),
        source_url=target_url,
        gazette_header=gazette_header,
        full_pdf_url=full_pdf_url,
        total_items=len(all_items),
        excluded_count=excluded_count,
        content_scanned_count=content_scanned_count,
        ocr_scanned_count=ocr_scanned_count,
        matched_items=tuple(matched_items),
    )

    report_md = render_markdown_report(result)

    report_path = args.output if args.output else (reports_dir / f"{scan_date}.md")
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(report_md, encoding="utf-8")

    print(report_md)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"[HATA] Resmî Gazete taraması başarısız oldu: {exc}", file=sys.stderr)
        raise SystemExit(1)
