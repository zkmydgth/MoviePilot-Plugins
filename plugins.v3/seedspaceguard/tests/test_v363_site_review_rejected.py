# -*- coding: utf-8 -*-
"""
可乐PT「审核未通过」措辞的站点删种判定（v3.6.3）。

背景（2026-12-12 实测）
---------------------
可乐PT 把种子删除/拒绝后，tracker 公告与下载器 ``errorString`` 只回
``torrent review not approved (retry in 120s)``：``error=2``、没有任何
tracker 公告 ``Success``，种子却继续留在 Transmission 里做无效做种。
旧白名单只有 ``not registered`` / ``torrent not exists`` 一类措辞，于是
这 6 个种子既不算空壳（文件还在）、也不算站点删种，永远不被回收。

本文件守护六件事：

  A. 可乐PT 实测原文必须命中；
  B. ``retry`` 秒数变化不影响命中（只匹配固定短语）；
  C. 大小写变体同样命中（判定统一 casefold）；
  D. 任一 tracker 公告 ``Success`` → 保留（多站辅种不得误摘）；
  E. ``error=3``（本地数据缺失）与「只有本地错误串、无公告」→ 保留；
  F. 端到端：命中后只摘种子、绝不删文件，且受「回收站点已删种」开关约束。
"""

import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

import tests  # noqa: F401  触发宿主桩路径注入

import seedspaceguard as ssg
from app.core.module import ModuleManager
from app.schemas.types import DownloaderType
from seedspaceguard import SeedSpaceGuard


# 可乐PT 实测原文（2026-12-12，6 个种子同一条公告）
COKE_REJECT = "torrent review not approved (retry in 120s)"


class _Server:
    """下载器桩：返回给定种子列表，并记录删种调用。"""

    def __init__(self, torrents):
        """
        保存种子列表。

        :param torrents: ``get_torrents`` 返回的原始条目
        """
        self._torrents = list(torrents)
        self.removed = []

    def get_torrents(self, *args, **kwargs):
        """返回构造时给定的种子列表。"""
        return list(self._torrents)

    def remove_torrents(self, hashs, delete_file=False, downloader=None):
        """记录删种参数并返回成功。"""
        normalized = [hashs] if isinstance(hashs, str) else list(hashs or [])
        self.removed.append((normalized, delete_file, downloader))
        return True


def _tr_item(dl_dir, name, hash_str, error=0, error_string="",
             announce=("Success",)):
    """
    构造一条 Transmission 原始条目。

    :param dl_dir: 下载目录
    :param name: 种子名（内容目录名）
    :param hash_str: 种子 hash
    :param error: Transmission 的 error 字段
    :param error_string: Transmission 的 errorString
    :param announce: 各 tracker 的最后一次公告结果
    :return: 条目字典
    """
    return {
        "download_dir": dl_dir,
        "name": name,
        "hash_string": hash_str,
        "percent_done": 1.0,
        "total_size": 1024 ** 3,
        "done_date": int(time.time()) - 40 * 86400,
        "added_date": int(time.time()) - 40 * 86400,
        "error": error,
        "errorString": error_string,
        "trackerStats": [
            {"lastAnnounceResult": text} for text in announce
        ],
    }


class _Base(unittest.TestCase):
    """真实临时目录 + 下载器桩的公共夹具。"""

    def setUp(self):
        """建立下载目录与媒体库目录。"""
        self.base = tempfile.mkdtemp(prefix="ssg-v363-")
        self.dl = os.path.join(self.base, "download")
        self.lib = os.path.join(self.base, "library")
        os.makedirs(self.dl)
        os.makedirs(self.lib)
        ModuleManager.reset()

    def tearDown(self):
        """清理临时目录与插件全局统计。"""
        shutil.rmtree(self.base, ignore_errors=True)
        SeedSpaceGuard._clean_stats = None
        ModuleManager.reset()

    def make_plugin(self):
        """
        构造只填必要运行态字段的插件实例。

        :return: 插件实例
        """
        plugin = SeedSpaceGuard()
        plugin._enabled = True
        plugin._target_dirs = [self.dl, self.lib]
        plugin._active_dirs = [self.dl, self.lib]
        plugin._volume_path = self.base
        plugin._protect_pattern = ""
        plugin._protect_dirs = []
        plugin._recent_skip_days = 0
        plugin._threshold_gb = 1.0
        plugin._companion_cleanup = False
        plugin._orphan_cleanup = False
        plugin._orphan_seed_scope = True
        plugin._empty_dir_sweep = False
        plugin._delete_torrents = False
        plugin._delete_history = False
        plugin._reap_site_deleted = False
        plugin._downloadhis = None
        plugin._transferhis = None
        plugin._ino_paths = {}
        plugin._mode = "seed"
        plugin._clean_stats = {
            "files": 0, "transfers": 0, "seeds": 0, "companions": 0,
            "orphans": 0, "dirs": 0, "stalled": False, "cancelled": False,
            "dry_run": False,
        }
        return plugin

    def make_file(self, path, size_kb=64):
        """
        创建一个真实文件。

        :param path: 文件路径
        :param size_kb: 文件大小（KB）
        :return: 文件路径
        """
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(b"x" * size_kb)
        return path

    def install(self, torrents):
        """
        注册一个 Transmission 下载器桩。

        :param torrents: ``get_torrents`` 返回的条目
        :return: 下载器桩
        """
        server = _Server(torrents)
        ModuleManager.reset()
        ModuleManager.register_downloader(
            DownloaderType.Transmission, "tr", server,
        )
        return server

    def parse(self, plugin, **kwargs):
        """
        用一条 Transmission 条目跑一次解析。

        :param plugin: 插件实例
        :param kwargs: 传给 ``_tr_item`` 的参数
        :return: 解析后的候选字典
        """
        return plugin._parse_torrent(
            DownloaderType.Transmission,
            _tr_item(self.dl, "风生水起.The.Fallen.Man.S01", "H1", **kwargs),
        )


