# -*- coding: utf-8 -*-
"""
综艺正片守卫回归测试。

覆盖四类风险（每条都对应一处可能写错的判定，变异脚本会逐条攻击）：

  A. 作用域：只在「电视剧 + 分类含综艺」生效，其它媒体一律放行
  B. 判定：排除词命中才跳过；白名单优先；坏正则不得崩
  C. 静默语义：全为非正片时改写成宿主的「无候选」跳过（不产生失败记录）
  D. 安全边界：试运行不过滤、异常放行、补丁可装可卸、失配不抛
  E. 词表同步：镜像写入目标规则、已一致时不写、缺配置/缺规则/词表异常/写入失败都不得动规则
"""

import asyncio
import json
import re
import time
import unittest
from types import SimpleNamespace

import tests  # noqa: F401  触发宿主桩路径注入

from app.application import configuration as stub_configuration
from app.application import rules as stub_rules
from app.chain.transfer import workflow as stub_workflow
from app.modules.filemanager import transhandler as stub_transhandler
from app.schemas.types import MediaType, SystemConfigKey
from app.sdk import scheduler as stub_scheduler
from varietyguard import VarietyGuard


class FakeHttpRequest:
    """FastAPI Request 的最小替身：只实现本插件用到的两个入口。"""

    def __init__(self, query=None, body=None):
        """保存查询参数与待返回的 JSON 体。"""
        self.query_params = dict(query or {})
        self._body = body

    async def json(self):
        """返回预置 JSON 体；没有体时抛错，模拟真实请求的空体。"""
        if self._body is None:
            raise ValueError("请求体为空或不是 JSON")
        return self._body


class FakeMedia:
    """媒体信息替身：只提供插件判定用到的字段。"""

    def __init__(self, title="现在就出发", year="2023", mtype=MediaType.TV,
                 library_category="综艺", category="综艺"):
        self.title = title
        self.year = year
        self.type = mtype
        self.library_category = library_category
        self.category = category
        self.metadata_category = ""


class FakeSubmissionCollector:
    """MP 3.3.1 整理回执收集器的最小复刻。

    只保留与本插件相关的语义：``expect`` 冻结候选，``record`` 逐项消账，
    收尾时把仍未消账的候选按整批结果兜底成 skipped / failed。
    """

    def __init__(self, enabled=True):
        """按宿主参数决定是否真的收集回执。"""
        self.enabled = enabled
        self.items = []
        self._pending = {}

    def expect(self, file_items):
        """冻结候选快照（宿主在调用建任务入口之前执行）。"""
        if self.enabled:
            self._pending.update(
                {(item.storage, item.path): item for item, _bluray in file_items}
            )

    def record(self, fileitem, state, message=None, *, target_dir=None):
        """登记单项回执，并从待执行清单里消账。"""
        if not self.enabled:
            return
        self._pending.pop((fileitem.storage, fileitem.path), None)
        self.items.append(
            {
                "path": fileitem.path,
                "state": state,
                "message": message,
                "success": state in {"accepted", "completed", "retry_wait", "skipped"},
            }
        )

    def result(self, success, message=""):
        """收尾：未消账的候选按整批结果兜底。"""
        for pending in list(self._pending.values()):
            self.record(pending, "skipped" if success else "failed", message)
        return self.items


class PlanResult:
    """整理候选的轻量视图：保留旧断言读取 ``items`` 的习惯写法。"""

    def __init__(self, raw_items, kept_items):
        """记录原始候选与真正会被建任务的候选。"""
        self.raw_items = raw_items
        self.kept_items = kept_items
        self.skip_reason = None
        self.items = tuple(
            SimpleNamespace(
                sequence=index,
                source_fileitem={"name": name, "path": path},
            )
            for index, (name, path) in enumerate(kept_items)
        )


