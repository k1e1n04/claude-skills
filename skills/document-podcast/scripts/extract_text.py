#!/usr/bin/env python3
"""資料ファイルからテキストを抽出する。

対応形式:
  - PDF (.pdf): PDFKit。テキスト層がほとんど無ければ Vision OCR に自動で切り替える
  - 画像 (.png .jpg .jpeg .heic .heif .tif .tiff .bmp .gif .webp): Vision OCR
  - テキスト (.txt .md .rst .csv .tsv .json .yaml .yml .xml .log .tex .srt .vtt など)
  - Word / RTF / WebArchive (.doc .docx .odt .rtf .rtfd .webarchive): macOS textutil
  - HTML (.html .htm): Python の HTML パーサー（charset 指定を尊重）
  - PowerPoint (.pptx): zip 内の XML から抽出
  - EPUB (.epub): zip 内の XHTML から抽出
  - 上記以外でもテキストとして読めるファイルはプレーンテキストとして扱う

使い方:
  python3 extract_text.py <input> [-o output.txt] [--ocr | --no-ocr]
"""

from __future__ import annotations

import argparse
import codecs
import posixpath
import re
import subprocess
import sys
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent

IMAGE_SUFFIXES = {
    ".png",
    ".jpg",
    ".jpeg",
    ".heic",
    ".heif",
    ".tif",
    ".tiff",
    ".bmp",
    ".gif",
    ".webp",
}

TEXTUTIL_SUFFIXES = {
    ".doc",
    ".docx",
    ".odt",
    ".rtf",
    ".rtfd",
    ".webarchive",
}

HTML_SUFFIXES = {".html", ".htm"}

TEXT_SUFFIXES = {
    ".txt",
    ".text",
    ".md",
    ".markdown",
    ".rst",
    ".csv",
    ".tsv",
    ".json",
    ".jsonl",
    ".yaml",
    ".yml",
    ".xml",
    ".log",
    ".ini",
    ".cfg",
    ".conf",
    ".toml",
    ".tex",
    ".srt",
    ".vtt",
    ".adoc",
    ".org",
}

SUPPORTED_SUMMARY = (
    "PDF (.pdf)、画像 (png/jpg/heic/tiff など)、"
    "テキスト/Markdown/CSV/JSON、Word (.doc/.docx/.odt)、RTF、HTML、PowerPoint (.pptx)、EPUB"
)


class ExtractError(Exception):
    """ユーザーに見せてよいエラー。空文字なら外部コマンドが詳細を出力済み。"""


@dataclass
class Extraction:
    kind: str
    blocks: list[tuple[str, str]]
    method: str
    extra_fields: dict[str, str] = field(default_factory=dict)
    extra_summary: str = ""

    @property
    def total_chars(self) -> int:
        return sum(len(text) for _, text in self.blocks)


