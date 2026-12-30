#!/usr/bin/env python3
"""Check that an HTML daily report contains actionable next-day adjustments."""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path


@dataclass
class Element:
    tag: str
    position: int
    parts: list[Element | str] = field(default_factory=list)

    def text(self) -> str:
        return "".join(part if isinstance(part, str) else part.text() for part in self.parts)

    def children(self, tag: str) -> list[Element]:
        return [part for part in self.parts if isinstance(part, Element) and part.tag == tag]


class ReportParser(HTMLParser):
    VOID_TAGS = frozenset({
        "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
        "meta", "param", "source", "track", "wbr",
    })

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Element("document", 0)
        self.stack = [self.root]
        self.elements: list[Element] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        element = Element(tag, len(self.elements) + 1)
        self.stack[-1].parts.append(element)
        self.elements.append(element)
        if tag not in self.VOID_TAGS:
            self.stack.append(element)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in self.VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                return

    def handle_data(self, data: str) -> None:
        self.stack[-1].parts.append(data)


def normalized(text: str) -> str:
    return " ".join(text.split())


def item_reasons(items: list[Element]) -> list[str]:
    reasons: list[str] = []
    seen: set[str] = set()
    for number, item in enumerate(items, 1):
        text = normalized(item.text())
        if "Owner:" not in text and "Owners:" not in text:
            reasons.append(f"item {number} lacks an owner")
        if "Worked if:" not in text and "Evidence:" not in text:
            reasons.append(f"item {number} lacks a success test")
        if len(text) < 80:
            reasons.append(f"item {number} is too short (under 80 characters)")
        if text in seen:
            reasons.append(f"item {number} is a duplicate")
        seen.add(text)
    return reasons


def check(html: str) -> list[str]:
    parser = ReportParser()
    parser.feed(html)
    headings = [
        element for element in parser.elements
        if element.tag == "h2"
        and "adjustments for the next 24 hours" in normalized(element.text()).casefold()
    ]
    if not headings:
        return ["section missing: Adjustments for the next 24 hours"]
    if len(headings) != 1:
        return ["more than one section: Adjustments for the next 24 hours"]

    heading = headings[0]
    next_heading = next(
        (element.position for element in parser.elements
         if element.position > heading.position and element.tag in {"h1", "h2"}),
        len(parser.elements) + 1,
    )
    lists = [
        element.children("li") for element in parser.elements
        if element.tag in {"ol", "ul"}
        and heading.position < element.position < next_heading
    ]
    eligible = [items for items in lists if len(items) >= 3]
    if not eligible:
        maximum = max((len(items) for items in lists), default=0)
        return [f"fewer than 3 items in a list ({maximum} found)"]

    assessments = [item_reasons(items) for items in eligible]
    if any(not reasons for reasons in assessments):
        return []
    return min(assessments, key=len)


def main(argv: list[str] | None = None) -> int:
    argument_parser = argparse.ArgumentParser(description=__doc__)
    argument_parser.add_argument("html_file", help="HTML report path, or - for standard input")
    args = argument_parser.parse_args(argv)
    try:
        html = sys.stdin.read() if args.html_file == "-" else Path(args.html_file).read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        print("UNABLE TO CHECK")
        print("could not read HTML file")
        return 2

    reasons = check(html)
    if reasons:
        print("FAIL")
        print("\n".join(reasons))
        return 1
    print("PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
