# -*- coding: utf-8 -*-
"""通知富文本回归：统一入口的结构、转义与参数透传。"""

import tests  # noqa: F401  触发宿主桩路径注入
import unittest

from app.schemas.types import MessageType
from tgsignin import TgSignin, _rich_notification


class TestRichNotification(unittest.TestCase):
    """_rich_notification 的结构契约。"""

    def test_structure(self):
        """标题、分隔线与逐行正文。"""
        rich = _rich_notification("【Telegram 签到】", "账号A：成功\n账号B：失败")
        self.assertTrue(rich.startswith("<h3>【Telegram 签到】</h3>"))
        self.assertIn("<hr/>", rich)
        self.assertIn("<p>账号A：成功</p>", rich)
        self.assertIn("<p>账号B：失败</p>", rich)

    def test_escape(self):
        """账号显示名或回复里的尖括号与 & 必须转义。"""
        rich = _rich_notification("【Telegram 登录】", "<A&B> 登录失败")
        self.assertIn("&lt;A&amp;B&gt;", rich)
        self.assertNotIn("<A&B>", rich)

    def test_empty_text(self):
        """没有正文时只保留标题，不画空分隔线。"""
        rich = _rich_notification("【Telegram 签到】", "")
        self.assertEqual(rich, "<h3>【Telegram 签到】</h3>")


class TestNotifySendsRich(unittest.TestCase):
    """统一通知入口实际带富文本，并透传渠道参数。"""

    def test_notify_attaches_rich(self):
        """标题与正文原样保留，同时附带 HTML 富文本。"""
        plugin = TgSignin()
        plugin._notify("【Telegram 签到状态】", "账号A：成功\n账号B：失败")
        message = plugin.messages[-1]
        self.assertEqual(message.get("rich_message_format"), "html")
        self.assertEqual(message.get("title"), "【Telegram 签到状态】")
        self.assertEqual(message.get("text"), "账号A：成功\n账号B：失败")
        rich = message.get("rich_message") or ""
        self.assertIn("<h3>【Telegram 签到状态】</h3>", rich)
        self.assertIn("<p>账号A：成功</p>", rich)
        self.assertIn("<p>账号B：失败</p>", rich)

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
