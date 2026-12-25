#!/usr/bin/env python3
"""
保种空间守护（SeedSpaceGuard）MoviePilot 插件。

存储空间不足时，自动清理 PT 保种目录中「保种最久」的资源，避免触发 H&R。

- 支持多目录：每行一个路径，可同时填写「下载目录」与「媒体库目录」等；
- 种子级模式：直接调用 qBittorrent/Transmission 下载器，按种子真实添加时间
  从早到晚删除种子（连带删除文件），一步到位不留红种；
- 仅文件模式：按文件修改时间从旧到新删除文件。下载目录与媒体库目录中的同名
  文件常为同一 inode 的硬链接，插件按 (st_dev, st_ino) 自动识别并**双侧一并删除**，
  无需依赖其它插件联动。
- 安全兜底：每轮删除后实测空间释放量，若空间几乎未释放（如硬链接仍有残留引用、
  快照占用），立即停止并告警，宁可空间不足也不过量删除。
- 清理范围：**除「保护文件后缀」命中的文件外，配置目录下所有文件均纳入清理候选**，
  不区分文件类型（视频、nfo、图片、字幕等一视同仁）。需要保留的文件请写入保护后缀；
  该项**留空即不保护任何文件**。
- 保护目录：可另填「保护目录」，这些目录及其内部内容在任何模式、任何清理链路
  下都不会被自动删除——即使该目录本身位于「保种/清理目录」之内。
- 联动清理：可选的「删除种子 / 删除转移记录」两项联动，由本插件主动执行，
  无需依赖其它插件。其中仅文件模式删除种子有严格前置条件：
  **必须该种子下的所有文件都已删除**，任一文件仍在磁盘上（含被保护后缀跳过的）
  即保留种子。
"""

import asyncio
import functools
import os
import re
import shutil
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from apscheduler.triggers.cron import CronTrigger
from fastapi import Request

from app.sdk.events import Event, eventmanager
from app.application.downloader import DownloaderHelper
from app.db.oper.downloadhistory import DownloadHistoryOper
from app.db.oper.transferhistory import TransferHistoryOper
from app.runtime.log import logger
from app.plugins import _PluginBase
from app.schemas.types import DownloaderType, EventType, MessageType
from app.sdk.notification import (
    NotificationBlock,
    NotificationContent,
    NotificationField,
    PluginNotificationSample,
    PluginNotificationType,
)

from .version import VERSION


# ============================ 释放校验常量 ============================

# 实测释放量 / 名义释放量 的达标比例：删除期间下载器与媒体库几乎必然有写入，
# 留 10% 余量吸收噪声；不能设为 1.0，否则永远判为「未达标」
RELEASE_TOLERANCE: float = 0.9
# 「部分释放」容忍轮数：释放缓慢（如 Btrfs 延迟分配）时最多容忍几轮，
# 超过即停止，避免在空间迟迟不回收的情况下持续扩张删除范围
MAX_STALL_ROUNDS: int = 2
# 释放轮询间隔（秒）：达标即提前退出，无需等到 sync_wait_seconds 上限
RELEASE_POLL_SECONDS: int = 5
# 名义释放量低于该值时跳过「未释放即停止」硬判定，避免小文件被测量噪声误伤
RELEASE_HARD_STOP_MIN_BYTES: int = 1024 ** 3
# 累计释放率低于该比例、且本轮几乎没有新增释放时，才判定「确实没释放」。
# 单一轮次的低释放率不足以停手：大批量删除后回收会顺延到下一轮窗口。
RELEASE_HARD_STOP_RATIO: float = 0.6
# 单轮新增释放低于该值即视为「零增长」（用于连续两轮判定）
RELEASE_STALL_MIN_BYTES: int = 1024 ** 3
# 「零增长」的相对门槛：单轮新增释放低于「本轮名义删除量 × 该比例」也算没进展。
# 只看绝对值会得出荒谬结论——删 100GB 只回收 1GB 与删 1GB 回收 1GB 同样算「有增长」。
# 绝对下限 RELEASE_STALL_MIN_BYTES 仍保留，避免小批量清理被测量噪声判成零增长。
RELEASE_STALL_MIN_RATIO: float = 0.1
# 自适应等待：名义释放量每满 10GB 放大一档，最多 6 倍、900 秒
RELEASE_WAIT_SCALE_GB: float = 10.0
RELEASE_WAIT_SCALE_MAX: float = 6.0
RELEASE_WAIT_MAX_SECONDS: int = 900
GIB: int = 1024 ** 3
# 默认保护后缀模板：**唯一真源**。表单占位符、新装默认配置与配置页
# 「恢复默认保护后缀」按钮的内联脚本都取自这里（由测试校验三者一致，
# 避免「按钮填回的模板」与「新装默认模板」各自漂移）。
DEFAULT_PROTECT_PATTERN: str = "*.part|*.!qb|*.download|*.aria2|*.tmp|*.crdownload"
# 空壳判定的目录扫描上限：超过该条目数即视为「扫不完」，保守判定为「有文件」。
# 设上限是为了防御异常巨大的目录，绝不允许因扫不完而把有内容的种子判成空壳。
DIR_SCAN_MAX_ENTRIES: int = 5000
# 监控目录空壳扫描的最大递归深度：超过即视为「无法确证为空」，保守不删。
# 目录树正常只有「下载分类/资源/季」两三层，设上限只为防御异常深层结构。
EMPTY_SWEEP_MAX_DEPTH: int = 10


# ============================ 空壳扫描性能常量 ============================
# 空壳判定的远程调用预算（秒）：一轮内累计超过即停止逐种子判定，剩余候选
# 一律按「仍有文件」保守保留。用于防止下载器响应退化时把一轮拖到小时级。
ORPHAN_SCAN_BUDGET_SECONDS: int = 300
# 远程调用连续失败阈值：达到即熔断本轮剩余判定。下载器超时一次通常要等满
# 读超时（宿主为 60 秒），串行重试会把慢查询放大成分钟级等待。
ORPHAN_RPC_FAILURE_LIMIT: int = 2
# 空间充足时的深度空壳扫描间隔（秒）：空壳回收不释放空间，只在空间不足时
# 才具有「尽早摘种」的时效价值，因此空间充足时降频到约每天一次。
ORPHAN_QUIET_SCAN_INTERVAL_SECONDS: int = 20 * 3600
# 已判定「仍有文件」的种子在该秒数内不复测；命中条件同时要求内容路径与
# 保存目录未变，避免路径迁移后沿用旧结论。
ORPHAN_ALIVE_CACHE_SECONDS: int = 24 * 3600
# 空壳判定向上查找「可见祖先」的最大层数（v3.6.7）：目录被逐级整体删除时，
# 保存目录的上一级可能也不在了（实测「系列/剧场版」两层同时消失），只查
# 一层会把这类空壳误判成「路径不可见」而永久滞留。上限用于防御异常路径
# 结构：超过该层数仍无结论即按不可见保守保留。
ORPHAN_ANCESTOR_MAX_DEPTH: int = 4
# 启用批量预取的候选数下限：候选很少时逐种子查询更简单，也避免无谓线程。
ORPHAN_BATCH_MIN_CANDIDATES: int = 20
# 批量预取的并发上限（仅无批量接口的下载器，如 qBittorrent）。
ORPHAN_PREFETCH_WORKERS: int = 8
# 判定「远程调用失败」的最短耗时（秒）：宿主会把超时吞成 None，无法只看
# 返回值区分；快速返回 None 多为「该下载器/种子不提供清单」，不应计入熔断。
ORPHAN_SLOW_CALL_SECONDS: float = 5.0
# Transmission 批量取文件清单的单批上限：一次请求带上千个 hash 时，请求体
# 与响应体都会显著放大，慢响应下容易整批超时，随后连累全部候选退回逐种子
# 查询（等于优化在最需要的时候失效）。按批请求并允许失败拆批，才能保住收益。
ORPHAN_TR_BATCH_SIZE: int = 400
# 单轮预算的可配置范围（秒）：过小会让大库永远扫不完，过大则失去「一轮
# 有界」的意义，因此给出上下限而不是完全放开。
ORPHAN_SCAN_BUDGET_MIN: int = 30
ORPHAN_SCAN_BUDGET_MAX: int = 3600
# 站点侧「删种」公告的判定片段：tracker 明确表示该种子在站点上已不存在。
# 只认这些**确定性**措辞。超时、连接失败、限流、5xx 等临时失败绝不能命中，
# 否则会把仍在正常做种的种子从下载器里摘掉（摘种即失去保号资格）。
SITE_DELETED_PATTERNS: tuple = (
    "not registered",
    "unregistered",
    "torrent not found",
    # Transmission / 部分站点对「种子已被删除」的标准措辞（v3.6.2 补）
    "torrent not exists",
    "no such torrent",
    "torrent has been deleted",
    "torrent deleted by",
    "已被删除",
    "种子不存在",
    # 可乐PT（2026-12-12 实测）：站点删除/拒绝种子后，tracker 公告只回
    # 「torrent review not approved (retry in 120s)」，种子仍留在下载器里
    # 做无效做种；错误码 2、无任何 Success 公告，符合站点删种判定前提。
    "torrent review not approved",
)


