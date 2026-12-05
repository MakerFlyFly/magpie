#!/usr/bin/env magpie-python
# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.
#
# /// script
# requires-python = ">=3.14"
# dependencies = []
# ///
"""Find subtree-only sections of an AGENTS.md and move them into nested files.

``suggest FILE`` lists every ``##`` / ``###`` section whose path references
(inline code and relative links that exist on disk) all sit under one
subdirectory: the candidates for a nested ``<dir>/AGENTS.md``. Read-only.

``apply FILE --section HEADING --dir DIR`` moves one section there:

- creates ``DIR/AGENTS.md`` when it is missing, with the root file's leading
  licence comment, a title, and one line saying the root file still governs;
  otherwise appends to it;
- moves the section's text byte-identical, except that its heading level is
  raised to ``##`` when it was deeper and every relative link is rewritten to
  reach the same target from the new directory;
- in the root, removes the section, or, when other files link to its anchor
  (or ``--pointer`` is given), keeps the heading with one line pointing at the
  nested file, so those links still land;
- mirrors the root's ``CLAUDE.md -> AGENTS.md`` symlink in ``DIR`` when the root
  has one.

``--dry-run`` prints the plan without writing anything; the skill shows it as
the proposal. Prove the move afterwards with ``rule_inventory.py --also
DIR/AGENTS.md``.
"""

import argparse
import json
import os
import re
import sys
from bisect import bisect_right
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
INDENTED_BACKTICKS = re.compile(r"[ \t]+(`{3,})[ \t\r\n]*")
LIST_ITEM = re.compile(r" {0,3}([-+*]|[0-9]{1,9}[.)])( +|$)")
THEMATIC_BREAK = re.compile(r" {0,3}(?:(?:- *){3,}|(?:\* *){3,}|(?:_ *){3,})$")
ATX_OR_BLOCK_QUOTE = re.compile(r" {0,3}(?:#{1,6}(?= |$)|(>) ?)")
SETEXT_UNDERLINE = re.compile(r" {0,3}(?:=+|-+) *")
HEADING = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
INLINE_CODE = re.compile(r"`([^`\s]+)`")
LINK = re.compile(r"(\]\()([^)\s]+)(\))")
LEADING_COMMENT = re.compile(r"\A\s*(<!--(?:(?!doctoc).)*?-->[ \t]*\n)", re.DOTALL)
SKIP_DIRS = {".git", "node_modules", ".apache-magpie", ".venv"}


def slug(heading: str) -> str:
    """GitHub's anchor for a heading."""
    text = re.sub(r"[^\w\- ]", "", heading.lower().replace("`", ""))
    return text.replace(" ", "-")


@dataclass
class Section:
    heading: str
    level: int
    start: int  # index of the heading line
    end: int  # index one past the last line

    def lines(self, lines: list[str]) -> list[str]:
        return lines[self.start : self.end]


def _list_content_column(text: str, column: int, *, interrupts_paragraph: bool) -> int | None:
    item = LIST_ITEM.match(text, column)
    if not item or THEMATIC_BREAK.fullmatch(text, column):
        return None
    marker, spaces = item.groups()
    empty = item.end() == len(text)
    if interrupts_paragraph and (empty or (marker[0].isdigit() and int(marker[:-1]) != 1)):
        return None
    # One to four spaces count as padding. For an empty item or a wider gap,
    # only the first space belongs to the marker.
    padding = len(spaces) if not empty and len(spaces) <= 4 else 1
    return item.start(2) + padding


def _outside_indented_code_spans(block: list[tuple[int, str]]) -> Iterator[tuple[int, str]]:
    """Skip multiline code spans bounded by indented lines of matching backticks.

    Pair the delimiters within this paragraph so text after an unmatched run
    stays eligible for link rewriting.
    """
    following: dict[str, int] = {}
    closes: dict[int, int] = {}
    for offset in reversed(range(len(block))):
        if match := INDENTED_BACKTICKS.fullmatch(block[offset][1]):
            run = match.group(1)
            if run in following:
                closes[offset] = following[run]
            following[run] = offset
    end = -1
    for offset, entry in enumerate(block):
        if offset > end:
            if offset in closes:
                end = closes[offset]
            else:
                yield entry