class VarietyGuardTestCase(unittest.TestCase):
    """插件核心行为的公共夹具。"""

    def setUp(self) -> None:
        """为每个用例准备全新插件实例，避免状态串味。"""
        self.plugin = VarietyGuard()

    def tearDown(self) -> None:
        """卸载补丁，避免污染其它用例。"""
        self.plugin.stop_service()

    def _enable(self, **overrides):
        """按配置启用插件。"""
        config = {
            "enabled": True,
            "dry_run": False,
            "exclude_keywords": "先导\n花絮\n加更\n纯享\nPrologue",
            "allow_keywords": "正片",
            "scope_media_types": "电视剧",
            "scope_categories": "综艺",
        }
        config.update(overrides)
        self.plugin.init_plugin(config)
        return self.plugin

    def _plan(self, mediainfo, items, download_hash="hash-test", preview=False, flush=True):
        """调用宿主（已被包装）的建任务入口，并按需结算本批次。"""
        raw = [(SimpleNamespace(name=name, path=path), False) for name, path in items]
        result = stub_workflow.TransferWorkflowOwner()._build_transfer_tasks(
            file_items=raw,
            mediainfo=mediainfo,
            download_hash=download_hash,
            preview=preview,
        )
        kept = [(item.name, item.path) for item, _is_bluray in result["file_items"]]
        if flush:
            self.plugin._flush_pending_batches()
        return PlanResult(items, kept)

    def _plan_via_plan_seam(self, mediainfo, items, preview=False, flush=True):
        """走回落接缝：调用宿主（已被包装）的整理计划方法。"""
        stub_transhandler.set_pending_items(items)
        checkpoint = stub_transhandler.TransHandler().plan_transfer(
            planning_input=None, meta=None, mediainfo=mediainfo, preview=preview
        )
        if flush:
            self.plugin._flush_pending_batches()
        return checkpoint

    def _drop_candidate_seam(self) -> None:
        """移除宿主候选接缝，模拟 MoviePilot 升级后方法改名。"""
        original = stub_workflow.TransferWorkflowOwner._build_transfer_tasks
        del stub_workflow.TransferWorkflowOwner._build_transfer_tasks
        self.addCleanup(
            setattr,
            stub_workflow.TransferWorkflowOwner,
            "_build_transfer_tasks",
            original,
        )

    # ---------------- A. 作用域 ----------------

    def test_variety_skips_non_main_episode(self):
        """综艺整季包：先导片被剔除，正片保留。"""
        self._enable()
        checkpoint = self._plan(
            FakeMedia(),
            [
                ("现在就出发.正片.S04E01.mkv", "/dl/现在就出发.S04/现在就出发.正片.S04E01.mkv"),
                ("现在就出发.先导片.S04E01.Prologue.mkv",
                 "/dl/现在就出发.S04/现在就出发.先导片.S04E01.Prologue.mkv"),
            ],
        )
        names = [item.source_fileitem["name"] for item in checkpoint.items]
        self.assertEqual(names, ["现在就出发.正片.S04E01.mkv"])
        self.assertEqual([item.sequence for item in checkpoint.items], [0])
        self.assertIsNone(checkpoint.skip_reason)

    def test_other_media_types_untouched(self):
        """非综艺内容（分类=国产剧）命中同名词也不得被过滤。"""
        self._enable()
        checkpoint = self._plan(
            FakeMedia(title="某剧", library_category="国产剧", category="国产剧"),
            [
                ("某剧.花絮.S01E01.mkv", "/dl/某剧.S01/某剧.花絮.S01E01.mkv"),
                ("某剧.S01E02.mkv", "/dl/某剧.S01/某剧.S01E02.mkv"),
            ],
        )
        self.assertEqual(len(checkpoint.items), 2)

    def test_movie_media_type_untouched(self):
        """电影类型不在作用域内。"""
        self._enable()
        checkpoint = self._plan(
            FakeMedia(title="某电影", mtype=MediaType.MOVIE,
                      library_category="外语电影", category="外语电影"),
            [("某电影.预告.mkv", "/dl/某电影.预告.mkv")],
        )
        self.assertEqual(len(checkpoint.items), 1)

    def test_scope_categories_empty_means_all(self):
        """分类作用域留空时只按媒体类型判定。"""
        self._enable(scope_categories="")
        checkpoint = self._plan(
            FakeMedia(title="某剧", library_category="国产剧", category="国产剧"),
            [("某剧.花絮.S01E01.mkv", "/dl/某剧.花絮.S01E01.mkv")],
        )
        self.assertEqual(len(checkpoint.items), 0)
        # 新语义：候选被摘干净即可，不再写 skip_reason（那会被记成整理失败）
        self.assertIsNone(checkpoint.skip_reason)

    # ---------------- B. 判定 ----------------

    def test_allowlist_wins_over_exclude(self):
        """白名单优先：同时含「正片」与「花絮」时保留。"""
        self._enable()
        checkpoint = self._plan(
            FakeMedia(),
            [("现在就出发.S04E01.正片花絮.mkv", "/dl/现在就出发.S04/现在就出发.S04E01.正片花絮.mkv")],
        )
        self.assertEqual(len(checkpoint.items), 1)

    def test_invalid_regex_is_ignored(self):
        """非法正则不得抛错，也不得误判为命中。"""
        self._enable(exclude_keywords="[\n先导")
        checkpoint = self._plan(
            FakeMedia(),
            [
                ("现在就出发.S04E01.mkv", "/dl/现在就出发.S04/现在就出发.S04E01.mkv"),
                ("现在就出发.先导片.S04E01.mkv", "/dl/现在就出发.S04/现在就出发.先导片.S04E01.mkv"),
            ],
        )
        self.assertEqual(len(checkpoint.items), 1)

    def test_match_full_path_mode(self):
        """开启路径匹配时，目录名含关键词会被一并命中（已知风险行为）。"""
        self._enable(match_full_path=True)
        checkpoint = self._plan(
            FakeMedia(),
            [
                ("现在就出发.S04E01.mkv", "/dl/现在就出发.先导片合集/现在就出发.S04E01.mkv"),
                ("现在就出发.S04E02.mkv", "/dl/现在就出发/现在就出发.S04E02.mkv"),
            ],
        )
        self.assertEqual(len(checkpoint.items), 1)
        self.assertEqual(checkpoint.items[0].source_fileitem["name"], "现在就出发.S04E02.mkv")

    # ---------------- C. 静默语义 ----------------

    def test_all_non_main_leaves_no_candidate_or_record(self):
        """候选全为非正片时从本轮候选里摘干净：不建任务、不产生失败记录。"""
        self._enable()
        checkpoint = self._plan(
            FakeMedia(),
            [
                ("现在就出发.先导片.S04E01.mkv", "/dl/现在就出发.S04/现在就出发.先导片.S04E01.mkv"),
                ("现在就出发.纯享.S04E01.mkv", "/dl/现在就出发.S04/现在就出发.纯享.S04E01.mkv"),
            ],
        )
        self.assertEqual(checkpoint.items, ())
        # 不再借用宿主的 skip_reason（那会被当成整理失败并留失败历史）
        self.assertIsNone(checkpoint.skip_reason)
        stats = self.plugin.get_data("stats")
        self.assertEqual(stats["full_skip_runs"], 1)

    def test_no_hit_keeps_checkpoint_identity(self):
        """没有命中时不做任何改写。"""
        self._enable()
        checkpoint = self._plan(
            FakeMedia(),
            [("现在就出发.S04E01.mkv", "/dl/现在就出发.S04/现在就出发.S04E01.mkv")],
        )
        self.assertEqual(len(checkpoint.items), 1)
        self.assertIsNone(checkpoint.skip_reason)

    def test_single_file_plan_untouched(self):
        """没有候选时原样放行，不产生任何改写。"""
        self._enable()
        checkpoint = self._plan(FakeMedia(), [])
        self.assertEqual(checkpoint.items, ())
        self.assertIsNone(checkpoint.skip_reason)

    def test_stats_and_records_written(self):
        """过滤后写入统计与记录。"""
        self._enable()
        self._plan(
            FakeMedia(),
            [("现在就出发.先导片.S04E01.mkv", "/dl/x/现在就出发.先导片.S04E01.mkv")],
        )
        stats = self.plugin.get_data("stats")
        self.assertEqual(stats["total_skipped"], 1)
        self.assertEqual(stats["by_keyword"]["先导"], 1)
        records = self.plugin.get_data("records")
        self.assertEqual(records[0]["keyword"], "先导")
        self.assertTrue(records[0]["applied"])
        self.assertEqual(records[0]["scope"], "all")

    def test_partial_skip_respects_notify_switch(self):
        """部分跳过时遵守通知开关：关闭则不发送。"""
        self._enable()
        self._plan(
            FakeMedia(),
            [
                ("现在就出发.先导片.S04E01.mkv", "/dl/x/先导片.mkv"),
                ("现在就出发.S04E02.mkv", "/dl/x/正片.mkv"),
            ],
        )
        self.assertEqual(self.plugin.sent_messages, [])

    def test_notify_when_enabled(self):
        """通知开关打开时发送一条跳过消息。"""
        self._enable(notify=True)
        self._plan(
            FakeMedia(),
            [
                ("现在就出发.先导片.S04E01.mkv", "/dl/x/先导片.mkv"),
                ("现在就出发.S04E02.mkv", "/dl/x/正片.mkv"),
            ],
        )
        self.assertEqual(len(self.plugin.sent_messages), 1)
        self.assertIn("跳过", self.plugin.sent_messages[0]["title"])
        message = self.plugin.sent_messages[0]
        self.assertEqual(message.get("notice_type"), "skip")
        content = message.get("rich_content")
        self.assertIsNotNone(content)
        self.assertEqual(content.title, message["title"])
        self.assertEqual(content.fields[0].value, "现在就出发 (2023)")
        self.assertEqual(content.fields[1].value, "1 个")

    def test_full_skip_notifies_even_when_switch_off(self):
        """本批次一个正片都没保留时必须发通知（即使通知开关关闭），并单独计数。"""
        self._enable()
        checkpoint = self._plan(
            FakeMedia(),
            [
                ("现在就出发.先导片.S04E01.mkv", "/dl/x/先导片.mkv"),
                ("现在就出发.纯享.S04E01.mkv", "/dl/x/纯享.mkv"),
            ],
        )
        self.assertEqual(checkpoint.items, ())
        self.assertEqual(len(self.plugin.sent_messages), 1)
        self.assertIn("均为非正片", self.plugin.sent_messages[0]["title"])
        # 标题与内容一致：正文要列出本批次全部命中文件
        self.assertIn("先导片.S04E01", self.plugin.sent_messages[0]["text"])
        self.assertIn("纯享.S04E01", self.plugin.sent_messages[0]["text"])
        stats = self.plugin.get_data("stats")
        self.assertEqual(stats["full_skip_runs"], 1)
        self.assertEqual(stats["total_skipped"], 2)
        records = self.plugin.get_data("records")
        self.assertTrue(all(record["scope"] == "all" for record in records))

    def test_batch_files_merge_into_one_notification(self):
        """同一种子的多个文件（宿主逐文件回调）只发一条汇总通知。"""
        self._enable(notify=True)
        self._plan(
            FakeMedia(),
            [
                ("现在就出发.先导片.S04E01.mkv", "/dl/x/先导片.S04E01.mkv"),
                ("现在就出发.S04E01.mkv", "/dl/x/正片.S04E01.mkv"),
            ],
            download_hash="hash-batch",
            flush=False,
        )
        self._plan(
            FakeMedia(),
            [("现在就出发.纯享.S04E02.mkv", "/dl/x/纯享.S04E02.mkv")],
            download_hash="hash-batch",
            flush=False,
        )
        self.assertEqual(self.plugin.sent_messages, [])
        self.plugin._flush_pending_batches()
        self.assertEqual(len(self.plugin.sent_messages), 1)
        message = self.plugin.sent_messages[0]
        self.assertIn("2 个非正片", message["title"])
        self.assertIn("保留 1 个正片", message["text"])
        self.assertIn("先导片.S04E01", message["text"])
        self.assertIn("纯享.S04E02", message["text"])

    def test_different_files_notify_separately(self):
        """不同文件各自汇总，不互相吞并。"""
        self._enable(notify=True)
        self._plan(
            FakeMedia(),
            [("现在就出发.先导片.S04E01.mkv", "/dl/a/先导片.mkv")],
            download_hash="hash-a",
            flush=False,
        )
        self._plan(
            FakeMedia(),
            [("现在就出发.纯享.S04E01.mkv", "/dl/b/纯享.mkv")],
            download_hash="hash-b",
            flush=False,
        )
        self.plugin._flush_pending_batches()
        self.assertEqual(len(self.plugin.sent_messages), 2)

    def test_same_file_across_torrents_notifies_once(self):
        """同一文件被多个站点重复下载（不同种子 hash）时只通知一次。"""
        self._enable(notify=True)
        items = [("现在就出发.先导片.S04E01.mkv", "/dl/a/先导片.S04E01.mkv")]
        self._plan(FakeMedia(), items, download_hash="hash-a")
        self._plan(FakeMedia(), items, download_hash="hash-b")
        self.assertEqual(len(self.plugin.sent_messages), 1)
        self.assertEqual(self.plugin.get_data("stats")["total_skipped"], 1)

    def test_notify_dedupe_survives_plugin_reload(self):
        """通知去重台账落盘：插件重载（内存清空）后同一文件不再重复通知。"""
        self._enable(notify=True)
        items = [("现在就出发.先导片.S04E01.mkv", "/dl/x/先导片.S04E01.mkv")]
        self._plan(FakeMedia(), items, download_hash="hash-reload")
        self.assertEqual(len(self.plugin.sent_messages), 1)

        reloaded = VarietyGuard()
        for key, value in (self.plugin.get_data() or {}).items():
            reloaded.save_data(key, value)
        reloaded._notified_files = reloaded._load_notified_files()
        # 模拟重载后的同一插件实例：内存台账从插件数据恢复，而不是空表
        self.plugin._notified_files = reloaded._notified_files
        self._plan(FakeMedia(), items, download_hash="hash-other")
        self.assertEqual(len(self.plugin.sent_messages), 1)
        self.assertEqual(self.plugin.get_data("stats")["total_skipped"], 1)

    def test_batch_lists_only_files_not_notified_before(self):
        """同一批次混有已通知文件时，只列出真正的新文件，并说明忽略数量。"""
        self._enable(notify=True)
        old = ("现在就出发.先导片.S04E01.mkv", "/dl/a/先导片.S04E01.mkv")
        self._plan(FakeMedia(), [old], download_hash="hash-old")
        self._plan(
            FakeMedia(),
            [old, ("现在就出发.纯享.S04E02.mkv", "/dl/b/纯享.S04E02.mkv")],
            download_hash="hash-new",
        )
        self.assertEqual(len(self.plugin.sent_messages), 2)
        latest = self.plugin.sent_messages[1]
        self.assertNotIn("S04E01", latest["text"])
        self.assertIn("S04E02", latest["text"])
        self.assertIn("1 个同一文件", latest["text"])

    def test_repeated_scan_does_not_notify_twice(self):
        """同一批次重复扫描（文件集合相同）不重复通知、不重复计数。"""
        self._enable(notify=True)
        items = [("现在就出发.先导片.S04E01.mkv", "/dl/x/先导片.mkv")]
        self._plan(FakeMedia(), items, download_hash="hash-repeat")
        self._plan(FakeMedia(), items, download_hash="hash-repeat")
        self.assertEqual(len(self.plugin.sent_messages), 1)
        self.assertEqual(self.plugin.get_data("stats")["total_skipped"], 1)

    def test_notify_dedupe_lasts_across_former_ttl_window(self):
        """去重台账长期有效：超过原 6 小时窗口后同一文件不再重复通知。"""
        self._enable(notify=True)
        items = [("现在就出发.先导片.S04E01.mkv", "/dl/x/先导片.S04E01.mkv")]
        self._plan(FakeMedia(), items, download_hash="hash-t0")
        self.assertEqual(len(self.plugin.sent_messages), 1)

        # 把台账时间戳回拨 7 天：旧实现的 6 小时窗口此时已经过期
        stamps = {key: time.time() - 7 * 86400 for key in self.plugin._notified_files}
        self.plugin.save_data("notified_files", {"items": stamps})
        self.plugin._notified_files = self.plugin._load_notified_files()

        self._plan(FakeMedia(), items, download_hash="hash-t1")
        self.assertEqual(len(self.plugin.sent_messages), 1)
        self.assertEqual(self.plugin.get_data("stats")["total_skipped"], 1)

    def test_full_skip_forced_notice_is_deduped_long_term(self):
        """全跳过强制提醒同样走长期台账：同一文件不会反复强制推送。"""
        self._enable()
        items = [("现在就出发.先导片.S04E01.mkv", "/dl/x/先导片.S04E01.mkv")]
        self._plan(FakeMedia(), items, download_hash="hash-full-1")
        self.assertEqual(len(self.plugin.sent_messages), 1)
        self.assertIn("均为非正片", self.plugin.sent_messages[0]["title"])

        stamps = {key: time.time() - 7 * 86400 for key in self.plugin._notified_files}
        self.plugin.save_data("notified_files", {"items": stamps})
        self.plugin._notified_files = self.plugin._load_notified_files()

        self._plan(FakeMedia(), items, download_hash="hash-full-2")
        self.assertEqual(len(self.plugin.sent_messages), 1)
        self.assertEqual(self.plugin.get_data("stats")["total_skipped"], 1)

    def test_preview_filters_without_records_or_notify(self):
        """预览只反映真实结果，不记账、不发通知。"""
        self._enable(notify=True)
        checkpoint = self._plan(
            FakeMedia(),
            [("现在就出发.先导片.S04E01.mkv", "/dl/x/先导片.mkv")],
            preview=True,
        )
        self.assertEqual(checkpoint.items, ())
        self.assertEqual(self.plugin.sent_messages, [])
        self.assertEqual(self.plugin.get_data("stats"), None)

    def test_dry_run_counted_separately(self):
        """试运行命中不计入「累计跳过」，单独计数。"""
        self._enable(dry_run=True)
        self._plan(
            FakeMedia(),
            [
                ("现在就出发.先导片.S04E01.mkv", "/dl/x/先导片.mkv"),
                ("现在就出发.S04E02.mkv", "/dl/x/正片.mkv"),
            ],
        )
        stats = self.plugin.get_data("stats")
        self.assertEqual(stats.get("total_dry_run_hits"), 1)
        self.assertNotIn("total_skipped", stats)

    # ---------------- D. 安全边界 ----------------

    def test_dry_run_records_but_keeps_items(self):
        """试运行只记录，不执行过滤。"""
        self._enable(dry_run=True)
        checkpoint = self._plan(
            FakeMedia(),
            [("现在就出发.先导片.S04E01.mkv", "/dl/x/现在就出发.先导片.S04E01.mkv")],
        )
        self.assertEqual(len(checkpoint.items), 1)
        records = self.plugin.get_data("records")
        self.assertFalse(records[0]["applied"])

    def test_fail_open_on_internal_error(self):
        """内部异常必须放行原始计划。"""
        self._enable()
        original_text = VarietyGuard._candidate_text
        VarietyGuard._candidate_text = lambda self, item: (_ for _ in ()).throw(
            RuntimeError("boom")
        )
        try:
            checkpoint = self._plan(
                FakeMedia(),
                [("现在就出发.先导片.S04E01.mkv", "/dl/x/现在就出发.先导片.S04E01.mkv")],
            )
        finally:
            VarietyGuard._candidate_text = original_text
        self.assertEqual(len(checkpoint.items), 1)

    def test_missing_mediainfo_fail_open(self):
        """取不到媒体信息时不得过滤。"""
        self._enable()
        checkpoint = self._plan(None, [("现在就出发.先导片.mkv", "/dl/x/先导片.mkv")])
        self.assertEqual(len(checkpoint.items), 1)

    def test_patch_install_and_restore(self):
        """启用时装补丁、停用时还原原方法。"""
        original = stub_workflow.TransferWorkflowOwner._build_transfer_tasks
        self._enable()
        patched = stub_workflow.TransferWorkflowOwner._build_transfer_tasks
        self.assertIsNot(patched, original)
        self.plugin.stop_service()
        self.assertIs(stub_workflow.TransferWorkflowOwner._build_transfer_tasks, original)

    def test_reinit_does_not_stack_patches(self):
        """重复初始化不得叠加包装（原方法只被调用一次）。"""
        self._enable()
        self._enable()
        stub_workflow.reset_calls()
        self._plan(FakeMedia(library_category="国产剧"), [("x.mkv", "/dl/x.mkv")])
        self.assertEqual(stub_workflow.BUILD_CALLS, 1)

    def test_seam_missing_disables_without_raise(self):
        """两条接缝都缺失时只标记失败、推一次告警，不抛异常。"""
        candidate_original = stub_workflow.TransferWorkflowOwner._build_transfer_tasks
        plan_original = stub_transhandler.TransHandler.plan_transfer
        del stub_workflow.TransferWorkflowOwner._build_transfer_tasks
        del stub_transhandler.TransHandler.plan_transfer
        try:
            self._enable()
        finally:
            stub_workflow.TransferWorkflowOwner._build_transfer_tasks = candidate_original
            stub_transhandler.TransHandler.plan_transfer = plan_original
        self.assertEqual(self.plugin._patch_state, "failed")
        self.assertIn("_build_transfer_tasks", self.plugin._patch_message)
        self.assertIn("plan_transfer", self.plugin._patch_message)
        self.assertEqual(len(self.plugin.sent_messages), 1)
        self.assertIn("未生效", self.plugin.sent_messages[0]["title"])

    # ---------------- F. 双接缝回落与失效告警 ----------------

    def test_fallback_installs_plan_seam_when_candidate_seam_missing(self):
        """候选接缝缺失时回落到整理计划接缝：过滤仍生效，并推一条降级告警。"""
        self._drop_candidate_seam()
        plan_original = stub_transhandler.TransHandler.plan_transfer
        plugin = self._enable(notify=True)
        self.assertEqual(plugin._patch_mode, "plan")
        self.assertEqual(plugin._patch_state, "installed")
        self.assertIsNot(stub_transhandler.TransHandler.plan_transfer, plan_original)

        checkpoint = self._plan_via_plan_seam(
            FakeMedia(),
            [
                ("现在就出发.先导片.S04E01.mkv", "/dl/x/先导片.mkv"),
                ("现在就出发.S04E02.mkv", "/dl/x/正片.mkv"),
            ],
        )
        names = [item.source_fileitem["name"] for item in checkpoint.items]
        self.assertEqual(names, ["现在就出发.S04E02.mkv"])
        self.assertIsNone(checkpoint.skip_reason)

        messages = [m for m in plugin.sent_messages if "降级" in m["title"]]
        self.assertEqual(len(messages), 1)
        self.assertIn("失败记录", messages[0]["text"])
        self.assertEqual(plugin.get_data("patch_alert").get("level"), "degraded")

    def test_degraded_alert_not_repeated_on_reload(self):
        """同一降级原因只提醒一次：重复初始化不再打扰。"""
        self._drop_candidate_seam()
        plugin = self._enable(notify=True)
        first = len(plugin.sent_messages)
        self.assertEqual(first, 1)
        self._enable(notify=True)
        self.assertEqual(len(plugin.sent_messages), first)

    def test_failed_alert_not_repeated_on_reload(self):
        """两条接缝都缺失时也只提醒一次。"""
        candidate_original = stub_workflow.TransferWorkflowOwner._build_transfer_tasks
        plan_original = stub_transhandler.TransHandler.plan_transfer
        del stub_workflow.TransferWorkflowOwner._build_transfer_tasks
        del stub_transhandler.TransHandler.plan_transfer
        try:
            plugin = self._enable(notify=True)
            self.assertEqual(len(plugin.sent_messages), 1)
            self._enable(notify=True)
            self.assertEqual(len(plugin.sent_messages), 1)
        finally:
            stub_workflow.TransferWorkflowOwner._build_transfer_tasks = candidate_original
            stub_transhandler.TransHandler.plan_transfer = plan_original

    def test_recovered_candidate_seam_clears_alert(self):
        """恢复到主接缝后清空告警状态，下次失效仍会提醒。"""
        candidate_original = stub_workflow.TransferWorkflowOwner._build_transfer_tasks
        plan_original = stub_transhandler.TransHandler.plan_transfer
        del stub_workflow.TransferWorkflowOwner._build_transfer_tasks
        del stub_transhandler.TransHandler.plan_transfer
        try:
            plugin = self._enable(notify=True)
            self.assertEqual(plugin.get_data("patch_alert").get("level"), "failed")
            # 宿主修好：主接缝恢复
            stub_workflow.TransferWorkflowOwner._build_transfer_tasks = candidate_original
            self._enable(notify=True)
            self.assertEqual(plugin._patch_mode, "candidates")
            self.assertIsNone(plugin.get_data("patch_alert"))
            # 再次失效：允许重新提醒
            del stub_workflow.TransferWorkflowOwner._build_transfer_tasks
            if hasattr(stub_transhandler.TransHandler, "plan_transfer"):
                del stub_transhandler.TransHandler.plan_transfer
            self._enable(notify=True)
            self.assertEqual(len(plugin.sent_messages), 2)
        finally:
            stub_workflow.TransferWorkflowOwner._build_transfer_tasks = candidate_original
            stub_transhandler.TransHandler.plan_transfer = plan_original

    def test_plan_seam_full_skip_uses_failure_channel(self):
        """回落模式下整批跳过走宿主的 skip_reason（会留一条失败记录，属已知代价）。"""
        self._drop_candidate_seam()
        self._enable()
        checkpoint = self._plan_via_plan_seam(
            FakeMedia(),
            [
                ("现在就出发.先导片.S04E01.mkv", "/dl/x/先导片.mkv"),
                ("现在就出发.纯享.S04E01.mkv", "/dl/x/纯享.mkv"),
            ],
        )
        self.assertEqual(checkpoint.items, ())
        self.assertIn("非正片", checkpoint.skip_reason or "")
        stats = self.plugin.get_data("stats")
        self.assertEqual(stats["full_skip_runs"], 1)

    def test_plan_seam_batches_notifications(self):
        """回落模式下同一媒体的多次命中仍汇总成一条通知。"""
        self._drop_candidate_seam()
        plugin = self._enable(notify=True)
        base = len(plugin.sent_messages)
        self._plan_via_plan_seam(
            FakeMedia(),
            [("现在就出发.先导片.S04E01.mkv", "/dl/x/先导1.mkv")],
            preview=False,
            flush=False,
        )
        stub_transhandler.set_pending_items(
            [("现在就出发.纯享.S04E02.mkv", "/dl/x/纯享2.mkv")]
        )
        stub_transhandler.TransHandler().plan_transfer(
            planning_input=None, meta=None, mediainfo=FakeMedia()
        )
        plugin._flush_pending_batches()
        self.assertEqual(len(plugin.sent_messages), base + 1)
        text = plugin.sent_messages[-1]["text"]
        self.assertIn("先导片.S04E01", text)
        self.assertIn("纯享.S04E02", text)

    def test_plan_seam_preview_untouched(self):
        """回落模式不参与预览：预览计划原样返回。"""
        self._drop_candidate_seam()
        self._enable()
        checkpoint = self._plan_via_plan_seam(
            FakeMedia(),
            [("现在就出发.先导片.S04E01.mkv", "/dl/x/先导片.mkv")],
            preview=True,
        )
        self.assertEqual(len(checkpoint.items), 1)
        self.assertIsNone(checkpoint.skip_reason)

    def test_disabled_plugin_does_not_filter(self):
        """未启用时不装补丁，也不过滤。"""
        self.plugin.init_plugin({"enabled": False})
        checkpoint = self._plan(FakeMedia(), [("现在就出发.先导片.mkv", "/dl/x/先导片.mkv")])
        self.assertEqual(len(checkpoint.items), 1)

    def test_host_kwargs_not_mutated_in_place(self):
        """过滤只返回新字典，不就地改造宿主传入的候选列表。"""
        self._enable()
        raw = [
            (SimpleNamespace(name="现在就出发.先导片.S04E01.mkv", path="/dl/x/先导片.mkv"), False),
            (SimpleNamespace(name="现在就出发.S04E02.mkv", path="/dl/x/正片.mkv"), False),
        ]
        kwargs = {
            "file_items": raw,
            "mediainfo": FakeMedia(),
            "download_hash": "hash-keep",
        }
        filtered = self.plugin._filter_candidates(kwargs)
        self.assertEqual(len(raw), 2)
        self.assertEqual(len(kwargs["file_items"]), 2)
        self.assertIsNot(filtered, kwargs)
        self.assertEqual(len(filtered["file_items"]), 1)
        self.plugin._flush_pending_batches()

    def test_patch_does_not_strip_foreign_wrapper(self):
        """顶层是别的插件的包装时：不得摘掉它，且停用后本插件不再过滤。"""
        host_original = stub_workflow.TransferWorkflowOwner._build_transfer_tasks
        self._enable()
        ours = stub_workflow.TransferWorkflowOwner._build_transfer_tasks

        def foreign(owner_self, *args, **kwargs):
            """模拟另一个插件的闭包式包装。"""
            return ours(owner_self, *args, **kwargs)

        stub_workflow.TransferWorkflowOwner._build_transfer_tasks = foreign
        try:
            self.plugin.stop_service()
            self.assertIs(stub_workflow.TransferWorkflowOwner._build_transfer_tasks, foreign)
            self.assertEqual(self.plugin._patch_state, "foreign")
            # 补丁层虽在链上，但停用开关让它失效
            checkpoint = self._plan(
                FakeMedia(), [("现在就出发.先导片.S04E01.mkv", "/dl/x/先导片.mkv")]
            )
            self.assertEqual(len(checkpoint.items), 1)
        finally:
            stub_workflow.TransferWorkflowOwner._build_transfer_tasks = host_original

    def test_stacked_own_layers_unwound_together(self):
        """模拟旧实例残留：本插件多层包装应一次摘干净，回到宿主原方法。"""
        original = stub_workflow.TransferWorkflowOwner._build_transfer_tasks
        self._enable()
        first_layer = stub_workflow.TransferWorkflowOwner._build_transfer_tasks

        def second_layer(owner_self, *args, **kwargs):
            """伪造旧实例留下的第二层包装（同样带本插件身份标记）。"""
            return first_layer(owner_self, *args, **kwargs)

        second_layer.__varietyguard_layer__ = "varietyguard"
        second_layer.__varietyguard_original__ = first_layer
        stub_workflow.TransferWorkflowOwner._build_transfer_tasks = second_layer

        self.plugin.stop_service()
        self.assertIs(stub_workflow.TransferWorkflowOwner._build_transfer_tasks, original)
        self.assertEqual(self.plugin._patch_state, "")

    def test_form_and_page_shapes(self):
        """配置表单与详情页结构可渲染（hint 布尔、无「使用说明」组标题）。"""
        form, defaults = VarietyGuard().get_form()
        self.assertTrue(form and isinstance(defaults, dict))
        blob = repr(form)
        self.assertNotIn("使用说明", blob)
        self.assertIn("'persistent-hint': True", blob)
        self.assertTrue(self._enable().get_page())

    def test_command_definitions(self):
        """远程命令定义完整。"""
        commands = VarietyGuard.get_command()
        self.assertEqual(
            {item["data"]["action"] for item in commands},
            {"varietyguard_status", "varietyguard_reset"},
        )

    def test_reset_command_clears_stats(self):
        """重置命令清空统计。"""
        plugin = self._enable()
        self._plan(FakeMedia(), [("现在就出发.先导片.mkv", "/dl/x/先导片.mkv")])

        class _Event:
            event_data = {"action": "varietyguard_reset"}

        plugin.on_plugin_action(_Event())
        self.assertEqual(plugin.get_data("stats"), {})
        self.assertEqual(plugin.get_data("records"), [])


    # ---------------- E. 边界 / 异常 ----------------

    def test_corrupted_stats_does_not_break_filtering(self):
        """统计/记录数据损坏时不影响过滤，也不抛异常。"""
        self._enable()
        self.plugin.save_data("stats", "not-a-dict")
        self.plugin.save_data("records", {"bad": "shape"})
        checkpoint = self._plan(
            FakeMedia(), [("现在就出发.先导片.S04E01.mkv", "/dl/x/先导片.mkv")]
        )
        self.assertEqual(checkpoint.items, ())
        self.assertEqual(self.plugin.get_data("stats")["total_skipped"], 1)

    def test_keep_records_zero_keeps_stats_only(self):
        """保留记录为 0 时只累计统计、不写记录。"""
        self._enable(keep_records=0)
        self._plan(FakeMedia(), [("现在就出发.先导片.S04E01.mkv", "/dl/x/先导片.mkv")])
        self.assertIsNone(self.plugin.get_data("records"))
        self.assertEqual(self.plugin.get_data("stats")["total_skipped"], 1)

    def test_case_insensitive_match(self):
        """关键词匹配忽略大小写。"""
        self._enable(exclude_keywords="prologue")
        checkpoint = self._plan(
            FakeMedia(), [("Show.S04E01.PROLOGUE.mkv", "/dl/Show/PROLOGUE.mkv")]
        )
        self.assertEqual(checkpoint.items, ())

    def test_keyword_value_accepts_form_list_shape(self):
        """关键词配置兼容表单可能回传的列表/对象形态。"""
        self._enable(exclude_keywords=["先导", {"value": "纯享"}], allow_keywords=[])
        checkpoint = self._plan(
            FakeMedia(),
            [
                ("a.先导片.mkv", "/dl/a.先导片.mkv"),
                ("b.纯享.mkv", "/dl/b.纯享.mkv"),
                ("c.S04E01.mkv", "/dl/c.S04E01.mkv"),
            ],
        )
        self.assertEqual([item.source_fileitem["name"] for item in checkpoint.items],
                         ["c.S04E01.mkv"])

    def test_item_without_source_identity_is_kept(self):
        """候选缺少文件名/路径时按放行处理，不抛异常。"""
        self._enable()
        kwargs = {
            "file_items": [(SimpleNamespace(name="", path=""), False)],
            "mediainfo": FakeMedia(),
            "download_hash": "hash-unknown",
        }
        filtered = self.plugin._filter_candidates(kwargs)
        self.assertIs(filtered, kwargs)
        self.assertEqual(len(filtered["file_items"]), 1)
        self.assertEqual(self.plugin.get_data("stats"), None)

    def test_scope_matches_metadata_category(self):
        """分类作用域同时匹配 metadata_category。"""
        media = FakeMedia(title="某综艺", library_category="", category="")
        media.metadata_category = "综艺"
        self._enable()
        checkpoint = self._plan(
            media, [("某综艺.先导片.S01E01.mkv", "/dl/某综艺.先导片.S01E01.mkv")]
        )
        self.assertEqual(checkpoint.items, ())

    def test_default_keyword_list_integrity(self):
        """默认词表：强词 40 + 零集号 2、歧义词 21，无重复且全部是合法正则。"""
        from varietyguard import (
            DEFAULT_AMBIGUOUS_KEYWORDS,
            DEFAULT_EXCLUDE_KEYWORDS,
            _ZERO_EPISODE_PATTERNS,
        )

        zero_markers = [p for p in DEFAULT_EXCLUDE_KEYWORDS if p in _ZERO_EPISODE_PATTERNS]
        strong_words = [p for p in DEFAULT_EXCLUDE_KEYWORDS if p not in _ZERO_EPISODE_PATTERNS]
        self.assertEqual(len(zero_markers), 2)
        self.assertEqual(len(strong_words), 40)
        self.assertEqual(len(DEFAULT_AMBIGUOUS_KEYWORDS), 21)
        self.assertEqual(len(set(DEFAULT_EXCLUDE_KEYWORDS)), 42)
        self.assertEqual(len(set(DEFAULT_AMBIGUOUS_KEYWORDS)), 21)
        for pattern in DEFAULT_EXCLUDE_KEYWORDS + DEFAULT_AMBIGUOUS_KEYWORDS:
            re.compile(pattern)  # 非法正则会直接抛错

        for item in strong_words + list(DEFAULT_AMBIGUOUS_KEYWORDS):
            if not item.isascii():
                self.assertFalse(item.startswith("(?<!"), f"{item} 中文词不应加词边界")
            else:
                self.assertTrue(item.startswith("(?<!"), f"{item} 缺少左词边界")
        # 两档不得重叠：同一个词不能既是强词又是歧义词
        self.assertFalse(set(DEFAULT_EXCLUDE_KEYWORDS) & set(DEFAULT_AMBIGUOUS_KEYWORDS))
        self.assertIn("(?<![A-Za-z])Before(?![A-Za-z])", DEFAULT_EXCLUDE_KEYWORDS)
        self.assertIn("巅峰", DEFAULT_AMBIGUOUS_KEYWORDS)
        self.assertIn("独家", DEFAULT_AMBIGUOUS_KEYWORDS)
        self.assertIn("直播", DEFAULT_EXCLUDE_KEYWORDS)

    def test_zero_episode_markers_only_match_zero_episode(self):
        """零集号标记只认 E00/E000/EP00，不得再命中 S04E0012、S01E0050 这类四位集号。"""
        from varietyguard import DEFAULT_EXCLUDE_KEYWORDS

        plugin = VarietyGuard()
        for name in ("Show.S01E00.mkv", "Show.EP00.mkv", "Show.S01E000.mkv"):
            self.assertIsNotNone(
                plugin._match_first(DEFAULT_EXCLUDE_KEYWORDS, name), f"{name} 应命中"
            )
        for name in (
            "现在就出发.S04E0012.2160p.mkv",
            "现在就出发.S01E0050.2160p.mkv",
            "现在就出发.S01E10.2160p.mkv",
            "现在就出发.EP008.2160p.mkv",
        ):
            self.assertIsNone(
                plugin._match_first(DEFAULT_EXCLUDE_KEYWORDS, name), f"{name} 不应命中"
            )

    def test_added_markers_hit_real_non_main(self):
        """v1.0.4 新增词：Extra / EX / 尝鲜篇 / 森林体验篇 必须命中对应命名。"""
        from varietyguard import DEFAULT_EXCLUDE_KEYWORDS

        plugin = VarietyGuard()
        for name in (
            "[现在就出发].Natural.High.2023.S01E05.Extra.2160p.WEB-DL.HEVC.DDP2Audios-QHstudio.mp4",
            "Natural.High.S01E05.EX1.20230816.2160p.WEB-DL.H265.AAC-CHDWEB.mp4",
            "[20230806][现在就出发 第一季 尝鲜篇].Natural.High.Appetizer.2023.S01E01.2160p.WEB-DL.H265.AAC-UBWEB.mp4",
            "[20230730][现在就出发 第一季 森林体验篇].Natural.High.Forest.Experience.2023.S01E01.2160p.WEB-DL.H265.AAC-UBWEB.mp4",
        ):
            self.assertIsNotNone(
                plugin._match_first(DEFAULT_EXCLUDE_KEYWORDS, name), f"{name} 应命中"
            )

    def test_added_markers_hit_real_non_main_v105(self):
        """v1.0.5 新增词：超前 / 尊享版 / 陪看 / 直拍 / 探班 / 直播 / Live / Pilot / Fancam 必须命中对应命名。"""
        from varietyguard import DEFAULT_EXCLUDE_KEYWORDS

        plugin = VarietyGuard()
        for name in (
            # S02 观众站 ADWeb（描述含「加更|特辑|超前」）
            "现在就出发.超前.Natural.High.S02E01.2024.2160p.TX.WEB-DL.H265.DDP2.0-ADWeb.mp4",
            # S03 观众站 ADWeb 五类命名
            "现在就出发.直播.Natural.High.S03E03.Live.2025-ADWeb.mp4",
            "现在就出发.直拍.Natural.High.S03E28.Fancam.2025-ADWeb.mp4",
            # 只写英文标签、无中文词的变体（原词表会漏；Live 已降为歧义词，见
            # test_ambiguous_live_keeps_numbered_episode）
            "现在就出发.Natural.High.S03E01.Pilot.2025-ADWeb.mp4",
            "现在就出发.Natural.High.S03E01.Fancam.2025-ADWeb.mp4",
            # 其余中文衍生词
            "现在就出发.尊享版.Natural.High.S02E02.2024-ADWeb.mp4",
            "现在就出发.陪看.Natural.High.S02E03.2024-ADWeb.mp4",
            "现在就出发.探班.Natural.High.S02E04.2024-ADWeb.mp4",
        ):
            self.assertIsNotNone(
                plugin._match_first(DEFAULT_EXCLUDE_KEYWORDS, name), f"{name} 应命中"
            )

    def test_added_markers_do_not_hit_word_containing_strings(self):
        """v1.0.5 新增英文词的词边界生效：LiveHouse / Pilotlight / FancamX 与纯正片名不得被误伤。"""
        from varietyguard import DEFAULT_EXCLUDE_KEYWORDS

        plugin = VarietyGuard()
        for name in (
            "现在就出发.Natural.High.S03E01.LiveHouse.2025-ADWeb.mp4",
            "现在就出发.Natural.High.S03E01.Pilotlight.2025-ADWeb.mp4",
            "现在就出发.Natural.High.S03E01.FancamX.2025-ADWeb.mp4",
            "现在就出发.Natural.High.S03E15.2025-ADWeb.mp4",
            "现在就出发.Natural.High.S03E15.正片.2025-ADWeb.mp4",
        ):
            self.assertIsNone(
                plugin._match_first(DEFAULT_EXCLUDE_KEYWORDS, name), f"{name} 不应命中"
            )

    def test_added_markers_do_not_hit_main_episodes(self):
        """v1.0.4 新增词不得误伤正片：Part1/Part2/VIP1/VIP2/第X期 上/下，及含词串（Extraction/Extension）。"""
        from varietyguard import DEFAULT_EXCLUDE_KEYWORDS

        plugin = VarietyGuard()
        for name in (
            "现在就出发.Natural.High.S01E01.Part1.2023.2160p.WEB-DL.H265.AAC-ADWeb.mp4",
            "[现在就出发].Natural.High.2023.S01E01.Part1.2160p.WEB-DL.HEVC.DDP2Audios-QHstudio.mp4",
            "Natural.High.S01E01.VIP1.20230813.2160p.WEB-DL.H265.AAC-CHDWEB.mp4",
            "[20230813][现在就出发 第一季 第01期 上].Natural.High.2023.S01E01.Part01.2160p.WEB-DL.H265.AAC-UBWEB.mp4",
            "Xian Zai Jiu Chu Fa 2023 S01E01.Part1 2160p WEB-DL H265 AAC-PTerWEB.mp4",
            "Extraction.2020.1080p.WEB-DL.mkv",
            "Extension.2024.S01E01.1080p.mkv",
        ):
            self.assertIsNone(
                plugin._match_first(DEFAULT_EXCLUDE_KEYWORDS, name), f"{name} 不应命中"
            )

    def test_default_boundary_does_not_hit_word_containing_strings(self):
        """词边界：含词串（MAXPLUS / StartUp / Clubhouse / Reactionary）不得命中。"""
        from varietyguard import DEFAULT_EXCLUDE_KEYWORDS

        plugin = VarietyGuard()
        for name in (
            "[风声].The.Message.S01E01.2160p.60Fps.MAXPLUS.H265.mp4",
            "StartUp.S01E03.1080p.mkv",
            "Clubhouse.S01E01.mkv",
            "Reactionary.S01E02.mkv",
        ):
            self.assertIsNone(
                plugin._match_first(DEFAULT_EXCLUDE_KEYWORDS, name), f"{name} 不应命中"
            )

    def test_default_boundary_hits_real_markers(self):
        """词边界：真标记仍必须命中（含多词短语与集号 E00/EP00）。"""
        from varietyguard import DEFAULT_EXCLUDE_KEYWORDS

        plugin = VarietyGuard()
        for name in (
            "现在就出发.S04E01.Plus.2160p.mkv",
            "Show.Rapid.Case.1080p.mkv",
            "Show.Rapid Case.1080p.mkv",
            "Show.Detective.Club.S01E01.mkv",
            "Show.S01E00.mkv",
            "Show.EP00.mkv",
            "现在就出发.S04E01.Pure.mkv",
            "现在就出发.S04E01.Prologue.mkv",
        ):
            self.assertIsNotNone(
                plugin._match_first(DEFAULT_EXCLUDE_KEYWORDS, name), f"{name} 应命中"
            )

    def test_default_keywords_still_catch_real_non_main(self):
        """默认词表：中文强词命中即跳过；中文歧义词命中歧义档（还要看集号）。"""
        from varietyguard import DEFAULT_AMBIGUOUS_KEYWORDS, DEFAULT_EXCLUDE_KEYWORDS

        plugin = VarietyGuard()
        for name in (
            "现在就出发.先导片.S04E01.mkv",
            "现在就出发.花絮.S04E01.mkv",
            "现在就出发.纯享版.S04E01.mkv",
            "现在就出发.未播.S04E01.mkv",
            "现在就出发.加更.S04E01.mkv",
        ):
            self.assertIsNotNone(
                plugin._match_first(DEFAULT_EXCLUDE_KEYWORDS, name), f"{name} 应命中强词"
            )
        for name in (
            "现在就出发.巅峰.S04E01.mkv",
            "现在就出发.盛典.S04E01.mkv",
            "现在就出发.独家.S04E01.mkv",
        ):
            self.assertIsNone(plugin._match_first(DEFAULT_EXCLUDE_KEYWORDS, name))
            self.assertIsNotNone(
                plugin._match_first(DEFAULT_AMBIGUOUS_KEYWORDS, name),
                f"{name} 应命中歧义词",
            )

    # ---------------- B2. 歧义词分档（v1.1.0） ----------------

    def test_ambiguous_live_keeps_numbered_episode(self):
        """歧义词 + 集号证据 = 正片：`…第3期.Live…` 必须保留并单独计数。"""
        self._enable()
        checkpoint = self._plan(
            FakeMedia(),
            [
                ("我们的歌.第六季.第3期.Live.2160p.mp4", "/dl/我们的歌/第3期.mp4"),
                ("现在就出发.S04E05.巅峰对决.Battle.2160p.mkv", "/dl/x/E05.mkv"),
            ],
        )
        self.assertEqual(len(checkpoint.items), 2)
        self.assertIsNone(checkpoint.skip_reason)
        stats = self.plugin.get_data("stats")
        self.assertEqual(stats["kept_numbered"], 2)
        self.assertIn("(?<![A-Za-z])Live(?![A-Za-z])", stats["kept_numbered_by_keyword"])
        self.assertIn("巅峰", stats["kept_numbered_by_keyword"])
        self.assertEqual(self.plugin.get_data("records"), None)

    def test_ambiguous_without_episode_evidence_is_skipped(self):
        """歧义词但没有集号/日期证据：按衍生内容跳过。"""
        self._enable()
        checkpoint = self._plan(
            FakeMedia(),
            [
                ("现在就出发.巅峰对决.2160p.mkv", "/dl/x/巅峰对决.mkv"),
                ("现在就出发.S04E02.mkv", "/dl/x/E02.mkv"),
            ],
        )
        self.assertEqual(
            [item.source_fileitem["name"] for item in checkpoint.items],
            ["现在就出发.S04E02.mkv"],
        )
        self.assertEqual(self.plugin.get_data("stats")["by_keyword"]["巅峰"], 1)

    def test_keep_numbered_switch_off_restores_old_behaviour(self):
        """关闭「歧义词遇集号保留」：歧义词命中即跳过（旧行为）。"""
        self._enable(keep_numbered=False)
        checkpoint = self._plan(
            FakeMedia(),
            [
                ("现在就出发.S04E05.巅峰对决.Battle.2160p.mkv", "/dl/x/E05.mkv"),
                ("现在就出发.S04E06.mkv", "/dl/x/E06.mkv"),
            ],
        )
        self.assertEqual(
            [item.source_fileitem["name"] for item in checkpoint.items],
            ["现在就出发.S04E06.mkv"],
        )

    def test_legacy_zero_episode_literal_migrated(self):
        """旧配置里的字面量 E00 / EP00 在加载时迁移成零集号正则。"""
        plugin = self._enable(exclude_keywords="先导\nE00\nEP00")
        from varietyguard import _ZERO_EPISODE_PATTERNS

        self.assertEqual(set(plugin._exclude_keywords), {"先导", *_ZERO_EPISODE_PATTERNS})
        checkpoint = self._plan(
            FakeMedia(), [("现在就出发.S04E0050.mkv", "/dl/x/E0050.mkv")]
        )
        self.assertEqual(len(checkpoint.items), 1)

    def test_legacy_ambiguous_word_downgraded_on_load(self):
        """旧配置（单档）里与内置歧义词同名的条目，加载时自动降为歧义档。"""
        plugin = self._enable(
            exclude_keywords="先导\n(?<![A-Za-z])Live(?![A-Za-z])\n巅峰"
        )
        self.assertEqual(plugin._exclude_keywords, ["先导"])
        self.assertIn("巅峰", plugin._ambiguous_keywords)
        self.assertIn("(?<![A-Za-z])Live(?![A-Za-z])", plugin._ambiguous_keywords)

    def test_empty_candidates_pass_through(self):
        """没有候选时原样返回宿主入参（不误判成需要过滤）。"""
        self._enable()
        kwargs = {"file_items": [], "mediainfo": FakeMedia()}
        self.assertIs(self.plugin._filter_candidates(kwargs), kwargs)

    # ---------------- D2. MP 3.3.1 整理回执 ----------------

    def test_excluded_candidates_settle_as_skipped_in_submission(self):
        """被摘掉的文件按「已跳过」结算，不随整批失败被误记成整理失败。"""
        self._enable()
        raw = [
            (
                SimpleNamespace(
                    name="现在就出发.先导片.S04E01.mkv",
                    path="/dl/x/先导.mkv",
                    storage="local",
                ),
                False,
            ),
            (
                SimpleNamespace(
                    name="现在就出发.S04E02.mkv",
                    path="/dl/x/正片.mkv",
                    storage="local",
                ),
                False,
            ),
        ]
        collector = FakeSubmissionCollector()
        collector.expect(raw)
        stub_workflow.TransferWorkflowOwner()._build_transfer_tasks(
            file_items=raw,
            mediainfo=FakeMedia(),
            download_hash="hash-submission",
            preview=False,
            submission=collector,
        )
        collector.result(False, "整批失败")
        by_path = {item["path"]: item for item in collector.items}
        self.assertEqual(by_path["/dl/x/先导.mkv"]["state"], "skipped")
        self.assertTrue(by_path["/dl/x/先导.mkv"]["success"])
        self.assertIn("非正片", by_path["/dl/x/先导.mkv"]["message"])
        # 正片仍由宿主执行回执，这里只验证插件没有替它擅自结账。
        self.assertEqual(by_path["/dl/x/正片.mkv"]["state"], "failed")
        self.plugin._flush_pending_batches()

    def test_preview_does_not_settle_submission(self):
        """预览不产生副作用，也不得改写宿主回执。"""
        self._enable()
        raw = [
            (
                SimpleNamespace(
                    name="现在就出发.先导片.S04E01.mkv",
                    path="/dl/x/先导.mkv",
                    storage="local",
                ),
                False,
            )
        ]
        collector = FakeSubmissionCollector()
        collector.expect(raw)
        stub_workflow.TransferWorkflowOwner()._build_transfer_tasks(
            file_items=raw,
            mediainfo=FakeMedia(),
            download_hash="hash-preview",
            preview=True,
            submission=collector,
        )
        self.assertEqual(collector.items, [])
        self.assertEqual(len(collector._pending), 1)

    def test_submission_record_failure_does_not_block_filtering(self):
        """回执写入异常时只记日志，过滤结果照常返回。"""
        self._enable()

        class BrokenSubmission(FakeSubmissionCollector):
            """模拟宿主回执结构变化：record 直接抛错。"""

            def record(self, fileitem, state, message=None, *, target_dir=None):
                """固定抛错，验证插件不把回执故障扩散成整理故障。"""
                raise RuntimeError("broken submission")

        raw = [
            (
                SimpleNamespace(
                    name="现在就出发.先导片.S04E01.mkv",
                    path="/dl/x/先导.mkv",
                    storage="local",
                ),
                False,
            ),
            (
                SimpleNamespace(
                    name="现在就出发.S04E02.mkv",
                    path="/dl/x/正片.mkv",
                    storage="local",
                ),
                False,
            ),
        ]
        collector = BrokenSubmission()
        collector.expect(raw)
        result = stub_workflow.TransferWorkflowOwner()._build_transfer_tasks(
            file_items=raw,
            mediainfo=FakeMedia(),
            download_hash="hash-broken",
            preview=False,
            submission=collector,
        )
        kept = [item.name for item, _bluray in result["file_items"]]
        self.assertEqual(kept, ["现在就出发.S04E02.mkv"])
        self.plugin._flush_pending_batches()

    # ---------------- E. 词表同步（可选能力） ----------------

    def test_rule_sync_mirrors_keywords_into_rule(self):
        """填了 sync_rule_id：强词写入目标规则，外部条目原样保留，并留档同步记录。"""
        stub_rules.RULES[:] = [{"id": "RULE4", "name": "排除综艺非正片", "exclude": "旧词|Plus"}]
        stub_configuration.SERVICE.writes.clear()
        stub_scheduler.JOBS.clear()
        self._enable(enabled=False, sync_rule_id="RULE4", exclude_keywords=None)
        # 未启用也应安排同步：词表一致性与「是否过滤」无关
        self.assertEqual(len(stub_scheduler.JOBS), 1)
        self.assertEqual(stub_scheduler.JOBS[0]["func"].__name__, "_sync_rule_keywords")
        asyncio.run(self.plugin._sync_rule_keywords())
        self.assertEqual(len(stub_configuration.SERVICE.writes), 1)
        key, value = stub_configuration.SERVICE.writes[0]
        self.assertEqual(key, SystemConfigKey.CustomFilterRules)
        mirror = next(rule for rule in value if rule["id"] == "RULE4")
        # 用户手工加的「旧词」不是本插件的词，必须留在最前面
        self.assertEqual(
            mirror["exclude"], "旧词|" + "|".join(self.plugin._exclude_keywords)
        )
        record = self.plugin.get_data("rule_sync")
        self.assertEqual(record["rule_id"], "RULE4")
        self.assertEqual(record["count"], len(self.plugin._exclude_keywords))
        self.assertIn("直播", record["added"])
        self.assertEqual(record["foreign_kept"], ["旧词"])
        self.assertNotIn("旧词", record["removed"])
        self.assertEqual(record["desired"], "|".join(self.plugin._exclude_keywords))

    def test_rule_sync_only_writes_strong_words_when_keep_numbered_on(self):
        """开关开启：歧义词不写进规则（规则层无法表达「带集号保留」）。"""
        stub_rules.RULES[:] = [{"id": "RULE4", "name": "排除综艺非正片", "exclude": ""}]
        stub_configuration.SERVICE.writes.clear()
        self._enable(
            enabled=False,
            sync_rule_id="RULE4",
            exclude_keywords=None,
            keep_numbered=True,
        )
        asyncio.run(self.plugin._sync_rule_keywords())
        _key, value = stub_configuration.SERVICE.writes[0]
        mirror = next(rule for rule in value if rule["id"] == "RULE4")["exclude"]
        for word in self.plugin._ambiguous_keywords:
            self.assertNotIn(word, mirror)
        for word in self.plugin._exclude_keywords:
            self.assertIn(word, mirror)
        record = self.plugin.get_data("rule_sync")
        self.assertTrue(record["keep_numbered"])
        self.assertEqual(record["ambiguous_count"], 0)

    def test_rule_sync_writes_ambiguous_when_keep_numbered_off(self):
        """开关关闭：歧义词随强词一起写进规则（退回旧行为）。"""
        stub_rules.RULES[:] = [{"id": "RULE4", "name": "排除综艺非正片", "exclude": ""}]
        stub_configuration.SERVICE.writes.clear()
        self._enable(
            enabled=False,
            sync_rule_id="RULE4",
            exclude_keywords=None,
            keep_numbered=False,
        )
        asyncio.run(self.plugin._sync_rule_keywords())
        _key, value = stub_configuration.SERVICE.writes[0]
        mirror = next(rule for rule in value if rule["id"] == "RULE4")["exclude"]
        for word in self.plugin._ambiguous_keywords:
            self.assertIn(word, mirror)
        for word in self.plugin._exclude_keywords:
            self.assertIn(word, mirror)
        record = self.plugin.get_data("rule_sync")
        self.assertFalse(record["keep_numbered"])
        self.assertEqual(record["ambiguous_count"], len(self.plugin._ambiguous_keywords))
        self.assertEqual(
            record["count"],
            len(self.plugin._exclude_keywords) + len(self.plugin._ambiguous_keywords),
        )

    def test_rule_sync_removes_previous_ambiguous_after_switch_on(self):
        """从「关闭集号保留」切到「开启」：清掉上次同步进去的歧义词。"""
        stub_rules.RULES[:] = [{"id": "RULE4", "name": "排除综艺非正片", "exclude": ""}]
        stub_configuration.SERVICE.writes.clear()
        self._enable(
            enabled=False,
            sync_rule_id="RULE4",
            exclude_keywords=None,
            keep_numbered=False,
        )
        asyncio.run(self.plugin._sync_rule_keywords())
        _key, value = stub_configuration.SERVICE.writes[0]
        first_mirror = next(rule for rule in value if rule["id"] == "RULE4")["exclude"]
        stub_rules.RULES[:] = [
            {"id": "RULE4", "name": "排除综艺非正片", "exclude": first_mirror}
        ]
        stub_configuration.SERVICE.writes.clear()
        self._enable(
            enabled=False,
            sync_rule_id="RULE4",
            exclude_keywords=None,
            keep_numbered=True,
        )
        asyncio.run(self.plugin._sync_rule_keywords())
        _key, value = stub_configuration.SERVICE.writes[0]
        mirror = next(rule for rule in value if rule["id"] == "RULE4")["exclude"]
        for word in self.plugin._ambiguous_keywords:
            self.assertNotIn(word, mirror)
        for word in self.plugin._exclude_keywords:
            self.assertIn(word, mirror)

    def test_rule_sync_saves_snapshot_before_overwrite(self):
        """写入前必须留档规则原文，便于手工回滚。"""
        stub_rules.RULES[:] = [{"id": "RULE4", "name": "排除综艺非正片", "exclude": "旧词1|旧词2"}]
        stub_configuration.SERVICE.writes.clear()
        self._enable(enabled=False, sync_rule_id="RULE4", exclude_keywords=None)
        asyncio.run(self.plugin._sync_rule_keywords())
        history = self.plugin.get_data("rule_history")
        self.assertEqual(history[0]["rule_id"], "RULE4")
        self.assertEqual(history[0]["exclude"], "旧词1|旧词2")

    def test_rule_sync_replaces_legacy_zero_episode_literals(self):
        """规则里旧版写入的字面量 E00 / EP00 必须被零集号正则取代（否则仍会误杀四位集号）。"""
        stub_rules.RULES[:] = [
            {"id": "RULE4", "name": "排除综艺非正片", "exclude": "E00|EP00|手工词"}
        ]
        stub_configuration.SERVICE.writes.clear()
        self._enable(enabled=False, sync_rule_id="RULE4", exclude_keywords=None)
        asyncio.run(self.plugin._sync_rule_keywords())
        _key, value = stub_configuration.SERVICE.writes[0]
        mirror = next(rule for rule in value if rule["id"] == "RULE4")["exclude"]
        parts = mirror.split("|")
        self.assertEqual(parts[0], "手工词")
        self.assertNotIn("E00", parts)
        self.assertNotIn("EP00", parts)
        self.assertIn("(?<![A-Za-z])E0+(?![0-9])", parts)
        self.assertEqual(self.plugin.get_data("rule_sync")["foreign_kept"], ["手工词"])

    def test_rule_sync_keeps_previous_user_entries_across_runs(self):
        """连续两次同步：用户新加的条目被视为外部条目，第二次不会触发改写。"""
        stub_rules.RULES[:] = [{"id": "RULE4", "name": "排除综艺非正片", "exclude": ""}]
        stub_configuration.SERVICE.writes.clear()
        self._enable(enabled=False, sync_rule_id="RULE4", exclude_keywords=None)
        asyncio.run(self.plugin._sync_rule_keywords())
        first = next(
            rule for rule in stub_configuration.SERVICE.writes[0][1] if rule["id"] == "RULE4"
        )["exclude"]
        # 用户手工再加一项
        stub_rules.RULES[:] = [{"id": "RULE4", "name": "排除综艺非正片", "exclude": "手工词|" + first}]
        stub_configuration.SERVICE.writes.clear()
        asyncio.run(self.plugin._sync_rule_keywords())
        # 外部条目被保留 → 目标文本已等于期望文本 → 不产生多余写入（也不会删掉「手工词」）
        self.assertEqual(stub_configuration.SERVICE.writes, [])
        self.assertEqual(
            self.plugin._foreign_rule_entries("手工词|" + first, "|".join(self.plugin._exclude_keywords)),
            ["手工词"],
        )

    def test_rule_sync_noop_when_rule_already_matches(self):
        """规则文本已与词表一致时不写入（不产生无谓的配置变更事件）。"""
        self._enable(enabled=False, sync_rule_id="RULE4", exclude_keywords=None)
        mirror = "|".join(self.plugin._exclude_keywords)
        stub_rules.RULES[:] = [{"id": "RULE4", "name": "排除综艺非正片", "exclude": mirror}]
        stub_configuration.SERVICE.writes.clear()
        asyncio.run(self.plugin._sync_rule_keywords())
        self.assertEqual(stub_configuration.SERVICE.writes, [])

    def test_rule_sync_disabled_without_rule_id(self):
        """未填写 rule_id：不安排任务、也不写入任何配置。"""
        stub_scheduler.JOBS.clear()
        stub_configuration.SERVICE.writes.clear()
        self._enable(enabled=False)
        self.assertEqual(stub_scheduler.JOBS, [])
        asyncio.run(self.plugin._sync_rule_keywords())
        self.assertEqual(stub_configuration.SERVICE.writes, [])

    def test_rule_sync_ignores_missing_target_rule(self):
        """目标规则不存在时只跳过：不新建规则、不写入。"""
        stub_rules.RULES[:] = [{"id": "RULE1", "name": "!HQ", "exclude": "HQ"}]
        stub_configuration.SERVICE.writes.clear()
        self._enable(enabled=False, sync_rule_id="RULE9", exclude_keywords=None)
        asyncio.run(self.plugin._sync_rule_keywords())
        self.assertEqual(stub_configuration.SERVICE.writes, [])

    def test_rule_sync_guard_rejects_abnormal_keywords(self):
        """词表项数过少时触发安全闸：绝不把异常词表写进目标规则。"""
        stub_rules.RULES[:] = [{"id": "RULE4", "name": "排除综艺非正片", "exclude": "旧词"}]
        stub_configuration.SERVICE.writes.clear()
        self._enable(enabled=False, sync_rule_id="RULE4", exclude_keywords="先导\n花絮")
        asyncio.run(self.plugin._sync_rule_keywords())
        self.assertEqual(stub_configuration.SERVICE.writes, [])

    def test_rule_sync_skips_when_merged_regex_invalid(self):
        """外部条目与词表合并后正则不合法：整次同步跳过，不改动规则。"""
        stub_rules.RULES[:] = [
            {"id": "RULE4", "name": "排除综艺非正片", "exclude": "用户加的坏词("}
        ]
        stub_configuration.SERVICE.writes.clear()
        self._enable(enabled=False, sync_rule_id="RULE4", exclude_keywords=None)
        asyncio.run(self.plugin._sync_rule_keywords())
        self.assertEqual(stub_configuration.SERVICE.writes, [])

    def test_rule_sync_failure_is_fail_open(self):
        """写入抛错时不得向上抛（fail-open），且不改变插件自身状态。"""
        stub_rules.RULES[:] = [{"id": "RULE4", "name": "排除综艺非正片", "exclude": "旧词"}]
        self._enable(enabled=False, sync_rule_id="RULE4", exclude_keywords=None)
        stub_configuration.SERVICE.fail_on_write = True
        try:
            asyncio.run(self.plugin._sync_rule_keywords())
        finally:
            stub_configuration.SERVICE.fail_on_write = False

    def test_form_exposes_sync_rule_id(self):
        """配置表单与默认模型都暴露 sync_rule_id（留空=关闭）。"""
        form, model = self.plugin.get_form()
        self.assertTrue(form)
        self.assertIn("sync_rule_id", model)
        self.assertEqual(model["sync_rule_id"], "")


