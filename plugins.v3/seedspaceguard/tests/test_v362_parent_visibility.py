# -*- coding: utf-8 -*-
"""
保存目录整体消失时的空壳判定（v3.6.2）。

背景（2026-11-30 实测）
---------------------
tr 里有 17 个「庆余年系列」种子，``download_dir``（/volume2/影视剧收藏/庆余年系列）
已整体被删除，但它的上一级 /volume2/影视剧收藏 仍可见；同期还有 18 个种子的
内容目录被空间清理删掉、保存目录仍在。两类种子在 TR 里都显示为正常做种
（percentDone=1、status=6），磁盘上却已经找不到任何数据文件。

旧逻辑要求「保存目录本身可见」才继续完整判定，否则直接按「仍活着」返回，
于是「目录被整体删除」被当成「路径映射 / 卷挂载不可见」，这 17 个空壳
永久滞留，空间不足时也不会被回收。

本文件守护五件事：

  A. 保存目录整体消失、但上一级可见 → 放行完整判定；
  B. 整条路径链都不可见（卷未挂载 / 映射不一致）→ 仍保守按活着处理；
  C. ``_seed_fully_removed`` 在无记录、无清单时同样按父目录可见性给出结论；
  D. 端到端 ``_reap_orphan_seeds`` 能回收这类空壳，且只摘种子、不删文件；
  E. 站点删种措辞 ``Torrent not exists`` 命中，``Success`` 仍然保留（防误杀）。
"""

import os
import shutil
import tempfile
import time
import unittest
import uuid
from unittest import mock

import tests  # noqa: F401  触发宿主桩路径注入

import seedspaceguard as ssg
from app.core.module import ModuleManager
from app.schemas.types import DownloaderType
from seedspaceguard import SeedSpaceGuard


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
        "total_size": 4 * 1024 ** 3,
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
        self.base = tempfile.mkdtemp(prefix="ssg-parent-")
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


# ======================================================================
# A/B. 廉价检查：保存目录可见性
# ======================================================================
class TestSaveDirVisibility(_Base):
    """``_seed_may_be_empty`` 对「目录被删」与「整链不可见」的分流。"""

    def test_parent_visible_allows_full_check(self):
        """保存目录不存在、上一级可见 → 值得做完整空壳判定。"""
        library_root = os.path.join(self.base, "影视剧收藏")
        os.makedirs(library_root)
        # 父目录必须非空（v3.6.7 起空目录不算可见证据，见 test_v367）
        os.makedirs(os.path.join(library_root, "另一部剧"))
        save_dir = os.path.join(library_root, "庆余年系列")

        plugin = self.make_plugin()
        cand = {
            "hash": "H1",
            "title": "庆余年",
            "path": os.path.join(save_dir, "庆余年.S01"),
            "dl_dir": save_dir,
        }

        self.assertTrue(
            plugin._seed_may_be_empty(cand),
            "上一级可见说明挂载正常，目录确实被删，必须放行完整判定",
        )

    def test_chain_invisible_kept(self):
        """整条路径链都不存在（卷未挂载，祖先链只剩下文件系统根）→ 仍按活着处理。"""
        save_dir = os.path.join(
            os.sep, f"ssg-absent-vol-{uuid.uuid4().hex[:8]}", "庆余年系列"
        )
        plugin = self.make_plugin()
        cand = {
            "hash": "H2",
            "title": "庆余年",
            "path": os.path.join(save_dir, "庆余年.S01"),
            "dl_dir": save_dir,
        }

        self.assertFalse(
            plugin._seed_may_be_empty(cand),
            "整链不可见无法区分「删了」与「看不见」，必须保守保留",
        )

    def test_existing_save_dir_still_allowed(self):
        """保存目录本身可见 → 行为不变（回归）。"""
        save_dir = os.path.join(self.dl, "Show.S01")
        os.makedirs(save_dir, exist_ok=True)
        plugin = self.make_plugin()
        cand = {
            "hash": "H3",
            "title": "Show.S01",
            "path": os.path.join(save_dir, "Show.S01"),
            "dl_dir": save_dir,
        }

        self.assertTrue(plugin._seed_may_be_empty(cand))


