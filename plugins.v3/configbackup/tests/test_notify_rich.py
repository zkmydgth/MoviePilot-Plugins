# -*- coding: utf-8 -*-
"""
通知结构化内容回归：段落拆分、字段与发送参数。

锁定结构化通知契约，同时确认纯文本正文保持原样（不支持富文本的渠道
仍能拿到完整信息）。
"""

from unittest import mock
import unittest

import tests  # noqa: F401  触发宿主桩路径注入

from configbackup import ConfigBackup, _text_content
from tests.test_boundary import _BoundaryBase


class TestTextContent(unittest.TestCase):
    """_text_content 的结构契约。"""

    def test_structure(self):
        """标题与逐行正文转为结构化段落。"""
        content = _text_content("【配置备份完成】", "已备份 3 项\n上传 WebDAV 成功")
        self.assertEqual(content.title, "【配置备份完成】")
        self.assertEqual(
            [block.text for block in content.blocks],
            ["已备份 3 项", "上传 WebDAV 成功"],
        )

    def test_keeps_raw_text_for_host_rendering(self):
        """文件名或错误信息里的尖括号与 & 原样保留，由宿主统一转义。"""
        content = _text_content("【配置备份失败】", "目录 <A&B> 不可写")
        self.assertEqual(content.blocks[0].text, "目录 <A&B> 不可写")

    def test_empty_text(self):
        """没有正文时只保留标题。"""
        content = _text_content("【配置备份完成】", "")
        self.assertEqual(content.title, "【配置备份完成】")
        self.assertEqual(content.blocks, [])

    def test_notification_types_declare_samples(self):
        """通知类型声明纯静态并带完整样本。"""
        self.assertTrue(ConfigBackup.plugin_icon)
        self.assertTrue(ConfigBackup.plugin_name)
        types = ConfigBackup.get_notification_types()
        self.assertEqual(
            [item.type for item in types],
            ["backup_success", "backup_failed", "restore_done", "guard_paused", "guard_decision"],
        )
        for item in types:
            self.assertIsNotNone(item.sample)
            self.assertIsNotNone(item.sample.content)
            self.assertTrue(item.sample.title)


class TestBackupNotifyStructured(_BoundaryBase):
    """备份完成通知实际携带结构化内容与通知类型。"""

    def test_backup_notification_includes_structured_content(self):
        """成功备份的通知同时带结构化内容，纯文本保持原样。"""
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
        self.assertEqual(notice.get("notice_type"), "backup_success")
        self.assertEqual(notice.get("text"), "备份成功")
        content = notice.get("rich_content")
        self.assertIsNotNone(content)
        self.assertEqual(content.title, "【配置备份完成】")
        self.assertEqual(content.blocks[0].text, "备份成功")
        self.assertNotIn("rich_message", notice)

    def test_failed_backup_uses_failed_notice_type(self):
        """失败备份使用独立通知类型。"""
        self.plugin._notify = True
        with mock.patch.object(
            ConfigBackup,
            "_ConfigBackup__run_backup",
            return_value=(False, "数据库备份失败"),
        ):
            ok, _msg = self.plugin._ConfigBackup__backup()
        self.assertFalse(ok)
        notice = self.plugin._stub_messages[-1][1]
        self.assertEqual(notice.get("notice_type"), "backup_failed")
        self.assertEqual(notice.get("rich_content").blocks[0].text, "数据库备份失败")