class SeedSpaceGuard(_PluginBase):
    """
    保种空间守护插件。
    """

    # 插件元数据
    plugin_name = "保种空间守护"
    plugin_desc = ("存储空间不足时自动清理保种目录中「保种最久」的资源（种子+文件），"
                   "避免 H&R。支持种子级删除与仅文件两种模式，可限定目标下载器；"
                   "除保护后缀外所有文件均纳入清理，可指定「保护目录」永不清理；"
                   "可选联动删除种子与转移记录。")
    plugin_icon = "seedspaceguard.png"
    plugin_version = VERSION
    plugin_author = "zkmydgth"
    plugin_config_prefix = "seedspaceguard_"
    plugin_order = 100
    auth_level = 1

    # 运行状态
    _enabled: bool = False
    # 保种/清理目录列表（由多行文本解析而来，已去重并剔除嵌套目录）
    _target_dirs: List[str] = []
    # 当前生效的目录集合（_target_dirs 中实际存在的那部分）
    _active_dirs: List[str] = []
    # 保护目录：这些目录及其内部内容在任何清理链路中都不删除，
    # 即使该目录本身位于「保种/清理目录」之内（用户显式要求保留的目录）。
    _protect_dirs: List[str] = []
    # 当前待删文件的 inode 索引：(st_dev, st_ino) -> 该文件在所有配置目录内的全部路径
    _ino_paths: Dict[Tuple[int, int], List[str]] = {}
    _volume_path: str = "/volume1"
    _threshold_gb: int = 500
    _cron: str = "0 */6 * * *"
    _recent_skip_days: int = 1
    _mode: str = "seed"
    # 保护文件后缀：**留空 = 不保护任何文件**（空值不再回落默认模板，
    # 否则「清空」会变成无效操作）。新装默认模板见 _default_config()。
    _protect_pattern: str = ""

    # Synology DSM 媒体索引目录与其中的元数据文件（删除真实文件后不会自动回收，
    # 会阻止父目录 rmdir，需按白名单甄别后清理，避免误删 @eaDir 下的用户数据）
    _SYNO_META_DIR: str = "@eaDir"
    _SYNO_META_FILE_PREFIXES: Tuple[str, ...] = ("SYNOINDEX", "SYNO_", "SYNOFILE", "THUMB")
    _SYNO_META_FILES: Tuple[str, ...] = ("Thumbs.db", ".DS_Store")
    # 下载器模块「按 hash 查询种子」的方法名。MoviePilot v2 起统一为
    # list_torrents，更早的版本叫 get_torrents（注意 get_torrents 本身是
    # transmission_rpc / qbittorrent-api 客户端实例的方法，不是模块方法）；
    # 基类并不提供任一方法，故只能逐个探测，两者都尝试以兼容不同版本。
    _TORRENT_QUERY_METHODS: Tuple[str, ...] = ("list_torrents", "get_torrents")
    _dry_run: bool = False
    _notify: bool = True
    _downloaders: List[str] = []
    # 真实删除后等待「源文件联动清理」等插件释放媒体库侧硬链接的秒数
    _sync_wait_seconds: int = 90
    # === 联动清理开关（默认全关，保守） ===
    # 删除文件后联动删除对应下载器种子
    _delete_torrents: bool = False
    # 删除文件后清理对应的转移历史记录
    _delete_history: bool = False
    # 种子级模式：删除种子后连带清理媒体库侧硬链接与同内容辅种（默认开）。
    # 仅种子级生效。关闭后恢复旧行为：只删主种子，硬链接与辅种不动。
    _companion_cleanup: bool = True
    # 种子级模式：清理「无主文件」——不被任何种子引用的孤儿硬链接（默认关）。
    # 仅种子级生效。默认关是因为它主动删除用户文件、判定逻辑复杂，需显式开启。
    _orphan_cleanup: bool = False
    # 种子级模式：连带删除辅种时，是否同样受「保护最近添加天数」约束。
    # 默认开启——辅种在其它站点同样是「下载过的种子」，同样可能有 H&R 要求，
    # 不能因为主种子可删就把刚辅上的新种一并摘掉。
    _companion_protect: bool = True
    # 空壳回收的扫描范围：是否覆盖「内容路径不在监控目录内」的种子（默认关）。
    # 默认关是因为它会把手伸到配置目录之外，属行为边界扩大，须显式授权。
    # ⚠️ 依赖 delete_torrents（联动删除种子）——总闸不开则本开关无任何效果。
    _orphan_seed_scope: bool = False
    # 站点删种回收：tracker 明确公告该种子已被站点删除/未注册时，把它从
    # 下载器摘掉但不删任何文件（默认开）。只依赖候选里已有的公告字段，
    # 不产生额外远程调用；⚠️ 同样依赖 delete_torrents 总闸。
    _reap_site_deleted: bool = True
    # 监控目录空壳扫描：清理「除 DSM 索引残片外已无任何内容」的空目录（默认开）。
    # 只删目录、不删任何真实文件；典型成因是下载器删种时删掉了文件，但
    # Synology 的 @eaDir 索引残片让目录无法被 rmdir，于是长期留下空壳。
    _empty_dir_sweep: bool = True
    # 数据层操作器（懒加载，导入失败时置 None 并降级跳过联动）
    _downloadhis: Optional[DownloadHistoryOper] = None
    _transferhis: Optional[TransferHistoryOper] = None
    _running: bool = False
    _last_result: str = ""
    # 单次清理的聚合计数（文件/转移记录/种子/辅种/无主文件），仅用于构造通知摘要，
    # 不进明细：明细全部写入日志由用户自行查阅
    _clean_stats: dict = {
        "files": 0,
        "transfers": 0,
        "seeds": 0,
        "companions": 0,
        "orphans": 0,
        "dirs": 0,
        "stalled": False,
        "cancelled": False,
        "dry_run": False,
    }
    # 本轮运行的取消信号：每轮开始时新建，停用/重载时置位旧事件，
    # 清理循环逐轮检查后尽快收手（用「每轮一个新事件」而不是复位同一个，
    # 才能既停住旧运行、又不误伤紧接着启动的新一轮）
    _run_cancel_event: Optional[threading.Event] = None
    # 本次实际执行的模式（配置模式与手动覆盖可能不同，联动判定必须用实际值）
    _active_mode: str = ""
    # 配置校验失败的原因（用于详情页提示，不阻断插件加载）
    _config_error: str = ""
    # 下载器路径映射：{实例名: [(存储路径, 下载器路径), ...]}
    _path_mappings: Dict[str, List[Tuple[str, str]]] = {}
    # 路径反查种子的本轮缓存（避免同一轮反复枚举全部种子）
    _seed_path_index_cache: Optional[Dict[str, str]] = None
    # 轮内种子快照：hash -> 候选（含 module/downloader/path/dl_dir/added/size）。
    # 一次枚举供候选判定、目录反查与删种定位复用，避免同轮重复拉全量列表。
    _torrent_snapshot: Optional[Dict[str, Dict[str, Any]]] = None
    # 轮内下载器实例与模块：名称 -> 客户端实例 / 删种模块
    _downloader_instances: Dict[str, Any] = {}
    _downloader_modules: Dict[str, Any] = {}
    # 轮内批量文件清单缓存：hash -> 相对种子根的路径列表
    _seed_files_cache: Dict[str, List[str]] = {}
    _seed_files_prefetched: bool = False
    # 远程判定熔断与预算状态
    _rpc_failures: int = 0
    _rpc_open: bool = False
    _scan_deadline: float = 0.0
    # 下载器实例名 → 归一化后的类型：决定预取是否可以并发
    _downloader_types: Dict[str, Any] = {}
    # 删种后待复核：{下载器名: set(hash)}
    _deleted_pending: Dict[str, set] = {}
    # 本轮清理的开始时间（供「仍在运行」回执说明已跑多久）
    _run_started_at: float = 0.0

    def init_plugin(self, config: dict = None) -> None:
        """根据插件配置初始化运行状态。"""
        self.stop_service()
        self._enabled = False
        self._target_dirs = []
        self._active_dirs = []
        self._protect_dirs = []
        self._ino_paths = {}
        self._volume_path = "/volume1"
        self._threshold_gb = 500
        self._cron = "0 */6 * * *"
        self._recent_skip_days = 1
        self._mode = "seed"
        # 未配置一律复位为空：空 = 不保护任何文件
        self._protect_pattern = ""
        self._dry_run = False
        self._notify = True
        self._downloaders = []
        self._sync_wait_seconds = 90
        self._delete_torrents = False
        self._delete_history = False
        self._companion_cleanup = True
        self._companion_protect = True
        self._orphan_cleanup = False
        self._orphan_seed_scope = False
        self._reap_site_deleted = True
        # 空壳判定单轮预算（秒）：默认 300
        self._orphan_scan_budget = ORPHAN_SCAN_BUDGET_SECONDS
        self._empty_dir_sweep = True
        self._active_mode = ""
        self._config_error = ""
        self._path_mappings = {}
        self._seed_path_index_cache = None
        if not config:
            return
        self._enabled = bool(config.get("enabled"))
        # 「恢复默认保护后缀」开关（App 端配置表单不能执行 JS，改用纯数据开关）：
        # 打开并保存即把保护后缀重置为内置模板，并立刻把开关复位，避免之后每次保存都覆盖。
        if config.get("restore_protect_pattern"):
            config = {**config, "protect_pattern": DEFAULT_PROTECT_PATTERN}
            try:
                saved = self.get_config() or {}
                self.update_config(
                    {
                        **saved,
                        "protect_pattern": DEFAULT_PROTECT_PATTERN,
                        "restore_protect_pattern": False,
                    }
                )
                logger.info(
                    "【保种空间守护】已恢复默认保护后缀：%s", DEFAULT_PROTECT_PATTERN
                )
            except Exception as err:
                logger.error("【保种空间守护】恢复默认保护后缀回写失败：%s", err)
        # 多目录配置：优先读新字段 target_dirs；为空则从旧的单目录 target_dir 迁移
        raw_dirs = config.get("target_dirs")
        if not (isinstance(raw_dirs, str) and raw_dirs.strip()):
            legacy = str(config.get("target_dir") or "").strip()
            if legacy:
                raw_dirs = legacy
                logger.info(
                    "【保种空间守护】检测到旧版单目录配置，自动迁移为多目录格式：%s", legacy
                )
                try:
                    saved = self.get_config() or {}
                    self.update_config(
                        {**saved, "target_dirs": legacy, "target_dir": ""}
                    )
                except Exception as err:
                    # 迁移回写失败不影响本次运行（内存中已生效），下次启动会重试
                    logger.error("【保种空间守护】迁移多目录配置失败：%s", err)
        self._volume_path = str(config.get("volume_path") or "/volume1").strip()
        self._target_dirs = self._filter_target_dirs(self._parse_dirs(raw_dirs))
        # 保护目录：与清理目录同样按多行文本解析；即便它落在清理目录内部，
        # 其中的内容也不会被任何清理链路删除
        self._protect_dirs = self._filter_protect_dirs(
            self._parse_dirs(config.get("protect_dirs"))
        )
        try:
            self._threshold_gb = int(config.get("threshold_gb") or 500)
        except (TypeError, ValueError):
            self._threshold_gb = 500
            self._config_error = "剩余空间阈值不是有效数字，已回退默认 500GB"
            logger.error("【保种空间守护】%s", self._config_error)
        if self._threshold_gb < 0:
            self._threshold_gb = 500
            self._config_error = "剩余空间阈值不能为负数，已回退默认 500GB"
            logger.error("【保种空间守护】%s", self._config_error)
        self._cron = str(config.get("cron") or "0 */6 * * *").strip()
        try:
            CronTrigger.from_crontab(self._cron)
        except (TypeError, ValueError) as err:
            logger.error(
                "【保种空间守护】定时规则无效（%s）：%s，已回退默认每 6 小时",
                self._cron, err,
            )
            self._cron = "0 */6 * * *"
            self._config_error = "定时规则无效，已回退默认每 6 小时"
        try:
            self._recent_skip_days = max(
                0, int(config.get("recent_skip_days") or 0)
            )
        except (TypeError, ValueError):
            self._recent_skip_days = 0
            self._config_error = "保护最近添加天数不是有效数字，已回退为 0"
            logger.error("【保种空间守护】%s", self._config_error)
        raw_mode = str(config.get("mode") or "seed").strip().lower()
        if raw_mode not in ("seed", "file"):
            # 配置里的模式没有经过前端白名单（手工改配置、旧版本残留都可能），
            # 非法值绝不能静默落到「仅文件」分支——那会在用户以为删种时只删文件。
            self._config_error = (
                f"清理模式配置无效：{raw_mode or '空'}（仅支持 seed/file），"
                f"已拒绝启用"
            )
            logger.error("【保种空间守护】%s", self._config_error)
            self._mode = "seed"
            self._enabled = False
        else:
            self._mode = raw_mode
        # 保护文件后缀：**留空即不保护任何文件**（2026-10-09 定案）。
        # 此处刻意不回落到默认模板——用户显式清空该项就是要「不做后缀保护」，
        # 回落会让清空变成无效操作（.part 等仍被挡住且无任何提示）。
        self._protect_pattern = str(config.get("protect_pattern") or "").strip()
        self._dry_run = bool(config.get("dry_run"))
        self._notify = bool(config.get("notify"))
        # 联动清理开关：默认关闭，仅显式为真时开启
        self._delete_torrents = bool(config.get("delete_torrents"))
        self._delete_history = bool(config.get("delete_history"))
        # 种子级连带清理（硬链接 + 辅种）：默认开启，仅显式为 False 时关闭。
        # 注意此处刻意不用 bool()——bool(None) 为 False，会让「未配置」变成关闭，
        # 与「默认开」的语义相反。
        self._companion_cleanup = config.get("companion_cleanup", True) is not False
        self._companion_protect = config.get("companion_protect", True) is not False
        # 种子级「无主文件」清理：默认**关闭**，仅显式为真时开启。
        # 与上一项相反，这里刻意用 bool()——它主动删除用户文件且判定逻辑
        # 复杂，必须由用户显式勾选，绝不能因「未配置」而默认打开。
        self._orphan_cleanup = bool(config.get("orphan_cleanup"))
        # 空壳回收范围：默认**关闭**，仅显式为真时覆盖监控目录外的种子。
        # 同样用 bool()——它把手伸到配置目录之外，属行为边界扩大，
        # 必须显式授权，绝不可因「未配置」而默认打开。
        self._orphan_seed_scope = bool(config.get("orphan_seed_scope"))
        # 站点删种回收：默认**开启**，仅显式为 False 时关闭。
        # 它只摘种子、不删除任何文件，风险低于主动删文件的开关，因此与
        # 「空壳目录扫描」同一策略；同样不用 bool()——bool(None) 会把
        # 「未配置」变成关闭，与默认开语义相反。
        self._reap_site_deleted = config.get("reap_site_deleted", True) is not False
        # 空壳判定单轮预算（秒）：默认 300，允许 30~3600。
        # 做成可配置是因为「候选数」与「下载器响应」随站点规模差异极大：
        # 固定值在慢下载器上会让尾部候选长期轮不到（饥饿），在快下载器上
        # 又白白浪费可用时间。非法值回退默认，避免加载失败。
        raw_budget = config.get("orphan_scan_budget")
        try:
            self._orphan_scan_budget = (
                max(ORPHAN_SCAN_BUDGET_MIN,
                    min(ORPHAN_SCAN_BUDGET_MAX, int(raw_budget)))
                if raw_budget not in (None, "")
                else ORPHAN_SCAN_BUDGET_SECONDS
            )
        except (TypeError, ValueError):
            self._orphan_scan_budget = ORPHAN_SCAN_BUDGET_SECONDS
        # 空壳目录扫描：默认**开启**，仅显式为 False 时关闭。
        # 它只删除「除 DSM 索引残片外没有任何内容」的目录，不碰任何真实文件，
        # 因此与「主动删文件」类开关的默认策略相反；同样不用 bool()，
        # 否则未配置（None）会被当成关闭，与默认开相反。
        self._empty_dir_sweep = config.get("empty_dir_sweep", True) is not False
        self._init_linkage_opers()
        # 联动释放等待秒数：0~1800，默认 90
        raw_wait = config.get("sync_wait_seconds")
        try:
            self._sync_wait_seconds = (
                max(0, min(1800, int(raw_wait))) if raw_wait not in (None, "") else 90
            )
        except (TypeError, ValueError):
            self._sync_wait_seconds = 90
        # 目标下载器：VSelect 多选保存为列表，也兼容逗号/空格分隔字符串；空=全部已启用下载器
        raw_dl = config.get("downloaders")
        if isinstance(raw_dl, list):
            self._downloaders = [str(x).strip() for x in raw_dl if str(x).strip()]
        else:
            self._downloaders = [
                item.strip()
                for item in re.split(r"[,，;；\s]+", str(raw_dl or ""))
                if item.strip()
            ]
        self._last_result = ""
        self._running = False
        try:
            self._last_result = str(self.get_data("last_result") or "")
        except Exception as err:
            logger.warning("【保种空间守护】读取上次运行结果失败：%s", err)
        # 手动触发动作：选中后保存即执行一次，执行后自动复位，避免重复触发
        manual_action = str(config.get("manual_action") or "").strip()
        if manual_action in ("dry", "clean") and self._enabled:
            try:
                saved = self.get_config() or {}
                self.update_config({**saved, "manual_action": ""})
            except Exception as err:
                logger.error("【保种空间守护】复位手动触发配置失败：%s", err)
            action_label = "试运行" if manual_action == "dry" else "正式清理"
            logger.info("【保种空间守护】收到手动触发（%s），后台执行中…", action_label)
            threading.Thread(
                target=self.check_and_clean,
                kwargs={
                    "source": "手动",
                    "dry_run_override": (manual_action == "dry"),
                },
                daemon=True,
            ).start()
        elif manual_action in ("dry", "clean"):
            logger.warning("【保种空间守护】插件未启用或配置无效，已忽略手动触发")
        if not self._enabled:
            return
        if not self._target_dirs:
            logger.error("【保种空间守护】未配置清理目录，插件不生效")
        else:
            logger.info(
                "【保种空间守护】插件已启用，监控 %d 个目录：\n%s",
                len(self._target_dirs),
                "\n".join(f"  - {d}" for d in self._target_dirs),
            )
            if self._protect_dirs:
                logger.info(
                    "【保种空间守护】保护目录（永不被自动清理）：\n%s",
                    "\n".join(f"  - {d}" for d in self._protect_dirs),
                )

    def get_state(self) -> bool:
        """获取插件启用状态。"""
        return self._enabled

    @staticmethod
    def get_notification_types() -> List[PluginNotificationType]:
        """声明插件会发送的通知类型与预览样本。"""
        sample_text = (
            "清理完成，停手时剩余 501GB\n"
            "共删除文件：12 个\n"
            "共删除转移记录：8 条\n"
            "共删除种子：3 个"
        )
        content = NotificationContent(
            title="🧹 保种空间守护",
            blocks=[NotificationBlock(text="清理完成，停手时剩余 501GB")],
            fields=[
                NotificationField("共删除文件", "12 个"),
                NotificationField("共删除转移记录", "8 条"),
                NotificationField("共删除种子", "3 个"),
            ],
        )
        return [
            PluginNotificationType(
                type="summary",
                name="清理汇总",
                description="每次空间检查与清理结束后发送汇总计数。",
                sample=PluginNotificationSample(
                    title="保种空间守护",
                    text=sample_text,
                    content=content,
                ),
            )
        ]

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """返回插件远程命令列表。"""
        return [
            {
                "cmd": "/seedguard",
                "event": EventType.PluginAction,
                "desc": "保种空间守护：立即执行一次空间检查与清理",
                "category": "管理",
                "data": {"action": "run"},
            }
        ]

    def get_api(self) -> List[Dict[str, Any]]:
        """返回插件 API 列表。"""
        return [
            {
                "path": "/run",
                "endpoint": self.api_run,
                "methods": ["POST"],
                "summary": "手动触发空间检查与清理",
                "description": "立即执行一次空间检查；低于阈值时按配置清理。"
                               "可选参数：mode=seed|file、dry_run=true|false 临时覆盖配置。",
            },
            {
                "path": "/status",
                "endpoint": self.api_status,
                "methods": ["GET"],
                "summary": "查询插件运行状态",
                "description": "返回当前配置、卷剩余空间与最近一次运行结果。",
            },
        ]

    def _get_downloader_items(self) -> List[Dict[str, str]]:
        """
        读取 MoviePilot 已启用的下载器，生成下拉选项。

        :return: VSelect items（title/value 对）
        """
        items: List[Dict[str, str]] = []
        try:
            # V3：ServiceConfigHelper 已彻底移除，改由应用层下载器目录提供配置。
            # get_configs() 已按 name/type/enabled 过滤（默认不含未启用项）。
            for conf in DownloaderHelper().get_configs().values():
                if not conf.name:
                    continue
                title = conf.name
                if conf.type:
                    title = f"{title}（{conf.type}）"
                items.append({"title": title, "value": conf.name})
        except Exception as err:
            logger.error("【保种空间守护】读取下载器列表失败：%s", err)
        return items

    @staticmethod
    def _group_header(title: str, desc: str = "",
                      show: Optional[str] = None) -> dict:
        """构造配置表单的「分组标题」节点（无 model，纯展示）。

        背景：本插件配置项较多，且部分项只在某一清理模式下生效，
        平铺展示时用户难以分辨「某项到底属于哪种模式」（历史误会来源）。
        故按「全局 / 种子级 / 仅文件 / 种子联动」分四组，用标题条区隔。

        :param title: 组标题
        :param desc: 组说明（一句话讲清生效范围）
        :param show: 条件显示的表达式（如 ``mode === 'seed'``）。
                     由 MoviePilot 前端 FormRender 求值为假时隐藏整条；
                     不传则该组标题常驻显示。
        :return: 表单节点 dict（不带 model，故不会被「表单字段须在默认
                 配置中」的校验误判）
        """
        props: Dict[str, Any] = {
            "type": "info",
            "variant": "tonal",
            "class": "mt-6",
            "text": f"▼ {title}　—　{desc}" if desc else f"▼ {title}",
        }
        # 注意：此处传的是 props 层级的 "show"，由前端 FormRender 解析；
        # 不要写成 v-show，二者前端都支持，但 show 更简洁。
        if show:
            props["show"] = show
        return {"component": "VAlert", "props": props}

    @staticmethod
    def _form_note(text: str) -> dict:
        """
        构造输入框下方的独立说明节点。

        长说明原先写在 ``props.hint`` + ``persistent-hint`` 里，App 原生渲染器会把常驻
        提示并进控件高度，长 hint 能撑出半屏空白（2026-11-26 用户实测）。改为独立的
        小字段落后，网页端观感接近，App 端不再按 hint 预留空间。

        :param text: 说明文字
        :return: p 节点
        """

        return {
            "component": "p",
            "props": {"class": "text-caption text-medium-emphasis mb-3"},
            "text": text,
        }

    def get_form(self) -> Tuple[Optional[List[dict]], Dict[str, Any]]:
        """返回插件配置表单与默认配置。"""
        downloader_items = self._get_downloader_items()
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": "使用说明：空间低于阈值时，按「保种最久」优先清理，"
                                                    "直到恢复到阈值以上。删除后会实测真实释放量，"
                                                    "若几乎未释放则立即停止并告警——"
                                                    "宁可空间不足，也不过量删除。"
                                                    "首次使用请先用「立即试运行一次」预览将删内容，"
                                                    "确认无误后再正式清理。",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    # ---- 分组标题：全局基础设置 ----
                    self._group_header(
                        "全局基础设置",
                        "以下设置与清理模式无关，两种模式均生效",
                    ),
                    {
                        "component": "VSelect",
                        "props": {
                            "model": "manual_action",
                            "label": "手动触发一次",
                            "class": "mt-4",
                            "hint": "选择动作后点击保存即后台执行一次，执行完自动复位。"
                                   "空间未低于阈值时提示无需清理；正式清理为真删，请先试运行确认",
                            "persistent-hint": True,
                            "items": [
                                {"title": "— 选择动作后保存触发 —", "value": ""},
                                {"title": "立即试运行一次（只列不删）", "value": "dry"},
                                {"title": "立即正式清理一次（真实删除）", "value": "clean"},
                            ],
                        },
                    },
                    {
                        "component": "VSwitch",
                        "props": {
                            "model": "enabled",
                            "label": "启用插件",
                            "class": "mt-4",
                            "hint": "启用后按下方定时规则检查空间，不足时自动清理保种最久的资源",
                            "persistent-hint": True,
                        },
                    },
                    {
                        "component": "VSelect",
                        "props": {
                            "model": "mode",
                            "label": "清理模式",
                            "class": "mt-4",
                            "hint": "种子级：直接删除下载器中最老的已完成种子（连带文件），一步到位不留红种；"
                                   "仅文件：只删文件，种子是否联动删除由下方「联动删除种子」开关决定"
                                   "（需该种子文件全部删除后才删种）。"
                                   "注意：仅文件模式不判断文件是否仍在做种，删除后对应种子可能变红，"
                                   "需要保留做种请改用种子级模式",
                            "persistent-hint": True,
                            "items": [
                                {"title": "种子级（推荐）", "value": "seed"},
                                {"title": "仅文件", "value": "file"},
                            ],
                        },
                    },
                    {
                        "component": "VTextarea",
                        "props": {
                            "model": "target_dirs",
                            "label": "保种/清理目录（每行一个）",
                            "class": "mt-4",
                            "rows": 3,
                            "auto-grow": True,
                            "max-rows": 8,
                            "placeholder": "/volume1/video/下载\n/volume1/video/媒体库",
                        },
                    },
                    self._form_note(
                        "每行一个绝对路径。若下载目录与媒体库目录中的文件互为硬链接，"
                        "请把两个目录都填进来，插件会自动识别并两侧一并删除；"
                        "只填一侧会导致删除后空间不释放（插件检测到会停止并告警）。"
                        "以 # 开头的行会被忽略，可用于临时停用某个目录。"
                    ),
                    {
                        "component": "VTextarea",
                        "props": {
                            "model": "protect_dirs",
                            "label": "保护目录（每行一个）",
                            "class": "mt-4",
                            "rows": 3,
                            "auto-grow": True,
                            "max-rows": 8,
                            "placeholder": "/volume1/video/长期保种\n/volume1/video/下载/收藏",
                        },
                    },
                    self._form_note(
                        "填写后，这些目录及其内部内容在任何模式、任何清理链路下都不会被自动删除"
                        "——即使该目录位于上方「保种/清理目录」之内。"
                        "用于保留长期做种或珍藏的资源；以 # 开头的行会被忽略；留空 = 不做目录级保护。"
                    ),
                    {
                        "component": "VTextField",
                        "props": {
                            "model": "volume_path",
                            "label": "空间检查路径",
                            "class": "mt-4",
                            "placeholder": "/volume1",
                            "hint": "df 对应的卷路径，插件读取其剩余空间",
                            "persistent-hint": True,
                        },
                    },
                    {
                        "component": "VTextField",
                        "props": {
                            "model": "threshold_gb",
                            "label": "剩余空间阈值（GB）",
                            "class": "mt-4",
                            "placeholder": "500",
                            "hint": "剩余空间低于该值才触发清理，清理到恢复至该值为止",
                            "persistent-hint": True,
                        },
                    },
                    {
                        "component": "VTextField",
                        "props": {
                            "model": "recent_skip_days",
                            "label": "保护最近添加天数",
                            "class": "mt-4",
                            "placeholder": "1",
                            "hint": "最近 N 天添加的种子/文件不清理（保种时间短，删了易触发 H&R）",
                            "persistent-hint": True,
                        },
                    },
                    {
                        "component": "VTextField",
                        "props": {
                            "model": "cron",
                            "label": "定时检查规则（cron）",
                            "class": "mt-4",
                            "placeholder": "0 */6 * * *",
                            "hint": "默认每 6 小时检查一次",
                            "persistent-hint": True,
                        },
                    },
                    {
                        "component": "VTextField",
                        "props": {
                            "model": "sync_wait_seconds",
                            "label": "空间释放最长等待秒数",
                            "class": "mt-4",
                            "placeholder": "90",
                        },
                    },
                    self._form_note(
                        "删除后轮询等待空间释放的时长上限，默认 90，可填 0-1800（0=不等待）。"
                        "每 5 秒轮询一次，释放达标即提前结束，无需空等整个时长；"
                        "仅当释放滞后（如快照占用、文件系统延迟回收）时才会等满。"
                    ),
                    {
                        "component": "VSwitch",
                        "props": {
                            "model": "dry_run",
                            "label": "试运行（只列不删）",
                            "class": "mt-4",
                            "hint": "开启后仅输出将清理的清单，不实际删除，建议首次先试运行",
                            "persistent-hint": True,
                        },
                    },
                    {
                        "component": "VSwitch",
                        "props": {
                            "model": "notify",
                            "label": "完成后通知",
                            "class": "mt-4",
                            "hint": "清理完成后发送站内消息通知",
                            "persistent-hint": True,
                        },
                    },
                    # ---- 分组标题：种子级模式设置（仅 mode=seed 显示） ----
                    self._group_header(
                        "种子级模式设置",
                        "仅在「清理模式 = 种子级」下生效；当前模式下显示",
                        show="mode === 'seed'",
                    ),
                    {
                        "component": "VSelect",
                        "props": {
                            "model": "downloaders",
                            "label": "目标下载器",
                            "class": "mt-4",
                            "hint": "弹出选项卡多选；不选 = 处理所有已启用下载器。"
                                    "仅种子级模式生效",
                            "persistent-hint": True,
                            "multiple": True,
                            "chips": True,
                            "items": downloader_items,
                            "show": "mode === 'seed'",
                        },
                    },
                    {
                        "component": "VSwitch",
                        "props": {
                            "model": "companion_cleanup",
                            "label": "连带清理硬链接与辅种",
                            "class": "mt-4",
                            "hint": "仅种子级模式生效，默认开启。删除种子后顺带清理两样东西："
                                    "①媒体库侧的硬链接（不清理则空间不释放，插件会误判"
                                    "「删了没释放」而停手告警）；"
                                    "②同一内容的所有辅种（同目录、同种子名的其它站点种子；"
                                    "文件已不存在，辅种无做种意义）。"
                                    "关闭后恢复旧行为：只删主种子，硬链接与辅种不动",
                            "persistent-hint": True,
                            "show": "mode === 'seed'",
                        },
                    },
                    {
                        "component": "VSwitch",
                        "props": {
                            "model": "companion_protect",
                            "label": "辅种也受保护期约束",
                            "class": "mt-4",
                            "hint": "仅种子级模式生效，默认开启。开启后，处于「保护最近添加"
                                    "天数」内的辅种不会被连带删除——同一个文件可能在别的"
                                    "站点是刚辅上的新种，那边同样可能有 H&R 要求。"
                                    "关闭表示：只要主种子够老，同内容的所有辅种一并摘除",
                            "persistent-hint": True,
                            "show": "mode === 'seed'",
                        },
                    },
                    {
                        "component": "VSwitch",
                        "props": {
                            "model": "orphan_cleanup",
                            "label": "清理无主文件（无种子引用）",
                            "class": "mt-4",
                            "show": "mode === 'seed'",
                        },
                    },
                    self._form_note(
                        "仅种子级模式生效，默认关闭。清理「不被任何种子引用」的孤儿硬链接"
                        "——典型成因：种子的内容与种子本身都被移到了「保种/清理目录」之外，"
                        "只剩媒体库侧的硬链接残留，既无种子可依、也不被「仅文件」模式触及。"
                        "判定采取保守策略：无法确证种子清单时整轮跳过；"
                        "同一 inode 只要有任一路径被种子引用就整组保留；保护期内的文件与保护后缀不动。"
                        "因涉及主动删除用户文件，请务必先开「试运行」核对清单。"
                    ),
                    # ---- 分组标题：仅文件模式设置（仅 mode=file 显示） ----
                    self._group_header(
                        "仅文件模式设置",
                        "仅在「清理模式 = 仅文件」下生效；当前模式下显示",
                        show="mode === 'file'",
                    ),
                    {
                        "component": "VTextField",
                        "props": {
                            "model": "protect_pattern",
                            "label": "保护文件后缀",
                            "class": "mt-4",
                            "placeholder": DEFAULT_PROTECT_PATTERN,
                            "show": "mode === 'file'",
                        },
                    },
                    self._form_note(
                        "以 | 分隔的通配符，命中的文件不删除；留空 = 不保护任何文件"
                        "（未完成的 *.part 等同样会被清理，留空请谨慎）。"
                        "在「仅文件」模式与种子级的「清理无主文件」中生效；种子级主链路（直接删种子）不适用。"
                    ),
                    # ---- 「恢复默认保护后缀」开关 ----
                    # 配置表单的按钮只能靠 props.onClick 的 JS 脚本，App 原生渲染器不执行 JS，
                    # 按钮会渲染成禁用态（2026-11-26 用户实测）。改成纯数据开关：打开并保存即
                    # 重置为内置默认模板，保存完成后开关自动复位（由 init_plugin 落库）。
                    {
                        "component": "VSwitch",
                        "props": {
                            "model": "restore_protect_pattern",
                            "label": "恢复默认保护后缀（保存后生效）",
                            "class": "mt-4",
                            "show": "mode === 'file'",
                        },
                    },
                    self._form_note(
                        f"打开本开关并保存，会把上方「保护文件后缀」重置为内置默认模板"
                        f"（{DEFAULT_PROTECT_PATTERN}）；保存完成后开关自动关闭。"
                        "只想改个别后缀就直接改输入框；要「不保护任何文件」则把输入框清空。"
                    ),
                    # ---- 分组标题：种子联动设置（两模式通用，不显隐） ----
                    self._group_header(
                        "种子联动设置（两种模式通用）",
                        "以下开关在两种模式下均生效",
                    ),
                    {
                        "component": "VSwitch",
                        "props": {
                            "model": "delete_torrents",
                            "label": "联动删除种子",
                            "class": "mt-4",
                            "hint": "**两种模式通用**。仅文件模式下：删除文件后联动删除对应种子，"
                                    "**必须该种子的所有文件都已删除**才会删种，"
                                    "任一文件仍在（含被保护后缀跳过的）则保留种子。"
                                    "种子级模式下：它是「空壳回收」的总闸——"
                                    "关闭后，文件已删完但仍留在下载器里的空壳种子不会被回收",
                            "persistent-hint": True,
                        },
                    },
                    {
                        "component": "VSwitch",
                        "props": {
                            "model": "delete_history",
                            "label": "删除转移记录",
                            "class": "mt-4",
                            "hint": "**两种模式通用**。删除文件后，顺带删除 MoviePilot 中对应的"
                                    "转移历史记录（先按目标路径匹配，未命中再按源路径匹配）",
                            "persistent-hint": True,
                        },
                    },
                    {
                        "component": "VSwitch",
                        "props": {
                            "model": "orphan_seed_scope",
                            "label": "空壳回收覆盖监控目录外的种子",
                            "class": "mt-4",
                            "hint": "**两种模式通用，默认关闭，需先开启「联动删除种子」才生效**。"
                                    "空壳回收原本只扫「内容路径在监控目录内」的种子，"
                                    "而空壳越彻底（目录已消失）越容易被这道范围过滤挡掉——"
                                    "最常见的情况是种子做过保存目录变更或做种转移，"
                                    "其内容路径已不在监控范围内，于是永远扫不到。"
                                    "开启后会把范围外的已完成种子一并纳入判定："
                                    "**只回收已无任何文件的空壳，只摘种子、不删除任何文件**；"
                                    "只要磁盘上仍有文件就绝不回收。"
                                    "注意这会让插件的行为边界扩展到配置目录之外，"
                                    "请确认理解后再开启",
                            "persistent-hint": True,
                        },
                    },
                    {
                        "component": "VSwitch",
                        "props": {
                            "model": "reap_site_deleted",
                            "label": "回收站点已删种的种子",
                            "class": "mt-4",
                            "hint": "**两种模式通用，默认开启，需先开启「联动删除种子」才生效**。"
                                    "tracker 明确公告该种子已被站点删除或未注册时，"
                                    "它已经没有做种意义：插件会把它从下载器移除，"
                                    "**只摘种子、不删除任何文件**（文件由空间清理链路负责）。"
                                    "只认站点侧的确定性措辞，连接超时、限流、临时失败"
                                    "一律不算；任一 tracker 公告成功即保留。"
                                    "目前只有 Transmission 能读到 tracker 公告消息，"
                                    "qBittorrent 不生效",
                            "persistent-hint": True,
                        },
                    },
                    {
                        "component": "VTextField",
                        "props": {
                            "model": "orphan_scan_budget",
                            "label": "空壳判定单轮预算（秒）",
                            "class": "mt-4",
                            "type": "number",
                            "placeholder": "300",
                        },
                    },
                    self._form_note(
                        "两种模式通用，默认 300 秒，范围 30~3600。空壳判定要逐个种子向下载器核对文件清单，"
                        "下载器响应慢时一轮可能拖到小时级；超过该预算即停止判定，"
                        "剩余候选按「仍有文件」保留并在下一轮从断点继续（不会永远轮不到）。"
                        "种子很多且下载器较快时可适当调大。"
                    ),
                    # ---- 分组标题：目录维护设置（两模式通用，不显隐） ----
                    self._group_header(
                        "目录维护设置（两种模式通用）",
                        "整理与删种留下的空壳目录清理，不删除任何真实文件",
                    ),
                    {
                        "component": "VSwitch",
                        "props": {
                            "model": "empty_dir_sweep",
                            "label": "扫描并清理监控目录空壳",
                            "class": "mt-4",
                        },
                    },
                    self._form_note(
                        "两种模式通用，默认开启。每轮检查监控目录，删除「除 @eaDir 等 DSM 索引残片外"
                        "已无任何内容」的空目录——典型成因是下载器删种时删掉了文件，"
                        "但群晖的 @eaDir 残片让目录无法被 rmdir，插件自身也不会再访问它。"
                        "只删目录与可安全识别的 DSM 索引残片：目录内只要还有任一真实文件、"
                        "符号链接或无法识别的元数据就整棵保留；配置目录本身永不删除。试运行时只列出不删。"
                    ),
                ],
            }
        ], self._default_config()

    def get_page(self) -> Optional[List[dict]]:
        """返回插件详情页面。"""
        if not self._enabled and not self._config_error:
            return None
        free_gb = self._disk_free_gb()
        free_text = f"{free_gb}GB" if free_gb is not None else "未知"
        if not self._target_dirs:
            dirs_text = "（未配置）"
        elif len(self._target_dirs) <= 3:
            dirs_text = "、".join(self._target_dirs)
        else:
            head = "、".join(self._target_dirs[:3])
            dirs_text = f"{head} 等 {len(self._target_dirs)} 个目录"
        if not self._protect_dirs:
            protect_text = ""
        elif len(self._protect_dirs) <= 2:
            protect_text = f"　|　保护目录：{'、'.join(self._protect_dirs)}"
        else:
            protect_text = (
                f"　|　保护目录：{'、'.join(self._protect_dirs[:2])}"
                f" 等 {len(self._protect_dirs)} 个"
            )
        page: List[dict] = []
        if self._config_error:
            page.append({
                "component": "VAlert",
                "props": {
                    "type": "error",
                    "text": f"配置校验失败：{self._config_error}",
                },
            })
        page.extend([
            {
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "text": f"监控目录：{dirs_text}　|　当前剩余空间：{free_text}"
                            f"　|　阈值：{self._threshold_gb}GB　|　"
                            f"模式：{'种子级' if self._mode == 'seed' else '仅文件'}"
                            f"{protect_text}",
                },
            },
            {
                "component": "VAlert",
                "props": {
                    "type": self._result_alert_type(self._last_result),
                    "text": self._last_result or "尚未运行，可在插件命令 /seedguard 或 API 手动触发",
                },
            },
        ])
        return page

    def get_service(self) -> List[Dict[str, Any]]:
        """注册插件定时服务。"""
        try:
            trigger = CronTrigger.from_crontab(self._cron)
        except (TypeError, ValueError) as err:
            logger.error(
                "【保种空间守护】定时规则无效（%s）：%s，本次改用默认每 6 小时",
                self._cron, err,
            )
            trigger = CronTrigger.from_crontab("0 */6 * * *")
        return [
            {
                "id": "space_check",
                "name": "保种空间检查与清理",
                "trigger": trigger,
                "func": self.check_and_clean,
                "kwargs": {},
            }
        ]

    def stop_service(self) -> None:
        """停止插件后台服务并释放资源。"""
        self._running = False
        # 只置位「当前正在跑的那一轮」的信号：正在跑的清理在下一轮循环
        # 检查时收手，而不是继续删；没有在跑时不留残余状态
        event = self.__dict__.get("_run_cancel_event")
        if event is not None:
            event.set()

    # ============================ API 入口 ============================

    async def api_run(self, request: Request) -> Dict[str, Any]:
        """
        手动触发空间检查与清理（API 入口）。

        :param request: FastAPI 请求对象
        """
        params = dict(request.query_params)
        body = {}
        try:
            data = await request.json()
            if isinstance(data, dict):
                body = data
        except Exception:
            body = {}
        mode = body.get("mode") or params.get("mode")
        raw_dry = body.get("dry_run", params.get("dry_run"))
        dry_run = None
        if raw_dry is not None:
            dry_run = str(raw_dry).strip().lower() in ("true", "1", "yes")
        mode_override = str(mode).strip().lower() if mode else None
        # 模式白名单：非法值一律拒绝，绝不静默退回默认模式 —— 默认模式是
        # 种子级「真删」，把参数写错当成真删执行属不可逆误操作。
        if mode_override and mode_override not in ("seed", "file"):
            return {
                "success": False,
                "message": f"无效的 mode：{mode_override}（仅支持 seed / file）",
                "data": None,
            }
        # check_and_clean 内含「删除 → 轮询等空间释放（最长 sync_wait_seconds）
        # → 复核」的多轮同步阻塞逻辑，直接放在事件循环里会让整个 MP 后端
        # 失去响应数分钟。与 init_plugin 的手动触发（后台 daemon 线程）
        # 保持同一并发模型：丢到工作线程，事件循环立即返回。
        result = await asyncio.to_thread(
            functools.partial(
                self.check_and_clean,
                source="手动",
                mode_override=mode_override,
                dry_run_override=dry_run,
            )
        )
        # 宿主 envelope 契约：前端 isApiResponse() 要求恰好三键
        # （success / message / data），且 success 为 bool、message 为 str。
        # 未执行成功的两种情形必须如实回报 False，否则前端会把「没跑」
        # 当成「跑成功了」，用户看不到任何异常。
        # 「仍在运行」的回执会带上已运行时长，不能再按整串比对；按前缀判定，
        # 否则「上一轮还在跑」会被当成执行成功，用户在 API 回执里看不到跳过。
        ok = not (
            result == "插件未启用"
            or result.startswith("上一轮清理仍在运行")
        )
        return {"success": ok, "message": result, "data": None}

    async def api_status(self, request: Request) -> Dict[str, Any]:
        """
        查询插件运行状态（API 入口）。

        :param request: FastAPI 请求对象
        """
        free_gb = self._disk_free_gb()
        # 业务字段一律放进 data，不得平铺在顶层：
        # 顶层多一个键就会破坏宿主 envelope 的三键契约，前端弹「无效响应」。
        return {
            "success": True,
            "message": "获取成功",
            "data": {
                "enabled": self._enabled,
                "target_dirs": self._target_dirs,
                # 兼容旧字段：返回首个目录，便于老调用方平滑过渡
                "target_dir": self._target_dirs[0] if self._target_dirs else "",
                "protect_dirs": self._protect_dirs,
                "volume_path": self._volume_path,
                "free_gb": free_gb,
                "threshold_gb": self._threshold_gb,
                "mode": self._mode,
                "dry_run": self._dry_run,
                "last_result": self._last_result,
            },
        }

    # ============================ 命令事件 ============================

    @eventmanager.register(EventType.PluginAction)
    def _command_handler(self, event: Event) -> None:
        """
        处理插件命令事件（/seedguard 触发）。

        :param event: 插件动作事件
        """
        if not event:
            return
        event_data = event.event_data or {}
        if event_data.get("action") != "run":
            return
        self.check_and_clean(source="命令")

    # ============================ 核心逻辑 ============================

    def check_and_clean(self, source: str = "定时",
                        mode_override: Optional[str] = None,
                        dry_run_override: Optional[bool] = None) -> str:
        """
        执行一次空间检查，剩余空间低于阈值时按模式清理保种最久的资源。

        :param source: 触发来源（定时/手动/命令）
        :param mode_override: 临时覆盖清理模式（seed/file）
        :param dry_run_override: 临时覆盖试运行开关
        :return: 运行结果摘要
        """
        if not self._enabled:
            return "插件未启用"
        if not self._lock.acquire(blocking=False):
            return self._busy_result()
        try:
            if self._running:
                return self._busy_result()
            self._running = True
            self._run_started_at = time.time()
            # 新一轮用全新的取消信号，与上一轮彻底隔离
            self._run_cancel_event = threading.Event()
            mode = mode_override or self._mode
            self._active_mode = mode
            dry_run = self._dry_run if dry_run_override is None else bool(dry_run_override)
            # 重置本次清理的聚合计数（供通知摘要使用，明细只进日志）
            self._clean_stats = {
                "files": 0,
                "transfers": 0,
                "seeds": 0,
                "companions": 0,
                "orphans": 0,
                "dirs": 0,
                "stalled": False,
                "cancelled": False,
                "dry_run": dry_run,
            }
            # 每轮清空跨轮缓存：`_dir_hash_cache`（目录 → hash 反查）若沿用
            # 上一轮映射，会按**已失效的归属**去删种（种子已被删/迁移后仍
            # 命中旧 hash），并让联动判定的 probe 取不到候选而被迫降级；
            # `_ino_paths` 是上一轮的全库路径表，既占内存也可能被误当作
            # 本轮的边界依据。两者都必须逐轮重置。
            self._dir_hash_cache = {}
            self._ino_paths = {}
            self._path_mappings = {}
            self._seed_path_index_cache = None
            self._torrent_snapshot = {}
            self._downloader_instances = {}
            self._downloader_modules = {}
            self._downloader_types = {}
            self._seed_files_cache = {}
            self._seed_files_prefetched = False
            self._rpc_failures = 0
            self._rpc_open = False
            # 每轮新建锁：并发预取在线程池收尾时已全部结束，不会跨轮残留
            self._rpc_lock = threading.Lock()
            self._scan_deadline = 0.0
            self._deleted_pending = {}
            self.__dict__["_syno_purged_roots"] = set()

            if not self._target_dirs:
                return self._finish(
                    "未配置清理目录（target_dirs）", None, notify=False
                )
            # 过滤出实际存在的目录，不存在的记警告并跳过（不因个别目录失效而整体罢工）
            invalid = [d for d in self._target_dirs if not os.path.isdir(d)]
            self._active_dirs = [d for d in self._target_dirs if os.path.isdir(d)]
            # 无效目录不仅记日志，还要带进结果消息：用户配错路径时需要被明确
            # 告知，否则会误以为插件在正常工作
            invalid_note = ""
            if invalid:
                invalid_note = f"（已跳过不存在的目录：{'、'.join(invalid)}）"
                notified = self.__dict__.setdefault(
                    "_invalid_dirs_notified", set()
                )
                invalid_key = tuple(sorted(invalid))
                invalid_repeat = invalid_key in notified
                if not invalid_repeat:
                    notified.add(invalid_key)
                    logger.warning(
                        "【保种空间守护】以下目录不存在，本次已跳过：%s",
                        "、".join(invalid),
                    )
            else:
                invalid_repeat = False
            if not self._active_dirs:
                return self._finish(
                    f"所有配置目录均不存在：{'、'.join(self._target_dirs)}",
                    None,
                    notify=not invalid_repeat,
                )

            free_bytes = self._disk_free_bytes()
            if free_bytes is None:
                return self._finish(f"无法获取 {self._volume_path} 剩余空间", None)
            free_gb = int(free_bytes // GIB)
            threshold_bytes = self._threshold_gb * GIB

            prefix = f"[{'试运行' if dry_run else '清理'}] "

            # 孤儿种子回收：先于「空间是否充足」的早退执行。
            #
            # 半删种子的成因是「单轮只删到预留空间即停」，其剩余文件要等后续轮次
            # 才会被删完。而一旦删完，空间往往刚刚越过阈值，后续轮次直接以
            # 「空间充足」早退，删种判定再无机会执行——种子便永久卡在下载器里。
            # 因此这里在早退之前无条件回收一次：只针对「文件已全部删除但种子仍
            # 在」的空壳，不删任何文件，空间充足时也不产生额外删除行为。
            # 空间充足时降频：空壳回收不释放空间，没必要每 6 小时全量判一遍。
            orphan_stats = self._reap_orphan_seeds(
                dry_run, space_tight=free_bytes < threshold_bytes
            )
            orphan_lines = orphan_stats.pop("_lines", [])
            orphan_note = ""
            if orphan_stats["torrent"]:
                orphan_note = (
                    f"（另{'预计' if dry_run else ''}回收空壳种子 "
                    f"{orphan_stats['torrent']} 个）"
                )
                # 空壳回收的本质就是「删种」，必须计入统一种子计数。
                # 否则摘要会出现「另回收空壳种子 130 个」与「删除种子：0 个」
                # 两个数字互相打架，用户会以为回收动作没生效。
                self._clean_stats["seeds"] = (
                    (self._clean_stats.get("seeds") or 0)
                    + orphan_stats["torrent"]
                )
            # 站点删种回收：与空壳回收同属「只摘种子、不删文件」，摘要里分开
            # 报数——两者的成因完全不同（一个是本地文件被删空，一个是站点把
            # 种子删了），混成一个数字会让用户无法判断自己在哪一侧出了问题。
            site_note = ""
            if orphan_stats.get("site_deleted"):
                site_note = (
                    f"（另{'预计' if dry_run else ''}回收站点已删种 "
                    f"{orphan_stats['site_deleted']} 个）"
                )
                self._clean_stats["seeds"] = (
                    (self._clean_stats.get("seeds") or 0)
                    + orphan_stats["site_deleted"]
                )

            # 空壳目录扫描：同样先于「空间是否充足」的早退执行。
            # 空壳目录与剩余空间无关（文件早被下载器/人工删掉，只剩 @eaDir
            # 残片），若只在空间不足时执行，绝大多数残留永远等不到那一轮。
            sweep_stats = self._sweep_empty_dirs(dry_run)
            sweep_lines = sweep_stats.pop("_lines", [])
            sweep_note = ""
            if sweep_stats["dirs"]:
                sweep_note = (
                    f"（另{'预计' if dry_run else ''}清理空壳目录 "
                    f"{sweep_stats['dirs']} 个）"
                )
                self._clean_stats["dirs"] = (
                    (self._clean_stats.get("dirs") or 0) + sweep_stats["dirs"]
                )

            # 阈值比较用字节，避免 GB 取整导致的边界反复触发或永不触发
            if free_bytes >= threshold_bytes:
                # 带上 prefix：试运行与正式清理必须一眼可辨，否则用户无法
                # 从结果判断本次到底是「只列不删」还是「已真删」
                msg = (
                    f"{prefix}空间充足（{free_gb}GB ≥ {self._threshold_gb}GB），"
                    f"无需清理{orphan_note}{site_note}{sweep_note}{invalid_note}"
                )
                logger.info("【保种空间守护】%s", msg)
                # 定时触发默认静默：cron 每 6 小时跑一次，若每次都推
                # 「无需清理」，一天 4 条纯噪音。
                # 但手动（界面按钮）与命令（/seedguard）是用户主动发起的，
                # 必须给回执——否则用户点了按钮却收不到任何结果，
                # 观感等同于「点了没反应」。本轮若确实回收了空壳种子，
                # 定时触发也要通知，否则回收动作会悄无声息。
                need_notify = (
                    bool(orphan_lines) or bool(sweep_lines) or source != "定时"
                )
                return self._finish(msg, (orphan_lines + sweep_lines) or None,
                                    notify=need_notify)

            logger.info("【保种空间守护】空间不足（%sGB < %sGB），开始%s处理（%s），"
                        "监控 %d 个目录",
                        free_gb, self._threshold_gb,
                        "试运行" if dry_run else "清理",
                        "种子级" if mode == "seed" else "仅文件",
                        len(self._active_dirs))

            no_candidates = False
            if mode == "seed":
                result = self._clean_by_seed(free_bytes, dry_run)
                # 种子级主链路跑完后，若仍未达标且用户开启了「无主文件」清理，
                # 再补一轮：处理「不被任何种子引用」的孤儿硬链接——它们既无种子
                # 可依（种子不在监控目录内），又不被文件级链路触及（模式互斥），
                # 若不在此处清理便永久残留。
                deleted, released_gb, detail_lines = result
                # 先归一化「没有候选」哨兵，避免它与无主清理数量相加后
                # 变成一个毫无意义的小正数（旧实现会少报并吞掉提示）。
                no_candidates = deleted == -1
                if no_candidates:
                    deleted = 0
                try:
                    free_after = self._disk_free_bytes()
                except Exception:
                    free_after = None
                if self._orphan_cleanup and (
                    free_after is None
                    or free_after < self._threshold_gb * GIB
                ):
                    o_deleted, o_gb, o_lines = self._clean_orphan_files(dry_run)
                    if o_deleted:
                        detail_lines = list(detail_lines or []) + o_lines
                        deleted += o_deleted
                        released_gb += o_gb
                result = (deleted, released_gb, detail_lines)
            else:
                result = self._clean_by_file(free_bytes, dry_run)
            deleted, released_gb, detail_lines = result
            detail_lines = orphan_lines + sweep_lines + list(detail_lines or [])

            # 停手后重新读一次真实剩余：「实测已回收」与「停手时剩余」都取自
            # 这一次读取。轮询推断值（等待前剩余 + 窗口内增量）在 Btrfs 回收
            # 滞后时会系统性偏低，用户稍后拿 df 对比必然对不上——2026-11-05
            # 现场：通知报「剩余 503GB」，二十分钟后实际 669GB。
            free_end = self._disk_free_bytes()
            free_gb_now = None if free_end is None else int(free_end // GIB)

            suffix = ""
            if no_candidates and deleted <= 0:
                # 只有确实什么都没删时才说「未找到候选」；若本轮的删除来自
                # 无主文件清理，仍要如实报告释放量，否则用户看到「没找到」
                # 却发生了删除，会怀疑统计出错。
                suffix = "（未找到可清理的已完成种子，可能均处于保护期内或无下载器连接）"
            elif dry_run:
                suffix = f"，共列出 {deleted} 个待删资源（预计释放约 {released_gb}GB）"
            elif deleted > 0:
                # 带上删除数量：只报 GB 无法核对「到底删了几个」，而本轮
                # 的删除可能来自种子 / 文件 / 无主文件三条链路
                actual_gb = self._clean_stats.get("released_actual_gb")
                free_base_bytes = self._clean_stats.get("free_base_bytes")
                if actual_gb is None:
                    suffix = f"，共处理 {deleted} 个资源，释放约 {released_gb}GB"
                else:
                    # 名义删除量与实测回收量分开报：Btrfs / 快照 / 后台写入
                    # 会让两者本就不相等，混成一个数字时用户会看到
                    # 「释放 242.5GB 但剩余 491GB」这种自相矛盾的行。
                    # 实测回收量同样用最终这次读取减去清理起点基线，保证
                    # 「实测已回收 + 起点剩余」与「停手时剩余」自洽。
                    if free_base_bytes is not None and free_end is not None:
                        actual_gb = round(
                            max(0, free_end - free_base_bytes) / GIB, 1
                        )
                    suffix = (
                        f"，共处理 {deleted} 个资源，名义删除约 {released_gb}GB"
                        f"（实测已回收 {actual_gb}GB）"
                    )
            suffix += self._stop_reason_suffix()
            # 空壳回收量同样要进结果消息：它发生在删文件之前，若不汇总，
            # 用户在「空间不足」这一主路径上反而看不到任何空壳回收痕迹
            suffix += orphan_note + site_note + sweep_note
            # 措辞点明这是「停手瞬间的快照」：回收还在后台推进时，用户隔
            # 十几分钟再看磁盘会看到更高值，旧文案「当前剩余」会被当成
            # 与事实不符的错误数字。
            msg = (
                f"{prefix}空间不足处理完成{suffix}，"
                f"停手时剩余 {free_gb_now}GB{invalid_note}"
            )
            return self._finish(msg, detail_lines)
        finally:
            self._running = False
            self._run_started_at = 0.0
            self._active_mode = ""
            # 删种复核放在收尾：删除链路中途抛异常时也必须执行，否则
            # 「请求被接受但种子仍在」的告警会静默丢失。复核失败不影响
            # 已发生的删除结果，只记日志。
            try:
                self._verify_deleted_hashes()
            except Exception as err:
                logger.warning("【保种空间守护】删种复核异常：%s", err)
            # 显式释放本轮持有的运行态大对象：全库 inode 索引与目录反查缓存
            # 会随媒体库规模增长，不清理则长期常驻（`init_plugin` 才清空）。
            self._ino_paths = {}
            self._dir_hash_cache = {}
            self._lock.release()

    def _finish(self, msg: str, details: Optional[List[str]] = None,
                notify: Optional[bool] = None) -> str:
        """
        记录结果并按需通知。

        通知只给「汇总计数」（删除文件数 / 转移记录数 / 种子数），不罗列每个
        被删文件的明细——明细全部写入插件日志，用户可自行查阅。

        :param msg: 结果摘要
        :param details: 明细行（仅入日志，不进通知）
        :param notify: 是否通知，None 表示按配置
        """
        self._last_result = msg
        logger.info("【保种空间守护】%s", msg)
        try:
            # 结果落盘：重启后详情页仍能看到上次运行结论
            self.save_data("last_result", msg)
        except Exception as err:
            logger.warning("【保种空间守护】保存上次运行结果失败：%s", err)
        if details:
            for line in details:
                logger.info("【保种空间守护】  %s", line)
        do_notify = self._notify if notify is None else notify
        if do_notify:
            try:
                text = self._build_notify_text(msg)
                self.post_message(
                    mtype=MessageType.Plugin,
                    title="保种空间守护",
                    text=text,
                    rich_content=self._build_notify_content(msg),
                    notice_type="summary",
                )
            except Exception as err:
                logger.error("【保种空间守护】发送通知失败：%s", err)
        return msg

    def _notify_detail_lines(self) -> List[str]:
        """
        汇总本轮清理计数，生成通知里的逐行明细。

        明细只含汇总数字，不罗列被删文件路径；没有可展示的计数时返回空列表，
        调用方据此决定是否追加计数区（纯文本不加空块，富文本不加多余分隔线）。

        :return: 计数与告警行
        """
        s = getattr(self, "_clean_stats", {}) or {}
        has_count = (
            s.get("files") or s.get("transfers") or s.get("seeds")
            or s.get("companions") or s.get("orphans") or s.get("stalled")
            or s.get("dirs") or s.get("cancelled")
        )
        if not has_count:
            return []
        prefix = "预计" if s.get("dry_run") else "共"
        lines = []
        if s.get("stalled"):
            lines.append("⚠️ 空间未如期释放，已停止清理（详见插件日志）")
        if s.get("cancelled"):
            lines.append("已按请求取消本轮清理")
        lines.append(f"{prefix}删除文件：{s.get('files') or 0} 个")
        lines.append(f"{prefix}删除转移记录：{s.get('transfers') or 0} 条")
        lines.append(f"{prefix}删除种子：{s.get('seeds') or 0} 个")
        if s.get("companions"):
            # 辅种独立成行：并入「删除种子」会让总数虚高，用户无法分辨
            # 删掉的是主种子还是连带摘除的辅种
            lines.append(f"{prefix}连带删除辅种：{s.get('companions')} 个")
        if s.get("orphans"):
            # 同样独立成行：无主文件既非「按种子删」也非「按文件删」，
            # 与 files/seeds 混在一起会让用户看不懂数字来源
            lines.append(f"{prefix}清理无主文件：{s.get('orphans')} 个")
        if s.get("dirs"):
            # 空壳目录只删目录、不删文件，单独成行避免与「删除文件」混淆
            lines.append(f"{prefix}清理空壳目录：{s.get('dirs')} 个")
        return lines

    def _build_notify_text(self, msg: str) -> str:
        """
        根据聚合计数构造通知正文：仅展示三类汇总数字，不罗列文件明细。

        :param msg: 结果摘要（已含运行状态与释放量）
        :return: 通知正文
        """
        lines = self._notify_detail_lines()
        if not lines:
            return msg
        return msg + "\n" + "\n".join(lines)

    def _build_notify_content(self, msg: str) -> NotificationContent:
        """
        构造与纯文本信息量一致的结构化通知内容。

        摘要作为段落，计数行转为字段，告警与取消行保持段落，信息量与
        ``_build_notify_text`` 一致。

        :param msg: 结果摘要（与纯文本通知同一份内容）
        :return: 结构化通知内容
        """
        blocks = [NotificationBlock(text=msg)]
        fields: List[NotificationField] = []
        for line in self._notify_detail_lines():
            if line.startswith(("⚠️", "已按请求取消")) or "：" not in line:
                blocks.append(NotificationBlock(text=line))
                continue
            label, value = line.split("：", 1)
            fields.append(NotificationField(label=label, value=value))
        return NotificationContent(
            title="🧹 保种空间守护", blocks=blocks, fields=fields
        )

    def _disk_free_bytes(self) -> Optional[int]:
        """
        获取卷剩余空间（字节，精确值）。

        判定空间是否真正释放必须用字节精度：GB 取整后小于 1GB 的释放量恒为 0，
        会导致「明明释放了却判定为未释放」的误伤。

        :return: 剩余字节数，失败返回 None
        """
        try:
            return shutil.disk_usage(self._volume_path).free
        except Exception as err:
            logger.error("【保种空间守护】获取 %s 剩余空间失败：%s", self._volume_path, err)
            return None

    def _disk_free_gb(self) -> Optional[int]:
        """
        获取卷剩余空间（GB，取整，仅用于展示）。

        :return: 剩余 GB，失败返回 None
        """
        free = self._disk_free_bytes()
        return None if free is None else int(free // GIB)

    @property
    def _lock(self) -> threading.Lock:
        """
        返回本轮运行的互斥锁（实例级，懒创建）。

        旧实现把锁挂在类上：插件的多个分身（clone）共用同一把锁，任何一个
        分身正在清理时，另一次触发都会被判成「已有清理任务正在运行」，
        而它们监控的目录可能完全不同。改为实例级后各分身互不影响。
        """
        lock = self.__dict__.get("_instance_run_lock")
        if lock is None:
            lock = threading.Lock()
            self._instance_run_lock = lock
        return lock

    def _stop_reason_suffix(self) -> str:
        """
        收尾状态文案：取消与停手互斥。

        用户主动停止时只报「已取消」——此时的「没释放」是等待被打断的结果，
        再叠加「空间未按预期释放」会让人误以为出了故障。
        """
        if self._clean_stats.get("cancelled"):
            return "（已取消，本轮提前结束）"
        if self._clean_stats.get("stalled"):
            return "（已提前停止：空间未按预期释放）"
        return ""

    def _busy_result(self) -> str:
        """
        并发触发的可见回执：说明上一轮还在跑、已经跑了多久。

        旧实现只回一句「已有清理任务正在运行」：既没有日志、也不说过了多久，
        用户点了手动清理没反应，很容易当成插件卡死。等待窗口按规模放大后，
        「上一轮还在跑」会变得更常见，更需要把话说清楚。
        """
        started = float(self.__dict__.get("_run_started_at") or 0.0)
        elapsed = int(max(0.0, time.time() - started)) if started else 0
        if elapsed:
            text = (
                f"上一轮清理仍在运行（已 {elapsed // 60} 分 {elapsed % 60} 秒），"
                f"本次触发跳过"
            )
        else:
            text = "上一轮清理仍在运行，本次触发跳过"
        logger.warning("【保种空间守护】%s", text)
        return text

    def _cancel_signal(self) -> threading.Event:
        """返回本轮运行的取消信号（懒创建，避免多个实例共享同一事件）。"""
        event = self.__dict__.get("_run_cancel_event")
        if event is None:
            event = threading.Event()
            self._run_cancel_event = event
        return event

    def _cancelled(self) -> bool:
        """是否已收到「停止清理」信号。"""
        return self._cancel_signal().is_set()

    @staticmethod
    def _result_alert_type(text: str) -> str:
        """
        根据上次运行结果选择详情页提示颜色。

        :param text: 上次运行摘要
        :return: VAlert 的 type 值
        """
        if not text:
            return "info"
        if "失败" in text or "无效" in text:
            return "error"
        if any(word in text for word in
               ("未按预期", "未配置", "不存在", "取消", "无法获取")):
            return "warning"
        if "空间充足" in text or "处理完成" in text:
            return "success"
        return "warning"

    def _filter_target_dirs(self, dirs: List[str]) -> List[str]:
        """
        过滤危险或无效的监控目录。

        拒绝根目录、空间检查卷本身与相对路径；对层级很浅的宽目录仅告警，
        因为「仅文件」模式下监控目录等价于清理范围，一次误配就不可逆。

        :param dirs: 解析后的目录列表
        :return: 可安全使用的目录列表
        """
        volume = os.path.normpath(self._volume_path) if self._volume_path else ""
        safe: List[str] = []
        for path in dirs:
            if not os.path.isabs(path):
                logger.error(
                    "【保种空间守护】监控目录必须是绝对路径，已忽略：%s", path
                )
                continue
            norm = os.path.normpath(path)
            if norm == os.sep:
                logger.error("【保种空间守护】拒绝把根目录作为监控目录：%s", path)
                continue
            if volume and norm == volume:
                logger.error(
                    "【保种空间守护】拒绝把空间检查卷本身作为监控目录：%s", path
                )
                continue
            if norm.count(os.sep) <= 1:
                logger.warning(
                    "【保种空间守护】监控目录范围很宽，请确认：%s", path
                )
            safe.append(norm)
        return safe

    def _filter_protect_dirs(self, dirs: List[str]) -> List[str]:
        """
        过滤无效的保护目录配置。

        保护目录的语义是「永不删除」，因此只要求绝对路径且不是根目录；
        与清理目录不同，这里**不做宽窄范围告警**——保护范围大只会少删，
        不会造成不可逆后果。完全不存在的目录同样保留：先配置、后建目录
        也应从建立那一刻起就受保护。

        :param dirs: 解析后的目录列表
        :return: 可用于路径匹配的保护目录列表
        """
        safe: List[str] = []
        for path in dirs:
            if not os.path.isabs(path):
                logger.error(
                    "【保种空间守护】保护目录必须是绝对路径，已忽略：%s", path
                )
                continue
            norm = os.path.normpath(path)
            if norm == os.sep:
                logger.error(
                    "【保种空间守护】拒绝把根目录作为保护目录（会等于全盘保护）：%s",
                    path,
                )
                continue
            if norm in (self._active_dirs or self._target_dirs):
                logger.warning(
                    "【保种空间守护】保护目录与清理目录完全相同，"
                    "该目录内的内容将不会被清理：%s", norm
                )
            safe.append(norm)
        return safe

    def _is_protected(self, path: str) -> bool:
        """
        判断路径是否落在任一保护目录内（含目录本身）。

        所有清理链路在真正删除前都必须先过这一道判定：保护目录只是配置里的
        一段路径，若不逐个入口拦截，种子级、仅文件、硬链接、无主文件、空壳
        目录任何一条链路漏判都会把受保护内容删掉。

        :param path: 待判断路径
        :return: 是否受保护
        """
        if not path:
            return False
        return any(self._path_under(path, d) for d in self._protect_dirs)

    def _contains_protected(self, path: str) -> bool:
        """
        判断一个目录内部是否包含保护目录。

        删除整个目录（或种子内容目录）会连带删掉它下面的保护目录，因此
        「路径本身不在保护目录内」还不够，必须再检查反方向。

        :param path: 待判断目录
        :return: 是否包含保护目录
        """
        if not path:
            return False
        norm = os.path.normpath(path)
        return any(self._path_under(d, norm) for d in self._protect_dirs)

    def _is_protected_seed(self, cand: Dict[str, Any]) -> bool:
        """
        判断种子内容是否受保护，命中即整条跳过。

        :param cand: 种子候选
        :return: 内容位于保护目录内、或内容目录包含保护目录时为 True
        """
        path = str(cand.get("path") or "").strip()
        if not path:
            return False
        return self._is_protected(path) or self._contains_protected(path)

    @staticmethod
    def _map_return_path(path: str, mapping: Any) -> str:
        """
        把下载器返回的路径按配置映射回本地存储路径。

        宿主下载器配置里保存的是 ``(存储路径, 下载器路径)`` 对；下载器报告的是
        后者，插件的文件复核需要前者。没有映射时原样返回。

        :param path: 下载器返回的路径
        :param mapping: 映射对列表
        :return: 本地路径（无法映射时原样返回）
        """
        if not path or not mapping:
            return path
        norm = os.path.normpath(str(path))
        best: Optional[Tuple[int, str, str]] = None
        for pair in mapping:
            try:
                storage, download = str(pair[0]), str(pair[1])
            except (TypeError, IndexError, KeyError):
                continue
            if not storage or not download:
                continue
            remote = os.path.normpath(download)
            if norm == remote or norm.startswith(remote + os.sep):
                if best is None or len(remote) > best[0]:
                    best = (len(remote), storage, remote)
        if not best:
            return path
        _length, storage, remote = best
        rest = norm[len(remote):].lstrip(os.sep)
        return (
            os.path.normpath(os.path.join(storage, rest))
            if rest else os.path.normpath(storage)
        )

    def _effective_wait_seconds(self, nominal: int) -> int:
        """
        按本轮名义释放规模放大等待时长。

        固定 90 秒在「一次删掉上百 GB」时远远不够：Btrfs 的空间回收是异步的，
        叠加媒体服务器/索引服务持有句柄，回收会持续数分钟。仍按小批量口径
        等待，就会在回收尚未完成时判「没释放」而提前停手（2026-11-05 实测：
        删 240GB 后 90 秒只回收 61%，几分钟后实际已全部回收）。

        :param nominal: 本轮名义释放字节数
        :return: 本轮应等待的秒数（配置为 0 表示不等待）
        """
        base = int(self._sync_wait_seconds or 0)
        if base <= 0:
            return 0
        # 阶梯放大：前 10GB 不放大（小批量删除几秒就回收完，白等没有意义），
        # 之后每满 10GB 加一档，最高 RELEASE_WAIT_SCALE_MAX 倍。
        step = max(0, int(nominal)) // int(RELEASE_WAIT_SCALE_GB * GIB)
        scale = 1 + min(int(RELEASE_WAIT_SCALE_MAX) - 1, step)
        return int(min(RELEASE_WAIT_MAX_SECONDS, base * scale))

    def _wait_for_release(self, free_before: int, nominal: int) -> int:
        """
        轮询等待空间释放，最长按规模自适应（上限见 RELEASE_WAIT_MAX_SECONDS）。

        相比固定 sleep，轮询可在释放达标时提前退出：独立目录（无硬链接）通常
        数秒内即达标，无需空等整个等待时长；仅在释放滞后时才等到上限。

        :param free_before: 删除前的剩余字节数
        :param nominal: 本轮累计名义释放字节数（按 inode 去重后的真实占用）
        :return: 实际观察到的释放字节数（可能为负，表示期间有其他进程写入）
        """
        wait = self._effective_wait_seconds(nominal)
        if wait <= 0:
            now = self._disk_free_bytes()
            return (now if now is not None else free_before) - free_before
        deadline = time.monotonic() + wait
        target = int(nominal * RELEASE_TOLERANCE)
        free_now = free_before
        while True:
            measured = self._disk_free_bytes()
            free_now = measured if measured is not None else free_before
            if free_now - free_before >= target:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            # 用户点「停止」后必须尽快收尾：等待窗口已按删除规模放大到十几
            # 分钟，若不在这里响应取消，一次停止要等到窗口结束才生效。
            if self._cancelled():
                break
            time.sleep(min(RELEASE_POLL_SECONDS, remaining))
        return free_now - free_before

    # ============================ 种子级清理 ============================

    def _clean_by_seed(self, free_bytes: int, dry_run: bool) -> Tuple[int, float, List[str]]:
        """
        种子级清理：按种子完成时间从早到晚删除已完成种子（连带文件），
        直到剩余空间恢复到阈值以上。

        真实删除采用「按缺口预选 → 删除 → 等待释放 → 复核」的分轮策略：
        删除前先按当前缺口从旧到新预选种子清单（名义累计 ≥ 缺口），删除后轮询
        等待空间真正回收，再实测空间决定是否按新缺口补删下一轮——避免边删边用
        滞后的实时空间判停而一次性删除过量或永不停止。

        「连带清理」（``_companion_cleanup`` 开启时，默认开）在每个种子删除时
        按严格顺序执行，顺序不可调换：

        1. **删种前**建 inode 索引：删种后下载器会删掉下载侧文件，届时该 inode
           的下载侧路径消失，只剩媒体库侧孤证，无法再确认双侧关系
        2. 删主种子（``delete_file=True``）
        3. **删种后**删硬链接：把索引中仍在盘上的同 inode 路径（媒体库侧）
           unlink 掉，空间才真正释放
        4. 连带删辅种：同内容（同路径 + 同种子名）的其它 hash 一并摘种。文件已
           不存在，辅种无做种意义；默认同样受保护期约束（辅种在其它站点也
           可能承担 H&R），可在配置里显式关闭该保护

        注意：``_companion_cleanup`` 关闭时恢复旧行为——由下载器负责删文件，
        媒体库侧硬链接插件不去触碰，空间迟迟不释放时按下述闭环停止并告警。

        :param free_bytes: 当前剩余空间（字节）
        :param dry_run: 是否试运行
        :return: （处理数，预计/实际释放 GB，明细行）
        """
        all_candidates = self._collect_seed_candidates()
        if not all_candidates:
            return -1, 0.0, []

        # 辅种映射：整轮构建一次，避免每个种子重复扫描候选列表。
        # 注意候选已由 _collect_seed_candidates 过滤为「内容在监控目录内」，
        # 因此监控目录外的同名种子不会被牵连删除。
        companion_map = (
            self._build_companion_map(all_candidates)
            if self._companion_cleanup else {}
        )

        cutoff = time.time() - self._recent_skip_days * 86400
        # 时间未知（0/负数）的种子按「受保护」处理：排在最前面删掉它们，
        # 等于绕过保护期，极可能误删刚加进来但没记录完成时间的种子。
        unknown_time = [
            c for c in all_candidates if int(c.get("added") or 0) <= 0
        ]
        if unknown_time:
            logger.warning(
                "【保种空间守护】%d 个种子读不到完成/添加时间，本次按保护处理：%s",
                len(unknown_time),
                "、".join(str(c.get("title") or c.get("hash")) for c in unknown_time[:5]),
            )
        candidates = [
            c for c in all_candidates
            if int(c.get("added") or 0) > 0 and int(c["added"]) < cutoff
        ]
        candidates.sort(key=lambda c: c["added"])
        added_by_hash = {
            str(c.get("hash") or ""): int(c.get("added") or 0)
            for c in all_candidates
        }

        def _peer_allowed(peer_hash: str) -> bool:
            """辅种是否允许连带删除（默认与主种子同受保护期约束）。"""
            if not self._companion_protect:
                return True
            added = added_by_hash.get(peer_hash, 0)
            return 0 < added < cutoff

        detail_lines: List[str] = []
        deleted = 0
        released_gb = 0.0
        # 本方法自身也保证统计存在（测试可能直接调用），不与 check_and_clean 重置冲突
        # 守卫必须判「本实例是否已有自己的统计字典」，不能判「字典里有没有
        # 这个键」—— 类级默认字典本就含全部键，旧写法恒为 False，等于死代码：
        # 一旦不经 check_and_clean 直接调用本方法，写入会**穿透到类属性**，
        # 在实例/测试用例之间串状态（表现为「单独跑通过、一起跑失败」）。
        if "_clean_stats" not in self.__dict__:
            self._clean_stats = {
                "files": 0, "transfers": 0, "seeds": 0, "companions": 0,
                "orphans": 0, "dirs": 0, "stalled": False,
                "cancelled": False, "dry_run": dry_run,
            }
        self._clean_stats["dry_run"] = dry_run

        # 试运行：空间不会真正释放，用累计候选大小模拟释放量判断是否达标
        if dry_run:
            est_free = free_bytes / GIB
            for cand in candidates:
                if est_free >= self._threshold_gb:
                    break
                added_text = datetime.fromtimestamp(cand["added"]).strftime("%Y-%m-%d")
                detail_lines.append(
                    f"[试运行] 将删除种子：{cand['title']}（{cand['downloader']}，"
                    f"添加于 {added_text}，{cand['size_gb']}GB）"
                )
                logger.info("【保种空间守护】%s", detail_lines[-1])
                # 如实预告连带清理范围：用户需据此核对是否会误伤辅种
                if self._companion_cleanup:
                    peers = [
                        h for h in companion_map.get(
                            self._content_key(cand), []) if h != cand["hash"]
                        and _peer_allowed(h)
                    ]
                    if peers:
                        line = (
                            f"[试运行] 　└ 将连带删除辅种 {len(peers)} 个"
                            f"（同内容其它站点）"
                        )
                        detail_lines.append(line)
                        logger.info("【保种空间守护】%s", line)
                deleted += 1
                released_gb += float(cand["size_gb"])
                est_free += float(cand["size_gb"])
            # 累加而非覆盖：本轮可能在进入本方法前就已回收过空壳种子，
            # 直接赋值会把那部分计数冲掉，导致摘要少报。
            self._clean_stats["seeds"] = (
                (self._clean_stats.get("seeds") or 0) + deleted
            )
            return deleted, round(released_gb, 1), detail_lines

        # 真实删除：分轮按缺口预选并删除，等待释放后复核
        idx = 0
        stall = 0
        # 累计口径：整次清理的实测释放与名义删除。逐轮单比会把上一轮尚未
        # 回收完的尾部算作本轮「未释放」，大批量删除时必然误判停手。
        # 基线取「本轮真正开始时的实时剩余」，不能沿用调用方传入的旧快照：
        # 进入本方法前还要跑空壳回收与目录扫描，可能已经过去几分钟，期间
        # 任何写入/释放都会被算进「本次清理释放了多少」。
        free_base: Optional[int] = None
        cum_released = 0
        prev_cum_released = 0
        cum_deleted = 0.0
        prev_cum_deleted = 0
        while True:
            if self._cancelled():
                detail_lines.append("收到停止信号，本轮清理提前结束")
                self._clean_stats["cancelled"] = True
                break
            free_now = self._disk_free_bytes()
            free_now = free_bytes if free_now is None else free_now
            if free_base is None:
                free_base = free_now
                self._clean_stats["free_base_bytes"] = free_base
            if free_now >= self._threshold_gb * GIB:
                break
            # 本轮按缺口预选种子：从最旧开始累计名义大小达到缺口即止
            gap_bytes = max(GIB, self._threshold_gb * GIB - free_now)
            plan: List[Dict[str, Any]] = []
            planned_bytes = 0.0
            while idx < len(candidates):
                cand = candidates[idx]
                idx += 1
                plan.append(cand)
                planned_bytes += float(cand["size_gb"]) * GIB
                if planned_bytes >= gap_bytes:
                    break
            if not plan:
                # 候选耗尽仍未达标，结束
                break
            for cand in plan:
                if self._cancelled():
                    detail_lines.append("收到停止信号，本轮清理提前结束")
                    self._clean_stats["cancelled"] = True
                    break
                # ---- ① 删种前建 inode 索引（顺序关键，不可后移）----
                # 删种后下载器会删掉下载侧文件，届时该 inode 的下载侧路径消失，
                # 只剩媒体库侧孤证，无法再确认「哪些路径是同一文件」。
                ino_index: Dict[Tuple[int, int], List[str]] = {}
                attr_inodes: Set[Tuple[int, int]] = set()
                if self._companion_cleanup:
                    related = self._seed_related_paths(cand)
                    # ⚠️ 先剔除「与其它种子共用」的内容目录：_build_inode_index
                    # 对目录是整目录 walk，若本种子的 content_path 同时承载别的
                    # 种子（实测存在「一个目录下多集各一个种子」的布局），
                    # 整目录索引 + 无差别删除会连带 unlink 别人的文件 → 红种。
                    # 必须用**未过滤**的全量候选做共用判断：保护期内的新种子
                    # 已被 candidates 排除，若拿过滤后的列表比对就看不到它们，
                    # 会把共用目录当成自己独占，连带删掉新种子的文件。
                    shared_dirs = self._shared_content_dirs(cand, all_candidates)
                    if shared_dirs:
                        kept_related = [
                            p for p in related
                            if not any(self._path_under(p, d) for d in shared_dirs)
                        ]
                        if len(kept_related) != len(related):
                            logger.warning(
                                "【保种空间守护】种子 %s 的内容目录 %s 与其它种子"
                                "共用（或包含其它种子），已从本次索引范围剔除 %d 条"
                                "路径，避免误删同目录其它种子的文件",
                                cand["title"], "、".join(shared_dirs),
                                len(related) - len(kept_related),
                            )
                        related = kept_related
                    ino_index = self._build_inode_index(related)
                    # 归属基准：只认「本种子自身文件清单」里的 inode。
                    # 必须在删种前取 —— 删种后下载侧路径即被下载器删除，
                    # 那时再问下载器已经拿不到清单了。
                    attr_inodes = self._inodes_of(
                        self._get_seed_files(cand["hash"], cand)
                    )
                    logger.info(
                        "【保种空间守护】种子 %s 关联路径 %d 条，inode %d 个"
                        "（其中确属本种子 %d 个，含媒体库侧硬链接）",
                        cand["title"], len(related), len(ino_index),
                        len(attr_inodes),
                    )

                # ---- ② 删主种子 ----
                try:
                    ok = cand["module"].remove_torrents(
                        hashs=cand["hash"],
                        delete_file=True,
                        downloader=cand["downloader"],
                    )
                except Exception as err:
                    logger.error("【保种空间守护】删除种子 %s 失败：%s", cand["title"], err)
                    continue
                if not ok:
                    # 下载器**未抛异常但返回假值**的分支原先完全静默：既不计入
                    # 统计、也无日志，与上面的异常分支（有 logger.error）不对称，
                    # 导致事后无法区分「没有可删的」与「删失败了」。
                    logger.warning(
                        "【保种空间守护】删除种子未成功（下载器返回假值），"
                        "跳过其后续硬链接/辅种清理：%s（%s，%s）",
                        cand["title"], cand["hash"], cand["downloader"],
                    )
                    continue

                deleted += 1
                released_gb += float(cand["size_gb"])
                cum_deleted += float(cand["size_gb"]) * GIB
                added_text = datetime.fromtimestamp(
                    cand["added"]).strftime("%Y-%m-%d")
                detail_lines.append(
                    f"已删除种子：{cand['title']}（{cand['downloader']}，"
                    f"添加于 {added_text}）"
                )
                logger.info("【保种空间守护】%s", detail_lines[-1])

                # ---- ③ 删硬链接：媒体库侧同 inode 路径一并 unlink ----
                # 下载侧已被下载器删除，此处清理的是媒体库侧；不清理则空间
                # 不释放，_release_is_healthy 会误判「删了没释放」而停手告警。
                if self._companion_cleanup and ino_index:
                    link_removed = self._clean_hardlinks_for(
                        ino_index, cand["title"], attr_inodes, related
                    )
                    if link_removed:
                        line = (
                            f"已清理硬链接 {link_removed} 条"
                            f"（种子：{cand['title']}）"
                        )
                        detail_lines.append(line)
                        logger.info("【保种空间守护】%s", line)

                # ---- ④ 连带删辅种：同内容其它 hash 一并摘种 ----
                # 文件已不存在，辅种无做种意义。辅种不受保护期约束——保护期
                # 针对的是「新下载尚未做种」的资源，而 H&R 只针对下载的种子。
                if self._companion_cleanup and companion_map:
                    peers = [
                        h for h in companion_map.get(
                            self._content_key(cand), []) if h != cand["hash"]
                        and _peer_allowed(h)
                    ]
                    if peers:
                        done = 0
                        for peer_hash in peers:
                            if self._delete_torrent_by_hash(peer_hash, cand["title"]):
                                done += 1
                        if done:
                            line = (
                                f"已连带删除辅种 {done} 个"
                                f"（内容：{cand['title']}）"
                            )
                            detail_lines.append(line)
                            logger.info("【保种空间守护】%s", line)
                            self._clean_stats["companions"] = (
                                (self._clean_stats.get("companions") or 0) + done
                            )

                # ---- ⑤ 联动收尾：转移记录 + 空目录 ----
                # 种子级模式下种子已被下载器删除，无需再按「文件全删才删种」
                # 判定；这里只需顺带清理文件侧残留（刮削产物、转移记录）
                history = self._run_linkage_on_seed_deleted(
                    cand, detail_lines, dry_run
                )
                self._clean_stats["transfers"] += history
                # 删除种子连带文件后，清理可能遗留的空目录（保护配置目录本身）
                self._prune_empty_dirs(cand["path"])
            # 轮询等待空间释放（达标提前退出），再按累计口径复核。
            # 等待时长与等待目标取「本轮新增名义量」：累计口径只用于判定，
            # 若拿累计值去等，尾轮只删几 GB 也要按最大窗口空等十几分钟。
            round_nominal = int(cum_deleted) - prev_cum_deleted
            wait_seconds = self._effective_wait_seconds(round_nominal)
            logger.info(
                "【保种空间守护】本轮已删除 %d 个种子，等待空间释放（最长 %d 秒）后复核…",
                len(plan), wait_seconds,
            )
            released_bytes = self._wait_for_release(free_now, round_nominal)
            # 用「等待前剩余 + 实测释放」推回最新剩余，避免再读一次磁盘：
            # 测试里的空间序列是定长的，多一次读取会越界（StopIteration）。
            cum_released = (free_now + released_bytes) - free_base
            # 取消发生在等待期间：不再做释放判定（此时的「没释放」只是
            # 等待被打断，不是硬信号），直接结束本轮。
            if self._cancelled():
                detail_lines.append("收到停止信号，本轮清理提前结束")
                self._clean_stats["cancelled"] = True
                break
            verdict = self._release_verdict(
                cum_released, int(cum_deleted), prev_cum_released, stall,
                round_nominal,
            )
            prev_cum_released = cum_released
            prev_cum_deleted = int(cum_deleted)
            stall = verdict["stall_rounds"]
            if verdict["stalled"]:
                logger.warning(
                    "【保种空间守护】空间回收慢于名义删除（累计名义 %.1fGB /"
                    " 实测 %.1fGB / 本轮新增 %.1fGB），继续观察",
                    cum_deleted / GIB, cum_released / GIB,
                    verdict["gain"] / GIB,
                )
            if verdict["stop"]:
                # 停手前宽限一轮：Btrfs 的空间回收可滞后数小时（叠加媒体
                # 服务器 / 索引服务持有句柄），窗口内「零增长」不等于
                # 「永不释放」。这里只等待、不再删除任何文件，避免
                # 「等不及就停」把清理做成半途而废；宽限后仍不达标才停手。
                grace_gain = self._wait_for_release(
                    free_base + cum_released, round_nominal
                )
                if grace_gain > 0:
                    cum_released += grace_gain
                    logger.info(
                        "【保种空间守护】判定未达标，宽限一轮后复测：再回收 %.1fGB",
                        grace_gain / GIB,
                    )
                    verdict = self._release_verdict(
                        cum_released, int(cum_deleted), prev_cum_released,
                        verdict["stall_rounds"], round_nominal,
                    )
                    stall = verdict["stall_rounds"]
            if verdict["stop"]:
                warn = (
                    f"删除 {len(plan)} 个种子后空间未按预期释放"
                    f"（累计名义 {cum_deleted / GIB:.1f}GB，"
                    f"累计实测 {cum_released / GIB:.1f}GB，"
                    f"本轮新增 {verdict['gain'] / GIB:.1f}GB），"
                    f"可能存在快照引用或媒体库侧硬链接未被清理。"
                    f"已停止清理以避免过量删除，请检查「保种/清理目录」"
                    f"是否已包含媒体库目录"
                )
                logger.warning("【保种空间守护】%s", warn)
                detail_lines.append(warn)
                self._clean_stats["stalled"] = True
                break
        # 累加而非覆盖：保留进入本方法前已回收的空壳种子计数
        self._clean_stats["seeds"] = (
            (self._clean_stats.get("seeds") or 0) + deleted
        )
        self._clean_stats["released_actual_gb"] = round(
            max(0, cum_released) / GIB, 1
        )
        # 复核统一放到 check_and_clean 的收尾执行：本方法中途抛异常时也要跑，
        # 否则「请求被接受但种子仍在」的告警会静默丢失。
        return deleted, round(released_gb, 1), detail_lines

    def _release_is_healthy(self, released: int, nominal: int,
                           round_nominal: Optional[int] = None) -> bool:
        """
        判定本轮空间释放是否正常。

        - **本轮**名义释放量过小时直接视为正常：小批量删除的测量噪声会淹没
          真实信号，若据此停止会误伤正常清理。判据必须用「本轮」名义量：
          用累计量做豁免等于永不触发，等于把这条保护写成死代码
        - 释放量达到名义值的 RELEASE_TOLERANCE 即正常（删除期间下载器与媒体库
          几乎必然有写入，需留余量）

        :param released: 实测释放字节数（可为负）
        :param nominal: 累计名义释放字节数（达标比例的分母）
        :param round_nominal: 本轮新增名义释放字节数，缺省取 nominal
        :return: 是否视为正常释放
        """
        if self._sync_wait_seconds <= 0:
            # 用户明确选择「不等待」时无法测量释放量，不能据此判失败
            return True
        current = nominal if round_nominal is None else round_nominal
        if current <= RELEASE_HARD_STOP_MIN_BYTES:
            return True
        return released >= int(nominal * RELEASE_TOLERANCE)

    def _release_verdict(self, cumulative_released: int, cumulative_nominal: int,
                         prev_cumulative_released: int,
                         stall_rounds: int,
                         round_nominal: Optional[int] = None) -> Dict[str, Any]:
        """
        按累计口径判定是否继续清理。

        逐轮单比的失效模式：第一轮删 220GB、90 秒只回收 197GB（回收还在排队），
        第二轮计划 22.5GB、90 秒回收 13.9GB，单看第二轮就是「只释放 61%」——
        而整次清理实际释放率已接近 100%，据此停手属于误判。

        停手条件（保守，宁可慢也不过量删除）：

        - 整次清理完全没释放（累计 ≤ 0）：立即停
        - 累计释放率低于 RELEASE_HARD_STOP_RATIO，且本轮几乎零增长：停
        - 连续 MAX_STALL_ROUNDS 轮不达标且零增长：停

        :param cumulative_released: 整次清理累计实测释放字节数
        :param cumulative_nominal: 整次清理累计名义删除字节数
        :param prev_cumulative_released: 上一轮的累计实测释放值
        :param stall_rounds: 之前连续不达标的轮数
        :param round_nominal: 本轮新增名义删除字节数，缺省取累计值
        :return: 判定结果（stalled / stop / gain / stall_rounds / ratio）
        """
        gain = cumulative_released - prev_cumulative_released
        ratio = (
            cumulative_released / cumulative_nominal
            if cumulative_nominal > 0 else 1.0
        )
        stalled = not self._release_is_healthy(
            cumulative_released, cumulative_nominal, round_nominal
        )
        if not stalled:
            return {
                "stalled": False, "stop": False, "gain": gain,
                "stall_rounds": 0, "ratio": ratio,
            }
        stall_rounds += 1
        # 「零增长」按本轮名义量的比例判定：只看绝对值会得出荒谬结论——
        # 删 100GB 只回收 1GB，与删 1GB 回收 1GB 会被判成同一回事。
        # 绝对下限保留，避免小批量清理被测量噪声判成零增长。
        # 未提供本轮名义量时退回绝对口径：拿累计值当本轮量会放大门槛，
        # 让「累计增长 14GB」这类真进展被判成零增长，正是要修掉的误判。
        min_gain = int(RELEASE_STALL_MIN_BYTES)
        if round_nominal:
            min_gain = max(
                min_gain, int(round_nominal * RELEASE_STALL_MIN_RATIO)
            )
        no_growth = gain < min_gain
        stop = (
            cumulative_released <= 0
            or (ratio < RELEASE_HARD_STOP_RATIO and no_growth)
            or (stall_rounds >= MAX_STALL_ROUNDS and no_growth)
        )
        return {
            "stalled": True, "stop": stop, "gain": gain,
            "stall_rounds": stall_rounds, "ratio": ratio,
        }

    # ======================= 联动清理（种子/记录/刮削） =======================

    def _init_linkage_opers(self) -> None:
        """
        懒加载数据层操作器。

        导入或实例化失败（如 MoviePilot 版本差异导致接口变更）时降级为 None，
        并在下一行日志说明原因——联动功能失效不应影响主清理流程。
        """
        self._downloadhis = None
        self._transferhis = None
        if not (self._delete_torrents or self._delete_history):
            return
        try:
            self._downloadhis = DownloadHistoryOper()
            self._transferhis = TransferHistoryOper()
        except Exception as err:
            logger.error("【保种空间守护】联动清理初始化失败，联动功能本次不可用：%s", err)

    def _linkage_enabled(self) -> bool:
        """是否存在任一已开启的联动清理项。"""
        return bool(self._delete_torrents or self._delete_history)

    def _delete_transfer_history(self, path: str) -> bool:
        """
        删除与给定路径关联的转移历史记录。

        与「源文件联动清理」一致，先按目标路径（dest）匹配，未命中再按源路径
        （src）匹配；两者都未命中说明该文件未经 MoviePilot 整理，直接跳过。

        同一路径可能对应多条记录（重复整理、改版重整理等），而宿主接口每次只
        返回一条，因此删除后继续回查，直到查不到为止（上限 5 条，避免异常
        情况下死循环）。

        :param path: 已删除的文件路径
        :return: 是否确实删除了一条记录
        """
        if not self._delete_history or not self._transferhis:
            return False
        removed_any = False
        seen_ids: Set[int] = set()
        for _attempt in range(5):
            record = None
            matched_query = None
            for query in (self._transferhis.get_by_dest,
                          self._transferhis.get_by_src):
                try:
                    found = query(path)
                except Exception as err:
                    logger.error("【保种空间守护】查询转移记录失败（%s）：%s", path, err)
                    continue
                if found:
                    record, matched_query = found, query
                    break
            if not record:
                return removed_any
            record_id = getattr(record, "id", None)
            if record_id is None or record_id in seen_ids:
                return removed_any
            seen_ids.add(record_id)
            # 宿主的新式「整理任务」记录由状态机独占，删除接口会直接过滤掉
            # 它们；这类记录不能报「已删除」，否则统计与事实不符。
            if getattr(record, "transfer_task_id", None) is not None:
                logger.warning(
                    "【保种空间守护】转移记录 %s 由整理任务管理，插件不删除", path
                )
                return removed_any
            try:
                self._transferhis.delete(record_id)
            except Exception as err:
                logger.error("【保种空间守护】删除转移记录失败（%s）：%s", path, err)
                return removed_any
            # 删除接口不返回影响行数，只能回查确认：仍能查到同 id 的那条
            # 就说明这次没删掉，不能报成功。
            try:
                still = matched_query(path)
            except Exception:
                still = None
            if still is not None and getattr(still, "id", None) == record_id:
                logger.warning(
                    "【保种空间守护】转移记录 %s 删除后仍可查到，视为未删除", path
                )
                return removed_any
            removed_any = True
        return removed_any

    def _resolve_hash_by_path(self, path: str) -> str:
        """
        按文件路径反查下载 hash，查不到返回空串。

        两级策略：

        1. **精确匹配**：``DownloadFiles.fullpath`` 直接命中。影片文件（.mkv/.mp4）
           走这条，命中率最高。
        2. **目录前缀兜底**：``DownloadFiles`` 只登记正片文件，``.md5``/``.nfo``/
           ``.srt``/``@eaDir`` 等刮削残留**不在表中**，精确匹配必然落空。此时改用
           「文件所在目录」与种子的 ``savepath`` 做最长前缀匹配，把残留文件归回
           它所属的种子。

        为什么必须有第 2 级：仅文件模式删完最后一个残留文件时，种子其实已经
        「文件全部删除」，本该联动删种；若反查落空导致 ``pending_hashes`` 为空，
        删种判定会被整段跳过，种子永远留在下载器里做种（实测 BUG）。

        :param path: 文件路径
        :return: 下载 hash，无法归属时返回空串
        """
        if not self._downloadhis or not path:
            return ""
        try:
            exact = str(self._downloadhis.get_hash_by_fullpath(path) or "")
        except Exception as err:
            logger.error("【保种空间守护】反查下载 hash 失败（%s）：%s", path, err)
            exact = ""
        if exact:
            return exact
        # 精确匹配落空：多半是刮削残留，退化为按目录前缀归属
        return self._resolve_hash_by_parent_dir(path)

    def _resolve_hash_by_parent_dir(self, path: str) -> str:
        """
        按「文件所在目录」反查下载 hash（刮削残留兜底）。

        ``DownloadFiles`` 只登记正片文件，``.md5``/``.nfo``/``.srt``/``@eaDir``
        这类刮削残留没有记录，拿它们的完整路径去精确匹配必然落空。但残留文件
        一定与正片同处一个**种子目录**，而目录名就是种子名，因此改用
        「被删文件所在目录」去和「活跃种子的内容路径」做最长前缀匹配。

        数据源取下载器实时种子列表（``_collect_seed_candidates``），而非
        ``DownloadFiles`` 表：前者能拿到全部种子且自带 ``module``，后者既无
        列举接口、又可能因历史未登记而缺项。

        :param path: 文件路径
        :return: 下载 hash，无法归属时返回空串
        """
        parent = os.path.dirname(os.path.normpath(path))
        if not parent:
            return ""
        cache = getattr(self, "_dir_hash_cache", None)
        if cache is None:
            cache = {}
            self._dir_hash_cache = cache
        if parent in cache:
            return cache[parent]

        # 种子路径索引整轮只建一次：仅文件模式会按「每个不同父目录」反查，
        # 旧实现每遇到一个新目录就重新枚举全部种子，几千个目录时会非常慢。
        index = self.__dict__.get("_seed_path_index_cache")
        if index is None or not cache:
            # 目录缓存被清空（新一轮开始或外部复位）时一并重建索引，
            # 否则会拿着上一轮已失效的种子视图继续判定归属。
            index = {}
            try:
                for cand in self._collect_seed_candidates():
                    seed_path = os.path.normpath(str(cand.get("path") or ""))
                    hash_str = str(cand.get("hash") or "")
                    if seed_path and hash_str:
                        index[seed_path] = hash_str
            except Exception as err:
                logger.error("【保种空间守护】按目录反查种子失败：%s", err)
            self._seed_path_index_cache = index

        hit = ""
        best_len = -1
        for seed_path, hash_str in index.items():
            if parent == seed_path or parent.startswith(seed_path + os.sep):
                if len(seed_path) > best_len:
                    best_len = len(seed_path)
                    hit = hash_str
        cache[parent] = hit
        return hit

    def _collect_all_torrent_refs(self) -> Optional[Set[str]]:
        """
        收集「全部种子」引用的规范化路径集合，供「无主文件」判定使用。

        与 ``_collect_seed_candidates`` 的**关键区别**（这正是本方法存在的理由）：

        1. **不过滤 content_path 范围**。候选收集会把内容路径不在监控目录内的
           种子标为 out_of_scope 并丢弃；但这类种子**仍在做种**，其文件绝不能被
           当成「无主」删掉——那样会直接破坏做种。
        2. **不过滤未完成种子**。``_parse_torrent`` 对 ``progress < 0.999`` 返回
           None，而未完成的种子**同样在磁盘上占着文件**。故此处不复用它，直接读
           原始条目的路径字段。

        每个种子取三级来源，任一命中即视为「有主」：

        1. 内容路径（下载器原始报告，最权威）
        2. 「配置目录 + 种子名」推断（覆盖记录缺失与路径迁移）
        3. ``DownloadFiles`` 记录（含各集完整路径）

        刻意**不**把「保存目录」整体当成有主：qB 的保存目录常是下载根目录，
        一旦把它按前缀算作有主，监控目录下的所有文件都会被判成有主，
        无主清理会静默失效。归属必须落到具体内容路径与文件清单。

        :return: 规范化路径集合；**返回 None 表示无法确证**（下载器枚举失败
                 或无可用下载器）——调用方必须据此放弃整轮判定，宁可不动
        """
        refs: Set[str] = set()
        try:
            services = DownloaderHelper().get_services()
        except Exception as err:
            logger.error("【保种空间守护】无主判定：获取下载器失败：%s", err)
            return None
        if not services:
            logger.warning("【保种空间守护】无主判定：无可用下载器，放弃本轮判定")
            return None

        bases = self._active_dirs or self._target_dirs
        probed = 0
        for name, service in services.items():
            # 与候选收集保持一致：仅处理配置选定的目标下载器（空=全部）
            if self._downloaders and name not in self._downloaders:
                continue
            server = getattr(service, "instance", None)
            if server is None:
                continue
            conf = getattr(service, "config", None)
            mapping = getattr(conf, "path_mapping", None) if conf else None
            self._path_mappings[name] = list(mapping or [])
            try:
                ret = server.get_torrents()
            except Exception as err:
                # 单个下载器读不到 → 整轮判定不可信，直接放弃
                logger.error(
                    "【保种空间守护】无主判定：读取下载器 %s 种子列表失败：%s",
                    name, err,
                )
                return None
            items = ret[0] if isinstance(ret, tuple) else ret
            for item in items or []:
                probed += 1
                # ① 内容路径 / 保存目录：不判完成度，未完成的种子同样在占文件
                content = str(
                    self._pick_attr(item, "content_path", "contentPath",
                                    default="") or ""
                ).strip()
                if content:
                    refs.add(os.path.normpath(
                        self._map_return_path(content, mapping)
                    ))
                # ② 种子名 → 各配置目录下的推断路径
                title = str(self._pick_attr(item, "name", default="") or "").strip()
                if title:
                    for base in bases:
                        refs.add(os.path.normpath(os.path.join(base, title)))
                # ③ DownloadFiles 记录：按 hash 取各集完整路径
                hash_str = str(self._pick_attr(item, "hash", default="") or "")
                if hash_str:
                    for path in self._seed_file_paths(
                        {"hash": hash_str, "title": title}
                    ):
                        refs.add(os.path.normpath(path))

        logger.info(
            "【保种空间守护】无主判定：扫描 %d 个种子（含未完成与监控范围外），"
            "得到 %d 条有主路径",
            probed, len(refs),
        )
        return refs

    @staticmethod
    def _is_owned_path(path: str, owned: Set[str]) -> bool:
        """
        判断某路径是否被任一「有主」路径覆盖（自身命中或落在其目录前缀下）。

        前缀匹配而非全等：种子的有主集合里可能只登记了**目录**
        （``content_path`` 指向种子目录），而其下的各集文件是逐个出现在
        磁盘上的，必须按前缀归属，否则会把正在做种的文件误判为无主。

        :param path: 待判定的文件路径
        :param owned: ``_collect_all_torrent_refs`` 的返回值
        :return: 是否属于某个有主路径
        """
        if not path or not owned:
            return False
        norm = os.path.normpath(path)
        if norm in owned:
            return True
        for owner in owned:
            if norm.startswith(owner + os.sep):
                return True
        return False

    def _clean_orphan_files(self, dry_run: bool) -> Tuple[int, float, List[str]]:
        """
        清理「无主文件」：不被任何种子引用的孤儿硬链接。

        典型成因：种子 A 的文件在媒体库目录生成了硬链接，之后 A 的内容与种子
        都被移到了监控目录之外。此时残留的硬链接既无种子可依（种子级候选要求
        种子在监控目录内），又不被文件级链路触及（模式二选一），于是永久残留。

        **保守优先**是这个方法的最高原则——只有能证明「不被任何种子引用」才删：

        - ``_collect_all_torrent_refs`` 返回 None（无法确证）→ 整轮放弃
        - 同 inode 的任一路径有主 → **整组保留**（同 inode 即同一物理文件，
          一侧有主说明它仍被引用，删任何一侧都会破坏做种）
        - 保护期内的文件（按 mtime）、命中保护后缀的文件 → 保留
        - 路径不在配置目录内 → 保留（``_delete_one`` 三层边界自动拦截）

        与 ``_clean_by_seed`` 主链路的关系：本方法**不参与**其「名义释放量」
        闭环。删除后空间未释放（该 inode 在监控范围外仍有链接）时只记明细告警，
        **不置 stalled**，避免污染主流程的停手判定。

        :param dry_run: 是否试运行（照常扫描并如实预告，但不执行删除）
        :return: （删除文件数，释放 GB，明细行）
        """
        detail_lines: List[str] = []

        # ① 先确证「有主」集合；拿不到就整轮放弃（宁可漏删不可误删）
        owned = self._collect_all_torrent_refs()
        if owned is None:
            line = "无主文件清理：无法获取种子清单（下载器不可用或读取失败），本轮跳过"
            logger.warning("【保种空间守护】%s", line)
            detail_lines.append(line)
            return 0, 0.0, detail_lines

        # ② 建立候选索引（复用文件级的遍历口径：保护期与保护后缀均已生效）
        patterns = [
            p.strip()
            for p in re.split(r"[,|，]", self._protect_pattern)
            if p.strip()
        ]
        recent_secs = self._recent_skip_days * 86400
        files, ino_paths = self._index_files(patterns, recent_secs)
        if not files:
            return 0, 0.0, detail_lines

        # _delete_one 从该成员取「同 inode 的全部路径」，这里必须是本次索引
        self._ino_paths = ino_paths

        # ③ 按 inode 归组：同 inode 任一路径有主 → 整组保留
        orphan_keys: List[Tuple[int, int]] = []
        seen_keys: Set[Tuple[int, int]] = set()
        for _mtime, _fpath, _size, key in files:
            if key in seen_keys:
                continue
            seen_keys.add(key)
            plist = ino_paths.get(key, [])
            if any(self._is_owned_path(p, owned) for p in plist):
                continue
            orphan_keys.append(key)

        if not orphan_keys:
            logger.info("【保种空间守护】无主文件清理：未发现无主文件")
            return 0, 0.0, detail_lines

        size_by_key = {key: size for _m, _p, size, key in files}

        # ④ 试运行：照常扫描，如实预告（不因 dry_run 而跳过扫描）
        if dry_run:
            total_gb = 0.0
            for key in orphan_keys:
                if self._cancelled():
                    break
                plist = self._ino_paths.get(key, [])
                rep = plist[0] if plist else ""
                size = float(size_by_key.get(key, 0))
                total_gb += size / GIB
                detail_lines.append(
                    f"[试运行] 将删除无主文件：{rep}"
                    f"（无种子引用，共 {len(plist)} 条路径）"
                )
                logger.info("【保种空间守护】%s", detail_lines[-1])
            self._clean_stats["orphans"] = (
                (self._clean_stats.get("orphans") or 0) + len(orphan_keys)
            )
            return len(orphan_keys), round(total_gb, 1), detail_lines

        # ⑤ 真实删除：逐组删，每组后复核空间，达标即停
        deleted = 0
        released_gb = 0.0
        for key in orphan_keys:
            if self._cancelled():
                break
            free_now = self._disk_free_bytes()
            if free_now is not None and free_now >= self._threshold_gb * GIB:
                break
            plist = self._ino_paths.get(key, [])
            rep = plist[0] if plist else ""
            if not rep:
                continue
            removed = self._delete_one(rep, key)
            if removed <= 0:
                continue
            deleted += 1
            released_gb += float(size_by_key.get(key, 0)) / GIB
            detail_lines.append(
                f"已删除无主文件：{rep}（无种子引用，清理 {removed} 条路径）"
            )
            logger.info("【保种空间守护】%s", detail_lines[-1])

        if deleted:
            self._clean_stats["orphans"] = (
                (self._clean_stats.get("orphans") or 0) + deleted
            )
        return deleted, round(released_gb, 1), detail_lines

    def _seed_may_be_empty(self, cand: Dict[str, Any]) -> bool:
        """
        用廉价检查先排除「显然还活着」的种子，避免逐个向下载器取文件清单。

        只做三种**安全**的排除：

        - 内容路径是个仍存在的文件 → 单文件种子一定活着
        - 内容路径、保存目录及其祖先链都不可见（或只剩空目录）→ 无从判定，
          按活着处理
        - 保存目录的可见祖先存在 → 目录确实被删，放行做完整判定
          （v3.6.2 起查上一级；v3.6.7 起逐级向上找可见祖先）

        刻意不看「内容目录里有没有文件」：一个目录下可能同时存放多个种子，
        目录里还有兄弟种子的文件时，本种子自己的文件可能已经删光——这正是
        必须靠「种子自身清单」才能分辨的情况，不能用目录扫描的廉价判断替代。

        :param cand: 种子候选
        :return: 是否值得继续做完整空壳判定
        """
        path = str(cand.get("path") or "").strip()
        if path and os.path.exists(path):
            return os.path.isdir(path)
        base = str(cand.get("dl_dir") or "").strip()
        if not base and path:
            base = os.path.dirname(os.path.normpath(path))
        if not base:
            return False
        if os.path.isdir(base):
            return True
        # v3.6.2 起：保存目录本身不存在、但它的上一级可见，说明挂载点正常、
        # 只是该种子目录已被整体删除——这正是「找不到源文件」的典型形态，
        # 必须放行给完整判定；只有整条路径链都不可见（卷未挂载 / 路径映射
        # 不一致）才继续按「仍活着」保守保留。
        # v3.6.7 起：逐级向上查找可见祖先，覆盖「系列 / 剧场版」两层同时
        # 被整体删除的情况（只看一层会永远判成不可见）。
        return self._parent_visible(base)

    @staticmethod
    def _parent_visible(path: str) -> bool:
        """
        判断路径是否存在「可见祖先目录」（v3.6.7 起逐级向上查找）。

        用于区分两种「路径不存在」：目录被整体删除（上一级仍在，说明挂载
        点正常）与路径映射 / 卷挂载不可见（整条链都不存在）。只有前者才
        允许继续做空壳判定。逐级向上查找，最多 ``ORPHAN_ANCESTOR_MAX_DEPTH``
        层；找到第一个存在的目录时还要过两道守卫：

        - **不能是文件系统根**：卷未挂载时任何路径向上都会走到根，把根算作
          可见祖先等于对所有不可见路径放行；
        - **必须是非空目录**：未挂载的挂载点常表现为空目录（或已被删空的
          父目录），不能当作「挂载正常」的证据（保守：宁可漏回收不可误删）。

        :param path: 待判断的目录路径
        :return: 存在可见且非空的祖先目录返回 True；空串 / 根路径 / 无证据返回 False
        """
        base = str(path or "").strip()
        if not base:
            return False
        cur = os.path.normpath(base)
        for _ in range(ORPHAN_ANCESTOR_MAX_DEPTH):
            parent = os.path.dirname(cur)
            if not parent or parent == cur:
                return False
            # 文件系统根（"/" 或 "C:\\"）不能当作可见证据
            if parent == os.path.dirname(parent):
                return False
            if os.path.isdir(parent):
                # 空目录可能是未挂载的挂载点或刚被删空的父目录 → 不算证据
                return SeedSpaceGuard._dir_has_entries(parent)
            cur = parent
        return False

    @staticmethod
    def _dir_has_entries(path: str) -> bool:
        """
        判断目录下是否至少有一个条目。

        只用于给「可见祖先」提供非空证据：空目录（尤其未挂载的挂载点）
        不能证明挂载正常，一律按无证据处理。

        :param path: 目录路径
        :return: 至少存在一个条目返回 True；空目录 / 读取失败返回 False
        """
        try:
            with os.scandir(path) as entries:
                return next(entries, None) is not None
        except OSError:
            return False

    def _reap_orphan_seeds(self, dry_run: bool,
                           space_tight: bool = True) -> Dict[str, Any]:
        """
        回收「空壳种子」：文件已全部删除，但种子仍留在下载器里做种。

        这是「跨轮补全」的收尾环节。仅文件模式的删除策略是「删到预留空间即停」，
        半删种子要等后续轮次才被删完；而删完的那一刻空间往往刚好越过阈值，
        后续轮次会以「空间充足」直接早退，删种判定再无入口。因此在每轮开始时
        无条件扫一次空壳：**不删任何文件**，只删已经被删空的种子。

        「已删空」的判定复用 ``_seed_fully_removed``（对磁盘做物理复核），
        与文件删除链路的判定标准完全一致，不存在两套口径。

        有意**不受保护期限制**：保护期保护的是「新下载、尚未做种的资源」，
        而文件都不存在了的种子已无保种价值，继续保留只会占着保号名额。

        试运行（``dry_run``）**照常扫描全部候选**，只把「删种」换成「记一笔」：
        试运行的价值就在于如实预告「这一轮将会回收哪些种子」，若因试运行而
        整段跳过扫描，用户得到的「回收 0 个」便是假象而非实情。真正的前置
        阻断只有两条——没有可用下载器、或用户未开启删种开关，此时扫了也无
        意义，直接返回。

        :param dry_run: 是否试运行（不执行真实删种，仅记录将回收的种子）
        :param space_tight: 本轮空间是否不足；False 时按低频间隔跳过深度扫描
        :return: 统计字典（torrent 回收数 / checked 候选数 / _lines 明细行）
        """
        stats: Dict[str, Any] = {
            "torrent": 0, "checked": 0, "alive": 0, "failed": 0,
            "cached": 0, "skipped": 0, "site_deleted": 0, "_lines": [],
        }
        # 前置阻断：无下载器则无从扫描；删种开关未开则扫了也没用。
        # 注意此处刻意**不含 dry_run**——试运行要如实预告将回收的种子。
        if not self._downloader_available() or not self._delete_torrents:
            return stats
        # 空间充足时降频：空壳回收本身不释放空间，只在空间不足时才需要
        # 尽快摘种；每 6 小时全量判定一次属于纯固定成本。
        # 试运行不受降频约束：用户点按钮就是要看「这一轮会回收哪些」，
        # 因距上次扫描不足间隔而返回 0 个，等于让预告失真。
        if not space_tight and not dry_run and not self._orphan_scan_due():
            logger.info(
                "【保种空间守护】空间充足，跳过深度空壳扫描"
                "（距上次不足 %d 小时）",
                ORPHAN_QUIET_SCAN_INTERVAL_SECONDS // 3600,
            )
            return stats

        try:
            # 候选范围由开关决定：默认只扫监控目录内（原行为）；
            # 开启 orphan_seed_scope 后连监控目录外的种子一并纳入——
            # 空壳的典型形态就是「目录已消失」，此时范围前缀匹配必然失败，
            # 最该回收的那批反而被挡在门外（详见 _collect_all_seed_candidates）。
            if self._orphan_seed_scope:
                candidates = self._collect_all_seed_candidates()
            else:
                candidates = self._collect_seed_candidates()
        except Exception as err:
            logger.error("【保种空间守护】空壳种子扫描失败：%s", err)
            return stats
        if not candidates:
            logger.info("【保种空间守护】空壳种子扫描：候选种子 0 个，跳过")
            return stats

        # 断点续扫：上一轮因预算/熔断提前结束时记下了「下一个待判定的种子」，
        # 本轮从那里开始，把已处理过的轮换到末尾。否则候选长期多于预算能覆盖
        # 的量时，排在后面的种子会永远轮不到（饥饿），而它们恰恰可能是最需要
        # 回收的那批。
        candidates = self._rotate_orphan_candidates(candidates)
        started = time.monotonic()
        # 逐种子判定预算：下载器响应退化时宁可保留剩余候选，也不把一轮
        # 拖成小时级（实测单轮曾达 50 分钟以上）。
        # 预算必须在预取之前建立：预取同样会发起远程调用，若不受预算约束，
        # 上千种子在慢响应下仍可能长时间占着运行锁（并发只是把总时长除以
        # 并发数，不改变量级）。
        self._scan_deadline = time.monotonic() + self._orphan_budget()
        # 批量预取文件清单：transmission 一次请求取回整批，其余下载器走
        # 有界并发；预取命中后单种子判定不再产生远程调用。
        self._prefetch_seed_files(candidates)

        for cand in candidates:
            if self._cancelled():
                break
            if self._scan_deadline and time.monotonic() > self._scan_deadline:
                remaining = max(0, len(candidates) - stats["checked"])
                stats["skipped"] += remaining
                # 记下断点：下轮从这个种子继续，形成轮转
                self._orphan_cursor_mark(cand.get("hash"))
                logger.warning(
                    "【保种空间守护】空壳判定已用满 %d 秒预算，剩余 %d 个候选"
                    "按保留处理（下轮从断点继续）",
                    self._orphan_budget(), remaining,
                )
                break
            if self._rpc_open:
                remaining = max(0, len(candidates) - stats["checked"])
                stats["skipped"] += remaining
                self._orphan_cursor_mark(cand.get("hash"))
                logger.warning(
                    "【保种空间守护】下载器远程查询连续失败，本轮停止逐种子判定，"
                    "剩余 %d 个候选按保留处理（下轮从断点继续）", remaining,
                )
                break
            hash_str = str(cand.get("hash") or "")
            if not hash_str:
                continue
            stats["checked"] += 1
            # 站点删种：tracker 已明确公告该种子在站点上不存在（未注册 /
            # 已被删除）时，它已经没有任何做种价值，继续留在下载器里只会
            # 反复报错、占着保号名额。这里**只摘种子、绝不删文件**——文件
            # 是否存在、要不要删，属于空间清理链路的职责，两条链路不能混。
            #
            # 判定只用候选里已经带着的公告字段（宿主请求种子列表时就已包含
            # error / errorString / trackerStats），因此不产生任何远程调用，
            # 放在最前面最省。也刻意不受下面的「仍有文件」缓存影响：那条
            # 缓存只约束空壳结论，站点删种是另一件独立的事实。
            site_reason = (
                str(cand.get("site_deleted") or "")
                if self._reap_site_deleted else ""
            )
            if site_reason:
                site_title = str(cand.get("title") or hash_str)
                site_module = cand.get("module")
                site_downloader = cand.get("downloader")
                if dry_run:
                    stats["site_deleted"] += 1
                    line = (
                        f"[试运行] 将回收站点已删种的种子"
                        f"（保留文件，{site_reason}）：{site_title}"
                    )
                    stats["_lines"].append(line)
                    logger.info("【保种空间守护】%s", line)
                    continue
                try:
                    ok = site_module.remove_torrents(
                        hashs=[hash_str],
                        delete_file=False,
                        downloader=site_downloader,
                    ) if site_module else False
                except Exception as err:
                    logger.error(
                        "【保种空间守护】回收站点已删种的种子失败（%s）：%s",
                        hash_str, err,
                    )
                    ok = False
                if ok:
                    stats["site_deleted"] += 1
                    self._orphan_alive_drop(hash_str)
                    self._deleted_note(site_downloader, hash_str)
                    line = (
                        f"已回收站点已删种的种子（保留文件）：{site_title}"
                        f"（{site_reason}）"
                    )
                    stats["_lines"].append(line)
                    logger.info("【保种空间守护】%s", line)
                continue
            # 先用一次 stat/目录扫描排除仍然有文件的种子：完整判定需要向
            # 下载器逐个取文件清单，上千种子时是一笔很大的 RPC 开销。
            if not self._seed_may_be_empty(cand):
                stats["alive"] += 1
                continue
            # 增量缓存：近期已确认仍有文件且路径未变的种子不再复测。
            # 试运行不读写缓存，保证「预告」与「实跑」始终同口径。
            # 空间不足时也不用缓存：缓存只按根目录 mtime 判失效，删掉的是
            # 深层子目录里的文件时根目录 mtime 不变，结论会滞后；而「空间
            # 不足」正是必须立刻拿到真实结论的场景，宁可多查一次。
            if not dry_run and not space_tight and self._orphan_alive_cached(cand):
                stats["cached"] += 1
                stats["alive"] += 1
                continue
            try:
                # 传入候选对象：判定需要种子的真实内容路径做物理复核，
                # 仅凭 hash 查 DownloadFiles 在双下载器/路径迁移场景会误判
                if not self._seed_fully_removed(hash_str, cand):
                    stats["alive"] += 1
                    if not dry_run:
                        self._orphan_alive_note(cand)
                    continue
            except Exception as err:
                logger.error("【保种空间守护】空壳种子判定失败（%s）：%s", hash_str, err)
                stats["failed"] += 1
                continue
            title = str(cand.get("title") or hash_str)
            module = cand.get("module")
            downloader = cand.get("downloader")
            # 试运行：判定照做，但不真删，只记录「将会回收」的种子
            if dry_run:
                stats["torrent"] += 1
                line = f"[试运行] 将回收空壳种子（该种子文件已全部删除）：{title}"
                stats["_lines"].append(line)
                logger.info("【保种空间守护】%s", line)
                continue
            try:
                ok = module.remove_torrents(
                    hashs=[hash_str], delete_file=False, downloader=downloader,
                ) if module else False
            except Exception as err:
                logger.error("【保种空间守护】回收空壳种子失败（%s）：%s", hash_str, err)
                ok = False
            if ok:
                stats["torrent"] += 1
                self._orphan_alive_drop(hash_str)
                # 空壳删种同样纳入收尾批量复核：只靠「接口返回成功」不足以
                # 证明种子真的消失，与其它删除链路保持一致的口径。
                self._deleted_note(downloader, hash_str)
                line = f"已回收空壳种子（该种子文件已全部删除）：{title}"
                stats["_lines"].append(line)
                logger.info("【保种空间守护】%s", line)

        # 只有完整跑完（未被预算/熔断截断）才记录扫描时间，否则下轮仍应扫描；
        # 试运行不落任何状态，避免影响后续实跑口径。
        if not dry_run and stats["checked"] and not stats["skipped"]:
            self._orphan_cursor_clear()
            self._orphan_scan_mark()
        if not dry_run:
            self._orphan_alive_flush()
        # 耗时进统计与日志：试运行会做完整判定，用户点一次可能要等数分钟，
        # 不报耗时会让「卡住了」与「在正常判定」无法区分。
        stats["elapsed"] = round(time.monotonic() - started, 1)
        if stats["torrent"] or stats["site_deleted"] or stats["checked"]:
            logger.info(
                "【保种空间守护】空壳种子回收完成：扫描 %d 个，%s空壳 %d 个，"
                "站点已删种 %d 个"
                "（判定仍有文件 %d 个，判定失败 %d 个，"
                "缓存命中 %d 个，因预算/熔断跳过 %d 个，耗时 %.1fs）",
                stats["checked"],
                "预计回收" if dry_run else "回收",
                stats["torrent"],
                stats["site_deleted"],
                stats["alive"], stats["failed"],
                stats["cached"], stats["skipped"], stats["elapsed"],
            )
        return stats

    # ---------------------- 空壳扫描的远程调用治理 ----------------------

    def _orphan_scan_due(self) -> bool:
        """
        判断空间充足时是否已到下一次深度空壳扫描时间。

        :return: 距上次扫描已超过低频间隔（或从未记录）时为 True
        """
        last = self.get_data("orphan_scan_at")
        try:
            last_ts = float(last or 0)
        except (TypeError, ValueError):
            last_ts = 0.0
        return (time.time() - last_ts) >= ORPHAN_QUIET_SCAN_INTERVAL_SECONDS

    def _orphan_scan_mark(self) -> None:
        """记录本次深度空壳扫描完成时间（供低频判定使用）。"""
        try:
            self.save_data("orphan_scan_at", time.time())
        except Exception as err:
            logger.warning("【保种空间守护】记录空壳扫描时间失败：%s", err)

    def _rotate_orphan_candidates(
        self, candidates: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """
        按上一轮的断点旋转候选顺序，避免尾部候选长期轮不到。

        先按 hash 排序保证跨轮顺序稳定（下载器返回顺序并不保证一致），再以
        断点 hash 为起点切成两段拼接。断点不在本轮候选里（种子已删或已不在
        范围内）时按排序结果处理。

        :param candidates: 本轮候选
        :return: 旋转后的候选列表
        """
        if len(candidates) <= 1:
            return candidates
        ordered = sorted(candidates, key=lambda c: str(c.get("hash") or ""))
        cursor = str(self.get_data("orphan_scan_cursor") or "")
        if not cursor:
            return ordered
        for index, cand in enumerate(ordered):
            if str(cand.get("hash") or "") == cursor:
                return ordered[index:] + ordered[:index]
        return ordered

    def _orphan_cursor_mark(self, hash_str: Any) -> None:
        """记录下一轮应从哪个种子开始判定（预算/熔断截断时调用）。"""
        value = str(hash_str or "")
        if not value:
            return
        try:
            self.save_data("orphan_scan_cursor", value)
        except Exception as err:
            logger.warning("【保种空间守护】记录空壳扫描断点失败：%s", err)

    def _orphan_cursor_clear(self) -> None:
        """完整跑完一轮后清除断点，下一轮重新从头开始。"""
        try:
            if self.get_data("orphan_scan_cursor"):
                self.save_data("orphan_scan_cursor", "")
        except Exception as err:
            logger.warning("【保种空间守护】清除空壳扫描断点失败：%s", err)

    @staticmethod
    def _orphan_alive_signature(cand: Dict[str, Any]) -> str:
        """
        生成判断「结论是否仍然适用」的路径签名。

        :param cand: 种子候选
        :return: 内容路径与保存目录拼接的签名
        """
        return f"{cand.get('path') or ''}|{cand.get('dl_dir') or ''}"

    def _orphan_alive_cache(self) -> Dict[str, Any]:
        """
        读取「已确认仍有文件」的增量缓存（首次访问时从插件数据载入）。

        :return: 缓存字典（hash -> {ts, sig}）
        """
        # 注意：状态存 `_orphan_alive_state`，不能与方法名同名，
        # 否则首次赋值会把方法覆盖成字典，后续调用直接抛 TypeError。
        cache = self.__dict__.get("_orphan_alive_state")
        if isinstance(cache, dict):
            return cache
        raw = None
        try:
            raw = self.get_data("orphan_alive")
        except Exception as err:
            logger.warning("【保种空间守护】读取空壳判定缓存失败：%s", err)
        cache = raw if isinstance(raw, dict) else {}
        self._orphan_alive_state = cache
        return cache

    def _orphan_alive_cached(self, cand: Dict[str, Any]) -> bool:
        """
        判断该种子是否在缓存有效期内已确认仍有文件。

        命中条件要求路径签名一致：内容路径或保存目录变化后，旧结论不再
        可信，必须重新做一次远程/物理判定。

        :param cand: 种子候选
        :return: 可跳过本轮复测时为 True
        """
        hash_str = str(cand.get("hash") or "")
        if not hash_str:
            return False
        cache = self._orphan_alive_cache()
        item = cache.get(hash_str)
        if not isinstance(item, dict):
            return False
        try:
            stamp = float(item.get("ts") or 0)
        except (TypeError, ValueError):
            return False
        if time.time() - stamp > ORPHAN_ALIVE_CACHE_SECONDS:
            cache.pop(hash_str, None)
            return False
        # 目录内容变化会让旧结论失效：文件被删后目录 mtime 会前移，此时必须
        # 复测。只用 mtime 与缓存时间比较，判断依据单一且廉价；取不到状态
        # 时同样按「已变化」处理——多查一次只会慢，不会误删。
        path = str(cand.get("path") or "")
        if path:
            if not os.path.isdir(path):
                # 目录已消失正是空壳最典型的形态（文件与目录都被删掉），
                # 旧结论「仍有文件」不再成立，必须复测。此前这里只在目录
                # 存在时比对 mtime，目录不存在就整段跳过，于是已删空的
                # 种子仍命中缓存、最长推迟一天才回收。
                cache.pop(hash_str, None)
                return False
            try:
                if os.stat(path).st_mtime > stamp:
                    cache.pop(hash_str, None)
                    return False
            except OSError:
                cache.pop(hash_str, None)
                return False
        return str(item.get("sig") or "") == self._orphan_alive_signature(cand)

    def _orphan_alive_note(self, cand: Dict[str, Any]) -> None:
        """
        记录「已确认仍有文件」的种子，供后续轮次跳过远程复测。

        :param cand: 种子候选
        """
        hash_str = str(cand.get("hash") or "")
        if not hash_str:
            return
        self._orphan_alive_cache()[hash_str] = {
            "ts": time.time(),
            "sig": self._orphan_alive_signature(cand),
        }

    def _orphan_alive_drop(self, hash_str: str) -> None:
        """
        种子已判定删空时移除其缓存条目。

        :param hash_str: 下载 hash
        """
        # 必须先确保缓存已载入：本轮若从未走到缓存判定，缓存状态还不存在，
        # 直接删除是空操作，旧条目会留在磁盘上直到自然过期（同 hash 重新
        # 出现时可能被旧结论影响）。载入成本只是一次插件数据读取。
        cache = self._orphan_alive_cache()
        cache.pop(str(hash_str or ""), None)

    def _orphan_alive_flush(self) -> None:
        """把增量缓存写回插件数据，并裁剪过期与超量条目。"""
        cache = self.__dict__.get("_orphan_alive_state")
        if not isinstance(cache, dict):
            return
        now = time.time()
        alive: Dict[str, Any] = {}
        for key, value in cache.items():
            if not isinstance(value, dict):
                continue
            try:
                stamp = float(value.get("ts") or 0)
            except (TypeError, ValueError):
                continue
            if now - stamp <= ORPHAN_ALIVE_CACHE_SECONDS:
                alive[str(key)] = value
        if len(alive) > 5000:
            ordered = sorted(
                alive.items(),
                key=lambda kv: float(kv[1].get("ts") or 0),
            )
            alive = dict(ordered[-5000:])
        try:
            self.save_data("orphan_alive", alive)
        except Exception as err:
            logger.warning("【保种空间守护】保存空壳判定缓存失败：%s", err)

    def _prefetch_seed_files(self, candidates: List[Dict[str, Any]]) -> None:
        """
        批量预取候选种子的文件清单。

        transmission 支持一次请求返回整批种子的文件清单，优先走批量接口；
        qBittorrent 没有批量文件接口，改用有界线程池并发。候选数很少时
        直接跳过预取，交给单种子判定时的按需查询。

        :param candidates: 本轮候选种子
        """
        if self.__dict__.get("_seed_files_prefetched"):
            return
        self._seed_files_prefetched = True
        if "_seed_files_cache" not in self.__dict__:
            self._seed_files_cache = {}
        if "_downloader_instances" not in self.__dict__:
            self._downloader_instances = {}
        if len(candidates) < ORPHAN_BATCH_MIN_CANDIDATES:
            return
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for cand in candidates:
            if str(cand.get("hash") or ""):
                grouped.setdefault(
                    str(cand.get("downloader") or ""), []
                ).append(cand)
        started = time.monotonic()
        for name, items in grouped.items():
            client = getattr(self._downloader_instances.get(name), "trc", None)
            if client is not None and hasattr(client, "get_torrents"):
                self._prefetch_seed_files_batch(name, client, items)
            else:
                # 只有基于短连接的 HTTP 下载器适合并发：共用同一个客户端
                # 实例做并发请求，对基于长连接/单会话的适配器并不安全。
                parallel = (
                    self._downloader_types.get(name)
                    == DownloaderType.Qbittorrent
                )
                self._prefetch_seed_files_concurrent(name, items, parallel)
        logger.info(
            "【保种空间守护】批量预取文件清单完成：候选 %d 个，命中 %d 个，"
            "耗时 %.1fs",
            len(candidates), len(self._seed_files_cache),
            time.monotonic() - started,
        )

    def _prefetch_seed_files_batch(self, name: str, client: Any,
                                   items: List[Dict[str, Any]]) -> None:
        """
        用一次 transmission 请求取回整批种子的文件清单。

        只请求 ``hashString`` 与 ``files`` 两个字段：宿主默认请求全部字段，
        在种子数多时响应体与耗时都会显著放大。

        :param name: 下载器实例名（仅用于日志）
        :param client: transmission 客户端（具备 get_torrents）
        :param items: 同一实例下的候选种子
        """
        hashes = [str(c.get("hash") or "") for c in items if c.get("hash")]
        if not hashes:
            return
        # 分批请求：单次带上千个 hash 时请求体与响应体都会放大，慢响应下
        # 容易整批超时；一旦整批放弃，全部候选都要退回逐种子查询，优化
        # 等于在最需要的时候失效。
        for start in range(0, len(hashes), ORPHAN_TR_BATCH_SIZE):
            if self._prefetch_blocked():
                break
            chunk = hashes[start:start + ORPHAN_TR_BATCH_SIZE]
            if self._fetch_seed_files_chunk(name, client, chunk):
                self._clear_rpc_failure()
                continue
            if len(chunk) <= 1:
                self._note_rpc_failure()
                continue
            # 整批失败时对半拆一次再试：把「一次超大请求」降级为两次小请求，
            # 通常就能拿到绝大部分结果，而不必整轮退化。
            middle = len(chunk) // 2
            for part in (chunk[:middle], chunk[middle:]):
                if self._prefetch_blocked():
                    break
                if self._fetch_seed_files_chunk(name, client, part):
                    self._clear_rpc_failure()
                else:
                    self._note_rpc_failure()

    def _prefetch_blocked(self) -> bool:
        """预取是否应停止（熔断已打开，或预算已用尽）。"""
        if self.__dict__.get("_rpc_open"):
            return True
        return bool(
            self._scan_deadline and time.monotonic() > self._scan_deadline
        )

    def _fetch_seed_files_chunk(self, name: str, client: Any,
                                hashes: List[str]) -> bool:
        """
        取一小批种子的文件清单并写入缓存。

        :param name: 下载器实例名（仅用于日志）
        :param client: transmission 客户端（具备 get_torrents）
        :param hashes: 本批 hash
        :return: 请求本身是否成功（与「该批是否真有文件」无关）
        """
        torrents = None
        try:
            torrents = client.get_torrents(
                ids=list(hashes), arguments=["hashString", "files"],
                timeout=(3, 20),
            )
        except TypeError:
            # 旧版客户端不接受 timeout / arguments 组合，退回最小参数
            try:
                torrents = client.get_torrents(
                    ids=list(hashes), arguments=["hashString", "files"]
                )
            except Exception as err:
                logger.warning(
                    "【保种空间守护】批量取文件清单失败（%s）：%s", name, err
                )
                return False
        except Exception as err:
            logger.warning(
                "【保种空间守护】批量取文件清单失败（%s）：%s", name, err
            )
            return False
        for item in torrents or []:
            hash_str = str(self._raw_torrent_field(item, "hashString") or "")
            if not hash_str:
                continue
            names = self._extract_file_names(
                self._raw_torrent_field(item, "files") or []
            )
            if not names:
                # ⚠️ 空清单**不进缓存**。批量接口没返回 files 字段（宿主没请求、
                # 字段被裁剪、或该版本客户端不支持）与「该种子确实没有文件」
                # 在这里无法区分；一旦把空列表写成「命中」，`_get_seed_files`
                # 会直接返回空 → 判定退回「扫整个内容目录」→ 同目录里兄弟
                # 种子的文件被当成本种子的残留 → 空壳永远回收不掉。
                # 2026-11-06 实测：transmission 的 Torrent 对象没有 `files`
                # 属性（字段在 `fields` 字典里），getattr 拿到 None，1552 个
                # 候选全被写成空清单，26 个真空壳因此长期卡在下载器里。
                # 不写缓存 → 判定时走逐种子清单接口兜底。
                self._seed_files_cache.pop(hash_str, None)
                continue
            self._seed_files_cache[hash_str] = names
        return True

    @staticmethod
    def _raw_torrent_field(item: Any, name: str) -> Any:
        """
        读取下载器原始条目里的字段（兼容字段字典与对象属性两种形态）。

        ``transmission_rpc`` 的 Torrent 对象把远程字段放在 ``fields`` 字典里，
        且**没有**为每个字段生成同名属性（``files`` / ``trackerStats`` 取属性
        只会得到 AttributeError）。因此这里优先读字段字典，再退回属性；对
        qBittorrent 的 dict 条目同样适用。

        :param item: 下载器条目（对象或 dict）
        :param name: 字段名（transmission 的 camelCase 形式，如 ``trackerStats``）
        :return: 字段值；不存在时为 None
        """
        if isinstance(item, dict):
            return item.get(name)
        fields = getattr(item, "fields", None)
        if isinstance(fields, dict) and name in fields:
            return fields.get(name)
        for attr in (name, re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()):
            value = getattr(item, attr, None)
            if value is not None:
                return value
        return None

    @staticmethod
    def _tracker_announce_result(stat: Any) -> str:
        """
        取单条 tracker 状态里的「最后一次公告结果」文本。

        :param stat: tracker 状态（dict 或对象）
        :return: 公告结果文本；取不到时返回空串
        """
        if isinstance(stat, dict):
            return str(stat.get("lastAnnounceResult") or "").strip()
        fields = getattr(stat, "fields", None)
        if isinstance(fields, dict) and fields.get("lastAnnounceResult"):
            return str(fields.get("lastAnnounceResult")).strip()
        for attr in ("last_announce_result", "lastAnnounceResult"):
            value = getattr(stat, attr, None)
            if value:
                return str(value).strip()
        return ""

    @staticmethod
    def _site_deleted_reason(error_code: Any, error_string: Any,
                             announce_results: List[str]) -> str:
        """
        判定站点是否已明确删种，返回命中的原文（未命中返回空串）。

        只认站点侧的**确定性**措辞（未注册 / 种子不存在 / 已被删除 等）：
        超时、连接失败、限流、5xx 等临时失败一律不算，否则会把仍在正常
        做种的种子摘掉。判定还需同时满足：

        - 没有任何 tracker 明确公告成功——任一成功即说明该种子在该站点
          仍然有效，此时即使别的 tracker 报删种也不能摘；
        - 下载器错误码为 0 或 2（2 = tracker 警告）。3（找不到本地数据）
          属于本地文件问题，交给空壳回收链路，绝不能当作站点删种。

        :param error_code: 下载器报告的 error 字段
        :param error_string: 下载器报告的 errorString
        :param announce_results: 各 tracker 的最后一次公告结果
        :return: 命中的措辞；未确认为站点删种时返回空串
        """
        results = [str(item or "").strip() for item in (announce_results or [])]
        if any(text.casefold() == "success" for text in results):
            return ""
        try:
            code = int(error_code or 0)
        except (TypeError, ValueError):
            code = 0
        if code not in (0, 2):
            return ""
        for text in [str(error_string or "").strip()] + results:
            if not text:
                continue
            lowered = text.casefold()
            for pattern in SITE_DELETED_PATTERNS:
                if pattern in lowered:
                    # 既没有任何 tracker 公告、错误码也不是 tracker 警告时，
                    # 单凭一段本地错误串不足以确认站点删种 → 保守保留。
                    if not results and code != 2:
                        return ""
                    return text
        return ""

    def _prefetch_seed_files_concurrent(self, name: str,
                                       items: List[Dict[str, Any]],
                                       parallel: bool = True) -> None:
        """
        对无批量文件接口的下载器取文件清单；短连接下载器用有界并发加速。

        :param name: 下载器实例名
        :param items: 同一实例下的候选种子
        :param parallel: 是否并发（基于长连接/单会话的适配器应传 False）
        """
        module = self._downloader_modules.get(name)
        if module is None:
            return

        def _one(cand: Dict[str, Any]) -> None:
            """取单个种子的文件清单并写入缓存；失败时不缓存。"""
            hash_str = str(cand.get("hash") or "")
            if not hash_str:
                return
            # 预算用尽或熔断已打开时不再发起新的远程调用：排队中的任务
            # 直接跳过，其判定会由主循环按「保留处理」统一收尾。
            if self._prefetch_blocked():
                return
            started = time.monotonic()
            raw = self._call_torrent_files(module, hash_str, name)
            if raw is None:
                # 预取同样计入熔断：下载器整体退化时，8 路并发会各自等满
                # 超时，不计数就只能靠预算硬截断，期间持续加压。
                # 慢返回才计：快速 None 多为「该种子不提供清单」。
                if time.monotonic() - started >= ORPHAN_SLOW_CALL_SECONDS:
                    self._note_rpc_failure()
                return
            self._clear_rpc_failure()
            self._seed_files_cache[hash_str] = self._extract_file_names(raw)

        try:
            with ThreadPoolExecutor(
                max_workers=ORPHAN_PREFETCH_WORKERS if parallel else 1
            ) as pool:
                list(pool.map(_one, items))
        except Exception as err:
            logger.warning(
                "【保种空间守护】并发取文件清单失败（%s）：%s", name, err
            )

    def _note_rpc_failure(self) -> None:
        """记录一次远程调用失败，达到阈值后熔断本轮剩余判定。"""
        opened_at = 0
        with self._rpc_guard():
            self._rpc_failures = (
                int(self.__dict__.get("_rpc_failures") or 0) + 1
            )
            if (self._rpc_failures >= ORPHAN_RPC_FAILURE_LIMIT
                    and not self._rpc_open):
                self._rpc_open = True
                opened_at = self._rpc_failures
        if opened_at:
            logger.warning(
                "【保种空间守护】下载器远程查询连续失败 %d 次，本轮停止逐种子"
                "判定（剩余候选按保留处理，避免被超时拖死）",
                opened_at,
            )

    def _clear_rpc_failure(self) -> None:
        """一次远程调用成功后复位连续失败计数（「连续」语义靠它成立）。"""
        with self._rpc_guard():
            self._rpc_failures = 0

    def _rpc_guard(self) -> threading.Lock:
        """取得熔断计数的互斥锁（懒创建，兼容未完整初始化的对象）。"""
        lock = self.__dict__.get("_rpc_lock")
        if lock is None:
            lock = threading.Lock()
            self._rpc_lock = lock
        return lock

    def _orphan_budget(self) -> int:
        """单轮预算（秒）；未初始化时回退默认值。"""
        try:
            value = int(
                self.__dict__.get("_orphan_scan_budget")
                or ORPHAN_SCAN_BUDGET_SECONDS
            )
        except (TypeError, ValueError):
            value = ORPHAN_SCAN_BUDGET_SECONDS
        # 上下限只在配置解析时夹取：这里再夹一次会让「预算为 0/负」这种
        # 显式的「本轮不判」语义失效，也让回归用例无法模拟预算已耗尽。
        return value

    def _downloader_available(self) -> bool:
        """是否存在任一可用的已启用下载器（供空壳回收做前置判断）。"""
        try:
            # V3：ModuleManager 已移除。get_services() 返回带有效配置的运行中
            # 下载器（ServiceInfo），非空即代表至少有一个可用下载器。
            return bool(DownloaderHelper().get_services())
        except Exception as err:
            logger.error("【保种空间守护】检测下载器可用性失败：%s", err)
        return False

    # V3 适配：DownloaderConf.type 是普通字符串（如 "qbittorrent"），
    # 而 DownloaderType 是**纯 Enum**（值为 "Qbittorrent"），二者用 == 比较
    # 恒为 False；这里统一归一化为枚举成员后再交给 _parse_torrent 判定。
    _DOWNLOADER_TYPE_MAP = {
        "qbittorrent": DownloaderType.Qbittorrent,
        "transmission": DownloaderType.Transmission,
    }

    @classmethod
    def _resolve_downloader_type(
            cls, type_str: Optional[str]) -> Optional[DownloaderType]:
        """把下载器配置里的类型字符串安全归一化为 DownloaderType 枚举。"""
        if isinstance(type_str, DownloaderType):
            return type_str
        if not type_str:
            return None
        return cls._DOWNLOADER_TYPE_MAP.get(str(type_str).strip().lower())

    def _seed_fully_removed(self, hash_str: str,
                            cand: Optional[Dict[str, Any]] = None) -> bool:
        """
        判定某 hash 对应的种子文件是否**已全部删除**。

        以「物理存在性」为准而非信任 ``DownloadFiles.state``：state 由
        MoviePilot 自身维护，我们用 ``os.unlink`` 删除文件后它不会被同步置 0，
        若直接查 ``state=1`` 会得到「仍有文件」的错误结论，导致种子永远删不掉。

        判定分两级，**任一环节发现「有文件」即立刻返回 False（保留种子）**：

        1. **记录复核**：列出该 hash 下所有 ``DownloadFiles`` 记录，逐个
           ``os.path.exists`` 复核。只要有任意一个文件在磁盘上仍然存在，
           就认为该种子尚未删完。
        2. **自身文件复核**（关键加固，v3.0.5 起）：向下载器查该种子
           **自己的**文件清单（``_get_seed_files``），逐个 ``os.path.exists``。
           任一文件仍在 → 未删空。取不到清单时**退回**扫 ``cand["path"]``
           目录的旧逻辑；内容路径也不可见时，只有保存目录可见（v3.6.7 起
           还包括存在可见且非空的祖先目录）才判空壳，否则视为「路径映射/
           挂载不可见」而保留（保守：宁可漏回收不可误删）。

        为什么必须有第 2 级：``DownloadFiles`` 记录的是**首次下载时**的路径，
        而种子可能经历 qBittorrent → Transmission 做种转移、下载器清空重建、
        目录迁移等变化，记录路径随之失效（指向已不存在的旧路径，或为空串）。
        此时仅凭第 1 级会得出「记录里的文件都不在了 → 已删空」的**错误结论**，
        把一个磁盘上文件完好的种子误删掉（实测事故）。第 2 级以下载器当前
        报告的真实清单为准，绕开失效记录，从根本上堵住这个误判。

        为什么第 2 级要用「自身清单」而非「扫目录」（v3.0.5 修复）：扫目录的
        语义是「这个种子**所在目录**里还有文件吗」，而一个目录下常同时存放
        多个不同种子的文件（实测某剧集目录下 19 个种子各管一集）。此时
        「自己的文件已删光、同目录还有兄弟种子的文件」会被误判为未删空，
        该种子便永远回收不掉——功能静默失效，且日志上毫无异常痕迹。

        **保守原则**：所有「判不了」与「看不见」的情况一律返回 False（保留
        种子）——记录为空、路径为空、内容路径与保存目录及其祖先链都不可见、
        查询异常等，宁可不删也不误删。

        :param hash_str: 下载 hash
        :param cand: 种子候选项（含 ``module`` / ``dl_dir`` / ``path``），可为 None
        :return: 是否已全部删除（仅当两级复核都确认无文件时才为 True）
        """
        if not hash_str:
            return False

        # ---- 第 1 级：DownloadFiles 记录复核 ----
        records_checked = 0
        if self._downloadhis:
            try:
                records = self._downloadhis.get_files_by_hash(hash_str)
            except Exception as err:
                logger.error("【保种空间守护】查询种子文件记录失败（%s）：%s", hash_str, err)
                return False
            for record in records or []:
                fullpath = str(getattr(record, "fullpath", "") or "")
                if not fullpath:
                    continue
                records_checked += 1
                if os.path.exists(fullpath):
                    return False

        # ---- 第 2 级：按「本种子自身文件清单」做物理复核 ----
        #
        # v3.0.5 改造：此前这里扫的是 cand["path"] 指向的**整个目录**，
        # 语义是「这个种子**所在目录**里还有文件吗」。一个目录下常同时存放
        # 多个不同种子的文件（实测某剧集目录下有 19 个种子各管一集），
        # 于是「自己的文件已删光、但同目录还有兄弟种子的文件」会被误判为
        # 「未删空」→ 该种子永远回收不掉（功能静默失效）。
        #
        # 现在改为先问下载器「这个种子自己有哪些文件」，只复核这些路径。
        # 取不到清单时**退回旧的扫目录逻辑**——宁可漏回收也不误删。
        own_files: List[str] = []
        if cand is None:
            # 没有候选对象时只剩记录一条依据（联动删种的兜底路径，调用方
            # 已单独计数并告警）。保持既有语义：记录都在且磁盘上都不存在
            # 才判已删空；没有任何记录则无法判定。
            return records_checked > 0
        own_files = self._get_seed_files(hash_str, cand)
        if own_files:
            # 下载器报告的本种子文件清单是最高证据：全都不在 → 确证删空
            return not any(os.path.exists(p) for p in own_files)

        content_path = str(cand.get("path") or "").strip()
        if content_path and os.path.exists(content_path):
            # 路径存在：目录要确认其中确无文件，文件则直接算「存在」
            if os.path.isdir(content_path):
                return not self._dir_has_any_file(content_path)
            return False

        # 内容路径不可见时不能直接判空壳：路径映射不一致、卷未挂载、容器
        # 看不到下载器路径，都会表现成「所有路径都不存在」。只有保存目录
        # 本身可见，才能确认「路径确实消失」而不是「我们看不见」。
        if content_path:
            base = str(cand.get("dl_dir") or "").strip()
            if not base:
                base = os.path.dirname(os.path.normpath(content_path))
            if base and os.path.isdir(base):
                return True
            # v3.6.2：保存目录整体消失、但其上一级可见，说明不是「看不见」
            # 而是「确实被删」——否则这类空壳会因 dl_dir 不存在被永久保留。
            # v3.6.7：逐级向上找可见祖先，覆盖多层目录同时消失的情况。
            if base and self._parent_visible(base):
                return True
        # 完全没有任何可见证据：无从判定，保守保留种子
        return False

    # ---------------------- 种子自身文件清单 ----------------------

    # 下载器模块上「取种子文件清单」的方法名（按优先级探测，兼容别名）
    _TORRENT_FILE_METHODS = ("torrent_files", "get_files")

    def _get_seed_files(self, hash_str: str,
                        cand: Optional[Dict[str, Any]]) -> List[str]:
        """
        取该种子**自身**负责的文件的绝对路径清单。

        与 ``_dir_has_any_file(cand["path"])`` 的**根本区别**：后者的语义是
        「这个种子**所在目录**里还有文件吗」，而本方法回答「这个种子**自己的**
        文件还在吗」。一个目录下常同时存放多个不同种子的文件（实测：某剧集
        目录下 19 个种子各管一集），两种语义在同目录多种子时必然分叉 ——
        前者会把「同目录的其它种子」误当成自己的残留，导致本该回收的种子
        永远回收不掉（v3.0.5 修复的核心缺陷）。

        走 MoviePilot 下载器模块的统一接口 ``torrent_files(tid, downloader)``
        （别名 ``get_files``）。两种下载器的返回形态不同，必须分别处理：

        - **qBittorrent**：``TorrentFilesList``（dict 列表），文件名取
          ``f["name"]`` / ``f.get("name")``
        - **Transmission**：``transmission_rpc.File`` 对象列表，取 ``f.name``

        两种下载器的 ``name`` 均为**相对种子根的路径**（含种子名子目录，
        如 ``The.Long.Watch.../E13.mkv``），必须与下载目录拼接成绝对路径
        才能落到磁盘上复核。

        **拼接基准**的取法（按可靠性排序）：

        1. ``cand["dl_dir"]``（解析种子时记下的下载目录，最可靠）
        2. 兜底：从 ``cand["path"]`` 反推 —— 若 ``path`` 是目录，则
           ``dirname(path)`` 即下载目录；若 ``path`` 是单个文件（qB 的
           ``content_path`` 可能是文件），则取 ``path`` 去掉种子名后的父级

        **保守原则**：任何「取不到」的情况一律返回**空列表** —— 无候选、
        无模块、方法不存在、调用抛异常、返回为空、基准目录取不到。调用方
        据此退回「扫内容目录」的旧逻辑，宁可漏回收也不误删。

        :param hash_str: 下载 hash
        :param cand: 种子候选（需含 ``module``；``dl_dir`` / ``path`` 用于拼接）
        :return: 绝对路径列表；任何异常/不支持/无结果 → 空列表
        """
        if not hash_str or not cand:
            return []
        module = cand.get("module")
        if module is None:
            return []

        # 批量预取命中：直接用缓存里的相对路径，不再产生远程调用
        cache = self.__dict__.get("_seed_files_cache")
        if isinstance(cache, dict) and hash_str in cache:
            names = cache.get(hash_str) or []
            if not names:
                return []
            base = self._seed_download_base(cand)
            if not base:
                return []
            return [os.path.normpath(os.path.join(base, n)) for n in names]
        # 熔断打开后不再逐种子请求，调用方按「取不到清单」保守回退
        if self.__dict__.get("_rpc_open"):
            return []
        if not any(callable(getattr(module, method_name, None))
                   for method_name in self._TORRENT_FILE_METHODS):
            return []

        started = time.monotonic()
        raw = self._call_torrent_files(module, hash_str, cand.get("downloader"))
        if raw is None:
            # 宿主在超时/连接失败时返回 None（异常已被其内部吞掉），
            # 只能按耗时区分：慢返回才计入熔断，快速 None 视为「无清单」。
            if time.monotonic() - started >= ORPHAN_SLOW_CALL_SECONDS:
                self._note_rpc_failure()
            return []
        # 成功拿到清单（包括「确认没有文件」的空清单）即复位连续失败计数：
        # 熔断的语义是「连续失败」，偶发一次超时不该累计到后面几轮。
        self._clear_rpc_failure()
        if not raw:
            return []

        names = self._extract_file_names(raw)
        if not names:
            return []

        # 拼接基准：下载目录。取不到基准目录 → 整体放弃（清单是相对路径，
        # 拼不出绝对路径；绝不拿相对路径去 os.path.exists，那会在进程
        # 工作目录下意外命中，把判定建立在错误依据上）。
        base = self._seed_download_base(cand)
        if not base:
            return []
        return [os.path.normpath(os.path.join(base, name)) for name in names]

    def _call_torrent_files(self, module: Any, hash_str: str,
                            downloader: Any) -> Any:
        """
        调用下载器模块的取文件清单接口，兼容方法名与签名差异。

        方法名按 ``_TORRENT_FILE_METHODS`` 优先探测（``torrent_files`` 为
        新版统一名，``get_files`` 为部分宿主版本的旧名）。签名上，
        少数版本不接受 ``downloader`` 关键字，捕获 ``TypeError`` 后退回
        只传 ``tid`` 重试。

        :param module: 下载器模块对象
        :param hash_str: 种子 hash（作为 tid 传入）
        :param downloader: 下载器实例名，可为 None
        :return: 原始返回（形态由下载器决定）；不可用/异常/无结果 → None
        """
        method = None
        for method_name in self._TORRENT_FILE_METHODS:
            candidate = getattr(module, method_name, None)
            if callable(candidate):
                method = candidate
                break
        if method is None:
            return None
        try:
            return method(tid=hash_str, downloader=downloader)
        except TypeError:
            # 签名不接受 downloader 关键字，退回只传 tid
            try:
                return method(tid=hash_str)
            except Exception as err:
                logger.warning(
                    "【保种空间守护】获取种子文件清单失败（%s）：%s", hash_str, err
                )
                return None
        except Exception as err:
            logger.warning(
                "【保种空间守护】获取种子文件清单失败（%s）：%s", hash_str, err
            )
            return None

    @staticmethod
    def _extract_file_names(raw: Any) -> List[str]:
        """
        从下载器返回的文件清单中提取文件名（相对路径）。

        兼容两种形态：``qBittorrent`` 返回 dict 列表（取 ``["name"]``），
        ``Transmission`` 返回 ``transmission_rpc.File`` 对象列表（取 ``.name``）。

        :param raw: 下载器 ``torrent_files`` 的原始返回
        :return: 非空文件名列表（顺序与清单一致）
        """
        names: List[str] = []
        for item in raw:
            if isinstance(item, dict):
                name = item.get("name")
            else:
                name = getattr(item, "name", None)
            name = str(name or "").strip()
            if name:
                names.append(name)
        return names

    def _seed_download_base(self, cand: Dict[str, Any]) -> str:
        """
        推断该种子文件清单的相对路径基准（即下载器的「保存目录」）。

        优先取 ``cand["dl_dir"]``（``_parse_torrent`` 解析时就地记下）。
        取不到时从 ``cand["path"]`` 反推，两条路径分别对应两种下载器：

        - **Transmission**：``path = os.path.join(dl_dir, name)`` → 是目录，
          下载目录 = ``dirname(path)``
        - **qBittorrent**：``path`` 取 ``content_path``，**可能是单文件路径**
          （实测：单集种子时 content_path 直接指向 .mkv）；此时文件名末尾
          恰好是种子名目录之后的部分，需逐级向上找到「种子名」这一层

        :param cand: 种子候选
        :return: 基准目录绝对路径；无法推断时返回空串
        """
        dl_dir = str(cand.get("dl_dir") or "").strip()
        if dl_dir:
            return dl_dir
        path = str(cand.get("path") or "").strip()
        if not path:
            return ""
        title = str(cand.get("title") or "").strip()
        # 目录形态：path 本身是种子目录 → 上一级即下载目录
        if os.path.isdir(path):
            parent = os.path.dirname(os.path.normpath(path))
            return parent if parent and parent != path else ""
        # 文件形态（qB 单文件种子）：沿路径向上找与种子名同名的目录层
        current = os.path.dirname(os.path.normpath(path))
        limit = 0
        while current and current != os.path.dirname(current) and limit < 8:
            if title and os.path.basename(current) == title:
                parent = os.path.dirname(current)
                return parent if parent and parent != current else ""
            current = os.path.dirname(current)
            limit += 1
        return ""

    @staticmethod
    def _dir_has_any_file(path: str, max_scan: Optional[int] = None,
                          _depth: int = 0) -> bool:
        """
        扫描目录，判断其中是否还存在任何普通文件（含子目录）。

        用于空壳判定的物理复核：只关心「有没有文件」，不关心有多少，
        因此一旦发现第一个文件立即返回 True，避免在超大种子目录上做全量遍历。

        :param path: 待扫描目录
        :param max_scan: 每层最多扫描的条目数（缺省取 DIR_SCAN_MAX_ENTRIES）
        :param _depth: 当前递归深度（内部使用，限制最大深度）
        :return: 目录中是否存在至少一个普通文件
        """
        if max_scan is None:
            max_scan = DIR_SCAN_MAX_ENTRIES
        try:
            count = 0
            with os.scandir(path) as it:
                for entry in it:
                    count += 1
                    if count > max_scan:
                        # 条目过多时保守判定「有文件」，绝不因扫不完而误删
                        return True
                    # DSM 索引/系统目录不是「种子内容」：只删真实文件后，
                    # @eaDir 残片会长期存在，若把它们算成文件，空壳永远
                    # 回收不了。回收站同理不应参与「是否删空」的判定。
                    if entry.name.startswith("@") or entry.name == "#recycle":
                        continue
                    try:
                        if entry.is_symlink():
                            # 符号链接也占着目录项，按「仍有内容」保守处理
                            return True
                        if entry.is_file(follow_symlinks=False):
                            return True
                        if entry.is_dir(follow_symlinks=False):
                            if _depth >= 8:
                                # 深度截断：无法确知更深层是否还有文件 →
                                # 必须保守判「有内容」。此处若静默跳过，深层
                                # 仍有文件的目录会被当作空壳，进而让种子被
                                # 误回收（本函数其余分支一律保守返回 True，
                                # 深度截断不应成为唯一例外）。
                                logger.debug(
                                    "【保种空间守护】目录深度超过 8 层，"
                                    "保守判定为「仍有文件」：%s", entry.path
                                )
                                return True
                            # 子目录里有文件同样算「未删空」
                            if SeedSpaceGuard._dir_has_any_file(
                                entry.path, max_scan, _depth + 1
                            ):
                                return True
                    except OSError:
                        # 单个条目读不了：保守认为有内容
                        return True
        except OSError as err:
            logger.error("【保种空间守护】扫描目录失败（%s）：%s", path, err)
            # 读不了目录 → 无从判定 → 保守保留
            return True
        return False

    def _delete_torrent_by_hash(self, hash_str: str, title: str = "") -> bool:
        """
        调用下载器删除指定 hash 的种子（不连带删文件，文件已由插件删除）。

        与「源文件联动清理」不同，这里不复用 ``DownloadFileDeleted`` 事件：
        该事件在 MoviePilot 内置处理器中要求 ``hash`` 字段，而删除动作本身
        也可能被其它插件拦截或异步化；直接调用下载器更可靠、结果可判定。

        删除前会尝试匹配配置的「目标下载器」范围；未配置则遍历全部已启用下载器。

        删种必须带上**刚定位到的下载器实例名**：宿主的删种接口省略该参数时
        会落到同类下载器的默认实例，多实例环境下会静默删错对象或什么都不删。
        """
        if not hash_str:
            return False
        # 清除上一次定位结果，避免把别的种子的下载器名带进来
        self._resolved_downloader_name = ""
        try:
            module = self._get_downloader_for(hash_str)
            # _get_downloader_for 会把命中的实例名写入该属性（供此处复用）
            owner = str(
                self.__dict__.get("_resolved_downloader_name") or ""
            ).strip()
        except Exception as err:
            logger.error("【保种空间守护】获取下载器失败（%s）：%s", hash_str, err)
            return False
        if not module:
            logger.warning(
                "【保种空间守护】未找到 hash %s 对应的下载器，跳过删种%s",
                hash_str, f"（{title}）" if title else "",
            )
            return False
        try:
            kwargs: Dict[str, Any] = {
                "hashs": [hash_str] if isinstance(hash_str, str) else hash_str,
                "delete_file": False,
            }
            if owner:
                kwargs["downloader"] = owner
            ok = module.remove_torrents(**kwargs)
            if ok:
                logger.info(
                    "【保种空间守护】已联动删除种子%s（hash：%s，下载器：%s）",
                    f"：{title}" if title else "", hash_str, owner or "默认",
                )
                if owner:
                    # 复核改为本轮结束后按下载器批量做一次：逐 hash 再查一遍
                    # 会让每个删种动作多付一次远程往返（transmission 单次
                    # 在慢响应下可达数秒甚至等满超时）。
                    pending = self.__dict__.get("_deleted_pending")
                    if not isinstance(pending, dict):
                        pending = {}
                        self._deleted_pending = pending
                    pending.setdefault(owner, set()).add(hash_str)
            return bool(ok)
        except Exception as err:
            logger.error("【保种空间守护】联动删除种子失败（%s）：%s", hash_str, err)
            return False

    def _query_torrents_by_hash(self, module, hash_str: str, name: str):
        """
        在单个下载器模块上按 hash 查询种子，兼容新旧方法名。

        MoviePilot 的下载器模块并未在基类统一提供查询方法：v2 起方法名为
        ``list_torrents``，更早的版本叫 ``get_torrents``（``get_torrents``
        实际是 transmission_rpc / qbittorrent-api 客户端实例的方法，不是
        模块方法）。这里按优先级逐个探测，取首个可用方法的结果。

        ``list_torrents`` 默认只返回带 MoviePilot 内置标签的种子，手动添加
        或从别处转移来的种子会被漏掉，因此显式传 ``include_all_tags=True``；
        若该版本的实现不接受此参数，捕获 TypeError 后退回不带参数的调用。

        :param module: 下载器模块实例
        :param hash_str: 种子 hash
        :param name: 下载器名称，仅用于日志
        :return: ``(种子列表, 命中的方法名, 异常)``，语义如下：
                 - 方法名为空：模块不具备任一查询方法（多半不是下载器模块）
                 - 异常非空：查询失败，种子列表不可信
                 - 否则：种子列表即查询结果，可能为空
        """
        for method_name in self._TORRENT_QUERY_METHODS:
            method = getattr(module, method_name, None)
            if not callable(method):
                continue
            attempts = [{"hashs": [hash_str]}]
            if method_name == "list_torrents":
                attempts.insert(0, {"hashs": [hash_str], "include_all_tags": True})
            last_err = None
            for kwargs in attempts:
                try:
                    return method(**kwargs), method_name, None
                except TypeError as err:
                    # 多半是签名不支持 include_all_tags，换一组参数重试
                    last_err = err
                    continue
                except Exception as err:
                    last_err = err
                    break
            logger.warning(
                "【保种空间守护】下载器 %s 的 %s 查询异常（hash：%s）：%s",
                name, method_name, hash_str, last_err,
            )
            return None, method_name, last_err
        return None, "", None

    def _deleted_note(self, name: Any, hash_str: str) -> None:
        """
        登记一条待复核的删种请求（按下载器汇总，收尾时批量查一次）。

        只记录归属明确的删除：未定位到下载器实例时无法按实例复核，记下来
        只会产生一条查不到任何东西的空请求。

        :param name: 下载器实例名
        :param hash_str: 种子 hash
        """
        owner = str(name or "")
        value = str(hash_str or "")
        if not owner or not value:
            return
        pending = self.__dict__.get("_deleted_pending")
        if not isinstance(pending, dict):
            pending = {}
            self._deleted_pending = pending
        pending.setdefault(owner, set()).add(value)

    def _verify_deleted_hashes(self) -> None:
        """
        对本轮已下发的删种请求做一次批量复核。

        宿主接口「请求被接受」不等于「任务已消失」。逐 hash 复核会给每个
        删种动作再加一次远程往返，因此改为按下载器汇总后一次查询，只在
        仍能查到时告警，且查询失败不改变任何删除结果。
        """
        pending = self.__dict__.get("_deleted_pending")
        if not isinstance(pending, dict) or not pending:
            return
        self._deleted_pending = {}
        for name, hashes in pending.items():
            module = self._downloader_modules.get(name)
            if module is None or not hashes:
                continue
            method = getattr(module, "list_torrents", None)
            if not callable(method):
                continue
            found = None
            try:
                found = method(hashs=list(hashes), include_all_tags=True)
            except TypeError:
                try:
                    found = method(hashs=list(hashes))
                except Exception as err:
                    logger.warning(
                        "【保种空间守护】删种复核失败（%s）：%s", name, err
                    )
                    continue
            except Exception as err:
                logger.warning(
                    "【保种空间守护】删种复核失败（%s）：%s", name, err
                )
                continue
            if found:
                still = [str(getattr(item, "hash", "") or "") for item in found]
                logger.warning(
                    "【保种空间守护】删种请求已被接受，但复核仍能查到 %d 个种子"
                    "（下载器：%s，hash：%s），可能是删除延迟或实例不匹配，"
                    "请核实",
                    len(found), name, "、".join(still[:5]),
                )

    def _get_downloader_for(self, hash_str: str):
        """
        找出该 hash 所属的下载器实例。

        先在实际持有该种子的下载器中定位（避免下发给不相关的下载器），
        再按配置的「目标下载器」范围过滤；未配置范围时返回命中实例。

        找到时把实例名写入实例属性 ``_resolved_downloader_name``，供删种调用
        一并下发；未找到时清空，避免复用上一次的实例名。
        """
        self._resolved_downloader_name = ""
        # 本轮已枚举过该 hash 的归属时直接用快照，省掉逐个下载器探测
        snapshot = self.__dict__.get("_torrent_snapshot") or {}
        hit = snapshot.get(hash_str) if isinstance(snapshot, dict) else None
        if hit and hit.get("module") is not None:
            self._resolved_downloader_name = str(hit.get("downloader") or "")
            return hit.get("module")
        try:
            # V3：ModuleManager 已移除，改由 DownloaderHelper 枚举运行中的下载器
            services = DownloaderHelper().get_services()
        except Exception as err:
            logger.error("【保种空间守护】读取下载器模块失败：%s", err)
            return None
        checked: List[str] = []
        seen: List[str] = []
        for service in services.values():
            name = str(getattr(service, "name", "") or "") or "?"
            # ServiceInfo.module 为下载器模块对象，同时具备种子查询
            # （list_torrents）与删种（remove_torrents）能力
            module = getattr(service, "module", None)
            if module is None:
                seen.append(f"{name}（无模块对象）")
                continue
            torrents, method_name, err = self._query_torrents_by_hash(
                module, hash_str, name
            )
            if not method_name:
                # 不具备查询方法的模块静默跳过
                seen.append(f"{name}（无查询方法）")
                continue
            seen.append(f"{name}（{method_name}）")
            if err is not None:
                checked.append(f"{name}（查询异常）")
                continue
            if not torrents:
                logger.info(
                    "【保种空间守护】下载器 %s 未持有 hash %s 的种子", name, hash_str
                )
                checked.append(f"{name}（未持有）")
                continue
            if self._downloaders and name not in self._downloaders:
                logger.info(
                    "【保种空间守护】下载器 %s 持有 hash %s，但不在配置的目标下载器范围内，跳过",
                    name, hash_str,
                )
                checked.append(f"{name}（范围外）")
                continue
            logger.info(
                "【保种空间守护】定位到下载器 %s 持有 hash %s（查询方法：%s）",
                name, hash_str, method_name,
            )
            self._resolved_downloader_name = name
            return module
        if not checked:
            logger.warning(
                "【保种空间守护】未找到可查询种子的下载器（hash：%s）；已遍历模块：%s",
                hash_str, "、".join(seen) or "无",
            )
        else:
            logger.warning(
                "【保种空间守护】遍历下载器均未命中 hash %s：%s", hash_str, "、".join(checked)
            )
        return None

    def _run_linkage_after_delete(
        self, deleted_paths: List[str], detail_lines: List[str], dry_run: bool
    ) -> Dict[str, int]:
        """
        在文件删除完成后执行联动清理（转移记录 → 种子）。

        顺序有意为之：先删转移记录，最后才判定删种。记录删除不影响文件
        存在性判定，但放在删种之前可保证「删种」是整条链路的最后动作。

        仅文件模式的删种约束（用户明确要求）：
        **必须该种子下的所有文件都已删除，才删除该种子**——用
        ``_seed_fully_removed`` 对磁盘做物理复核，任一文件仍在即保留种子。

        :param deleted_paths: 本轮实际删除的文件路径
        :param detail_lines: 明细行（就地追加）
        :param dry_run: 试运行时不产生任何联动副作用
        :return: 各项联动计数统计
        """
        stats = {"history": 0, "torrent": 0, "torrent_kept": 0}
        # 注意：不能往 stats 里加新键 —— 该字典形状被多处断言（含
        # `assertEqual(stats, {...})`）固定，加键会让既有用例整体失败。
        unverified_kept = 0
        if dry_run or not deleted_paths or not self._linkage_enabled():
            return stats

        # 待判定的 hash 集合：多个文件可能同属一个种子，去重后统一判定
        pending_hashes: Dict[str, str] = {}

        for path in deleted_paths:
            if self._delete_history and self._delete_transfer_history(path):
                stats["history"] += 1
                detail_lines.append(f"已删除转移记录：{os.path.basename(path)}")
                logger.info("【保种空间守护】%s", detail_lines[-1])
            if self._delete_torrents:
                hash_str = self._resolve_hash_by_path(path)
                if hash_str:
                    pending_hashes.setdefault(hash_str, path)
                else:
                    # 反查失败会让该文件所属种子彻底失去删种机会，必须留痕；
                    # 常见于未经 MoviePilot 登记的刮削残留或手动放入的文件。
                    logger.warning(
                        "【保种空间守护】无法按路径归属种子，跳过该文件的删种判定：%s",
                        path,
                    )

        # 种子级判定：仅文件模式下「所有文件都删完」才删种。
        # 必须用**本次实际执行**的模式：手动/接口可以用参数临时覆盖模式，
        # 回读配置里的 _mode 会让「手动仅文件清理」的联动删种整段失效。
        active_mode = getattr(self, "_active_mode", "") or self._mode
        if self._delete_torrents and active_mode == "file":
            # 按 hash 取一次种子的**完整候选对象**，供物理复核使用。
            #
            # ⚠️ 这里必须传完整候选（含 module / dl_dir / path），不能只传
            # path：_seed_fully_removed 现在要先向下载器查「这个种子自己的
            # 文件清单」（_get_seed_files），而该方法需要 cand["module"]。
            # 只传 path 会让清单永远取不到 → 退回扫目录 → 同目录多种子时
            # 依旧误判「未删空」，本次修复在该链路等于没做（v3.0.5 补漏）。
            #
            # 同样不能用「被删文件的父目录」当复核对象：一个目录下常同时存放
            # 多个不同种子的文件，扫父目录会把「同目录的其它种子」误当成自己的
            # 残留，导致本该删掉的种子永远保留（功能静默失效）。
            cand_by_hash: Dict[str, Dict[str, Any]] = {}
            # 放宽候选集（不判范围）懒加载：仅当主候选集取不到 probe 时才构建
            cand_by_hash_wide: Optional[Dict[str, Dict[str, Any]]] = None
            # 优先复用本轮快照：同轮已枚举过候选时不必再拉一次全量种子列表
            snapshot = self.__dict__.get("_torrent_snapshot") or {}
            if isinstance(snapshot, dict):
                for h, cand in snapshot.items():
                    if h and isinstance(cand, dict):
                        cand_by_hash[h] = cand
            if any(h not in cand_by_hash for h in pending_hashes):
                try:
                    for cand in self._collect_seed_candidates():
                        h = str(cand.get("hash") or "")
                        if h and h not in cand_by_hash:
                            cand_by_hash[h] = cand
                except Exception as err:
                    logger.error("【保种空间守护】联动删种前获取种子信息失败：%s", err)

            for hash_str, sample_path in pending_hashes.items():
                probe = cand_by_hash.get(hash_str)
                if probe is None:
                    # 主候选集（scope_only）过滤掉了「内容路径不在监控目录内」
                    # 的种子，导致这些 hash 取不到 probe → `_seed_fully_removed`
                    # 的第 2 级（下载器实时清单）被整体跳过，只剩第 1 级失效记录
                    # 复核 —— 这正是 §5.8 结论 2 记过的**同一个调用点**（当时
                    # 因只传 path 不传 module 而使修复失效）。
                    # 改进：改用「不判范围」的放宽候选集再取一次，尽量把 probe
                    # 拿到手，让第 2 级物理复核真正生效（不放过）。
                    if cand_by_hash_wide is None:
                        cand_by_hash_wide = {}
                        try:
                            for cand_w in self._collect_all_seed_candidates():
                                h_w = str(cand_w.get("hash") or "")
                                if h_w and h_w not in cand_by_hash_wide:
                                    cand_by_hash_wide[h_w] = cand_w
                        except Exception as err:
                            logger.error(
                                "【保种空间守护】放宽候选集收集失败：%s", err
                            )
                    probe = cand_by_hash_wide.get(hash_str)
                if probe is None:
                    # 放宽后仍取不到：无法做第 2 级复核。此处保持既有语义
                    # （退化为第 1 级记录复核），但必须计数 + 告警 —— 该种子
                    # 属「未能物理复核即判定」的高风险集合，不做静默处理。
                    unverified_kept += 1
                    logger.warning(
                        "【保种空间守护】种子 %s 放宽候选集后仍取不到种子信息，"
                        "本次仅凭 DownloadFiles 记录判定（未做物理复核），"
                        "若该种子记录已失效则存在误删风险，请留意",
                        hash_str,
                    )
                if self._seed_fully_removed(hash_str, probe):
                    if self._delete_torrent_by_hash(hash_str,
                                                    os.path.basename(sample_path)):
                        stats["torrent"] += 1
                        detail_lines.append(f"已联动删除种子（该种子文件已全部删除）：{hash_str}")
                        logger.info("【保种空间守护】%s", detail_lines[-1])
                else:
                    stats["torrent_kept"] += 1
                    logger.info(
                        "【保种空间守护】种子 %s 仍有文件未删除，保留种子不删", hash_str
                    )
            if unverified_kept:
                # 不静默：这些种子未经第 2 级物理复核即判定，需人工留意
                detail_lines.append(
                    f"其中 {unverified_kept} 个种子未做物理复核（记录可能已失效），"
                    f"如出现异常删种请对照日志核对"
                )
        # 复核统一放到 check_and_clean 的收尾执行（见 _verify_deleted_hashes）
        return stats

    def _run_linkage_on_seed_deleted(
        self, cand: Dict[str, Any], detail_lines: List[str], dry_run: bool
    ) -> int:
        """
        种子级模式下，种子（连带文件）已被下载器删除后的联动收尾。

        此模式下种子本身就是清理对象，不存在「文件未删完」的顾虑，因此
        **不执行删种判定**，只处理文件侧的遗留：删除该种子下各文件的转移历史记录。

        文件路径来源见 ``_seed_file_paths``；拿不到时跳过，不做全盘扫描。

        :return: 本次清理的转移记录条数（供通知聚合，不进明细）
        """
        if dry_run or not self._linkage_enabled():
            return 0
        paths = self._seed_file_paths(cand)
        if not paths:
            return 0
        history = 0
        for path in paths:
            if self._delete_history and self._delete_transfer_history(path):
                history += 1
        if history:
            detail_lines.append(f"已删除转移记录 {history} 条（种子：{cand['title']}）")
            logger.info("【保种空间守护】%s", detail_lines[-1])
        return history

    def _seed_file_paths(self, cand: Dict[str, Any]) -> List[str]:
        """
        取种子对应的本地文件路径清单。

        优先级：
        1. 按 hash 查 MoviePilot 下载文件记录（最可靠，与「仅文件」模式同源）
        2. 按「配置目录 + 种子名」推断，仅返回磁盘上确实存在过的路径

        均不做全盘遍历，避免在大媒体库上产生额外开销。
        """
        paths: List[str] = []
        hash_str = str(cand.get("hash") or "").strip()
        if hash_str and self._downloadhis is None:
            # 种子级模式下若未开启「删除转移记录」，oper 可能未初始化，
            # 这里按需补建，使刮削/记录清理可用
            try:
                self._downloadhis = DownloadHistoryOper()
            except Exception as err:
                logger.error("【保种空间守护】初始化下载历史操作器失败：%s", err)
        if hash_str and self._downloadhis:
            try:
                records = self._downloadhis.get_files_by_hash(hash_str) or []
                paths = [
                    str(getattr(r, "fullpath", "") or "").strip()
                    for r in records
                    if str(getattr(r, "fullpath", "") or "").strip()
                ]
            except Exception as err:
                logger.error("【保种空间守护】按 hash 查询文件记录失败：%s", err)
        if paths:
            return paths
        title = str(cand.get("title") or "").strip()
        if not title:
            return []
        guess: List[str] = []
        for base in self._active_dirs or self._target_dirs:
            candidate = os.path.join(base, title)
            if os.path.exists(candidate):
                guess.append(candidate)
        return guess

    def _collect_seed_candidates(self) -> List[Dict[str, Any]]:
        """
        收集目标目录下所有下载器的已完成种子候选。

        排除两类种子：**未完成**的（下载中/暂停/校验中），以及**内容路径不在
        监控目录内**的。内容落在「保护目录」内（或内容目录包含保护目录）的
        种子同样排除。排除数量会在汇总日志中列出，便于核对「下载器里有 N 个
        种子，为何只有 M 个进入候选」。

        :return: 候选列表，每项含 module/downloader/hash/title/added/size_gb
        """
        return self._collect_candidates(scope_only=True)

    def _collect_all_seed_candidates(self) -> List[Dict[str, Any]]:
        """
        收集**全部**已完成种子候选（**不判内容路径范围**），供空壳回收使用。

        与 ``_collect_seed_candidates`` 的**唯一差异**是取消范围过滤：

        - ``_collect_seed_candidates`` 会把 ``content_path`` 不在监控目录内的
          种子标为 ``out_of_scope`` 并丢弃；
        - 本方法**保留**它们。理由：**空壳越彻底越容易被范围过滤挡掉** ——
          空壳的典型形态就是「文件全没了、目录也没了」，此时 ``content_path``
          指向已不存在的路径，``_path_under_any`` 的前缀匹配必然失败。于是
          「一个种子越是变成空壳，越进不了空壳回收的候选」，最该回收的那批
          反而被拦在门外（实测：3 个空壳只回收 1 个）。

        其余行为与 ``_collect_seed_candidates`` **完全一致**：仍过滤未完成种子、
        仍复用 ``_parse_torrent`` 解析、仍受「目标下载器」配置约束。

        > 未完成种子（``progress < 0.999``）的文件被删光同样会形成空壳，但
        > 处理它涉及「暂停态可能被用户主动保留待续传」的语义分歧，**本版
        > 暂不覆盖**，留待后续评估。

        :return: 候选列表（结构同 ``_collect_seed_candidates``）
        """
        return self._collect_candidates(scope_only=False)

    def _collect_candidates(self, scope_only: bool) -> List[Dict[str, Any]]:
        """
        候选收集核心实现，由上面两个入口按 ``scope_only`` 择路调用。

        :param scope_only: True=只收监控目录内的种子（主链路）；
                           False=不过滤范围（空壳回收用）
        :return: 候选列表，每项含 module/downloader/hash/title/added/size_gb
        """
        candidates: List[Dict[str, Any]] = []
        counted = {
            "total": 0, "unfinished": 0, "out_of_scope": 0, "protected": 0,
        }
        # 本轮状态必须是实例级：类级可变默认字典会跨实例串状态
        if "_torrent_snapshot" not in self.__dict__:
            self._torrent_snapshot = {}
        if "_downloader_instances" not in self.__dict__:
            self._downloader_instances = {}
        if "_downloader_modules" not in self.__dict__:
            self._downloader_modules = {}
        try:
            services = DownloaderHelper().get_services()
        except Exception as err:
            logger.error("【保种空间守护】获取下载器失败：%s", err)
            return candidates
        for name, service in services.items():
            # 仅处理配置选定的目标下载器（空=全部）
            if self._downloaders and name not in self._downloaders:
                continue
            # DownloaderConf.type 是字符串；_parse_torrent 依赖 DownloaderType
            # 枚举做严格判定，必须先归一化
            dl_type = self._resolve_downloader_type(service.type)
            if dl_type not in (DownloaderType.Qbittorrent,
                               DownloaderType.Transmission):
                continue
            # instance 为具体客户端实例（负责枚举种子），
            # module 为下载器模块对象（负责后续删种）
            server = getattr(service, "instance", None)
            module = getattr(service, "module", None)
            if server is None or module is None:
                logger.error("【保种空间守护】下载器 %s 缺少可用实例或模块，跳过", name)
                continue
            # 记录实例与模块，供批量预取文件清单与批量删种复核复用
            self._downloader_instances[name] = server
            self._downloader_modules[name] = module
            self._downloader_types[name] = dl_type
            # 下载器返回的是「下载器侧路径」，与 MoviePilot 看到的本地路径可能
            # 不同（跨容器/挂载）。按宿主配置的路径映射先归一化，后续的物理
            # 复核与归属判断才有意义。
            conf = getattr(service, "config", None)
            mapping = getattr(conf, "path_mapping", None) if conf else None
            self._path_mappings[name] = list(mapping or [])
            try:
                ret = server.get_torrents()
            except Exception as err:
                logger.error("【保种空间守护】读取下载器 %s 种子列表失败：%s", name, err)
                continue
            items = ret[0] if isinstance(ret, tuple) else ret
            for item in items or []:
                counted["total"] += 1
                cand = self._parse_torrent(dl_type, item)
                if not cand:
                    # 未完成（下载中/暂停/校验）的种子一律排除。
                    # 两个入口在此**行为一致**——空壳回收暂不覆盖未完成种子。
                    counted["unfinished"] += 1
                    continue
                cand["path"] = self._map_return_path(cand["path"], mapping)
                cand["dl_dir"] = self._map_return_path(cand["dl_dir"], mapping)
                in_scope = bool(cand["path"]) and self._path_under_any(cand["path"])
                if not in_scope:
                    counted["out_of_scope"] += 1
                    # 主链路：范围外直接丢弃；空壳回收：保留（见上方方法说明）
                    if scope_only:
                        continue
                # 保护目录：内容本身在保护目录内、或内容目录包含保护目录，
                # 两种情形删掉种子都会连带删到受保护内容，一律跳过。
                # 放在范围判定之后：范围外的种子已按各自开关处理，互不干扰。
                if self._is_protected_seed(cand):
                    counted["protected"] += 1
                    logger.warning(
                        "【保种空间守护】种子 %s 的内容位于保护目录，已跳过：%s",
                        cand.get("title") or cand.get("hash") or "",
                        cand.get("path") or "",
                    )
                    continue
                cand["module"] = module
                cand["downloader"] = name
                candidates.append(cand)
                hash_str = str(cand.get("hash") or "")
                if hash_str:
                    self._torrent_snapshot.setdefault(hash_str, cand)
        # 汇总日志：说明「下载器里有多少 / 为何只剩这些候选」，
        # 避免用户看到「tr 有一千多个种子却只扫了几百个」时无从判断
        if scope_only:
            logger.info(
                "【保种空间守护】种子候选收集：下载器共 %d 个，"
                "未完成 %d 个，不在监控目录 %d 个，在保护目录 %d 个，"
                "纳入候选 %d 个",
                counted["total"], counted["unfinished"],
                counted["out_of_scope"], counted["protected"], len(candidates),
            )
        else:
            # 空壳回收口径：范围外种子被保留，日志要如实说明，避免用户
            # 误以为「不在监控目录的种子也被排除」而放弃排查
            logger.info(
                "【保种空间守护】种子候选收集（含监控目录外）：下载器共 %d 个，"
                "未完成 %d 个（仍排除），范围外 %d 个（本次保留），"
                "在保护目录 %d 个（仍排除），纳入候选 %d 个",
                counted["total"], counted["unfinished"],
                counted["out_of_scope"], counted["protected"], len(candidates),
            )
        return candidates

    @staticmethod
    def _pick_attr(item: Any, *names: str, default: Any = None) -> Any:
        """
        按候选属性名依次取值，兼容同一字段的不同命名风格。

        ``transmission_rpc`` 的 ``Torrent`` 对象暴露的是 **snake_case** 属性
        （``percent_done`` / ``download_dir`` / ``total_size``），而 MoviePilot
        在部分版本或包装层里会转成 **camelCase**（``percentDone`` / ``downloadDir``）。
        插件此前只按 camelCase 取，导致 Transmission 的种子全部因
        ``percentDone`` 缺失而被判为「未完成」丢弃——实测 1765 个种子全数解析失败，
        删种与空壳回收彻底失效。这里对两种命名都做兼容。

        :param item: 种子对象（对象或 dict）
        :param names: 候选属性名，按顺序取第一个「存在且非 None」的值
        :param default: 全部缺失时的返回值
        :return: 取到的值或 default
        """
        for name in names:
            if isinstance(item, dict):
                if name in item and item[name] is not None:
                    return item[name]
                continue
            value = getattr(item, name, None)
            if value is not None:
                return value
        return default

    def _parse_torrent(self, dl_type: DownloaderType,
                       item: Any) -> Optional[Dict[str, Any]]:
        """
        解析单个种子对象为统一候选结构。

        :param dl_type: 下载器类型
        :param item: 下载器返回的种子对象
        :return: 候选字典或 None（未完成/缺关键字段）
        """
        if dl_type == DownloaderType.Qbittorrent:
            # qBittorrent：TorrentDictionary，camelCase 之外的键名保持原样
            progress = float(self._pick_attr(item, "progress", default=0) or 0)
            if progress < 0.999:
                return None
            path = (
                self._pick_attr(item, "content_path", "contentPath", default="")
                or self._pick_attr(item, "save_path", "savePath", default="")
                or ""
            )
            # 保种起点优先取完成时间（completion_on），无则退化为添加时间
            added = int(
                self._pick_attr(item, "completion_on", "completionOn",
                                "added_on", "addedOn", default=0) or 0
            )
            return {
                "path": path,
                "hash": self._pick_attr(item, "hash", default=""),
                "title": self._pick_attr(item, "name", default="") or "",
                "added": added,
                "size_gb": round(
                    int(self._pick_attr(item, "size", "total_size",
                                        "totalSize", default=0) or 0)
                    / (1024 ** 3), 1
                ),
                # 种子文件清单（torrent_files）返回的是**相对路径**，
                # 需要一个基准目录才能拼成绝对路径做物理复核。
                # qB 的 save_path 即「保存目录」，语义正确。
                "dl_dir": str(
                    self._pick_attr(item, "save_path", "savePath",
                                    default="") or ""
                ).strip(),
            }
        # Transmission：Torrent 对象（snake_case）或 dict（camelCase）
        percent = float(
            self._pick_attr(item, "percent_done", "percentDone", default=0) or 0
        )
        if percent < 0.999:
            return None
        dl_dir = self._pick_attr(item, "download_dir", "downloadDir", default="") or ""
        name = self._pick_attr(item, "name", default="") or ""
        path = os.path.join(dl_dir, name) if dl_dir else ""
        # 保种起点优先取完成时间（done_date），无则退化为添加时间（addedDate）
        done = self._pick_attr(item, "done_date", "date_done", "doneDate",
                               "dateDone", default=None)
        added = 0
        if done is not None:
            try:
                added = int(done.timestamp())
            except (AttributeError, OSError, ValueError):
                added = 0
        if not added:
            added = int(
                self._pick_attr(item, "added_date", "addedDate", default=0) or 0
            )
        return {
            "path": path,
            "hash": self._pick_attr(item, "hash_string", "hashString",
                                    "id", default="") or "",
            "title": name,
            "added": added,
            "size_gb": round(
                int(self._pick_attr(item, "total_size", "totalSize", default=0) or 0)
                / (1024 ** 3), 1
            ),
            # 文件清单的相对路径基准（TR 即 download_dir）
            "dl_dir": str(dl_dir).strip(),
            # 站点删种：tracker 是否已明确公告该种子在站点上不存在。
            # 只取候选里已有的公告字段，不产生额外远程调用。
            "site_deleted": self._site_deleted_reason(
                self._raw_torrent_field(item, "error"),
                self._raw_torrent_field(item, "errorString"),
                [
                    self._tracker_announce_result(stat)
                    for stat in (
                        self._raw_torrent_field(item, "trackerStats") or []
                    )
                ],
            ),
        }

    # ============ 种子级连带清理（硬链接 + 辅种） ============

    @staticmethod
    def _content_key(cand: Dict[str, Any]) -> Tuple[str, str]:
        """
        计算种子的「内容身份」键，用于识别辅种。

        键为 (归一化内容路径, 归一化种子名)。**两者都必须相同**才视为同一
        内容的不同种子：

        - 同目录 + 同种子名 + 多 hash → **真辅种**（同一内容在不同站点各一条
          种子），文件已删则无做种意义，应连带删除
        - 同目录 + **不同**种子名 + 多 hash → **合集/多集各自成种**（如一部剧
          33 集各自一条种子共用一个目录），**绝不能**连带删除

        实测生产环境：真辅种 29 组（单组最多 19 个 hash），合集多集 121 组。
        仅凭路径判定会把后者全部误删，是本次改造最高危的点。

        :param cand: 种子候选
        :return: (normpath(path), title.casefold())
        """
        path = os.path.normpath(str(cand.get("path") or ""))
        title = str(cand.get("title") or "").strip().casefold()
        return path, title

    def _build_companion_map(self, cands: List[Dict[str, Any]]
                             ) -> Dict[Tuple[str, str], List[str]]:
        """
        构建「内容键 → hash 列表」映射，整轮复用。

        只纳入已被 ``_collect_seed_candidates`` 判定为「内容路径在监控目录内」
        的种子——即辅种连带同样受「只删监控目录内种子」的约束，范围外的同名
        种子不会被牵连。

        :param cands: 候选种子列表
        :return: {(path, title): [hash, ...]}
        """
        mapping: Dict[Tuple[str, str], List[str]] = {}
        for cand in cands:
            key = self._content_key(cand)
            h = str(cand.get("hash") or "")
            if not key[0] or not key[1] or not h:
                continue
            mapping.setdefault(key, []).append(h)
        return mapping

    def _seed_related_paths(self, cand: Dict[str, Any]) -> List[str]:
        """
        汇总某种子在配置目录内的全部可能路径（下载侧 + 媒体库侧）。

        与 ``_seed_file_paths`` 的区别：本方法**不过滤存在性**，且额外补充
        「按种子名在各配置目录下推断的路径」——下载目录与媒体库目录常常同名
        同结构，媒体库侧的硬链接正是落在这里。

        这三个来源缺一不可：
        1. DownloadFiles 记录 → 下载侧的权威清单（含各集文件的完整路径）
        2. 各配置目录 + 种子名 → 媒体库侧硬链接的落点
        3. 下载器报告的 content_path → 兜底（记录缺失/路径迁移时）

        :param cand: 种子候选
        :return: 去重后的路径列表（可能含尚不存在的路径，由调用方过滤）
        """
        paths: List[str] = []
        seen: set = set()

        def _add(p: str) -> None:
            p = os.path.normpath(str(p or "").strip())
            if p and p != "." and p not in seen:
                seen.add(p)
                paths.append(p)

        # ① DownloadFiles 记录：下载侧权威清单
        for p in self._seed_file_paths(cand):
            _add(p)
        # ② 各配置目录 + 种子名：媒体库侧硬链接的落点
        title = str(cand.get("title") or "").strip()
        if title:
            for base in (self._active_dirs or self._target_dirs):
                _add(os.path.join(base, title))
        # ③ 下载器报告的真实内容路径
        _add(str(cand.get("path") or ""))
        return paths

    @staticmethod
    def _inodes_of(paths: Iterable[str]) -> Set[Tuple[int, int]]:
        """
        取一批路径的 ``(st_dev, st_ino)`` 身份集合（仅普通文件）。

        用于建立「归属基准」：只把**确属某种子**的 inode 记入基准，后续
        删除时以基准为闸门，避免把同目录里其它资源的文件一并删掉。

        与 ``_build_inode_index`` 的 ``_record`` 语义一致（``lstat``、symlink
        不算普通文件、取不到即跳过），因此两者产出的 key 可直接比对。

        :param paths: 绝对路径列表
        :return: inode 身份集合（不存在的路径直接忽略）
        """
        out: Set[Tuple[int, int]] = set()
        for p in paths or []:
            if not p:
                continue
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                out.add((st.st_dev, st.st_ino))
        return out

    def _protected_inodes(self) -> Set[Tuple[int, int]]:
        """
        收集保护目录内普通文件的 inode 身份。

        只跳过「保护目录里的那一份」并不够：同一 inode 的其它硬链接一旦被删，
        受保护的那份仍在，空间不会释放，反而会命中「删了没释放」的兜底而
        停手告警。因此仅文件模式按整组跳过——同 inode 只要有一处落在保护
        目录内，整组都不删。

        :return: 保护目录内普通文件的 (st_dev, st_ino) 集合
        """
        keys: Set[Tuple[int, int]] = set()
        for base in self._protect_dirs:
            if not os.path.isdir(base):
                continue
            for root, dirs, fnames in os.walk(base):
                dirs[:] = [
                    d for d in dirs
                    if not d.startswith("@") and d != "#recycle"
                ]
                for fname in fnames:
                    try:
                        st = os.lstat(os.path.join(root, fname))
                    except OSError:
                        continue
                    if stat.S_ISREG(st.st_mode):
                        keys.add((st.st_dev, st.st_ino))
        return keys

    @staticmethod
    def _shared_content_dirs(
        cand: Dict[str, Any], candidates: List[Dict[str, Any]]
    ) -> List[str]:
        """
        找出「与其它种子共用」的内容目录，返回需要从索引中排除的根列表。

        为什么必须排除：``_build_inode_index`` 对**目录**是整目录 walk，
        凡 ``lstat`` 成功的普通文件都会被收录。若本种子的 ``content_path``
        同时承载别的种子（一个目录下多集各一个种子是实测存在的布局），
        整目录索引 + 无差别删除就会把**同目录其它种子的文件**（含其媒体库
        侧副本）一并 unlink → 直接红种 / H&R。此函数负责把这类目录识别
        出来并从索引范围中剔除，是「不误删」的主要防线。

        判据：存在**另一个**候选种子的 ``content_path`` 与本种子相同、
        或落在本种子内容目录之内 —— 满足即视为共用。

        :param cand: 本种子候选
        :param candidates: 同一轮的全量候选（用于交叉比对）
        :return: 需要排除的目录列表（无共用时为空）
        """
        own = os.path.normpath(str(cand.get("path") or ""))
        if not own:
            return []
        own_hash = str(cand.get("hash") or "")
        for other in candidates or []:
            if str(other.get("hash") or "") == own_hash:
                continue
            op = os.path.normpath(str(other.get("path") or ""))
            if not op:
                continue
            if op == own or op.startswith(own + os.sep):
                return [own]
        return []

    def _build_inode_index(self, paths: List[str]
                           ) -> Dict[Tuple[int, int], List[str]]:
        """
        对给定路径清单建立 inode 索引（不遍历全盘）。

        复用 ``_index_files`` 的 ``(st_dev, st_ino)`` 身份判定与 ``os.lstat``
        语义（symlink 不算普通文件），但作用域限定为「本次要删的种子涉及的
        路径」，避免在大媒体库上做全盘 walk。

        索引必须**在删种之前**建立：删种后下载器会删掉下载侧文件，届时再想
        枚举该 inode 的所有路径已不可能（下载侧路径消失，只剩媒体库侧孤证）。

        :param paths: 待索引的路径（文件或目录）
        :return: (st_dev, st_ino) -> 该 inode 在配置目录内的全部路径
        """
        index: Dict[Tuple[int, int], List[str]] = {}

        # 路径可能并不存在：_seed_related_paths 刻意「不过滤存在性」
        # （会补上「配置目录 + 种子名」这类推断路径，媒体库侧硬链接的
        # 落点常在此），缺失路径必须直接跳过而非抛异常——否则半残种子
        # （记录残留、路径已删）在删种前的建索引阶段就会崩，整轮清理中断。
        def _record(fpath: str) -> None:
            try:
                st = os.lstat(fpath)
            except OSError:
                return
            if not stat.S_ISREG(st.st_mode):
                return
            plist = index.setdefault((st.st_dev, st.st_ino), [])
            if fpath not in plist:
                plist.append(fpath)

        for p in paths:
            # 保护目录内的路径不建入索引：索引里的路径就是「允许删除」的清单，
            # 一旦落入受保护内容，后续删种后的硬链接清理会把它 unlink 掉。
            if not p or not self._path_under_any(p) or self._is_protected(p):
                continue
            if os.path.isdir(p):
                for root, dirs, fnames in os.walk(p):
                    # 与 _index_files 一致：跳过 DSM 系统目录与回收站
                    # 以及保护目录：不递归进去，其内部路径不会进入待删清单
                    dirs[:] = [
                        d for d in dirs
                        if not d.startswith("@") and d != "#recycle"
                        and not self._is_protected(os.path.join(root, d))
                    ]
                    for fname in fnames:
                        fpath = os.path.join(root, fname)
                        if self._is_protected(fpath):
                            continue
                        _record(fpath)
            else:
                _record(p)
        return index

    def _clean_hardlinks_for(
        self, ino_index: Dict[Tuple[int, int], List[str]], title: str = "",
        attr_inodes: Optional[Set[Tuple[int, int]]] = None,
        owned_roots: Optional[List[str]] = None,
    ) -> int:
        """
        删除给定 inode 索引中仍存在于磁盘的同 inode 路径（媒体库侧硬链接）。

        复用 ``_delete_one`` 的三层安全边界（词法校验 / inode 复核 / realpath
        校验），确保不会越出配置目录、不会误删已被重建的同名新文件。

        调用时机：**主种子删除之后**。此时下载侧路径已被下载器删除，索引中
        仍存在的基本就是媒体库侧的硬链接。

        ⚠️ **归属闸门（本版新增）**：``_build_inode_index`` 是按**目录** walk
        出来的索引 —— 目录里凡 ``lstat`` 成功的普通文件都会被收录，**并不
        校验文件是否属于本种子**。而一个目录下常同时存放多个不同种子的文件
        （实测某剧集目录下 19 个种子各管一集）。调用方（``_clean_by_seed``）
        已通过「排除与其它种子共用的内容目录」消除了主要越界来源；本闸门是
        第二道防线：``owned_roots`` 传入本次真正纳入索引的路径根（①下载侧
        记录 ∪ ②配置目录+种子名 ∪ ③内容路径），凡不在这些根之下、且无归属
        证据的 inode，一律不删并计数告警（**不做静默放过**）。

        :param ino_index: ``_build_inode_index`` 的返回值
        :param title: 种子名（仅用于日志）
        :param attr_inodes: 本种子自身文件的 inode 基准（可为 None）
        :param owned_roots: 本次纳入索引的路径根；为 None 时**不做闸门**
            （保持既有调用签名与既有语义，供单测直接调用）
        :return: 成功 unlink 的路径数
        """
        if not ino_index:
            return 0

        # ---- 归属判定：只删有证据属于本种子的 inode ----
        # 证据三选一（并集）：① 自身清单 inode；② 索引内「建索引时存在、
        # 现已消失」的路径所属 inode（第 ② 步下载器删掉的正是本种子文件）；
        # ③ 位于本次纳入索引的路径根之下。
        attributable: Set[Tuple[int, int]] = set(attr_inodes or ())
        for key, plist in ino_index.items():
            if key in attributable:
                continue
            if any(not os.path.exists(p) for p in plist):
                attributable.add(key)
                continue
            if owned_roots and any(
                self._path_under(p, root) for p in plist for root in owned_roots
            ):
                attributable.add(key)
        gate = owned_roots is not None
        if gate and not attributable:
            logger.warning(
                "【保种空间守护】种子 %s：取不到任何归属依据，为免误删同目录"
                "其它资源，本次跳过硬链接清理（媒体库侧可能残留，需人工确认）",
                title or "（未知）",
            )
            return 0

        # _delete_one 从该成员取「同 inode 的全部路径」
        self._ino_paths = ino_index
        removed = 0
        blocked = 0
        for key, plist in ino_index.items():
            if gate and key not in attributable:
                # 无归属证据：属同目录其它种子/无关文件，一律不删
                blocked += len(plist)
                continue
            for path in plist:
                if not os.path.exists(path):
                    # 下载侧已被下载器删除，属预期
                    continue
                removed += self._delete_one(path, key)
        if blocked:
            logger.warning(
                "【保种空间守护】种子 %s：跳过 %d 条无法归属本种子的路径"
                "（同目录其它资源），已删除 %d 条本种子路径",
                title or "（未知）", blocked, removed,
            )
        return removed

    # ============================ 仅文件清理 ============================

    def _index_files(self, patterns: List[str], recent_secs: float
                     ) -> Tuple[List[Tuple[float, str, int, Tuple[int, int]]],
                                Dict[Tuple[int, int], List[str]]]:
        """
        遍历所有配置目录，按 inode 建立文件索引。

        下载目录与媒体库目录中的同名文件常为同一 inode 的硬链接：删除单个路径
        （``os.remove``）只是减少一处目录项引用，inode 仍被其它链接引用，**空间
        不会释放**。因此这里以 ``(st_dev, st_ino)`` 为文件身份，把同一文件在所有
        配置目录内的全部路径收集起来，删除时一并处理。

        关键点：
        - 使用 ``os.lstat`` 而非 ``os.stat``：symlink 会被 ``lstat`` 标记为链接
          类型，从而被 ``S_ISREG`` 过滤掉；用 ``stat`` 会取到目标文件的 inode，
          导致把符号链接误认为硬链接而删除错误对象
        - ``st_size`` 每个 inode 只累计**一份**，避免同一文件两侧各计一次、
          预计释放量虚高约 100%
        - inode 去重判定在保护期过滤**之前**：同一 inode 两侧 mtime 必然相同，
          但若先过滤 mtime，一旦某侧被保护期拦截会出现去重失效
        - 除 protect_pattern 命中的文件外，**目录下所有文件均纳入候选**
          （含 nfo/图片/字幕等刮削产物）：统一由一条规则决定删除范围，
          不区分文件类型。需要保留的文件请写入「保护文件后缀」；
          该项留空时 ``patterns`` 为空列表，即**不做任何后缀保护**

        :param patterns: 保护文件后缀通配符列表；空列表 = 不做任何后缀保护
        :param recent_secs: 保护期秒数，最近修改的文件不纳入候选
        :return: (候选文件列表, inode→全部路径映射)
                 候选元素为 (mtime, 代表路径, 大小字节, inode 键)，按 mtime 升序
        """
        now = time.time()
        files: List[Tuple[float, str, int, Tuple[int, int]]] = []
        ino_paths: Dict[Tuple[int, int], List[str]] = {}
        seen_ino: set = set()
        # 保护目录内文件的 inode：同一物理文件的其它硬链接也必须整组跳过——
        # 只删一侧不会释放空间，反而会让「删除后空间未释放」的兜底误判停手。
        protected_inodes = self._protected_inodes()
        for target in (self._active_dirs or self._target_dirs):
            for root, dirs, fnames in os.walk(target):
                # 排除 DSM 系统目录（@eaDir/@tmp/@SynoFinder/@Recently-Snapshot 等）
                # 与回收站 #recycle，避免把 0 字节系统文件纳入清理候选
                # 以及保护目录：不递归进去、不纳入任何候选
                dirs[:] = [
                    d for d in dirs
                    if not d.startswith("@") and d != "#recycle"
                    and not self._is_protected(os.path.join(root, d))
                ]
                for fname in fnames:
                    if any(self._match_pattern(fname, pat) for pat in patterns):
                        continue
                    fpath = os.path.join(root, fname)
                    if self._is_protected(fpath):
                        continue
                    try:
                        # lstat：不跟随符号链接，symlink 会被下面的 S_ISREG 排除
                        st = os.lstat(fpath)
                    except OSError:
                        continue
                    if not stat.S_ISREG(st.st_mode):
                        # 跳过 symlink/目录/设备文件/fifo 等非普通文件
                        continue
                    key = (st.st_dev, st.st_ino)
                    # 先登记路径映射（不受保护期影响），确保双侧都能被识别到
                    paths = ino_paths.setdefault(key, [])
                    if fpath not in paths:
                        paths.append(fpath)
                    if key in seen_ino:
                        continue
                    if now - st.st_mtime < recent_secs:
                        continue
                    seen_ino.add(key)
                    files.append((st.st_mtime, fpath, st.st_size, key))
        if protected_inodes and files:
            kept = [item for item in files if item[3] not in protected_inodes]
            skipped = len(files) - len(kept)
            files = kept
            if skipped:
                logger.info(
                    "【保种空间守护】%d 个候选文件的 inode 同时存在于保护目录，"
                    "已整组跳过（删除其余硬链接不会释放空间）",
                    skipped,
                )
        files.sort(key=lambda x: x[0])
        return files, ino_paths

    def _delete_one(self, fpath: str, key: Tuple[int, int]) -> int:
        """
        删除同一 inode 在所有配置目录内的全部路径（硬链接两侧一并删除）。

        三层安全边界，任一不满足即跳过该路径：
        1. 词法校验：路径必须落在某个配置目录内
        2. inode 复核：``lstat`` 确认仍是普通文件且 inode 未变
           （防止遍历之后下载器重建了同名文件，删错新文件）
        3. realpath 校验：解析符号链接后仍须在配置目录内，杜绝链接逃逸

        :param fpath: 代表路径（仅在索引缺失时作为兜底）
        :param key: 文件身份 (st_dev, st_ino)
        :return: 成功 unlink 的路径数
        """
        removed = 0
        for path in self._ino_paths.get(key, [fpath]):
            # 边界⓪：保护目录内的路径一律不删。放在最前面，确保后续任何
            # 分支（含 inode 索引来自外部注入的调用）都无法绕过。
            if self._is_protected(path):
                logger.warning("【保种空间守护】跳过保护目录内的路径：%s", path)
                continue
            # 边界①：必须在配置目录内
            if not self._path_under_any(path):
                logger.warning("【保种空间守护】跳过配置目录外的路径：%s", path)
                continue
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                # 已不存在（可能被其它进程删除），视为已处理
                removed += 1
                continue
            except OSError as err:
                logger.warning("【保种空间守护】无法读取 %s：%s", path, err)
                continue
            # 边界②：仍是普通文件且 inode 未变
            if not stat.S_ISREG(st.st_mode):
                logger.warning("【保种空间守护】跳过非普通文件：%s", path)
                continue
            if (st.st_dev, st.st_ino) != key:
                logger.warning("【保种空间守护】inode 已变化，跳过（文件可能被重建）：%s", path)
                continue
            # 边界③：realpath 不得越界
            if not self._path_under_any(os.path.realpath(path)):
                logger.warning("【保种空间守护】realpath 越界，跳过：%s", path)
                continue
            try:
                os.unlink(path)
                removed += 1
                # 删除后清理可能遗留的空目录（保护配置目录本身）
                self._prune_empty_dirs(path)
            except OSError as err:
                logger.warning("【保种空间守护】删除文件 %s 失败：%s", path, err)
        return removed

    def _clean_by_file(self, free_bytes: int, dry_run: bool) -> Tuple[int, float, List[str]]:
        """
        仅文件清理：按文件修改时间从旧到新删除配置目录内文件，
        直到剩余空间恢复到阈值以上。

        下载目录与媒体库目录中的同名文件常为同一 inode 的硬链接：只删一侧空间
        不会释放。因此本方法按 ``(st_dev, st_ino)`` 识别硬链接并**两侧一并删除**，
        无需依赖「源文件联动清理」等插件。

        真实删除采用「按缺口预选 → 删除 → 等待释放 → 复核」的分轮策略：
        删除后轮询等待空间真正回收，再实测空间决定是否按新缺口补删下一轮。
        若空间几乎未释放（如仍有配置目录外的硬链接、或 Btrfs 快照占用），
        立即停止并告警，宁可空间不足也不过量删除。

        :param free_bytes: 当前剩余空间（字节）
        :param dry_run: 是否试运行
        :return: （处理数，预计/实际释放 GB，明细行）
        """
        patterns = [p.strip() for p in re.split(r"[,|，]", self._protect_pattern) if p.strip()]
        recent_secs = self._recent_skip_days * 86400
        files, ino_paths = self._index_files(patterns, recent_secs)
        self._ino_paths = ino_paths

        detail_lines: List[str] = []
        deleted = 0
        released_gb = 0.0
        # 本方法自身也保证统计存在（测试可能直接调用），不与 check_and_clean 重置冲突
        # 守卫必须判「本实例是否已有自己的字典」：类级默认字典本就含全部键，
        # 判键会出现恒假条件，直接把写入穿透到类属性、在实例间串状态。
        if "_clean_stats" not in self.__dict__:
            self._clean_stats = {
                "files": 0, "transfers": 0, "seeds": 0, "companions": 0,
                "orphans": 0, "dirs": 0, "stalled": False,
                "cancelled": False, "dry_run": dry_run,
            }
        self._clean_stats["dry_run"] = dry_run

        # 试运行：空间不会真正释放，用累计文件大小模拟释放量判断是否达标
        if dry_run:
            est_free = free_bytes / GIB
            for mtime, fpath, size, key in files:
                if self._cancelled():
                    break
                if est_free >= self._threshold_gb:
                    break
                mtime_text = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d")
                linked = ino_paths.get(key, [fpath])
                side_note = (
                    f"，含 {len(linked)} 条路径（硬链接，共占 {round(size / GIB, 1)}GB）"
                    if len(linked) > 1 else ""
                )
                detail_lines.append(
                    f"[试运行] 将删除：{fpath}（修改于 {mtime_text}，"
                    f"{round(size / GIB, 1)}GB{side_note}）"
                )
                logger.info("【保种空间守护】%s", detail_lines[-1])
                deleted += 1
                released_gb += size / GIB
                est_free += size / GIB
            self._clean_stats["files"] = deleted
            return deleted, round(released_gb, 1), detail_lines

        # 真实删除：分轮按缺口预选文件并删除，等待空间真正回收后复核，
        # 达标或候选耗尽即止；出现「删了也不释放」的硬信号则立即停止
        idx = 0
        stall = 0
        # 累计口径：整次清理的实测释放与名义删除（理由同种子级清理）
        free_base: Optional[int] = None
        cum_released = 0
        prev_cum_released = 0
        cum_deleted = 0.0
        # 本轮实际删除的文件路径，供删除结束后执行联动清理
        deleted_paths: List[str] = []
        prev_cum_deleted = 0
        while True:
            if self._cancelled():
                detail_lines.append("收到停止信号，本轮清理提前结束")
                self._clean_stats["cancelled"] = True
                break
            free_now = self._disk_free_bytes()
            free_now = free_bytes if free_now is None else free_now
            if free_base is None:
                free_base = free_now
                self._clean_stats["free_base_bytes"] = free_base
            if free_now >= self._threshold_gb * GIB:
                break
            # 本轮按缺口预选文件：从最旧开始累计名义大小达到缺口即止
            gap_bytes = max(GIB, self._threshold_gb * GIB - free_now)
            plan: List[Tuple[float, str, int, Tuple[int, int]]] = []
            planned_bytes = 0.0
            while idx < len(files):
                item = files[idx]
                idx += 1
                plan.append(item)
                planned_bytes += float(item[2])
                if planned_bytes >= gap_bytes:
                    break
            if not plan:
                # 候选耗尽仍未达标，结束
                break
            for mtime, fpath, size, key in plan:
                if self._cancelled():
                    detail_lines.append("收到停止信号，本轮清理提前结束")
                    self._clean_stats["cancelled"] = True
                    break
                removed = self._delete_one(fpath, key)
                if removed <= 0:
                    continue
                deleted += 1
                released_gb += size / GIB
                cum_deleted += float(size)
                # 记录代表路径（仅一次），供联动清理反查 hash / 转移记录 / 刮削
                if fpath not in deleted_paths:
                    deleted_paths.append(fpath)
                mtime_text = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d")
                linked = self._ino_paths.get(key, [fpath])
                side_note = (
                    f"，连同其余 {len(linked) - 1} 条路径一并删除"
                    if len(linked) > 1 else ""
                )
                detail_lines.append(
                    f"已删除文件：{fpath}（修改于 {mtime_text}{side_note}）"
                )
                logger.info("【保种空间守护】%s", detail_lines[-1])
            # 轮询等待空间释放（达标提前退出），再按累计口径复核
            # 等待时长取「本轮新增名义量」（理由同种子级清理）
            round_nominal = int(cum_deleted) - prev_cum_deleted
            wait_seconds = self._effective_wait_seconds(round_nominal)
            logger.info(
                "【保种空间守护】本轮已删除 %d 个文件，等待空间释放（最长 %d 秒）后复核…",
                len(plan), wait_seconds,
            )
            released_bytes = self._wait_for_release(free_now, round_nominal)
            # 用「等待前剩余 + 实测释放」推回最新剩余，避免再读一次磁盘：
            # 测试里的空间序列是定长的，多一次读取会越界（StopIteration）。
            cum_released = (free_now + released_bytes) - free_base
            # 取消发生在等待期间：不再做释放判定（此时的「没释放」只是
            # 等待被打断，不是硬信号），直接结束本轮。
            if self._cancelled():
                detail_lines.append("收到停止信号，本轮清理提前结束")
                self._clean_stats["cancelled"] = True
                break
            verdict = self._release_verdict(
                cum_released, int(cum_deleted), prev_cum_released, stall,
                round_nominal,
            )
            prev_cum_released = cum_released
            prev_cum_deleted = int(cum_deleted)
            stall = verdict["stall_rounds"]
            if verdict["stalled"]:
                logger.warning(
                    "【保种空间守护】空间回收慢于名义删除（累计名义 %.1fGB /"
                    " 实测 %.1fGB / 本轮新增 %.1fGB），继续观察",
                    cum_deleted / GIB, cum_released / GIB,
                    verdict["gain"] / GIB,
                )
            if verdict["stop"]:
                # 停手前宽限一轮（理由同种子级清理）：只等待、不再删文件。
                grace_gain = self._wait_for_release(
                    free_base + cum_released, round_nominal
                )
                if grace_gain > 0:
                    cum_released += grace_gain
                    logger.info(
                        "【保种空间守护】判定未达标，宽限一轮后复测：再回收 %.1fGB",
                        grace_gain / GIB,
                    )
                    verdict = self._release_verdict(
                        cum_released, int(cum_deleted), prev_cum_released,
                        verdict["stall_rounds"], round_nominal,
                    )
                    stall = verdict["stall_rounds"]
            if verdict["stop"]:
                warn = (
                    f"删除 {len(plan)} 个文件后空间未按预期释放"
                    f"（累计名义 {cum_deleted / GIB:.1f}GB，"
                    f"累计实测 {cum_released / GIB:.1f}GB，"
                    f"本轮新增 {verdict['gain'] / GIB:.1f}GB），"
                    f"可能存在快照引用，或该文件的其它硬链接不在配置目录内。"
                    f"已停止清理以避免过量删除，请检查「保种/清理目录」"
                    f"是否已包含与之互为硬链接的全部目录"
                )
                logger.warning("【保种空间守护】%s", warn)
                detail_lines.append(warn)
                self._clean_stats["stalled"] = True
                break
        # 删除流程结束后统一执行联动清理（转移记录 / 种子）
        if deleted_paths and self._linkage_enabled():
            stats = self._run_linkage_after_delete(deleted_paths, detail_lines, dry_run)
            self._clean_stats["transfers"] += stats["history"]
            self._clean_stats["seeds"] += stats["torrent"]
            logger.info(
                "【保种空间守护】联动清理完成：转移记录 %d 条，"
                "删除种子 %d 个，保留种子 %d 个",
                stats["history"], stats["torrent"], stats["torrent_kept"],
            )
        self._clean_stats["files"] = deleted
        self._clean_stats["released_actual_gb"] = round(
            max(0, cum_released) / GIB, 1
        )
        return deleted, round(released_gb, 1), detail_lines

    # ============================ 工具方法 ============================

    def _owner_dir_of(self, path: str) -> Optional[str]:
        """
        找出路径所属的配置目录（取最长匹配）。

        _parse_dirs 已剔除嵌套目录，因此正常情况下 owner 唯一；这里取最长匹配
        仅作防御，避免配置被绕过修改后出现歧义。

        :param path: 待判断路径
        :return: 所属配置目录，不属于任何配置目录时返回 None
        """
        owner: Optional[str] = None
        for target in (self._active_dirs or self._target_dirs):
            normalized = os.path.normpath(target)
            if path == normalized or path.startswith(normalized + os.sep):
                if owner is None or len(normalized) > len(owner):
                    owner = normalized
        return owner

    def _prune_empty_dirs(self, file_or_dir: str) -> None:
        """
        自底向上清理删除后遗留的空目录，直到所属配置目录为止。
        - 每层先清理 @eaDir 中「已无对应真实文件」的 DSM 索引残片：Synology 不会
          自动回收这些残片，会阻止父目录 rmdir，留下「仅剩 @eaDir」的空壳目录
        - 只删除空目录（os.rmdir 语义，非空目录会抛 OSError 自动停止）
        - 不删除配置目录本身
        - 目录已不存在（如下载器删除种子时已顺带清理）则继续向上

        :param file_or_dir: 被删除的文件或目录路径，从它所在层开始向上清理
        """
        start = os.path.normpath(
            file_or_dir if os.path.isdir(file_or_dir) else os.path.dirname(file_or_dir) or ""
        )
        owner = self._owner_dir_of(start)
        if not owner:
            # 不属于任何配置目录，不动它
            return
        if self._is_protected(start):
            # 保护目录及其内部不允许被改动：既不清理索引残片，也不尝试 rmdir
            return
        current = start
        while current and current != owner and current.startswith(owner + os.sep):
            if self._is_protected(current):
                # 向上收尾遇到保护目录即停：删除它会违背用户显式保留的要求
                break
            # 先清 DSM 索引残片，否则仅剩 @eaDir 的目录永远无法 rmdir
            self._purge_syno_index(current)
            try:
                os.rmdir(current)
            except FileNotFoundError:
                # 目录已被其他进程删除，继续向上清理父级
                pass
            except OSError:
                # 目录仍有内容（未删除文件或不可清理的残片），停止向上清理
                break
            current = os.path.dirname(current)
        # 配置目录本身不删除，但其内部的索引残片同样会长期堆积，需一并清理
        # 同一轮里每删一个文件都会走到这里，@eaDir 的 listdir 不必重复做；
        # 每个配置目录每轮只清一次。
        purged = self.__dict__.setdefault("_syno_purged_roots", set())
        if owner not in purged:
            purged.add(owner)
            self._purge_syno_index(owner)

    # ---------------------- 监控目录空壳扫描 ----------------------

    def _sweep_empty_dirs(self, dry_run: bool) -> Dict[str, Any]:
        """
        扫描监控目录，清理「除 DSM 索引残片外已无任何内容」的空壳目录。

        与 ``_prune_empty_dirs`` 的分工：

        - ``_prune_empty_dirs`` 只在插件自己删文件 / 删种之后沿该路径向上收尾；
        - 本方法每轮独立巡检，专门处理「文件早已被下载器或人工删掉、只剩
          @eaDir 残片」的目录——这类目录没有任何触发点，旧逻辑永远扫不到。

        只删除目录与可安全识别的 DSM 索引残片，不删除任何真实文件：
        目录内只要还有任一真实文件、符号链接或无法识别的元数据，
        整棵子树都会被保留（见 ``_sweep_dir_tree``）。

        :param dry_run: 是否试运行（只统计与记录，不做任何删除）
        :return: 统计字典（dirs：清理的目录数 / checked：检查的目录数 / _lines：明细行）
        """
        stats: Dict[str, Any] = {"dirs": 0, "checked": 0, "_lines": []}
        if not self._empty_dir_sweep:
            return stats
        existing_protect = [d for d in self._protect_dirs if os.path.isdir(d)]
        if existing_protect:
            logger.info(
                "【保种空间守护】空壳目录扫描：%d 个保护目录不参与扫描（永不清除）",
                len(existing_protect),
            )
        for root in (self._active_dirs or self._target_dirs):
            if not root or not os.path.isdir(root) or self._is_protected(root):
                continue
            try:
                self._sweep_dir_tree(os.path.normpath(root), dry_run, stats, 0)
            except OSError as err:
                # 单个根目录读不了不应影响其它目录，记一条告警继续
                logger.warning("【保种空间守护】空壳目录扫描失败（%s）：%s", root, err)
        if stats["dirs"] or stats["checked"]:
            logger.info(
                "【保种空间守护】空壳目录扫描完成：检查 %d 个目录，%s %d 个",
                stats["checked"],
                "预计清理" if dry_run else "清理",
                stats["dirs"],
            )
        return stats

    def _sweep_dir_tree(self, dir_path: str, dry_run: bool,
                        stats: Dict[str, Any], depth: int) -> bool:
        """
        自底向上检查并清理一棵目录树，返回该目录清理后是否已无真实内容。

        判定从严：任一真实文件、符号链接、无法识别的元数据、读取失败或
        超出递归深度上限，都会让整棵子树被判定为「有内容」而保留。

        :param dir_path: 当前目录路径
        :param dry_run: 是否试运行（只统计，不删除）
        :param stats: 统计字典（原地累加）
        :param depth: 相对监控根目录的深度（0 表示配置目录本身）
        :return: 该目录在清理后是否已无任何真实内容
        """
        if depth > EMPTY_SWEEP_MAX_DEPTH:
            # 深度异常时保守判「有内容」，绝不因扫不完而误删
            return False
        try:
            with os.scandir(dir_path) as iterator:
                entries = list(iterator)
        except OSError:
            return False
        stats["checked"] += 1
        empty = True
        for entry in entries:
            if entry.name == self._SYNO_META_DIR:
                # DSM 索引目录不算内容，但其内部残留是否可清由后续判定把关
                continue
            try:
                if entry.is_symlink():
                    # 符号链接一律视为内容：不跟随、不删除
                    empty = False
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if self._is_protected(entry.path):
                        # 保护目录及其内容不参与空壳判定：视为「有内容」，
                        # 连它的父目录也不会被当成空壳删掉
                        empty = False
                        continue
                    if not self._sweep_dir_tree(entry.path, dry_run, stats, depth + 1):
                        empty = False
                    continue
            except OSError:
                empty = False
                continue
            if not self._is_syno_meta_file(entry.name):
                empty = False
        if not empty:
            return False
        if depth == 0:
            # 配置目录本身永不删除，即使它是空的
            return True
        if not self._syno_index_only(dir_path):
            # @eaDir 内还有不可安全识别的条目（可能是用户数据）→ 保留
            return False
        if dry_run:
            stats["dirs"] += 1
            line = f"[试运行] 将删除空壳目录（已无真实文件）：{dir_path}"
            stats["_lines"].append(line)
            logger.info("【保种空间守护】%s", line)
            return True
        self._purge_syno_index(dir_path)
        try:
            os.rmdir(dir_path)
        except OSError as err:
            # 目录在扫描后被其它进程写入 / 权限不足：保留并记录，不强行删除
            logger.warning("【保种空间守护】删除空壳目录失败 %s：%s", dir_path, err)
            return False
        stats["dirs"] += 1
        line = f"已删除空壳目录（已无真实文件）：{dir_path}"
        stats["_lines"].append(line)
        logger.info("【保种空间守护】%s", line)
        return True

    def _syno_index_only(self, dir_path: str) -> bool:
        """
        只读判断目录的 @eaDir 内是否只剩可安全清理的 DSM 索引残片。

        :param dir_path: 待判断目录（真实内容已由调用方判定为无）
        :return: @eaDir 不存在或其中条目全为 DSM 索引残片时为 True
        """
        ea_dir = os.path.join(dir_path, self._SYNO_META_DIR)
        if not os.path.isdir(ea_dir):
            return True
        try:
            entries = os.listdir(ea_dir)
        except OSError:
            return False
        for entry in entries:
            if entry == self._SYNO_META_DIR:
                continue
            if os.path.exists(os.path.join(dir_path, entry)):
                # 对应真实文件仍在 → 不属于空壳
                return False
            if not self._is_syno_meta_tree(os.path.join(ea_dir, entry)):
                return False
        return True

    # ---------------------- DSM 索引残片清理 ----------------------

    def _purge_syno_index(self, dir_path: str) -> int:
        """
        清理目录内 @eaDir 中已失去对应真实文件的 DSM 媒体索引残片。

        Synology 会为媒体文件在 @eaDir 下创建「同名子目录 + SYNOINDEX_MEDIA_INFO」，
        且不随原文件删除自动回收，会导致父目录长期非空、无法 rmdir。

        :param dir_path: 待清理目录
        :return: 清理的条目数
        """
        if not dir_path:
            return 0
        ea_dir = os.path.join(dir_path, self._SYNO_META_DIR)
        if not os.path.isdir(ea_dir):
            return 0
        try:
            entries = os.listdir(ea_dir)
        except OSError:
            return 0
        removed = 0
        for entry in entries:
            if entry == self._SYNO_META_DIR:
                continue
            # 真实文件仍在 → 保留其索引，避免误删仍在保种内容的元数据
            if os.path.exists(os.path.join(dir_path, entry)):
                continue
            entry_path = os.path.join(ea_dir, entry)
            if not self._is_syno_meta_tree(entry_path):
                logger.debug("【保种空间守护】跳过非 DSM 索引残片：%s", entry_path)
                continue
            try:
                if os.path.isdir(entry_path) and not os.path.islink(entry_path):
                    shutil.rmtree(entry_path)
                else:
                    os.remove(entry_path)
                removed += 1
            except OSError as err:
                logger.warning("【保种空间守护】清理 DSM 索引残片 %s 失败：%s", entry_path, err)
        # 索引目录已空则一并删除，父目录才能继续向上清理
        try:
            if os.path.isdir(ea_dir) and not os.listdir(ea_dir):
                os.rmdir(ea_dir)
        except OSError as err:
            # 静默吞错会让「目录明明已空却删不掉」无从追查；这里只影响清理
            # 彻底性（父目录会因残留而保留），不影响任何数据安全。
            logger.warning("【保种空间守护】清理空的 @eaDir 目录失败：%s", err)
        if removed:
            logger.info("【保种空间守护】已清理 %d 项 DSM 索引残片：%s", removed, ea_dir)
        return removed

    def _is_syno_meta_tree(self, path: str) -> bool:
        """
        判断路径是否为 DSM 自动生成的媒体索引残片（内部只含 SYNOINDEX 等元数据文件）。

        只认可白名单内的元数据文件，任一无关键都会让整个条目被保留，
        避免误删 @eaDir 下可能存在的用户数据。

        :param path: 待判断路径
        :return: 是否可安全删除
        """
        if os.path.isdir(path) and not os.path.islink(path):
            for _root, _dirs, fnames in os.walk(path):
                for fname in fnames:
                    if not self._is_syno_meta_file(fname):
                        return False
            return True
        return self._is_syno_meta_file(os.path.basename(path))

    def _is_syno_meta_file(self, name: str) -> bool:
        """
        判断文件名是否为 DSM 媒体索引元数据文件。

        :param name: 文件名
        :return: 是否为 DSM 索引文件
        """
        if not name:
            return False
        if name in self._SYNO_META_FILES:
            return True
        upper = name.upper()
        return any(upper.startswith(prefix) for prefix in self._SYNO_META_FILE_PREFIXES)

    @staticmethod
    def _path_under(path: str, target_dir: str) -> bool:
        """
        判断路径是否位于目标目录下。

        :param path: 待判断路径
        :param target_dir: 目标目录
        :return: 是否在其下
        """
        if not path:
            return False
        norm = os.path.normpath(path).replace("\\", "/")
        target = os.path.normpath(target_dir).replace("\\", "/")
        return norm == target or norm.startswith(target + "/")

    def _path_under_any(self, path: str, dirs: Optional[List[str]] = None) -> bool:
        """
        判断路径是否位于任一配置目录下（安全边界校验用）。

        :param path: 待判断路径
        :param dirs: 目录列表，默认取当前生效目录
        :return: 是否在任一目录下
        """
        targets = self._active_dirs or dirs or self._target_dirs
        return any(self._path_under(path, d) for d in targets)

    @staticmethod
    def _parse_dirs(raw: Any) -> List[str]:
        """
        解析多行目录配置为规范化路径列表。

        处理内容：跳过空行与 ``#`` 注释行、normpath 规范化、去重、
        剔除嵌套目录（父目录已覆盖子目录时丢弃子目录，避免重复遍历与
        空目录清理时的归属歧义）。

        :param raw: 多行文本（每行一个路径），也兼容单个路径字符串
        :return: 规范化后的目录列表
        """
        seen, dirs = set(), []
        for line in str(raw or "").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            path = os.path.normpath(line)
            if path not in seen:
                seen.add(path)
                dirs.append(path)
        # 剔除嵌套：/a 与 /a/b 同时存在时丢弃 /a/b
        return [
            d for d in dirs
            if not any(d != other and d.startswith(other + os.sep) for other in dirs)
        ]

    @staticmethod
    def _match_pattern(fname: str, pattern: str) -> bool:
        """
        使用 fnmatch 匹配文件名模式。

        :param fname: 文件名
        :param pattern: 通配符模式
        :return: 是否匹配
        """
        import fnmatch
        return fnmatch.fnmatch(fname, pattern)

    def _default_config(self) -> Dict[str, Any]:
        """返回默认配置。"""
        return {
            "enabled": False,
            "mode": "seed",
            "target_dirs": "/volume1/video/下载",
            # 兼容字段：旧版单目录配置，升级后由 init_plugin 自动迁移至 target_dirs
            "target_dir": "",
            # 保护目录：留空 = 不做目录级保护（每行一个绝对路径）
            "protect_dirs": "",
            "volume_path": "/volume1",
            "threshold_gb": 500,
            "recent_skip_days": 1,
            "cron": "0 */6 * * *",
            "sync_wait_seconds": 90,
            # 新装默认模板：预填一组推荐后缀。该值仅作安装时的初始配置，
            # 用户清空后即为「不保护任何文件」，不会再被 init_plugin 回落。
            "protect_pattern": DEFAULT_PROTECT_PATTERN,
            # 「恢复默认保护后缀」开关：保存时生效并自动复位（App 端替代 JS 按钮）
            "restore_protect_pattern": False,
            "dry_run": False,
            "notify": True,
            "delete_torrents": False,
            "delete_history": False,
            "companion_cleanup": True,
            "companion_protect": True,
            "orphan_cleanup": False,
            "orphan_seed_scope": False,
            # 站点删种回收：新装默认开启（只摘种子、不删文件）
            "reap_site_deleted": True,
            # 空壳判定单轮预算（秒）：新装默认 300
            "orphan_scan_budget": ORPHAN_SCAN_BUDGET_SECONDS,
            # 空壳目录扫描：新装默认开启（只删空目录，不碰真实文件）
            "empty_dir_sweep": True,
            "downloaders": [],
            "manual_action": "",
        }
