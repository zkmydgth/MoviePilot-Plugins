# -*- coding: utf-8 -*-
"""
空壳判定的「可见祖先」多层查找（v3.6.7）。

背景（2026-12-25 实测）
---------------------
tr 里有两个「哆啦A梦剧场版」种子（error=3 Piece corrupt）：

- ``download_dir`` = ``/volume2/张景和/动画片/哆啦A梦系列/剧场版``
- 整个 ``哆啦A梦系列`` 目录已在 2026-12-18 被整体移除（父目录「动画片」
  仍在），种子文件全部不存在，影片已进 115strm；
- 但插件的空壳预检 v3.6.2 只检查 ``dl_dir`` 的**上一级**（``哆啦A梦系列``），
  它同样不存在 → 被当成「路径链不可见 / 卷未挂载」按「仍有文件」跳过，
  ``_seed_fully_removed`` 从未执行 → 两个空壳永久滞留。

本文件守护五件事：

  A. 保存目录连同中间层一起被删、更上层祖先仍可见（非空）→ 放行完整判定；
  B. 祖先链上第一个存在的目录是**空目录**（未挂载的挂载点形态）→ 保守不放行；
  C. 祖先链只剩下文件系统根（顶层目录整体消失 / 路径映射不一致）→ 保守不放行；
  D. 向上查找有层数上限（``ORPHAN_ANCESTOR_MAX_DEPTH``）→ 超过即保守不放行；
  E. 端到端 ``_reap_orphan_seeds`` 能回收这类多层消失的空壳，且只摘种子、
     不删文件；真实 TR 候选形态（``path = download_dir + name``）同样命中。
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


def _tr_item(dl_dir, name, hash_str):
    """
    构造一条 Transmission 原始条目。

    :param dl_dir: 下载目录（保存目录）
    :param name: 种子名
    :param hash_str: 种子 hash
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
        "error": 0,
        "errorString": "",
        "trackerStats": [{"lastAnnounceResult": "Success"}],
    }


def _absent_top_dir():
    """
    构造一个顶层不存在的路径（祖先链只剩下文件系统根）。

    用随机后缀避免与真实目录重名。

    :return: 不存在的顶层目录路径
    """
    return os.path.join(os.sep, f"ssg-absent-vol-{uuid.uuid4().hex[:8]}")


class _Base(unittest.TestCase):
    """真实临时目录 + 下载器桩的公共夹具。"""

    def setUp(self):
        """建立临时根目录。"""
        self.base = tempfile.mkdtemp(prefix="ssg-ancestor-")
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
        plugin._target_dirs = [self.base]
        plugin._active_dirs = [self.base]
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
# A/B/C/D. 祖先可见性判定
# ======================================================================
class TestAncestorVisibility(_Base):
    """``_parent_visible`` 的多层查找与保守边界。"""

    def _cand(self, dl_dir, name="Show.S01"):
        """
        构造候选字典。

        :param dl_dir: 保存目录
        :param name: 种子名
        :return: 候选字典
        """
        return {
            "hash": "H1",
            "title": name,
            "path": os.path.join(dl_dir, name),
            "dl_dir": dl_dir,
        }

    def test_two_level_vanished_dir_allowed(self):
        """哆啦A梦实测形态：系列 / 剧场版 两层都没了，动画片仍在（非空）→ 放行。"""
        series_root = os.path.join(self.base, "张景和", "动画片")
        os.makedirs(os.path.join(series_root, "海贼王系列"))
        dl_dir = os.path.join(series_root, "哆啦A梦系列", "剧场版")

        plugin = self.make_plugin()
        self.assertTrue(
            plugin._seed_may_be_empty(self._cand(dl_dir)),
            "多层目录被整体删除、更上层祖先可见时必须放行完整判定（v3.6.7）",
        )

    def test_three_level_vanished_dir_allowed(self):
        """向上三层才找到可见祖先（仍在层数上限内）→ 放行。"""
        root = os.path.join(self.base, "root")
        os.makedirs(os.path.join(root, "sibling"))
        dl_dir = os.path.join(root, "a", "b", "c")

        plugin = self.make_plugin()
        self.assertTrue(plugin._seed_may_be_empty(self._cand(dl_dir)))

    def test_empty_ancestor_is_not_evidence(self):
        """第一个存在的祖先是空目录（未挂载挂载点形态）→ 保守不放行。"""
        empty_root = os.path.join(self.base, "vol_empty")
        os.makedirs(empty_root)
        dl_dir = os.path.join(empty_root, "系列", "剧场版")

        plugin = self.make_plugin()
        self.assertFalse(
            plugin._seed_may_be_empty(self._cand(dl_dir)),
            "空目录不能证明挂载正常，必须保守按仍有文件处理",
        )
        self.assertFalse(
            plugin._parent_visible(dl_dir),
            "空目录不能当作可见祖先证据",
        )

    def test_root_not_treated_as_ancestor(self):
        """祖先链只剩下文件系统根 → 保守不放行（卷整体未挂载 / 路径映射不一致）。"""
        dl_dir = os.path.join(_absent_top_dir(), "庆余年系列")

        plugin = self.make_plugin()
        self.assertFalse(
            plugin._seed_may_be_empty(self._cand(dl_dir)),
            "根目录不能当作可见祖先，否则所有不可见路径都会被放行",
        )

    def test_depth_cap_blocks_very_deep_chain(self):
        """超过 ``ORPHAN_ANCESTOR_MAX_DEPTH`` 层仍找不到可见祖先 → 保守不放行。"""
        root = os.path.join(self.base, "root")
        os.makedirs(os.path.join(root, "sibling"))
        # 距 root 正好 5 层（上限 4）：祖先链检查 5、4、3、2 后仍无结论
        dl_dir = os.path.join(root, "1", "2", "3", "4", "5")

        plugin = self.make_plugin()
        self.assertFalse(
            plugin._parent_visible(dl_dir),
            "超过层数上限必须保守保留，防止异常路径结构下误判",
        )

    def test_depth_limit_constant(self):
        """层数上限保持有界（防止被改成无限查找）。"""
        self.assertEqual(ssg.ORPHAN_ANCESTOR_MAX_DEPTH, 4)


