#!/usr/bin/env python3
"""
Resmi Gazete Takip Sistemi - Deterministik Veri Toplama ve Filtreleme Betiği.

Sıfır halüsinasyon kuralı:
- Yalnızca resmigazete.gov.tr üzerinden gerçekte çekilen başlıkları, bağlantıları
  ve belgeleri işler.
- Hiçbir yorum, tahmin veya özet üretmez; özetleme katmanı ayrı tutulur.
- Eşleşme bulunmazsa çıktıda açıkça "Bugün ilgili düzenleme bulunamadı" yazar.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import pathlib
import re
import sys
import urllib.parse
from typing import Any
from zoneinfo import ZoneInfo

import requests
import yaml
from bs4 import BeautifulSoup, Tag

try:
    from pypdf import PdfReader
except ImportError:  # pragma: no cover - optional fallback
    PdfReader = None  # type: ignore[assignment]


ALLOWED_DOMAINS = {"www.resmigazete.gov.tr", "resmigazete.gov.tr"}
NO_MATCH_MESSAGE = "Bugün ilgili düzenleme bulunamadı"


@dataclasses.dataclass(frozen=True)
class GazetteItem:
    section: str
    subsection: str
    title: str
    url: str
    file_type: str  # "HTML", "PDF", "OTHER"
    matched_keywords: tuple[str, ...] = ()
    local_file: str | None = None
    local_text_file: str | None = None


@dataclasses.dataclass(frozen=True)
class ScrapeResult:
    scan_date: str
    scan_timestamp: str
    source_url: str
    gazette_header: str
    full_pdf_url: str | None
    total_items: int
    excluded_count: int
    matched_items: tuple[GazetteItem, ...]


def turkish_normalize(text: str) -> str:
    """Türkçe harf kurallarına (İ->i, I->ı) ve inceltme işaretlerine uygun normalizasyon."""
    if not text:
        return ""
    # Unicode punctuation spaces & whitespace collapse
    normalized = re.sub(r"\s+", " ", text).strip()
    # Turkish uppercase I / İ handling before .lower()
    normalized = normalized.replace("İ", "i").replace("I", "ı")
    normalized = normalized.lower()
    # Strip combining dot above if decomposed Unicode was present
    normalized = normalized.replace("i\u0307", "i")
    # Normalize circumflex vowels for deterministic keyword matching (e.g., ilân -> ilan, resmî -> resmi)
    normalized = (
        normalized.replace("â", "a")
        .replace("î", "i")
        .replace("û", "u")
    )
    return normalized


def clean_display_text(text: str) -> str:
    """Ekranda ve raporda gösterilecek ham metni yalnızca boşluk/tire açısından temizler."""
    cleaned = re.sub(r"\s+", " ", text or "").strip()
    # Başlangıçtaki fihrist liste tirelerini (–– veya –) temizle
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
    # 1. HTTP Content-Type header charset
    if content_type_header:
        m = re.search(r"charset=([^\s;\"']+)", content_type_header, flags=re.IGNORECASE)
        if m:
            try:
                return raw.decode(m.group(1).strip(), errors="replace")
            except LookupError:
                pass

    # 2. HTML <meta ... charset=...>
    head_sample = raw[:4096].decode("ascii", errors="ignore")
    m = re.search(r"charset\s*=\s*['\"]?([a-zA-Z0-9_\-]+)", head_sample, flags=re.IGNORECASE)
    if m:
        charset = m.group(1).strip()
        try:
            return raw.decode(charset, errors="replace")
        except LookupError:
            pass

    # 3. Try UTF-8 strictly first, then Windows-1254 (Turkish Word HTML exports)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("windows-1254", errors="replace")


def fetch_page(session: requests.Session, url: str, timeout: int) -> str:
    response = session.get(url, timeout=timeout)
    response.raise_for_status()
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


def filter_items(
    items: list[GazetteItem],
    include_keywords: list[str],
    exclude_keywords: list[str],
    match_fields: list[str],
) -> tuple[list[GazetteItem], int]:
    """Deterministik anahtar kelime filtrelemesi uygular."""
    norm_excludes = [(kw, turkish_normalize(kw)) for kw in exclude_keywords if kw and kw.strip()]
    norm_includes = [(kw, turkish_normalize(kw)) for kw in include_keywords if kw and kw.strip()]

    matched: list[GazetteItem] = []
    excluded_count = 0

    for item in items:
        # Hariç tutma kontrolü başlık + alt bölüm + bölüm üzerinde uygulanır
        full_norm = turkish_normalize(f"{item.section} {item.subsection} {item.title}")
        if any(ex_norm in full_norm for _, ex_norm in norm_excludes):
            excluded_count += 1
            continue

        target_norm = build_searchable_text(item, match_fields)
        hits = tuple(orig_kw for orig_kw, inc_norm in norm_includes if inc_norm in target_norm)
        if hits:
            matched.append(dataclasses.replace(item, matched_keywords=hits))

    return matched, excluded_count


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


def extract_text_from_pdf_file(pdf_path: pathlib.Path) -> str | None:
    if PdfReader is None:
        return None
    try:
        reader = PdfReader(str(pdf_path))
        pages_text: list[str] = []
        for idx, page in enumerate(reader.pages, start=1):
            text = (page.extract_text() or "").strip()
            if text:
                pages_text.append(f"--- Sayfa {idx} ---\n{text}")
        return "\n\n".join(pages_text) if pages_text else None
    except Exception:
        return None


def download_matched_items(
    session: requests.Session,
    items: list[GazetteItem],
    downloads_dir: pathlib.Path,
    scan_date: str,
    timeout: int,
    extract_text: bool,
    project_root: pathlib.Path,
) -> list[GazetteItem]:
    if not items:
        return []

    day_dir = downloads_dir / scan_date
    day_dir.mkdir(parents=True, exist_ok=True)
    updated: list[GazetteItem] = []

    for idx, item in enumerate(items, start=1):
        filename = safe_filename_from_url(item.url, idx)
        dest_path = day_dir / filename
        text_path: pathlib.Path | None = None

        try:
            resp = session.get(item.url, timeout=timeout)
            resp.raise_for_status()
            dest_path.write_bytes(resp.content)

            if extract_text:
                if item.file_type == "HTML":
                    extracted = extract_text_from_html_bytes(
                        resp.content, resp.headers.get("Content-Type")
                    )
                    if extracted:
                        text_path = dest_path.with_suffix(".txt")
                        text_path.write_text(extracted + "\n", encoding="utf-8")
                elif item.file_type == "PDF":
                    extracted = extract_text_from_pdf_file(dest_path)
                    if extracted:
                        text_path = dest_path.with_suffix(".txt")
                        text_path.write_text(extracted + "\n", encoding="utf-8")

            rel_file = str(dest_path.relative_to(project_root)) if dest_path.is_relative_to(project_root) else str(dest_path)
            rel_txt = (
                str(text_path.relative_to(project_root))
                if text_path and text_path.is_relative_to(project_root)
                else (str(text_path) if text_path else None)
            )
            updated.append(
                dataclasses.replace(item, local_file=rel_file, local_text_file=rel_txt)
            )
        except Exception as exc:
            # İndirme başarısız olursa uydurma içerik yazma; yalnızca uyarıyı stderr'e bas
            print(f"[UYARI] Dosya indirilemedi ({item.url}): {exc}", file=sys.stderr)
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
        lines.append(f"- **Doğrulanmış Resmî Gazete Linki:** {item.url}")
        lines.append(
            f"- **Eşleşen Anahtar Kelimeler:** {', '.join(item.matched_keywords)}"
        )
        if item.local_file:
            lines.append(f"- **İndirilen Dosya:** `{item.local_file}`")
        if item.local_text_file:
            lines.append(f"- **Çıkarılan Ham Metin:** `{item.local_text_file}`")
        lines.append("")

    return "\n".join(lines)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Resmî Gazete günlük deterministik tarayıcı ve anahtar kelime filtresi."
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
        help="Eşleşen HTML/PDF dosyalarını yerel diske indirmeyi devre dışı bırakır.",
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

    base_url: str = source_cfg.get("base_url", "https://www.resmigazete.gov.tr/")
    timeout: int = int(source_cfg.get("timeout_seconds", 30))
    user_agent: str = source_cfg.get(
        "user_agent", "Mozilla/5.0 (compatible; ResmiGazeteTakip/1.0)"
    )

    tz_name: str = output_cfg.get("timezone", "Europe/Istanbul")
    tz = ZoneInfo(tz_name)
    now = dt.datetime.now(tz)

    if args.date:
        # Tarih biçimini deterministik olarak doğrula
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

    html = fetch_page(session, target_url, timeout=timeout)
    gazette_header, full_pdf_url, all_items = parse_gazette_page(html, target_url)

    matched_items, excluded_count = filter_items(
        all_items,
        include_keywords=include_keywords,
        exclude_keywords=exclude_keywords,
        match_fields=match_fields,
    )

    if should_download and matched_items:
        matched_items = download_matched_items(
            session=session,
            items=matched_items,
            downloads_dir=downloads_dir,
            scan_date=scan_date,
            timeout=timeout,
            extract_text=extract_text,
            project_root=project_root,
        )

    result = ScrapeResult(
        scan_date=scan_date,
        scan_timestamp=now.strftime("%Y-%m-%d %H:%M:%S %Z"),
        source_url=target_url,
        gazette_header=gazette_header,
        full_pdf_url=full_pdf_url,
        total_items=len(all_items),
        excluded_count=excluded_count,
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