@dataclass
class _QuoteLevel:
    list_columns: list[int] = field(default_factory=lambda: [0])
    fence: str | None = None
    empty_item: bool = False


def outside_fences(lines: list[str]) -> Iterator[tuple[int, str]]:
    """Yield editable source lines, retaining paragraph state across omitted container markers."""
    levels = [_QuoteLevel()]
    block: list[tuple[int, str]] = []
    paragraph = False
    for index, line in enumerate(lines):
        text = line.rstrip("\r\n").expandtabs(4)
        depth = 0
        continued = None
        while True:
            level = levels[depth]
            content = text.lstrip(" ")
            if not content:
                if level.empty_item:
                    level.list_columns.pop()
                    level.empty_item = False
                paragraph = False
                break
            level.empty_item = False
            indent = len(text) - len(content)
            previous_columns = level.list_columns
            dedented = indent < previous_columns[-1]
            if dedented:
                # A list fence ends with its item even when it has no closing marker.
                level.list_columns = previous_columns[: bisect_right(previous_columns, indent)]
                level.fence = None
            column = level.list_columns[-1]
            if level.fence is not None:
                match = FENCE.match(text, column)
                if match and match.group(1).startswith(level.fence) and not match.group(2).strip(" "):
                    level.fence = None
                break

            while (
                next_column := _list_content_column(
                    text, column, interrupts_paragraph=paragraph and not dedented
                )
            ) is not None:
                column = next_column
                level.list_columns.append(column)
                del levels[depth + 1 :]
                paragraph = False
                level.empty_item = not text[column:].strip(" ")
            if not paragraph and text.startswith("    ", column):
                break  # indented code, including a literal fence marker
            match = FENCE.match(text, column)
            if match and (match.group(1).startswith("~") or "`" not in match.group(2)):
                level.fence = match.group(1)
                paragraph = False
                break

            marker = ATX_OR_BLOCK_QUOTE.match(text, column)
            if marker and marker.group(1):
                # Inspect the quoted block to decide whether an unmarked line can continue it.
                if dedented:
                    del levels[depth + 1 :]
                depth += 1
                if depth == len(levels):
                    levels.append(_QuoteLevel())
                    paragraph = False
                text = text[marker.end() :]
                continue

            # An underline must be in the same container as the preceding paragraph.
            prose = not (
                level.empty_item
                or marker
                or THEMATIC_BREAK.fullmatch(text, column)
                or (
                    paragraph
                    and depth == len(levels) - 1
                    and not dedented
                    and SETEXT_UNDERLINE.fullmatch(text, column)
                )
            )
            continued = paragraph and prose
            if continued:
                level.list_columns = previous_columns
            paragraph = prose
            break

        if not continued:
            del levels[depth + 1 :]
        if not depth and continued is None:
            continue
        if depth or not continued:
            yield from _outside_indented_code_spans(block)
            block.clear()
        block.append((index, line))
    yield from _outside_indented_code_spans(block)


def sections(lines: list[str]) -> list[Section]:
    found: list[Section] = []
    for index, line in outside_fences(lines):
        heading = HEADING.match(line)
        if heading and len(heading.group(1)) >= 2:
            found.append(Section(heading.group(2), len(heading.group(1)), index, len(lines)))
    for i, section in enumerate(found):
        for later in found[i + 1 :]:
            if later.level <= section.level:
                section.end = later.start
                break
    return found


def is_relative(target: str) -> bool:
    return not (re.match(r"^[a-z][a-z0-9+.-]*:", target, re.IGNORECASE) or target.startswith(("/", "#")))