# ======================================================================
# A/B/C. 措辞命中
# ======================================================================
class TestReviewRejectedPattern(_Base):
    """可乐PT「审核未通过」措辞必须被识别为站点删种。"""

    def test_coke_reject_detected(self):
        """可乐PT 实测原文（error=2，公告同为该文本）→ 判站点删种。"""
        plugin = self.make_plugin()
        cand = self.parse(plugin, error=2, error_string=COKE_REJECT,
                          announce=(COKE_REJECT,))

        self.assertTrue(
            cand["site_deleted"],
            "可乐PT 删除种子后的唯一措辞必须命中，否则这批种子永不回收",
        )

    def test_retry_seconds_variant_detected(self):
        """``retry`` 秒数变化不影响命中（只匹配固定短语）。"""
        plugin = self.make_plugin()
        cand = self.parse(
            plugin, error=2,
            error_string="torrent review not approved (retry in 300s)",
            announce=("torrent review not approved (retry in 300s)",),
        )

        self.assertTrue(cand["site_deleted"])

    def test_case_insensitive(self):
        """大小写变体同样命中（判定统一 casefold）。"""
        plugin = self.make_plugin()
        cand = self.parse(
            plugin, error=2,
            error_string="Torrent Review Not Approved",
            announce=("Torrent Review Not Approved",),
        )

        self.assertTrue(cand["site_deleted"])


# ======================================================================
# D/E. 保守边界
# ======================================================================
class TestReviewRejectedGuards(_Base):
    """命中措辞也不得越过既有的三条保守前提。"""

    def test_success_announce_keeps_seed(self):
        """任一 tracker 公告成功 → 绝不摘种（多站辅种保护）。"""
        plugin = self.make_plugin()
        cand = self.parse(plugin, error=2, error_string=COKE_REJECT,
                          announce=("Success", COKE_REJECT))

        self.assertEqual(cand["site_deleted"], "")

    def test_local_error_code_ignored(self):
        """``error=3``（本地数据缺失）属于空壳链路，不得判站点删种。"""
        plugin = self.make_plugin()
        cand = self.parse(plugin, error=3, error_string=COKE_REJECT,
                          announce=(COKE_REJECT,))

        self.assertEqual(cand["site_deleted"], "")

    def test_local_only_text_kept(self):
        """没有任何 tracker 公告、错误码 0 → 单凭本地错误串不摘种。"""
        plugin = self.make_plugin()
        cand = self.parse(plugin, error=0, error_string=COKE_REJECT,
                          announce=())

        self.assertEqual(cand["site_deleted"], "")


# ======================================================================
# F. 端到端：只摘种子、不删文件
# ======================================================================
class TestReviewRejectedReap(_Base):
    """``_reap_orphan_seeds`` 对可乐PT 措辞的处理。"""

    def _run(self, plugin):
        """
        在禁用批量预取的情况下跑一轮空壳回收。

        :param plugin: 插件实例
        :return: 统计字典
        """
        with mock.patch.object(ssg, "ORPHAN_BATCH_MIN_CANDIDATES", 10 ** 6):
            return plugin._reap_orphan_seeds(dry_run=False)

    def test_reap_keeps_files(self):
        """命中后摘掉种子，文件必须原样保留。"""
        folder = os.path.join(self.dl, "风生水起.The.Fallen.Man.S01")
        target = self.make_file(os.path.join(
            folder, "风生水起.The.Fallen.Man.S01E11.mkv"))
        server = self.install([
            _tr_item(self.dl, "风生水起.The.Fallen.Man.S01", "h1",
                     error=2, error_string=COKE_REJECT,
                     announce=(COKE_REJECT,)),
        ])
        plugin = self.make_plugin()
        plugin._delete_torrents = True
        plugin._reap_site_deleted = True

        stats = self._run(plugin)

        self.assertEqual(stats["site_deleted"], 1)
        self.assertEqual(server.removed[0][0], ["h1"])
        self.assertFalse(server.removed[0][1], "站点删种回收不得删除任何文件")
        self.assertTrue(os.path.exists(target), "文件必须原样保留")

    def test_switch_off_keeps_seed(self):
        """「回收站点已删种」开关关闭时不得摘种。"""
        self.make_file(os.path.join(
            self.dl, "风生水起.The.Fallen.Man.S01",
            "风生水起.The.Fallen.Man.S01E11.mkv"))
        server = self.install([
            _tr_item(self.dl, "风生水起.The.Fallen.Man.S01", "h2",
                     error=2, error_string=COKE_REJECT,
                     announce=(COKE_REJECT,)),
        ])
        plugin = self.make_plugin()
        plugin._delete_torrents = True
        plugin._reap_site_deleted = False

        stats = self._run(plugin)

        self.assertEqual(stats["site_deleted"], 0)
        self.assertEqual(server.removed, [])


if __name__ == "__main__":
    unittest.main()
