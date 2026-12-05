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

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from itertools import product
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import measure
import nest
import rule_inventory

BEFORE = """\
# Agents

<!-- START doctoc -->
- [Commits](#commits)
<!-- END doctoc -->

## Commits

Never add a co-author trailer.
Keep messages short.
Commits land on main.

## Releases

Always sign the tag before pushing it.

- Run the link check.
- **Verify the hook** before every commit.
- The changelog lives in docs/.

```bash
git tag -s v1
```
"""


class MeasureTest(unittest.TestCase):
    def test_counts_toc_code_and_sections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "AGENTS.md"
            path.write_text(BEFORE, encoding="utf-8")
            report = measure.measure(path)
        self.assertEqual(report.chars, len(BEFORE))
        self.assertFalse(report.over_harness_warning)
        self.assertGreater(report.toc_chars, 0)
        self.assertEqual(report.code_blocks, 1)
        self.assertEqual([s["heading"] for s in report.sections], ["Releases", "Commits"])

    def test_reports_imports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "extra.md").write_text("x" * 40, encoding="utf-8")
            path = Path(tmp) / "CLAUDE.md"
            path.write_text("@extra.md\n@missing.md\n", encoding="utf-8")
            report = measure.measure(path)
        self.assertEqual(
            [(i["path"], i["chars"]) for i in report.imports],
            [("extra.md", 40), ("missing.md", None)],
        )


