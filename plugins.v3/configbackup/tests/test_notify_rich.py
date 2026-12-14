# -*- coding: utf-8 -*-
"""
通知富文本回归：结构、转义与发送参数。

锁定与特效字幕监控 / 保种空间守护一致的富文本格式，同时确认纯文本正文
保持原样（不支持富文本的渠道仍能拿到完整信息）。
"""

from unittest import mock
import unittest

import tests  # noqa: F401  触发宿主桩路径注入

from configbackup import ConfigBackup, _rich_notification
from tests.test_boundary import _BoundaryBase


class TestRichNotification(unittest.TestCase):
    """_rich_notification 的结构契约。"""

    def test_structure(self):
        """标题、分隔线与逐行正文。"""
        rich = _rich_notification("【配置备份完成】", "已备份 3 项\n上传 WebDAV 成功")
        self.assertTrue(rich.startswith("<h3>【配置备份完成】</h3>"))
        self.assertIn("<hr/>", rich)
        self.assertIn("<p>已备份 3 项</p>", rich)
        self.assertIn("<p>上传 WebDAV 成功</p>", rich)

    def test_escape(self):
        """文件名或错误信息里的尖括号与 & 必须转义。"""
        rich = _rich_notification("【配置备份失败】", "目录 <A&B> 不可写")
        self.assertIn("&lt;A&amp;B&gt;", rich)
        self.assertNotIn("<A&B>", rich)

    def test_warning_bold(self):
        """告警行加粗，普通行保持普通段落。"""
        rich = _rich_notification("【配置备份】", "⚠️ 备份数量超过上限")
        self.assertIn("<p><b>⚠️ 备份数量超过上限</b></p>", rich)

    def test_empty_text(self):
        """没有正文时只保留标题，不画空分隔线。"""
        rich = _rich_notification("【配置备份完成】", "")
        self.assertEqual(rich, "<h3>【配置备份完成】</h3>")


class TestBackupNotifyRich(_BoundaryBase):
    """备份完成通知实际携带富文本参数。"""

    def test_backup_notification_includes_rich_message(self):
        """成功备份的通知同时带 HTML 富文本，纯文本保持原样。"""
        self.plugin._notify = True
        with mock.patch.object(
            ConfigBackup,
            "_ConfigBackup__run_backup",
            return_value=(True, "备份成功"),
        ):
            ok, _msg = self.plugin._ConfigBackup__backup()
        self.assertTrue(ok)
        notices = [
            item[1]
            for item in self.plugin._stub_messages
            if item[1].get("title") == "【配置备份完成】"
        ]
        self.assertEqual(len(notices), 1, "应发送一条配置备份完成通知")
        notice = notices[0]
        self.assertEqual(notice.get("rich_message_format"), "html")
        self.assertEqual(notice.get("text"), "备份成功")
        rich = notice.get("rich_message") or ""
        self.assertIn("<h3>【配置备份完成】</h3>", rich)
        self.assertIn("<p>备份成功</p>", rich)
