# -*- coding: utf-8 -*-
"""通知结构化内容回归：段落拆分、字段与纯文本信息量一致。"""

import tests  # noqa: F401  触发宿主桩路径注入
import unittest

from varietyguard import VarietyGuard, _text_content


class TestTextContent(unittest.TestCase):
    """_text_content 的结构契约。"""

    def test_structure(self):
        """标题与逐行正文转为结构化段落。"""
        content = _text_content("【综艺正片守卫】运行统计", "累计跳过 12 个\n最近一次：现在就出发")
        self.assertEqual(content.title, "【综艺正片守卫】运行统计")
        self.assertEqual(
            [block.text for block in content.blocks],
            ["累计跳过 12 个", "最近一次：现在就出发"],
        )

    def test_keeps_raw_text_for_host_rendering(self):
        """片名或文件名里的尖括号与 & 原样保留，由宿主按渠道统一转义。"""
        content = _text_content("【综艺正片守卫】已跳过 1 个非正片文件", "媒体：<A&B>")
        self.assertEqual(content.blocks[0].text, "媒体：<A&B>")

    def test_empty_text(self):
        """没有正文时只保留标题。"""
        content = _text_content("【综艺正片守卫】统计已重置", "")
        self.assertEqual(content.title, "【综艺正片守卫】统计已重置")
        self.assertEqual(content.blocks, [])

    def test_notification_types_declare_samples(self):
        """通知类型声明纯静态并带完整样本。"""
        types = VarietyGuard.get_notification_types()
        self.assertEqual(
            [item.type for item in types],
            ["skip", "full_skip", "patch_degraded", "patch_failed", "stats", "stats_reset"],
        )
        for item in types:
            self.assertIsNotNone(item.sample)
            self.assertIsNotNone(item.sample.content)
            self.assertTrue(item.sample.title)