class RuleInventoryTest(unittest.TestCase):
    def run_inventory(self, after: str, extra: dict[str, str] | None = None):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "before.md").write_text(BEFORE, encoding="utf-8")
            (root / "AGENTS.md").write_text(after, encoding="utf-8")
            for name, text in (extra or {}).items():
                (root / name).write_text(text, encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = rule_inventory.main(
                    ["--before", str(root / "before.md"), "--after", str(root / "AGENTS.md"), "--json"]
                )
        return code, json.loads(out.getvalue())

    def test_extracts_normative_and_imperative_prose_only(self) -> None:
        self.assertEqual(
            rule_inventory.rules(BEFORE),
            [
                "Never add a co-author trailer.",
                "Keep messages short.",
                "Always sign the tag before pushing it.",
                "Run the link check.",
                "**Verify the hook** before every commit.",
            ],
        )

    def test_imperative_detection(self) -> None:
        for sentence in ("Run it.", "`Re-run` the hook.", "**Check** the TOC.", "Use `gh browse`."):
            self.assertTrue(rule_inventory.is_imperative(sentence), sentence)
        for sentence in ("The hook runs on commit.", "Commits land on main.", "- Plain fact."):
            self.assertFalse(rule_inventory.is_imperative(sentence), sentence)

    def test_unchanged_file_keeps_everything(self) -> None:
        code, result = self.run_inventory(BEFORE)
        self.assertEqual(code, 0)
        self.assertEqual((result["kept"], result["missing"]), (5, []))

    def test_rewrapped_rule_still_counts_as_kept(self) -> None:
        code, result = self.run_inventory(BEFORE.replace("Always sign the tag", "Always sign\nthe tag"))
        self.assertEqual(code, 0)
        self.assertEqual(result["kept"], 5)

    def test_rule_moved_behind_a_link_is_reported_as_moved(self) -> None:
        head, releases = BEFORE.split("## Releases\n")
        after = head + "## Releases\n\nBefore tagging, read [releasing](docs-releasing.md).\n"
        code, result = self.run_inventory(after, {"docs-releasing.md": "# Releasing\n" + releases})
        self.assertEqual(code, 0)
        self.assertEqual(len(result["moved"]), 3)
        self.assertTrue(all(m["to"].endswith("docs-releasing.md") for m in result["moved"]))

    def test_dropped_rule_is_missing_and_fails(self) -> None:
        code, result = self.run_inventory(BEFORE.replace("Never add a co-author trailer.\n", ""))
        self.assertEqual(code, 1)
        self.assertEqual(result["missing"], ["Never add a co-author trailer."])

    def test_dropped_plain_command_is_missing(self) -> None:
        # The gap a normative-words-only check had: no "must", still a rule.
        code, result = self.run_inventory(BEFORE.replace("- Run the link check.\n", ""))
        self.assertEqual(code, 1)
        self.assertEqual(result["missing"], ["Run the link check."])


NESTED_ROOT = """\
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Agents

## Commits

Never push to main.

## Writing tools

Run the `tools/foo/` tests; see [docs](docs/x.md) and [above](#commits).
Keep `tools/foo/pyproject.toml` tidy.

### Tool READMEs

Use the template.

## Other

Check links.
"""


class NestTest(unittest.TestCase):
    def make_repo(self, tmp: str, inbound: bool = False, claude_link: bool = False) -> Path:
        root = Path(tmp)
        (root / "tools/foo").mkdir(parents=True)
        (root / "tools/foo/pyproject.toml").write_text("", encoding="utf-8")
        (root / "docs").mkdir()
        (root / "docs/x.md").write_text(
            "see [w](../AGENTS.md#writing-tools)\n" if inbound else "docs\n", encoding="utf-8"
        )
        (root / "AGENTS.md").write_text(NESTED_ROOT, encoding="utf-8")
        if claude_link:
            (root / "CLAUDE.md").symlink_to("AGENTS.md")
        return root

    def test_suggest_finds_the_subtree_section_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = self.make_repo(tmp)
            found = nest.suggest(root / "AGENTS.md", min_refs=2)
        self.assertEqual([(c["heading"], c["dir"]) for c in found], [("Writing tools", "tools/foo")])

    def test_apply_creates_nested_file_and_rewrites_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = self.make_repo(tmp)
            plan = nest.apply(root / "AGENTS.md", "Writing tools", "tools", pointer=False, dry_run=False)
            nested = (root / "tools/AGENTS.md").read_text(encoding="utf-8")
            after = (root / "AGENTS.md").read_text(encoding="utf-8")
        self.assertTrue(plan["nested_created"])
        self.assertFalse(plan["root_keeps_pointer"])
        self.assertTrue(nested.startswith("<!-- SPDX-License-Identifier: Apache-2.0 -->\n\n# AGENTS"))
        self.assertIn("[docs](../docs/x.md) and [above](../AGENTS.md#commits)", nested)
        self.assertIn("### Tool READMEs\n\nUse the template.", nested)
        self.assertNotIn("Writing tools", after)
        self.assertIn("## Other", after)

    def test_apply_preserves_fenced_code_at_each_heading_level(self) -> None:
        for level in (2, 3, 4):
            for fence in ("```", "~~~"):
                with self.subTest(level=level, fence=fence), tempfile.TemporaryDirectory() as tmp:
                    root = self.make_repo(tmp)
                    heading = "#" * level
                    block = f"{fence}text\n# Reference\n## Example\n\n  [sample](docs/x.md)  \n{fence}\n"
                    agents = root / "AGENTS.md"
                    agents.write_text(
                        f"# Root\n\n## Reference\n\n{heading} Build\n\n{block}\n{heading}# Detail\n\n"
                        "[root](#reference) [local](#detail) [guide](docs/x.md)\n\n## Next\n\nKeep this.\n",
                        encoding="utf-8",
                    )
                    with contextlib.redirect_stdout(io.StringIO()):
                        code = nest.main(["apply", str(agents), "--section", "Build", "--dir", "tools"])
                    self.assertEqual(code, 0)
                    moved = (root / "tools/AGENTS.md").read_bytes()
                    expected = f"## Build\n\n{block}\n### Detail\n".replace("\n", os.linesep)
                    self.assertIn(expected.encode(), moved)
                    links = moved.decode().rstrip().splitlines()[-1]
                    self.assertEqual(
                        links.replace(os.sep, "/"),
                        "[root](../AGENTS.md#reference) [local](#detail) [guide](../docs/x.md)",
                    )
                    self.assertEqual(
                        agents.read_text(encoding="utf-8"),
                        "# Root\n\n## Reference\n\n## Next\n\nKeep this.\n",
                    )

    def test_apply_waits_for_a_matching_closing_fence(self) -> None:
        block = (
            "````markdown\n```\n## Shorter marker\n~~~\n## Other marker\n"
            "```` with text\n````\u00a0\n## Still in the example\n[inside](docs/x.md)\n`````  \n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = self.make_repo(tmp)
            agents = root / "AGENTS.md"
            agents.write_text(f"# Root\n\n### Build\n\n{block}\n#### After\n\n## Next\n", encoding="utf-8")
            nest.apply(agents, "Build", "tools", pointer=False, dry_run=False)
            moved = (root / "tools/AGENTS.md").read_text(encoding="utf-8")
            self.assertIn(f"## Build\n\n{block}\n### After\n", moved)
            self.assertEqual(agents.read_text(encoding="utf-8"), "# Root\n\n## Next\n")

    def test_apply_distinguishes_indented_code_from_list_fences(self) -> None:
        examples = {
            "indented code": "    ```\n    [sample](docs/x.md)\n",
            "indented backticks in a paragraph": "Paragraph\n    ```\n  [sample](docs/x.md)\n    ```\n",
            "list marker on its own line": "-   \n    ```text\n  [sample](docs/x.md)\n    ```\n",
            "list fence": "- Notes\n\n    ```text\n  [sample](docs/x.md)\n    ```\n",
            "list paragraph continues without indentation": "- Notes\ncontinued here\n\n    ```\n  [sample](docs/x.md)\n    ```\n",
            "list ends before the fence closes": "- Notes\n\n    ```text\n  [sample](docs/x.md)\n",
            "nested list fence": "1. Notes\n   - Example\n\n       ~~~text\n     [sample](docs/x.md)\n       ~~~\n",
        }
        for name, example in examples.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                root = self.make_repo(tmp)
                agents = root / "AGENTS.md"
                nested = root / "tools/AGENTS.md"
                nested.write_text("# Existing\n", encoding="utf-8")
                agents.write_text(
                    f"# Root\n\n### Build\n\n{example}\n#### Real\n\n## Next\n\nKeep this.\n",
                    encoding="utf-8",
                )
                nest.apply(agents, "Build", "tools", pointer=False, dry_run=False)
                self.assertEqual(
                    nested.read_text(encoding="utf-8"), f"# Existing\n\n## Build\n\n{example}\n### Real\n\n"
                )
                self.assertEqual(agents.read_text(encoding="utf-8"), "# Root\n\n## Next\n\nKeep this.\n")

    def test_indented_marker_after_prose_does_not_hide_a_relative_link(self) -> None:
        for prefix in (
            "Paragraph\n2. continuation\n\n",
            "-   \n\n",
            "Paragraph\n",
            "Paragraph\n    ```\n\nMore prose\n",
        ):
            with self.subTest(prefix=prefix), tempfile.TemporaryDirectory() as tmp:
                root = self.make_repo(tmp)
                agents = root / "AGENTS.md"
                section = f"{prefix}    ```\n   [guide](docs/x.md)\n"
                agents.write_text(f"# Root\n\n### Build\n\n{section}\n## Next\n", encoding="utf-8")
                nest.apply(agents, "Build", "tools", pointer=False, dry_run=False)
                moved = (root / "tools/AGENTS.md").read_text(encoding="utf-8")
                self.assertIn("[guide](../docs/x.md)", moved.replace(os.sep, "/"))

    def test_marker_indentation_keeps_links_in_paragraph_continuations(self) -> None:
        root = Path(__file__).parent
        paragraphs = (("Paragraph", 0), ("- Paragraph", 2), ("1. Paragraph", 3))
        for (paragraph, column), indent, marker in product(
            paragraphs, (3, 4, 5), ("#### literal", "> literal", "* * *", "plain text")
        ):
            with self.subTest(paragraph=paragraph, indent=indent, marker=marker):
                pad = " " * (column + indent)
                body = f"{paragraph}\n{pad}{marker}\n{pad}[guide](guide.md)\n"
                moved = nest.rewrite_links(body, root, root / "sub", root / "AGENTS.md", set())
                self.assertEqual(moved.replace(os.sep, "/"), body.replace("(guide.md)", "(../guide.md)"))

    def test_indented_code_after_a_list_heading_keeps_links_literal(self) -> None:
        root = Path(__file__).parent
        items = (("- Title", 2), ("1. Title", 3), ("- Outer\n  - Title", 4))
        for (item, column), indent, marker in product(
            items, (0, 2), ("=", "===", "-", "--", "---", "####", "####   ", "#### Detail")
        ):
            with self.subTest(item=item, indent=indent, marker=marker):
                heading_pad = " " * (column + indent)
                code_pad = " " * (column + 4)
                body = f"{item}\n{heading_pad}{marker}\n{code_pad}```text\n{code_pad}[guide](guide.md)\n{code_pad}```\n"
                self.assertEqual(
                    nest.rewrite_links(body, root, root / "sub", root / "AGENTS.md", set()), body
                )

    def test_indented_link_after_a_block_quote(self) -> None:
        root = Path(__file__).parent
        cases = (
            ("> quote", "    ", True),
            ("> quote", "\t", True),
            ("> quote\n    continued", "    ", True),
            ("> > quote", "    ", True),
            ("- > quote", "      ", True),
            ("> 1. item", "    ", True),
            ("> ```\n> sample\n> ```\n> New paragraph", "    ", True),
            ("> quote\n", "    ", False),
            ("> quote\n>", "    ", False),
            ("> # Heading", "    ", False),
            ("> * * *", "    ", False),
            ("> title\n> ===", "    ", False),
            (">     code", "    ", False),
            ("> ```\n> sample\n> ```", "    ", False),
            ("> ```\n> sample", "    ", False),
        )
        for quote, indent, continues in cases:
            with self.subTest(quote=quote, indent=indent):
                links = "[x](a.md) [root](#reference) [local](#detail)"
                body = f"{quote}\n{indent}{links}\n\n[y](a.md)\n"
                moved = nest.rewrite_links(body, root, root / "sub", root / "AGENTS.md", {"detail"})
                expected = (
                    "[x](../a.md) [root](../AGENTS.md#reference) [local](#detail)" if continues else links
                )
                self.assertEqual(moved.replace(os.sep, "/"), f"{quote}\n{indent}{expected}\n\n[y](../a.md)\n")

    def test_setext_underline_requires_a_paragraph_in_the_same_container(self) -> None:
        root = Path(__file__).parent
        for paragraph in ("- Title\n===", "Title\n    ===", "===", "Paragraph\n    ####"):
            with self.subTest(paragraph=paragraph):
                body = f"{paragraph}\n    [guide](guide.md)\n"
                moved = nest.rewrite_links(body, root, root / "sub", root / "AGENTS.md", set())
                self.assertEqual(moved.replace(os.sep, "/"), body.replace("(guide.md)", "(../guide.md)"))

    def test_pointer_preview_and_apply_with_an_unclosed_fence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = self.make_repo(tmp)
            agents = root / "AGENTS.md"
            nested = root / "tools/AGENTS.md"
            block = "```text\n## Example\n[inside](docs/x.md)\n"
            agents.write_text(f"# Root\n\n### Build\n\n{block}", encoding="utf-8")
            nested.write_text("# Existing\n", encoding="utf-8")
            before = agents.read_bytes(), nested.read_bytes()
            args = ["apply", str(agents), "--section", "Build", "--dir", "tools", "--pointer"]
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(nest.main([*args, "--dry-run"]), 0)
            self.assertTrue(json.loads(out.getvalue())["root_keeps_pointer"])
            self.assertEqual((agents.read_bytes(), nested.read_bytes()), before)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(nest.main(args), 0)
            target = nested.relative_to(root)
            self.assertEqual(
                agents.read_text(encoding="utf-8"),
                f"# Root\n\n### Build\n\nWhen working under `tools/`, read [`{target}`]({target}#build).\n\n",
            )
            self.assertEqual(nested.read_text(encoding="utf-8"), f"# Existing\n\n## Build\n\n{block}")

    def test_suggest_ignores_section_headings_in_an_example(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = self.make_repo(tmp)
            agents = root / "AGENTS.md"
            paths = "Use `tools/foo/` and `tools/foo/pyproject.toml`.\n"
            agents.write_text(f"## Build\n\n{paths}\n````md\n```\n## Sample\n{paths}````\n", encoding="utf-8")
            self.assertEqual([item["heading"] for item in nest.suggest(agents, min_refs=2)], ["Build"])

    def test_link_through_a_symlink_keeps_its_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = self.make_repo(tmp)
            (root / "plugins/setup").mkdir(parents=True)
            (root / "plugins/setup/install.md").write_text("x\n", encoding="utf-8")
            (root / "skills").mkdir()
            (root / "skills/setup").symlink_to("../plugins/setup")
            text = NESTED_ROOT.replace("Use the template.", "Use [it](skills/setup/install.md).")
            (root / "AGENTS.md").write_text(text, encoding="utf-8")
            nest.apply(root / "AGENTS.md", "Writing tools", "tools", pointer=False, dry_run=False)
            nested = (root / "tools/AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("Use [it](../skills/setup/install.md).", nested)

    def test_inbound_anchor_keeps_a_pointer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = self.make_repo(tmp, inbound=True, claude_link=True)
            plan = nest.apply(root / "AGENTS.md", "Writing tools", "tools", pointer=False, dry_run=False)
            after = (root / "AGENTS.md").read_text(encoding="utf-8")
            mirrored = (root / "tools/CLAUDE.md").is_symlink()
        self.assertEqual(plan["inbound_links"], ["docs/x.md"])
        self.assertIn(
            "## Writing tools\n\nWhen working under `tools/`, read [`tools/AGENTS.md`](tools/AGENTS.md#writing-tools).",
            after,
        )
        self.assertTrue(mirrored)

    def test_refuses_to_write_through_a_planted_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside:
            root = self.make_repo(tmp)
            victim = Path(outside) / "victim"
            victim.write_text("untouched\n", encoding="utf-8")
            (root / "tools/AGENTS.md").symlink_to(victim)
            with self.assertRaises(SystemExit):
                nest.apply(root / "AGENTS.md", "Writing tools", "tools", pointer=False, dry_run=False)
            self.assertEqual(victim.read_text(encoding="utf-8"), "untouched\n")
            self.assertEqual((root / "AGENTS.md").read_text(encoding="utf-8"), NESTED_ROOT)

    def test_dry_run_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = self.make_repo(tmp)
            nest.apply(root / "AGENTS.md", "Writing tools", "tools", pointer=False, dry_run=True)
            self.assertFalse((root / "tools/AGENTS.md").exists())
            self.assertEqual((root / "AGENTS.md").read_text(encoding="utf-8"), NESTED_ROOT)

    def test_moved_section_passes_the_inventory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = self.make_repo(tmp)
            (root / "before.md").write_text(NESTED_ROOT, encoding="utf-8")
            nest.apply(root / "AGENTS.md", "Writing tools", "tools", pointer=False, dry_run=False)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = rule_inventory.main(
                    [
                        "--before",
                        str(root / "before.md"),
                        "--after",
                        str(root / "AGENTS.md"),
                        "--also",
                        str(root / "tools/AGENTS.md"),
                        "--json",
                    ]
                )
            result = json.loads(out.getvalue())
        self.assertEqual(code, 0, result["missing"])
        self.assertEqual(len(result["moved"]), 3)


if __name__ == "__main__":
    unittest.main()
