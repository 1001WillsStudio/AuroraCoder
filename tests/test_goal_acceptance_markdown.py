"""Authored tests for bold-marked acceptance headings and Chinese numbered markers."""

import unittest

from src.goal_acceptance import explicit_acceptance


class BoldHeadingTest(unittest.TestCase):
    def test_bold_headings_with_optional_colon_and_prefix(self):
        for heading in (
            "**Acceptance criteria**",
            "**验收标准：**",
            "**验收条件**：",
            "### **验收项**：",
            "__Acceptance criteria__:",
        ):
            with self.subTest(heading=heading):
                self.assertEqual(
                    explicit_acceptance(heading + "\n- 保留原文"),
                    ["保留原文"],
                )

    def test_plain_headings_still_recognized(self):
        self.assertEqual(
            explicit_acceptance("Acceptance criteria:\n1. First\n2) Second"),
            ["First", "Second"],
        )

    def test_unclosed_or_mismatched_bold_not_accepted(self):
        for heading in (
            "**Acceptance criteria",
            "**验收标准：__",
            "__验收条件**",
            "**just some text**",
            "**验收条件：**：",
        ):
            with self.subTest(heading=heading):
                self.assertIsNone(explicit_acceptance(heading + "\n- 保留原文"))

    def test_quoted_fenced_and_indented_examples_ignored(self):
        request = (
            "> **Acceptance criteria**\n"
            "- 引用条目\n"
            "```\n"
            "**验收标准**\n"
            "- 围栏条目\n"
            "```\n"
            "    - 缩进条目\n"
        )
        self.assertIsNone(explicit_acceptance(request))

    def test_duplicate_heading_raises(self):
        with self.assertRaises(ValueError):
            explicit_acceptance(
                "**验收标准**\n- 第一项\n**验收标准**\n- 第二项"
            )


class ChineseNumberedMarkerTest(unittest.TestCase):
    def test_full_width_numbered_markers(self):
        self.assertEqual(
            explicit_acceptance("**验收条件**：\n１．保留原文\n２）继续同一个目标"),
            ["保留原文", "继续同一个目标"],
        )

    def test_ascii_digits_with_chinese_punctuation(self):
        self.assertEqual(
            explicit_acceptance("验收项：\n1、标签\n3．另一个"),
            ["标签", "另一个"],
        )

    def test_ascii_digit_full_width_and_ascii_paren(self):
        self.assertEqual(
            explicit_acceptance("**Acceptance criteria**\n1. First\n２. Second\n3）Third"),
            ["First", "Second", "Third"],
        )

    def test_existing_ascii_list_syntax_preserved(self):
        self.assertEqual(
            explicit_acceptance("Acceptance criteria\n- Dash\n* Star\n+ Plus\n2) Paren"),
            ["Dash", "Star", "Plus", "Paren"],
        )

    def test_duplicate_labels_and_limit(self):
        with self.assertRaises(ValueError):
            explicit_acceptance(
                "验收标准\n" + "\n".join(f"{i}、标签{i}" for i in range(1, 23))
            )
        self.assertEqual(
            explicit_acceptance("验收标准\n1、相同\n1、相同"),
            ["相同"],
        )


if __name__ == "__main__":
    unittest.main()