class RestoreDefaultKeywordsTestCase(unittest.TestCase):
    """F. 恢复默认关键词：配置表单按钮、详情页按钮与 API 三条入口。"""

    def setUp(self) -> None:
        """为每个用例准备全新插件实例。"""
        self.plugin = VarietyGuard()

    def tearDown(self) -> None:
        """卸载补丁，避免污染其它用例。"""
        self.plugin.stop_service()

    def test_form_uses_switch_not_js_button(self):
        """配置表单改用纯数据开关：App 原生渲染不执行 props.onClick，JS 按钮会变成禁用态。"""
        form, defaults = VarietyGuard().get_form()

        def walk(node):
            """深度遍历表单节点。"""
            if isinstance(node, dict):
                yield node
                yield from walk(node.get("content"))
            elif isinstance(node, list):
                for item in node:
                    yield from walk(item)

        switches = [
            node for node in walk(form)
            if node.get("component") == "VSwitch"
            and (node.get("props") or {}).get("model") == "restore_keywords"
        ]
        self.assertEqual(len(switches), 1, "表单缺少「恢复默认关键词」开关")
        self.assertEqual(
            [n for n in walk(form) if n.get("component") == "VBtn"], [],
            "配置表单不应再有按钮（App 端点不动）",
        )
        self.assertNotIn("onClick", repr(form))
        self.assertIs(defaults.get("restore_keywords"), False)

    def test_restore_switch_rewrites_keywords_and_resets(self):
        """打开开关保存：三栏写回默认词表，开关立刻复位，避免之后每次保存都覆盖。"""
        from varietyguard import (
            DEFAULT_ALLOW_KEYWORDS,
            DEFAULT_AMBIGUOUS_KEYWORDS,
            DEFAULT_EXCLUDE_KEYWORDS,
        )

        plugin = VarietyGuard()
        plugin.init_plugin(
            {
                "enabled": False,
                "exclude_keywords": "手工词",
                "ambiguous_keywords": "手工歧义词",
                "allow_keywords": "手工白名单",
                "restore_keywords": True,
            }
        )
        self.assertEqual(list(plugin._exclude_keywords), list(DEFAULT_EXCLUDE_KEYWORDS))
        self.assertEqual(list(plugin._ambiguous_keywords), list(DEFAULT_AMBIGUOUS_KEYWORDS))
        self.assertEqual(list(plugin._allow_keywords), list(DEFAULT_ALLOW_KEYWORDS))
        saved = plugin.get_config() or {}
        self.assertIs(saved.get("restore_keywords"), False)
        self.assertEqual(saved.get("exclude_keywords"), "\n".join(DEFAULT_EXCLUDE_KEYWORDS))

    def test_restore_switch_off_keeps_user_keywords(self):
        """开关关闭时不得覆盖用户手填的词。"""
        plugin = VarietyGuard()
        plugin.init_plugin(
            {"enabled": False, "exclude_keywords": "手工词", "restore_keywords": False}
        )
        self.assertIn("手工词", plugin._exclude_keywords)


    def test_default_keywords_text_shape(self):
        """默认词表文本形态：与常量逐项一致（供配置文本框与 API 写回共用）。"""
        from varietyguard import (
            DEFAULT_ALLOW_KEYWORDS,
            DEFAULT_AMBIGUOUS_KEYWORDS,
            DEFAULT_EXCLUDE_KEYWORDS,
        )

        payload = VarietyGuard.default_keywords()
        self.assertEqual(payload["exclude_keywords"].splitlines(), list(DEFAULT_EXCLUDE_KEYWORDS))
        self.assertEqual(
            payload["ambiguous_keywords"].splitlines(), list(DEFAULT_AMBIGUOUS_KEYWORDS)
        )
        self.assertEqual(payload["allow_keywords"].splitlines(), list(DEFAULT_ALLOW_KEYWORDS))

    def test_api_requires_confirmation(self):
        """两阶段：第一次调用只写待确认，配置与运行期词表都不得变化。"""
        self.plugin.init_plugin({"enabled": True, "exclude_keywords": "只留这一个"})

        first = self.plugin.api_restore_default_keywords()

        self.assertTrue(first["success"])
        self.assertIn("确认", first["message"])
        self.assertIsNotNone(self.plugin._restore_pending())
        self.assertEqual(self.plugin._exclude_keywords, ["只留这一个"])

    def test_api_confirm_writes_defaults_and_keeps_other_fields(self):
        """确认阶段：写回默认词表、保留其它配置项，并让运行期词表立即生效。"""
        from varietyguard import (
            DEFAULT_ALLOW_KEYWORDS,
            DEFAULT_AMBIGUOUS_KEYWORDS,
            DEFAULT_EXCLUDE_KEYWORDS,
        )

        self.plugin.update_config({"enabled": True, "notify": True, "sync_rule_id": "RULE4"})
        self.plugin.init_plugin({"enabled": True, "exclude_keywords": "只留这一个"})
        self.plugin.api_restore_default_keywords()

        result = self.plugin.api_restore_default_keywords(confirm="1")

        self.assertTrue(result["success"])
        saved = self.plugin.get_config()
        self.assertEqual(saved["exclude_keywords"].splitlines(), list(DEFAULT_EXCLUDE_KEYWORDS))
        self.assertEqual(
            saved["ambiguous_keywords"].splitlines(), list(DEFAULT_AMBIGUOUS_KEYWORDS)
        )
        self.assertEqual(saved["allow_keywords"].splitlines(), list(DEFAULT_ALLOW_KEYWORDS))
        self.assertTrue(saved["notify"])
        self.assertEqual(saved["sync_rule_id"], "RULE4")
        self.assertEqual(self.plugin._exclude_keywords, list(DEFAULT_EXCLUDE_KEYWORDS))
        self.assertEqual(self.plugin._ambiguous_keywords, list(DEFAULT_AMBIGUOUS_KEYWORDS))
        self.assertEqual(self.plugin._allow_keywords, list(DEFAULT_ALLOW_KEYWORDS))
        self.assertIsNone(self.plugin._restore_pending())

    def test_api_confirm_without_pending_fails(self):
        """没先选中就直接确认：必须拒绝，且不得改动配置。"""
        self.plugin.init_plugin({"enabled": True, "exclude_keywords": "只留这一个"})

        result = self.plugin.api_restore_default_keywords(confirm="1")

        self.assertFalse(result["success"])
        self.assertEqual(self.plugin._exclude_keywords, ["只留这一个"])

    def test_api_cancel_clears_pending(self):
        """取消：清除待确认状态，且不得改动配置。"""
        self.plugin.init_plugin({"enabled": True, "exclude_keywords": "只留这一个"})
        self.plugin.api_restore_default_keywords()

        result = self.plugin.api_restore_default_keywords(confirm="cancel")

        self.assertTrue(result["success"])
        self.assertIsNone(self.plugin._restore_pending())
        self.assertEqual(self.plugin._exclude_keywords, ["只留这一个"])

    def test_pending_expires(self):
        """待确认超过 TTL 自动作废：过期后确认必须失败。"""
        import time as _time

        self.plugin.init_plugin({"enabled": True, "exclude_keywords": "只留这一个"})
        self.plugin.save_data("restore_pending", {"count": 61, "time": _time.time() - 601})

        self.assertIsNone(self.plugin._restore_pending())
        self.assertFalse(self.plugin.api_restore_default_keywords(confirm="1")["success"])
        self.assertEqual(self.plugin._exclude_keywords, ["只留这一个"])

    def test_api_reports_save_failure(self):
        """确认阶段保存异常必须回告失败，不得静默当成功。"""
        self.plugin.init_plugin({"enabled": True, "exclude_keywords": "只留这一个"})
        self.plugin.api_restore_default_keywords()

        def boom(config, plugin_id=None):
            raise RuntimeError("磁盘满了")

        self.plugin.update_config = boom  # type: ignore[assignment]
        result = self.plugin.api_restore_default_keywords(confirm="1")

        self.assertFalse(result["success"])
        self.assertIn("磁盘满了", result["message"])

    def test_page_shows_two_phase_buttons(self):
        """详情页两阶段：按钮走 POST 且不携带宿主 API Token。"""
        idle = repr(self.plugin.get_page() or [])
        self.assertIn("恢复默认关键词", idle)
        self.assertIn("plugin/VarietyGuard/restore_default_keywords", idle)
        self.assertIn("'method': 'post'", idle)
        self.assertNotIn("apikey", idle)
        self.assertNotIn("确认恢复", idle)

        self.plugin.api_restore_default_keywords()

        armed = repr(self.plugin.get_page() or [])
        self.assertIn("确认恢复", armed)
        self.assertIn("取消", armed)
        self.assertIn("'confirm': '1'", armed)
        self.assertIn("'confirm': 'cancel'", armed)

    def test_api_registered(self):
        """插件 API 列表暴露恢复端点（详情页按钮依赖它）。"""
        apis = VarietyGuard().get_api()
        self.assertEqual({item["path"] for item in apis}, {"/restore_default_keywords"})
        self.assertEqual(apis[0]["methods"], ["POST"])

    def test_api_uses_bear_auth(self):
        """
        恢复端点必须声明 Bearer 鉴权（回归 v1.4.1）。

        未声明 ``auth`` 时 MP 按默认 ``apikey`` 校验，而它只读 query / 请求头；
        前端点详情页按钮把参数放在请求体里 → 401「apikey 校验不通过」→ 前端清会话
        跳登录页，恢复动作根本没执行。
        """
        apis = VarietyGuard().get_api()
        self.assertEqual(apis[0].get("auth"), "bear")

    def test_page_has_no_apikey(self):
        """页面 JSON 里不得出现 apikey（宿主桩不提供 settings，故只查键名）。"""
        plugin = VarietyGuard()
        plugin.init_plugin({"enabled": True})
        plain = json.dumps(plugin.get_page(), ensure_ascii=False)
        self.assertNotIn("apikey", plain)

    # ---- 参数链路：前端 POST 的 params 在请求体里，FastAPI 只绑 query ----
    def test_http_endpoint_reads_confirm_from_body(self):
        """
        回归 v1.4.2：前端把按钮 params 放请求体，端点必须显式读 body。

        修复前 ``confirm`` 绑在查询参数上，POST 请求体里的 ``confirm=cancel`` 读不到，
        表现为「点取消也只是重新选中」「点确认恢复永远不执行」。
        """
        plugin = VarietyGuard()
        plugin.init_plugin({"enabled": True, "exclude_keywords": "只留这一个"})
        result = asyncio.run(
            plugin.api_restore_default_keywords_http(
                FakeHttpRequest(body={"confirm": "cancel"})
            )
        )
        self.assertTrue(result["success"])
        self.assertIn("已取消", result["message"])

    def test_http_endpoint_reads_confirm_from_query(self):
        """URL 查询参数同样生效（脚本直连与 curl 排查都走这条路）。"""
        plugin = VarietyGuard()
        plugin.init_plugin({"enabled": True, "exclude_keywords": "只留这一个"})
        result = asyncio.run(
            plugin.api_restore_default_keywords_http(
                FakeHttpRequest(query={"confirm": "cancel"})
            )
        )
        self.assertTrue(result["success"])
        self.assertIn("已取消", result["message"])

    def test_http_endpoint_arms_without_confirm(self):
        """没有任何 confirm 时仍走第一阶段（选中待确认），不得误执行写回。"""
        plugin = VarietyGuard()
        plugin.init_plugin({"enabled": True, "exclude_keywords": "只留这一个"})
        result = asyncio.run(
            plugin.api_restore_default_keywords_http(FakeHttpRequest(body={}))
        )
        self.assertTrue(result["success"])
        self.assertIn("待确认", result["message"])
        self.assertEqual(plugin._exclude_keywords, ["只留这一个"])

    def test_api_endpoint_uses_http_wrapper(self):
        """注册给宿主的端点必须是读 body 的那一层（回归：别退回纯逻辑方法）。"""
        apis = VarietyGuard().get_api()
        self.assertEqual(
            getattr(apis[0]["endpoint"], "__name__", ""),
            "api_restore_default_keywords_http",
        )


if __name__ == "__main__":
    unittest.main()