def references(body: str, base: Path) -> list[Path]:
    """Existing paths the section names, as inline code or relative links.

    A Markdown file is named to be read ("see this"), not as evidence that the
    section governs its directory, so it does not count.
    """
    candidates = [*INLINE_CODE.findall(body), *(m.group(2) for m in LINK.finditer(body))]
    found: list[Path] = []
    for raw in candidates:
        target = raw.split("#", 1)[0].rstrip("/")
        if not target or not is_relative(target) or "<" in target or "*" in target or target.endswith(".md"):
            continue
        path = (base / target).resolve()
        if path.exists() and path not in found:
            found.append(path)
    return found


def common_dir(paths: list[Path], root: Path) -> Path | None:
    """The deepest directory below ``root`` holding every path, if there is one."""
    dirs = [p if p.is_dir() else p.parent for p in paths]
    common = Path(os.path.commonpath([str(d) for d in dirs]))
    if common == root or root not in common.parents:
        return None
    return common


def suggest(file: Path, min_refs: int) -> list[dict]:
    lines = file.read_text(encoding="utf-8").splitlines(keepends=True)
    root = file.parent.resolve()
    out = []
    for section in sections(lines):
        body = "".join(section.lines(lines)[1:])
        refs = references(body, root)
        if len(refs) < min_refs:
            continue
        directory = common_dir(refs, root)
        if directory is None:
            continue
        out.append(
            {
                "heading": section.heading,
                "line": section.start + 1,
                "tokens": round(len(body) / 4),
                "dir": str(directory.relative_to(root)),
                "references": [str(p.relative_to(root)) for p in refs],
                "nested_exists": (directory / file.name).is_file(),
            }
        )
    return out


def rewrite_links(text: str, old_base: Path, new_base: Path, root_file: Path, local: set[str]) -> str:
    def fix(match: re.Match[str]) -> str:
        target = match.group(2)
        if target.startswith("#"):
            if target[1:] in local:
                return match.group(0)
            new = os.path.relpath(root_file, new_base) + target
        elif is_relative(target):
            path, _, anchor = target.partition("#")
            # normpath, not resolve(): a link through a symlink (skills/<name>
            # -> plugins/...) must keep the path it was written with.
            new = os.path.relpath(os.path.normpath(old_base / path), new_base)
            new += f"#{anchor}" if anchor else ""
        else:
            return match.group(0)
        return f"{match.group(1)}{new}{match.group(3)}"

    lines = text.splitlines(keepends=True)
    for index, line in outside_fences(lines):
        lines[index] = LINK.sub(fix, line)
    return "".join(lines)


def inbound_links(file: Path, anchor: str) -> list[str]:
    root = file.parent.resolve()
    pattern = re.compile(re.escape(file.name) + "#" + re.escape(anchor) + r"\b")
    hits = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            if not name.endswith(".md"):
                continue
            path = Path(dirpath) / name
            try:
                if pattern.search(path.read_text(encoding="utf-8")):
                    hits.append(str(path.relative_to(root)))
            except OSError, UnicodeDecodeError:
                continue
    return hits


