from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Iterable, Optional

import requests
from bs4 import BeautifulSoup, NavigableString, Tag


URL = "https://docs.upbit.com/kr/reference/auth"
OUT_PATH = Path(__file__).resolve().parents[1] / "docs" / "upbit_api_auth_full.md"


def _clean_text(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _iter_content_nodes(root: Tag) -> Iterable[Tag]:
    for el in root.find_all(["h1", "h2", "h3", "h4", "p", "ul", "ol", "pre", "table"]):
        yield el


def _render_list(el: Tag) -> str:
    lines = []
    for li in el.find_all("li", recursive=False):
        text = _clean_text(li.get_text(" ", strip=True))
        if text:
            lines.append(f"- {text}")
    return "\n".join(lines)


def _render_table(el: Tag) -> str:
    rows = []
    for tr in el.find_all("tr"):
        cols = [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
        if cols:
            rows.append(cols)
    if not rows:
        return ""
    header = rows[0]
    body = rows[1:] if len(rows) > 1 else []
    md = []
    md.append("| " + " | ".join(header) + " |")
    md.append("| " + " | ".join(["---"] * len(header)) + " |")
    for row in body:
        md.append("| " + " | ".join(row) + " |")
    return "\n".join(md)


def _render_pre(el: Tag) -> str:
    code = el.get_text("\n", strip=False)
    code = code.rstrip()
    return f"```\n{code}\n```"


def _find_main_content(soup: BeautifulSoup) -> Tag:
    for selector in [
        "main",
        "article",
        "div.reference-content",
        "div.content",
        "div.docs-content",
        "body",
    ]:
        node = soup.select_one(selector)
        if node:
            return node
    return soup.body or soup


def _build_md(soup: BeautifulSoup) -> str:
    main = _find_main_content(soup)
    lines = []
    lines.append("# Upbit API Auth (Full)")
    lines.append("")
    lines.append(f"Source: {URL}")
    lines.append("")

    for el in _iter_content_nodes(main):
        if isinstance(el, NavigableString):
            continue
        tag = el.name.lower()
        if tag in {"h1", "h2", "h3", "h4"}:
            text = _clean_text(el.get_text(" ", strip=True))
            if text:
                level = int(tag[1])
                lines.append("#" * level + f" {text}")
                lines.append("")
        elif tag == "p":
            text = _clean_text(el.get_text(" ", strip=True))
            if text:
                lines.append(text)
                lines.append("")
        elif tag in {"ul", "ol"}:
            rendered = _render_list(el)
            if rendered:
                lines.append(rendered)
                lines.append("")
        elif tag == "pre":
            rendered = _render_pre(el)
            if rendered:
                lines.append(rendered)
                lines.append("")
        elif tag == "table":
            rendered = _render_table(el)
            if rendered:
                lines.append(rendered)
                lines.append("")
    return "\n".join(lines).strip() + "\n"


def _fetch_html_requests() -> Optional[str]:
    resp = requests.get(URL, timeout=20)
    if resp.status_code != 200:
        return None
    return resp.text


def main() -> int:
    html = _fetch_html_requests()
    if not html:
        print("Failed to fetch HTML.")
        return 1
    soup = BeautifulSoup(html, "lxml")
    md = _build_md(soup)
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(md, encoding="utf-8")
    print(f"Saved: {OUT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
