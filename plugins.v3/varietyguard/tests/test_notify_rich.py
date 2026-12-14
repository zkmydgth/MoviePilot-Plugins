# -*- coding: utf-8 -*-
"""通知富文本回归：结构、转义与纯文本信息量一致。"""

import tests  # noqa: F401  触发宿主桩路径注入
import unittest

from varietyguard import _rich_notification


class TestRichNotification(unittest.TestCase):
    """_rich_notification 的结构契约。"""

    def test_structure(self):
        """标题、分隔线与逐行正文。"""
        rich = _rich_notification("【综艺正片守卫】运行统计", "累计跳过 12 个\n最近一次：现在就出发")
        self.assertTrue(rich.startswith("<h3>【综艺正片守卫】运行统计</h3>"))
        self.assertIn("<hr/>", rich)
        self.assertIn("<p>累计跳过 12 个</p>", rich)
        self.assertIn("<p>最近一次：现在就出发</p>", rich)

    def test_escape(self):
        """片名或文件名里的尖括号与 & 必须转义。"""
        rich = _rich_notification("【综艺正片守卫】已跳过 1 个非正片文件", "媒体：<A&B>")
        self.assertIn("&lt;A&amp;B&gt;", rich)
        self.assertNotIn("<A&B>", rich)

    def test_empty_text(self):
        """没有正文时只保留标题，不画空分隔线。"""
        rich = _rich_notification("【综艺正片守卫】统计已重置", "")
        self.assertEqual(rich, "<h3>【综艺正片守卫】统计已重置</h3>")