def decode_bytes(data: bytes) -> str:
    if data.startswith(codecs.BOM_UTF8):
        return data.decode("utf-8-sig", errors="replace")
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16", errors="replace")
    for encoding in ("utf-8", "cp932", "euc_jp"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def decode_html(data: bytes) -> str:
    """HTML の charset 指定を尊重してデコードする。"""
    if data.startswith((codecs.BOM_UTF8, codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return decode_bytes(data)
    match = re.search(rb"charset\s*=\s*[\"']?\s*([A-Za-z0-9._-]+)", data[:4096], re.IGNORECASE)
    if match:
        declared = match.group(1).decode("ascii", errors="ignore").lower()
        aliases = {"shift_jis": "cp932", "shift-jis": "cp932", "sjis": "cp932", "x-sjis": "cp932"}
        declared = aliases.get(declared, declared)
        try:
            return data.decode(declared)
        except (LookupError, UnicodeDecodeError):
            pass
    return decode_bytes(data)


def normalize_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\x0c", "\n").replace("\x00", "").replace("\ufffc", "")
    text = text.replace("\u00a0", " ")
    lines = [re.sub(r"[ \t]+$", "", line) for line in text.split("\n")]
    result: list[str] = []
    blank_run = 0
    for line in lines:
        if line.strip():
            blank_run = 0
            result.append(line)
        else:
            blank_run += 1
            if blank_run <= 2:
                result.append("")
    return "\n".join(result).strip()


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


class _HTMLTextExtractor(HTMLParser):
    SKIP_TAGS = {"script", "style", "noscript", "head", "title", "svg"}
    BLOCK_TAGS = {
        "p",
        "div",
        "br",
        "li",
        "tr",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "section",
        "article",
        "blockquote",
        "pre",
        "table",
        "ul",
        "ol",
        "hr",
        "dt",
        "dd",
        "figcaption",
        "header",
        "footer",
        "main",
        "aside",
        "nav",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in self.SKIP_TAGS:
            self._skip += 1
            return
        if self._skip == 0 and tag in self.BLOCK_TAGS:
            self._parts.append("\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if self._skip == 0 and tag == "br":
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in self.SKIP_TAGS:
            if self._skip > 0:
                self._skip -= 1
            return
        if self._skip == 0 and tag in self.BLOCK_TAGS and tag != "br":
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip == 0:
            self._parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self._parts).replace("\xa0", " ")
        lines: list[str] = []
        for line in raw.splitlines():
            line = re.sub(r"[ \t\u3000]+", " ", line).strip()
            if line:
                lines.append(line)
        return "\n".join(lines)


def html_to_text(markup: str) -> str:
    parser = _HTMLTextExtractor()
    parser.feed(markup)
    parser.close()
    return parser.get_text()


def run_swift(script_name: str, args: list[str]) -> str:
    swift_script = SCRIPT_DIR / script_name
    if not swift_script.exists():
        raise ExtractError(f"抽出ヘルパーが見つかりません: {swift_script}")
    try:
        # stderr はそのまま流す（OCR の進捗や Swift 側のエラー詳細を表示するため）
        proc = subprocess.run(
            ["swift", str(swift_script), *args],
            stdout=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
        )
    except FileNotFoundError:
        raise ExtractError("swift コマンドが見つかりません。Xcode Command Line Tools をインストールしてください。")
    if proc.returncode != 0:
        # Swift 側が stderr に「エラー: ...」を出している
        raise ExtractError("")
    return proc.stdout


def extract_pdf(path: Path, ocr_mode: str) -> str:
    args = [str(path)]
    if ocr_mode == "force":
        args.append("--ocr")
    elif ocr_mode == "off":
        args.append("--no-ocr")
    output = run_swift("extract_pdf.swift", args)
    if not output.strip():
        raise ExtractError(f"PDF からテキストを抽出できませんでした: {path.name}")
    return output


def extract_image(path: Path, ocr_mode: str) -> Extraction:
    if ocr_mode == "off":
        raise ExtractError("画像入力では OCR を無効にできません（--ocr または指定なしで実行してください）。")
    raw = run_swift("ocr_image.swift", [str(path)])
    text = normalize_text(raw)
    if not text:
        raise ExtractError(f"画像からテキストを認識できませんでした: {path.name}")
    return Extraction(
        kind="image",
        blocks=[("image", text)],
        method="Vision OCR",
    )


def extract_plain(path: Path, kind: str) -> Extraction:
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise ExtractError(f"ファイルを読めません: {path} ({exc})")
    text = normalize_text(decode_bytes(data))
    if not text:
        raise ExtractError(f"ファイルが空か、テキストを抽出できませんでした: {path.name}")
    return Extraction(kind=kind, blocks=[("document", text)], method="text")


def extract_html(path: Path) -> Extraction:
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise ExtractError(f"ファイルを読めません: {path} ({exc})")
    text = normalize_text(html_to_text(decode_html(data)))
    if not text:
        raise ExtractError(f"HTML からテキストを抽出できませんでした: {path.name}")
    return Extraction(
        kind=path.suffix.lower().lstrip("."),
        blocks=[("document", text)],
        method="HTML",
    )


def extract_textutil(path: Path) -> Extraction:
    cmd = ["textutil", "-convert", "txt", "-stdout", "-encoding", "UTF-8", str(path)]
    try:
        proc = subprocess.run(cmd, capture_output=True)
    except FileNotFoundError:
        raise ExtractError("textutil コマンドが見つかりません（macOS 標準のコマンドです）。")
    if proc.returncode != 0:
        detail = normalize_text(decode_bytes(proc.stderr))
        raise ExtractError(f"textutil で変換できませんでした ({path.name}): {detail}")
    text = normalize_text(decode_bytes(proc.stdout))
    if not text:
        raise ExtractError(f"テキストを抽出できませんでした: {path.name}")
    return Extraction(kind=path.suffix.lower().lstrip("."), blocks=[("document", text)], method="textutil")


def extract_pptx(path: Path) -> Extraction:
    try:
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
            slides: list[tuple[int, str]] = []
            for name in names:
                match = re.fullmatch(r"ppt/slides/slide(\d+)\.xml", name)
                if match:
                    slides.append((int(match.group(1)), name))
            if not slides:
                raise ExtractError(f"PowerPoint のスライドが見つかりませんでした: {path.name}")

            blocks: list[tuple[str, str]] = []
            for number, name in sorted(slides):
                try:
                    root = ET.fromstring(archive.read(name))
                except ET.ParseError:
                    continue
                paragraphs: list[str] = []
                for element in root.iter():
                    if local_name(element.tag) != "p":
                        continue
                    runs = [
                        child.text
                        for child in element.iter()
                        if local_name(child.tag) == "t" and child.text
                    ]
                    line = "".join(runs).strip()
                    if line:
                        paragraphs.append(line)
                text = normalize_text("\n".join(paragraphs))
                if text:
                    blocks.append((f"slide {number}", text))
    except zipfile.BadZipFile:
        raise ExtractError(f"pptx を開けませんでした（壊れているか、古い .ppt 形式の可能性があります）: {path.name}")

    if not blocks:
        raise ExtractError(
            f"PowerPoint からテキストを抽出できませんでした（画像だけのスライドは未対応です）: {path.name}"
        )
    return Extraction(
        kind="pptx",
        blocks=blocks,
        method="zip XML",
        extra_summary=f"{len(blocks)} スライド",
    )


def extract_epub(path: Path) -> Extraction:
    try:
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
            if "META-INF/container.xml" not in names:
                raise ExtractError(f"EPUB の container.xml が見つかりません: {path.name}")
            container = ET.fromstring(archive.read("META-INF/container.xml"))
            opf_path = None
            for element in container.iter():
                if local_name(element.tag) == "rootfile":
                    opf_path = element.attrib.get("full-path")
                    break
            if not opf_path or opf_path not in names:
                raise ExtractError(f"EPUB の OPF ファイルが見つかりません: {path.name}")

            opf = ET.fromstring(archive.read(opf_path))
            manifest: dict[str, str] = {}
            spine_ids: list[str] = []
            for element in opf.iter():
                tag = local_name(element.tag)
                if tag == "item":
                    item_id = element.attrib.get("id")
                    href = element.attrib.get("href")
                    if item_id and href:
                        manifest[item_id] = href
                elif tag == "itemref":
                    idref = element.attrib.get("idref")
                    if idref:
                        spine_ids.append(idref)

            base_dir = posixpath.dirname(opf_path)
            blocks: list[tuple[str, str]] = []
            section = 0
            for idref in spine_ids:
                href = manifest.get(idref)
                if not href:
                    continue
                href_path = urllib.parse.unquote(href.split("#", 1)[0])
                full_path = posixpath.normpath(posixpath.join(base_dir, href_path)) if base_dir else posixpath.normpath(href_path)
                if full_path not in names:
                    continue
                text = html_to_text(decode_bytes(archive.read(full_path)))
                if not text:
                    continue
                section += 1
                blocks.append((f"section {section}", text))
    except zipfile.BadZipFile:
        raise ExtractError(f"epub を開けませんでした（壊れている可能性があります）: {path.name}")
    except ET.ParseError as exc:
        raise ExtractError(f"epub の XML を読めませんでした ({path.name}): {exc}")

    if not blocks:
        raise ExtractError(f"EPUB からテキストを抽出できませんでした（DRM 付きの可能性があります）: {path.name}")
    return Extraction(
        kind="epub",
        blocks=blocks,
        method="zip XHTML",
        extra_summary=f"{len(blocks)} セクション",
    )


def try_decode_as_text(path: Path) -> str | None:
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if not data:
        return ""
    if b"\x00" in data[:4096] and not data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return None
    text = decode_bytes(data)
    sample = text[:4000]
    if not sample:
        return None
    bad = sum(1 for ch in sample if ord(ch) < 32 and ch not in "\n\r\t")
    if bad > max(2, int(len(sample) * 0.02)):
        return None
    return text


def format_extraction(path: Path, extraction: Extraction) -> str:
    extra = "".join(f" | {key}: {value}" for key, value in extraction.extra_fields.items())
    lines = [
        f"<!-- source: {path.name} | type: {extraction.kind} | chars: {extraction.total_chars} "
        f"| method: {extraction.method}{extra} -->"
    ]
    for label, text in extraction.blocks:
        lines.append(f"<!-- {label} -->")
        lines.append(text)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def describe_extraction(path: Path, extraction: Extraction) -> str:
    parts = [f"種類={extraction.kind}"]
    if extraction.extra_summary:
        parts.append(extraction.extra_summary)
    parts.append(f"{extraction.total_chars:,} 文字")
    parts.append(f"方法: {extraction.method}")
    return "抽出完了: " + " / ".join(parts)


def extract(path: Path, ocr_mode: str) -> tuple[str, str | None]:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return extract_pdf(path, ocr_mode), None
    if suffix in IMAGE_SUFFIXES:
        extraction = extract_image(path, ocr_mode)
    elif suffix in HTML_SUFFIXES:
        extraction = extract_html(path)
    elif suffix in TEXTUTIL_SUFFIXES:
        extraction = extract_textutil(path)
    elif suffix == ".pptx":
        extraction = extract_pptx(path)
    elif suffix == ".epub":
        extraction = extract_epub(path)
    elif suffix in TEXT_SUFFIXES:
        extraction = extract_plain(path, suffix.lstrip("."))
    else:
        text = try_decode_as_text(path)
        if text is None:
            raise ExtractError(
                f"対応していないファイル形式です ({suffix or '拡張子なし'})。対応形式: {SUPPORTED_SUMMARY}"
            )
        extraction = extract_plain(path, suffix.lstrip(".") or "text")
    return format_extraction(path, extraction), describe_extraction(path, extraction)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="資料ファイルからテキストを抽出する")
    parser.add_argument("input", type=Path, help="PDF・画像・テキスト・Office など")
    parser.add_argument("-o", "--output", type=Path, help="抽出結果を書き出すファイル（省略時は標準出力）")
    ocr_group = parser.add_mutually_exclusive_group()
    ocr_group.add_argument("--ocr", action="store_true", help="PDF を強制的に OCR する")
    ocr_group.add_argument("--no-ocr", action="store_true", help="スキャン PDF でも OCR しない")
    args = parser.parse_args(argv)

    input_path = args.input.expanduser().resolve()
    if not input_path.exists():
        print(f"エラー: 入力ファイルが見つかりません: {input_path}", file=sys.stderr)
        return 1
    if not input_path.is_file():
        print(f"エラー: 入力がファイルではありません: {input_path}", file=sys.stderr)
        return 1

    ocr_mode = "auto"
    if args.ocr:
        ocr_mode = "force"
    elif args.no_ocr:
        ocr_mode = "off"

    try:
        content, summary = extract(input_path, ocr_mode)
    except ExtractError as exc:
        if str(exc):
            print(f"エラー: {exc}", file=sys.stderr)
        return 1

    if args.output:
        output_path = args.output.expanduser().resolve()
        try:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(content, encoding="utf-8")
        except OSError as exc:
            print(f"エラー: 出力ファイルを書き込めませんでした: {output_path} ({exc})", file=sys.stderr)
            return 1
    else:
        sys.stdout.write(content)

    if summary:
        print(summary, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