# ======================================================================
# E. 完整判定与端到端
# ======================================================================
class TestFullyRemovedMultiLevel(_Base):
    """``_seed_fully_removed`` 兜底分支同步支持可见祖先。"""

    def test_fully_removed_returns_true(self):
        """无记录、无清单，保存目录与多层中间目录均消失、祖先可见 → 判已删空。"""
        series_root = os.path.join(self.base, "动画片")
        os.makedirs(os.path.join(series_root, "海贼王系列"))
        dl_dir = os.path.join(series_root, "哆啦A梦系列", "剧场版")
        plugin = self.make_plugin()
        cand = {
            "hash": "H7",
            "title": "哆啦A梦剧场版",
            "path": os.path.join(dl_dir, "哆啦A梦剧场版"),
            "dl_dir": dl_dir,
            "module": None,
        }

        self.assertTrue(plugin._seed_fully_removed("H7", cand))

    def test_real_tr_candidate_shape(self):
        """真实 TR 候选形态（path = download_dir + name）同样命中放行。"""
        series_root = os.path.join(self.base, "动画片")
        os.makedirs(os.path.join(series_root, "海贼王系列"))
        dl_dir = os.path.join(series_root, "哆啦A梦系列", "剧场版")
        plugin = self.make_plugin()
        cand = plugin._parse_torrent(
            DownloaderType.Transmission,
            _tr_item(dl_dir, "哆啦A梦大雄的地球交响乐.2024-PigoWeb", "H9"),
        )

        self.assertEqual(
            cand["path"],
            os.path.join(dl_dir, "哆啦A梦大雄的地球交响乐.2024-PigoWeb"),
        )
        self.assertTrue(plugin._seed_may_be_empty(cand))


class TestReapMultiLevelVanished(_Base):
    """端到端：``_reap_orphan_seeds`` 回收多层消失的空壳。"""

    def _run(self, plugin):
        """
        在禁用批量预取的情况下跑一轮空壳回收。

        :param plugin: 插件实例
        :return: 统计字典
        """
        with mock.patch.object(ssg, "ORPHAN_BATCH_MIN_CANDIDATES", 10 ** 6):
            return plugin._reap_orphan_seeds(dry_run=False)

    def test_multi_level_vanished_seed_reaped(self):
        """保存目录与中间目录均消失、祖先可见 → 回收种子且不删文件。"""
        series_root = os.path.join(self.base, "动画片")
        os.makedirs(os.path.join(series_root, "海贼王系列"))
        dl_dir = os.path.join(series_root, "哆啦A梦系列", "剧场版")
        server = self.install([
            _tr_item(dl_dir, "哆啦A梦大雄的地球交响乐.2024-PigoWeb", "h1"),
        ])
        plugin = self.make_plugin()
        plugin._delete_torrents = True

        stats = self._run(plugin)

        self.assertEqual(stats["torrent"], 1, "多层目录消失的空壳必须被回收")
        self.assertEqual(server.removed[0][0], ["h1"])
        self.assertFalse(server.removed[0][1], "空壳回收不得删除任何文件")

    def test_unmounted_with_empty_ancestor_kept(self):
        """空祖先（未挂载挂载点形态）→ 不得回收。"""
        empty_root = os.path.join(self.base, "vol_empty")
        os.makedirs(empty_root)
        dl_dir = os.path.join(empty_root, "系列", "剧场版")
        server = self.install([
            _tr_item(dl_dir, "庆余年.S01", "h2"),
        ])
        plugin = self.make_plugin()
        plugin._delete_torrents = True

        stats = self._run(plugin)

        self.assertEqual(stats["torrent"], 0)
        self.assertEqual(server.removed, [])

    def test_root_only_ancestor_kept(self):
        """祖先链只剩下文件系统根 → 不得回收（防卷未挂载误摘种）。"""
        dl_dir = os.path.join(_absent_top_dir(), "庆余年系列")
        server = self.install([
            _tr_item(dl_dir, "庆余年.S01", "h3"),
        ])
        plugin = self.make_plugin()
        plugin._delete_torrents = True

        stats = self._run(plugin)

        self.assertEqual(stats["torrent"], 0)
        self.assertEqual(server.removed, [])


if __name__ == "__main__":
    unittest.main()