# ======================================================================
# C. 完整判定：无记录、无清单时的兜底
# ======================================================================
class TestFullyRemovedFallback(_Base):
    """``_seed_fully_removed`` 兜底分支的父目录判断。"""

    def test_parent_visible_returns_true(self):
        """内容与保存目录都不存在、上一级可见 → 判已删空。"""
        library_root = os.path.join(self.base, "影视剧收藏")
        os.makedirs(library_root)
        # 父目录必须非空（v3.6.7 起空目录不算可见证据，见 test_v367）
        os.makedirs(os.path.join(library_root, "另一部剧"))
        save_dir = os.path.join(library_root, "庆余年系列")
        plugin = self.make_plugin()
        cand = {
            "hash": "H4",
            "title": "庆余年",
            "path": os.path.join(save_dir, "庆余年.S01"),
            "dl_dir": save_dir,
            "module": None,
        }

        self.assertTrue(plugin._seed_fully_removed("H4", cand))

    def test_chain_invisible_returns_false(self):
        """整链不可见 → 保守返回 False。"""
        save_dir = os.path.join(
            os.sep, f"ssg-absent-vol-{uuid.uuid4().hex[:8]}", "庆余年系列"
        )
        plugin = self.make_plugin()
        cand = {
            "hash": "H5",
            "title": "庆余年",
            "path": os.path.join(save_dir, "庆余年.S01"),
            "dl_dir": save_dir,
            "module": None,
        }

        self.assertFalse(plugin._seed_fully_removed("H5", cand))

    def test_existing_file_still_kept(self):
        """内容路径本身是仍在的文件 → 绝不能判空壳。"""
        target = self.make_file(os.path.join(self.dl, "movie.mkv"))
        plugin = self.make_plugin()
        cand = {
            "hash": "H6",
            "title": "movie.mkv",
            "path": target,
            "dl_dir": self.dl,
            "module": None,
        }

        self.assertFalse(plugin._seed_fully_removed("H6", cand))


# ======================================================================
# D. 端到端：空壳回收链路
# ======================================================================
class TestReapVanishedSaveDir(_Base):
    """``_reap_orphan_seeds`` 对「保存目录整体消失」的处理。"""

    def _run(self, plugin):
        """
        在禁用批量预取的情况下跑一轮空壳回收。

        :param plugin: 插件实例
        :return: 统计字典
        """
        with mock.patch.object(ssg, "ORPHAN_BATCH_MIN_CANDIDATES", 10 ** 6):
            return plugin._reap_orphan_seeds(dry_run=False)

    def test_vanished_save_dir_seed_reaped(self):
        """保存目录整体消失、上一级可见 → 回收种子，且不删文件。"""
        library_root = os.path.join(self.base, "影视剧收藏")
        os.makedirs(library_root)
        # 父目录必须非空（v3.6.7 起空目录不算可见证据，见 test_v367）
        os.makedirs(os.path.join(library_root, "另一部剧"))
        save_dir = os.path.join(library_root, "庆余年系列")
        server = self.install([
            _tr_item(save_dir, "庆余年.S01", "h1"),
        ])
        plugin = self.make_plugin()
        plugin._delete_torrents = True

        stats = self._run(plugin)

        self.assertEqual(stats["torrent"], 1, "目录整体消失的空壳必须被回收")
        self.assertEqual(server.removed[0][0], ["h1"])
        self.assertFalse(server.removed[0][1], "空壳回收不得删除任何文件")

    def test_chain_invisible_seed_kept(self):
        """整链不可见时不得回收（防止卷未挂载导致误删）。"""
        save_dir = os.path.join(
            os.sep, f"ssg-absent-vol-{uuid.uuid4().hex[:8]}", "庆余年系列"
        )
        server = self.install([
            _tr_item(save_dir, "庆余年.S01", "h2"),
        ])
        plugin = self.make_plugin()
        plugin._delete_torrents = True

        stats = self._run(plugin)

        self.assertEqual(stats["torrent"], 0)
        self.assertEqual(server.removed, [])


# ======================================================================
# E. 站点删种措辞
# ======================================================================
class TestSiteDeletedPatternV362(_Base):
    """``Torrent not exists`` 必须命中，``Success`` 必须保留。"""

    def test_torrent_not_exists_detected(self):
        """dstudio 实测措辞「Torrent not exists」→ 判为站点删种。"""
        plugin = self.make_plugin()
        cand = plugin._parse_torrent(
            DownloaderType.Transmission,
            _tr_item(self.dl, "River.of.No.Return", "h3", error=2,
                     error_string="Torrent not exists",
                     announce=("Torrent not exists",)),
        )

        self.assertTrue(cand["site_deleted"])

    def test_success_announce_kept(self):
        """任一 tracker 公告成功 → 不得判站点删种。"""
        plugin = self.make_plugin()
        cand = plugin._parse_torrent(
            DownloaderType.Transmission,
            _tr_item(self.dl, "River.of.No.Return", "h4", error=2,
                     error_string="Torrent not exists",
                     announce=("Success",)),
        )

        self.assertEqual(cand["site_deleted"], "")


if __name__ == "__main__":
    unittest.main()