def write_no_follow(path: Path, text: str) -> None:
    """Write ``path`` without following a symlink planted in its place.

    A file that already exists keeps its mode (``O_TRUNC`` does not change it);
    a new one is created owner-only, and git records no read bits anyway.
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)


def apply(file: Path, heading: str, directory: str, pointer: bool, dry_run: bool) -> dict:
    # Both files are written, so neither may be a symlink: in a repository the
    # user did not write, one could point anywhere the user can write.
    if file.is_symlink():
        raise SystemExit(f"error: {file} is a symlink; pass the file it points at")
    root_file = file.resolve()
    root = root_file.parent
    lines = root_file.read_text(encoding="utf-8").splitlines(keepends=True)
    matches = [s for s in sections(lines) if s.heading == heading]
    if len(matches) != 1:
        raise SystemExit(f"error: {len(matches)} sections are headed {heading!r}; need exactly one")
    section = matches[0]
    target_dir = (root / directory).resolve()
    if not target_dir.is_dir() or root not in target_dir.parents:
        raise SystemExit(f"error: {directory!r} is not a subdirectory of {root}")
    nested = target_dir / root_file.name
    if nested.is_symlink():
        raise SystemExit(f"error: {nested} is a symlink; refusing to write through it")

    moved = section.lines(lines)
    shift = section.level - 2
    local = set()
    for i, line in outside_fences(moved):
        match = HEADING.match(line)
        if match:
            local.add(slug(match.group(2)))
            if shift > 0:
                moved[i] = "#" * (len(match.group(1)) - shift) + line[len(match.group(1)) :]
    body = rewrite_links("".join(moved), root, target_dir, root_file, local)

    if nested.is_file():
        existing = nested.read_text(encoding="utf-8")
        new_nested = existing.rstrip("\n") + "\n\n" + body
    else:
        header = LEADING_COMMENT.match(root_file.read_text(encoding="utf-8"))
        back = os.path.relpath(root_file, target_dir)
        new_nested = (
            (header.group(1) + "\n" if header else "")
            + f"# AGENTS — conventions for `{directory.rstrip('/')}/`\n\n"
            + f"Loaded in addition to the repository-wide [`{root_file.name}`]({back}), "
            + "which still governs everything here.\n\n"
            + body
        )

    anchor = slug(heading)
    inbound = [h for h in inbound_links(root_file, anchor) if (root / h).resolve() != root_file]
    keep_heading = pointer or bool(inbound)
    rel_nested = os.path.relpath(nested, root)
    replacement = []
    if keep_heading:
        replacement = [
            lines[section.start],
            "\n",
            f"When working under `{directory.rstrip('/')}/`, read "
            f"[`{rel_nested}`]({rel_nested}#{slug(heading)}).\n",
            "\n",
        ]
    new_root = lines[: section.start] + replacement + lines[section.end :]

    claude_link = root / "CLAUDE.md"
    mirror = (
        claude_link.is_symlink()
        and os.readlink(claude_link) == root_file.name
        and not os.path.lexists(target_dir / "CLAUDE.md")
    )

    plan = {
        "section": heading,
        "moved_lines": len(moved),
        "moved_tokens": round(len(body) / 4),
        "nested_file": rel_nested,
        "nested_created": not nested.is_file(),
        "heading_shift": max(shift, 0),
        "root_keeps_pointer": keep_heading,
        "inbound_links": inbound,
        "claude_symlink": mirror,
        "dry_run": dry_run,
    }
    if not dry_run:
        write_no_follow(nested, new_nested)
        write_no_follow(root_file, "".join(new_root))
        if mirror:
            (target_dir / "CLAUDE.md").symlink_to(root_file.name)
    return plan


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    s = sub.add_parser("suggest", help="list subtree-only sections (read-only)")
    s.add_argument("file", type=Path)
    s.add_argument("--min-refs", type=int, default=2, help="path references a section needs (default 2)")
    a = sub.add_parser(
        "apply",
        help="move one section into <dir>/AGENTS.md",
        description=(
            "Move a named level 2 to 6 heading with its first # in column one and the section below it. "
            "The move tracks fenced and indented code in top-level text and list items."
        ),
    )
    a.add_argument("file", type=Path)
    a.add_argument("--section", required=True, help="the heading text, without the #s")
    a.add_argument("--dir", required=True, help="the subdirectory, relative to the file")
    a.add_argument(
        "--pointer", action="store_true", help="keep a pointer in the root even without inbound links"
    )
    a.add_argument("--dry-run", action="store_true", help="print the plan, write nothing")
    args = parser.parse_args(argv)

    if not args.file.is_file():
        print(f"error: {args.file} is not a file", file=sys.stderr)
        return 2
    if args.command == "suggest":
        print(json.dumps(suggest(args.file, args.min_refs), indent=2))
    else:
        print(json.dumps(apply(args.file, args.section, args.dir, args.pointer, args.dry_run), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
