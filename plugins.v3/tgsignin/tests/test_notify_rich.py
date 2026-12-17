# -*- coding: utf-8 -*-
"""通知结构化内容回归：统一入口的结构、通知类型与参数透传。"""

import tests  # noqa: F401  触发宿主桩路径注入
import unittest

from app.schemas.types import MessageType
from tgsignin import TgSignin, _text_content


class TestTextContent(unittest.TestCase):
    """_text_content 的结构契约。"""

    def test_structure(self):
        """标题与逐行正文转为结构化段落。"""
        content = _text_content("【Telegram 签到】", "账号A：成功\n账号B：失败")
        self.assertEqual(content.title, "【Telegram 签到】")
        self.assertEqual(
            [block.text for block in content.blocks], ["账号A：成功", "账号B：失败"]
        )

    def test_keeps_raw_text_for_host_rendering(self):
        """账号显示名或回复里的尖括号与 & 原样保留，由宿主统一转义。"""
        content = _text_content("【Telegram 登录】", "<A&B> 登录失败")
        self.assertEqual(content.blocks[0].text, "<A&B> 登录失败")

    def test_empty_text(self):
        """没有正文时只保留标题。"""
        content = _text_content("【Telegram 签到】", "")
        self.assertEqual(content.title, "【Telegram 签到】")
        self.assertEqual(content.blocks, [])

    def test_notification_types_declare_samples(self):
        """通知类型声明纯静态并带完整样本。"""
        types = TgSignin.get_notification_types()
        self.assertEqual(
            [item.type for item in types],
            ["signin_result", "login_notice", "command_reply", "status"],
        )
        for item in types:
            self.assertIsNotNone(item.sample)
            self.assertIsNotNone(item.sample.content)
            self.assertTrue(item.sample.title)


class TestNotifySendsStructured(unittest.TestCase):
    """统一通知入口实际带结构化内容，并透传渠道参数。"""

    def test_notify_attaches_structured_content(self):
        """标题与正文原样保留，同时附带结构化内容与通知类型。"""
        plugin = TgSignin()
        plugin._notify(
            "【Telegram 签到状态】",
            "账号A：成功\n账号B：失败",
            notice_type="status",
        )
        message = plugin.messages[-1]
        self.assertEqual(message.get("notice_type"), "status")
        self.assertEqual(message.get("title"), "【Telegram 签到状态】")
        self.assertEqual(message.get("text"), "账号A：成功\n账号B：失败")
        content = message.get("rich_content")
        self.assertIsNotNone(content)
        self.assertEqual(content.title, "【Telegram 签到状态】")
        self.assertEqual(
            [block.text for block in content.blocks], ["账号A：成功", "账号B：失败"]
        )
        self.assertNotIn("rich_message", message)

    def test_notify_keeps_channel_and_mtype(self):
        """命令回执的渠道、用户与消息类型不被统一入口吞掉。"""
        plugin = TgSignin()
        plugin._notify(
            "Telegram 登录",
            "找不到账号 demo",
            mtype=MessageType.Plugin,
            channel=None,
            source=None,
            userid="42",
        )
        message = plugin.messages[-1]
        self.assertEqual(message.get("mtype"), MessageType.Plugin)
        self.assertEqual(message.get("userid"), "42")
        self.assertEqual(message.get("notice_type"), "command_reply")
