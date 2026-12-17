#!/usr/bin/env python3
"""
综艺正片守卫（VarietyGuard）MoviePilot 插件。

整理综艺整季包时，按关键词只保留正片、静默跳过非正片（先导 / 纯享 / 花絮 / 加更 / 预告等）。

为什么需要它
------------
综艺整季包常把「正片」与衍生内容放在同一个包里，且**共用同一集号**
（例如先导片与正片都叫 E01）。整理链只认集号，结果就是非正片顶掉正片，
或两个文件争同一个目标名。

为什么不用另外两条路（2026-10-08 在本机取证）
------------------------------------------
1. 系统设置「转移屏蔽词」``TransferExcludeWords``：全局按**完整文件路径**做正则匹配
   （``app/chain/transfer/history.py::_is_blocked_by_exclude_words``），
   无法按媒体类型限定 → 会误伤剧集、电影里同名的「花絮 / 预告」文件。
2. ``transfer.intercept`` 事件的 ``cancel``：宿主把它当**整理失败**
   （``app/chain/transfer/settlement.py`` 写失败历史 + 无条件发送失败通知），
   在开启「文件整理失败智能接管」的实例上会触发接管重试循环。

因此本插件走**候选阶段过滤**：包装 ``TransferWorkflowOwner._build_transfer_tasks``，
在建整理任务之前，把命中的非正片从 ``file_items`` 里摘掉。
被摘掉的文件不生成任务 → 不进片库、不写整理历史、不进失败重试；
同一批次（同一种子）的命中会汇总成**一条**通知，而不是逐文件刷屏。

这条接缝是宿主内部方法，升级后可能改名。因此保留**回落路径**：候选接缝不可用时
自动改挂 ``TransHandler.plan_transfer``（v1.1.0 的做法）——过滤仍然生效，但被跳过
的文件会被宿主记成整理失败、各留一条失败历史。降级与完全失效都会推一条一次性告警，
不会静默失效。

安全边界
--------
- **只在配置的媒体范围内生效**（默认：媒体类型=电视剧 且 分类含「综艺」），
  范围外的整理一律原样返回 → 不影响其它媒体类型。
- **只做只读判定**：不移动、不删除、不重命名任何源文件 → 不影响做种。
- **失败即放行**（fail-open）：补丁失配、正则非法、内部异常都只记日志并返回宿主
  的原始候选，绝不阻断正常整理。
- 支持**试运行**：只记录「本应跳过」的文件，不真正过滤，便于先观察再启用。
- **两档词表**（v1.1.0）：只有「衍生内容专用词」命中就跳过；会出现在正片标题或环节名里的
  歧义词（巅峰 / 盛典 / Live / Battle 等）要再确认「文件名不带集号或播出日期」才跳过，
  避免把整集正片当成衍生内容丢掉。
- **批次全跳过必留痕**：一个批次里一个正片都没保留时，仍强制发一条通知、单独计数
  并在详情页标红，避免「片库悄悄缺内容」无人察觉；措辞只描述本批次事实，不夸大成整季结论。
- **失效不静默**：候选接缝不可用时回落到整理计划过滤并告警；两条接缝都不可用时
  只记状态并告警，绝不阻断整理。
- **可选词表同步**（配置 ``sync_rule_id``）：插件在加载与保存配置时把生效词表写入指定的
  自定义过滤规则 —— 强词始终同步；歧义词随「歧义词遇集号保留」开关决定是否同步
  （开关关闭时同步，开启时不同步并清掉上次同步的歧义词，因为规则层无法表达「带集号保留」）。
  新增与删减都同步、即时生效、不额外消耗模型额度；用户手工加进该规则的条目会被保留，
  覆盖前的原文另存快照；留空即关闭；目标规则不存在或词表异常时只记日志、绝不改动规则。
"""

import dataclasses
import re
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

from fastapi import Request

from app.plugins import _PluginBase
from app.runtime.log import logger
from app.schemas.types import EventType, MessageType
from app.sdk.events import Event, eventmanager
from app.sdk.notification import (
    NotificationBlock,
    NotificationContent,
    NotificationField,
    PluginNotificationSample,
    PluginNotificationType,
)

# 可选能力（词表同步）的宿主依赖：缺失时仅关闭该能力，不影响过滤主链。
try:  # pragma: no cover - 宿主版本差异分支
    from app.application.configuration import get_configured_system_config
    from app.application.rules import RuleHelper
    from app.schemas.types import SystemConfigKey
except Exception:  # noqa: BLE001 - 兼容不提供该应用服务的宿主
    get_configured_system_config = None  # type: ignore[assignment]
    RuleHelper = None  # type: ignore[assignment]
    SystemConfigKey = None  # type: ignore[assignment]

try:  # pragma: no cover - 宿主版本差异分支
    from app.sdk.scheduler import add_plugin_once_job
except Exception:  # noqa: BLE001 - 兼容不提供该调度门面的宿主
    add_plugin_once_job = None  # type: ignore[assignment]

from .version import VERSION


def _text_content(title: str, text: str) -> NotificationContent:
    """
    把逐行纯文本通知整理为结构化内容。

    :param title: 通知标题
    :param text: 通知纯文本正文
    :return: 结构化通知内容
    """
    blocks = [
        NotificationBlock(text=line)
        for line in str(text or "").splitlines()
        if line.strip()
    ]
    return NotificationContent(title=title, blocks=blocks)


# ============================ 默认配置 ============================

# 默认的非正片关键词分两档（v1.1.0 起）：
#   - 「强词」命中即跳过：本身只出现在衍生 / 加更 / 直播类命名里；
#   - 「歧义词」要再确认「文件名不带集号或播出日期」才跳过：它们同样会出现在正片标题
#     或环节名里（实测 `…S04E01.巅峰对决.Battle…`、`我们的歌.第3期.Live…` 都是正片）。
# ⚠️ 词边界是必需的：实测本机下载目录里有 70 个文件名含发行组名 MAXPLUS
#    （如 `...60Fps.MAXPLUS.H265...`），裸写 Plus 会把正片一起误伤（2026-10-08 实测）。
# 词表来源：用户 2026-10-08 提供的 RULE4「排除综艺非正片」词表，去重后并入。
#   v1.0.4 起 51 项：+ Extra / EX / 尝鲜篇 / 森林体验篇
#   v1.0.5 起 60 项：+ 超前 / 尊享版 / 陪看 / 直拍 / 探班 / 直播 / Live / Pilot / Fancam
#   v1.0.7 起 61 项：并入 Before，把词表口径对齐用户线上配置（中文 35 + 英文/数字 26）
#   v1.1.0：拆成强词 40 项 + 歧义词 21 项；E00 / EP00 改成只匹配「集号全零」的正则，
#     不再命中 S04E0012 / S01E0050 这类四位集号（v1.0.x 的无边界写法会整季误杀）。
_RAW_DEFAULT_EXCLUDE: Tuple[str, ...] = (
    # —— 中文强词（无需边界）——
    "纯享",
    "花絮",
    "预告",
    "会员版",
    "加更",
    "抢先",
    "先导",
    "衍生",
    "速看",
    "特别篇",
    "特辑",
    "彩蛋",
    "未播",
    "尝鲜篇",
    "森林体验篇",
    "超前",
    "尊享版",
    "陪看",
    "直拍",
    "探班",
    "直播",
    "母带",
    # —— 英文强词（自动加词边界）——
    "Pure",
    "Plus",
    "Teaser",
    "Preview",
    "Behind",
    "Making",
    "Detective Club",
    "Rapid Case",
    "Extra",
    "EX",
    "SP",
    "Pilot",
    "Fancam",
    "Prologue",
    "Epilogue",
    "Reaction",
    "Before",
    "Tape",
)

# 歧义词：命中后还要确认文件名不带集号 / 播出日期证据，否则按正片保留。
_RAW_DEFAULT_AMBIGUOUS: Tuple[str, ...] = (
    # —— 中文歧义词 ——
    "学院",
    "互动",
    "采访",
    "幕后",
    "见面会",
    "发布会",
    "巅峰",
    "盛典",
    "颁奖",
    "群访",
    "晋级",
    "突围",
    "直击",
    "独家",
    # —— 英文歧义词 ——
    "Dinner",
    "Club",
    "Battle",
    "Round",
    "Cut",
    "Start",
    "Live",
)

# 「零集号」标记：E0 / E00 / E000、EP0 / EP00 才算特辑；S04E0012、S01E0050 这类
# 四位集号不再命中（v1.0.x 的无边界 E00 会把整季正片判成非正片，2026-10 审计发现）。
_ZERO_EPISODE_PATTERNS: Tuple[str, ...] = (
    r"(?<![A-Za-z])EP0+(?![0-9])",
    r"(?<![A-Za-z])E0+(?![0-9])",
)

# 旧配置 / 词表里的字面量 E00、EP00 → 新的零集号正则（加载时自动迁移）。
_LEGACY_ZERO_EPISODE: Dict[str, str] = {
    "e00": _ZERO_EPISODE_PATTERNS[1],
    "ep00": _ZERO_EPISODE_PATTERNS[0],
}


def _wrap_boundary(keyword: str) -> str:
    """给纯 ASCII 关键词加词边界，避免命中 MAXPLUS / StartUp 这类"含词串"。

    - 中文（或含中文）关键词原样返回；
    - 多词短语允许 `.` `_` `-` 空格 作为词间分隔（如 `Rapid Case` 也能命中 `Rapid.Case`）；
    - 大小写不敏感由匹配处的 re.IGNORECASE 保证（与 Plus 一致）。
    """
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]*", keyword or ""):
        return keyword
    parts = [re.escape(part) for part in re.split(r"[ ._-]+", keyword) if part]
    body = r"[ ._-]*".join(parts)
    return rf"(?<![A-Za-z]){body}(?![A-Za-z])"


def _canonical_keyword(keyword: str) -> str:
    """把词条归一化成可比较的形式（去掉词边界包装、统一分隔与大小写）。

    用于「同一词写在强词还是歧义词里」「旧配置与内置默认是否是同一个词」的判定。
    """
    text = str(keyword or "").strip()
    text = text.replace("(?<![A-Za-z])", "").replace("(?![A-Za-z])", "")
    text = text.replace("[ ._-]*", " ")
    return re.sub(r"\s+", " ", text).strip().casefold()


def _dedupe(values: Iterable[str]) -> List[str]:
    """按归一化形式去重，保留首次出现的原始写法与顺序。"""
    seen: set = set()
    result: List[str] = []
    for value in values:
        canon = _canonical_keyword(value)
        if not canon or canon in seen:
            continue
        seen.add(canon)
        result.append(value)
    return result


# 生效的默认词表（ASCII 关键词已带词边界；零集号标记是正则，原样保留）
DEFAULT_EXCLUDE_KEYWORDS: Tuple[str, ...] = tuple(
    _wrap_boundary(word) for word in _RAW_DEFAULT_EXCLUDE
) + _ZERO_EPISODE_PATTERNS

# 生效的默认歧义词表
DEFAULT_AMBIGUOUS_KEYWORDS: Tuple[str, ...] = tuple(
    _wrap_boundary(word) for word in _RAW_DEFAULT_AMBIGUOUS
)

# 内置词表的归一化集合：词表同步时用来判定「这条是插件自己的词，可以随插件删除」
_BUILTIN_KEYWORD_CANONICAL: frozenset = frozenset(
    _canonical_keyword(word)
    for word in DEFAULT_EXCLUDE_KEYWORDS + DEFAULT_AMBIGUOUS_KEYWORDS
)

# 「像一整集」的证据：标准季集号、第 N 期、播出日期、单独 E/EP 编号、区间集号。
# 歧义词命中时用它区分「正片标题里恰好有这个字」与「这是衍生内容」。
_EPISODE_EVIDENCE_PATTERNS: Tuple[str, ...] = (
    r"[Ss]\d{1,2}[\s._-]*[Ee][Pp]?\d{1,4}",
    r"第\s*\d{1,4}\s*[期集话]",
    r"(?<![0-9])(?:19|20)\d{2}[\s._-]?(?:0[1-9]|1[0-2])[\s._-]?"
    r"(?:0[1-9]|[12]\d|3[01])(?![0-9])",
    r"(?:^|[^A-Za-z])(?:EP|E)\d{1,4}(?![0-9])",
    r"(?:^|[^0-9])\d{1,3}\s*[-~至]\s*\d{1,3}\s*期",
)
_EPISODE_EVIDENCE = tuple(
    re.compile(pattern, re.IGNORECASE) for pattern in _EPISODE_EVIDENCE_PATTERNS
)

# 判定结果（内部动作）
ACTION_ALLOW = "allow"
ACTION_SKIP = "skip"
ACTION_KEEP = "keep"
ACTION_KEEP_NUMBERED = "numbered"

# 默认的正片白名单：命中即保留，优先于排除词（用于「正片花絮」这类混合文件名）。
DEFAULT_ALLOW_KEYWORDS: Tuple[str, ...] = (
    "正片",
)

# 默认作用域：只在「电视剧 + 分类含综艺」时生效
DEFAULT_SCOPE_MEDIA_TYPES: str = "电视剧"
DEFAULT_SCOPE_CATEGORIES: str = "综艺"

# 插件数据键
DATA_KEY_STATS = "stats"
DATA_KEY_RECORDS = "records"
DATA_KEY_RULE_SYNC = "rule_sync"
DATA_KEY_RULE_HISTORY = "rule_history"
DATA_KEY_RESTORE_PENDING = "restore_pending"
DATA_KEY_NOTIFIED_FILES = "notified_files"

# 词表同步（可选能力）：一次性任务 ID 与写入前的安全闸区间
RULE_SYNC_JOB_ID = "sync_rule_keywords"
RULE_SYNC_MIN_ITEMS = 10
RULE_SYNC_MAX_ITEMS = 200
RULE_SYNC_MAX_TOTAL_ITEMS = 300
# 规则原文快照保留份数（覆盖前留底，便于手工回滚）
RULE_SNAPSHOT_KEEP = 5

# 「恢复默认关键词」两阶段确认：待确认状态的存活时长（秒），过期即自动作废。
RESTORE_PENDING_TTL_SECONDS = 600

# 补丁安装失败时的提示（供详情页显示）
PATCH_STATE_OK = "installed"
PATCH_STATE_FAILED = "failed"
PATCH_STATE_FOREIGN = "foreign"

# 补丁层的身份标记：卸载时只摘自己这一层，不碰其它插件的包装
PATCH_TAG = "__varietyguard_layer__"
PATCH_ORIGINAL_ATTR = "__varietyguard_original__"
PATCH_TAG_NAME = "varietyguard"
PATCH_MAX_LAYERS = 5

# 主接缝：宿主逐文件建任务前冻结的候选清单入口（媒体信息与整批候选都在这里可见）
PATCH_TARGET_CANDIDATES = "_build_transfer_tasks"
# 备选接缝：v1.1.0 使用的整理计划入口。主接缝改名时回落到这里——过滤仍然有效，
# 但被跳过的文件会被宿主记成「整理失败」，各留一条失败历史。
PATCH_TARGET_PLAN = "plan_transfer"

# 当前生效的接缝（详情页与告警文案据此区分）
PATCH_MODE_CANDIDATES = "candidates"
PATCH_MODE_PLAN = "plan"

# 补丁告警状态：同一原因只提醒一次，恢复主接缝后清除
DATA_KEY_PATCH_ALERT = "patch_alert"

# 跳过通知按「批次」汇总：最后一条命中后再等这么久才发，避免逐文件刷屏
BATCH_NOTIFY_DEBOUNCE_SECONDS = 120
# 汇总最长等待：包太大时也不无限延后
BATCH_NOTIFY_MAX_HOLD_SECONDS = 900
# 通知去重：同一个文件名只进入一次通知。
# 去重维度是「文件名」而不是种子 hash —— 同一整季包被多个站点重复下载时（hash 不同、
# 文件名相同）也只通知一次；台账持久化在插件数据里，插件重载后仍然有效。
# 0 表示永不过期：被跳过的文件按设计留在下载目录，整理计划会反复重扫同一批文件；
# 若按时间过期，同一批文件会周期性再次通知（1.5.0 曾每 6 小时推一条同样的汇总）。
NOTIFY_DEDUPE_TTL_SECONDS = 0
# 通知去重台账的条数上限（超出时丢弃最旧记录，避免插件数据无限膨胀）
NOTIFY_DEDUPE_MAX_ENTRIES = 5000

# 统计读改写是跨线程的（整理任务可能并发），用进程内锁串行化
_STATS_LOCK = threading.RLock()
# 批次缓冲同样是跨线程的（整理队列并发消费）
_BATCH_LOCK = threading.RLock()


class VarietyGuard(_PluginBase):
    """综艺正片守卫插件。"""

    # 插件元数据
    plugin_name = "综艺正片守卫"
    plugin_desc = "整理综艺整季包时按关键词只保留正片、静默跳过先导/花絮/加更等非正片；同一包的命中汇总成一条通知，不产生整理失败记录，也不影响其它媒体类型。"
    plugin_icon = "varietyguard.png"
    plugin_version = VERSION
    plugin_author = "zkmydgth"
    plugin_config_prefix = "varietyguard_"
    plugin_order = 30
    auth_level = 1

    # 运行状态
    _enabled: bool = False
    _dry_run: bool = True
    _exclude_keywords: List[str] = []
    _ambiguous_keywords: List[str] = []
    _allow_keywords: List[str] = []
    _scope_media_types: List[str] = []
    _scope_categories: List[str] = []
    _match_full_path: bool = False
    _keep_numbered: bool = True
    _notify: bool = False
    _keep_records: int = 200
    _sync_rule_id: str = ""

    # 补丁状态
    _patch_state: str = ""
    _patch_message: str = ""
    _patch_mode: str = ""
    _patch_owner_cls: Optional[Any] = None
    _patch_attr: str = ""
    _original_patched: Optional[Any] = None
    _patch_wrapper: Optional[Any] = None
    _patch_lock = threading.RLock()

    # 待汇总的跳过批次：同一整理批次（同一种子）的文件合并成一条通知
    _pending_batches: Dict[str, Dict[str, Any]] = {}
    # 通知去重台账：文件名 -> 最近一次通知的时间戳（跨种子、跨插件重载生效）
    _notified_files: Dict[str, float] = {}

    # ==================== 生命周期 ====================

    def init_plugin(self, config: dict = None) -> None:
        """读取配置并按需安装候选过滤补丁。"""
        self.stop_service()
        self._reset_runtime_state()
        self._pending_batches = {}
        self._notified_files = self._load_notified_files()
        if not config:
            return
        self._enabled = bool(config.get("enabled"))
        # 「恢复默认关键词」开关（App 端配置表单不能执行 JS，改用纯数据开关）：
        # 打开并保存即把三栏写回内置默认词表，并立刻把开关复位，避免之后每次保存都覆盖。
        if config.get("restore_keywords"):
            defaults = self.default_keywords()
            config = {**config, **defaults}
            try:
                saved = self.get_config() or {}
                self.update_config({**saved, **defaults, "restore_keywords": False})
                logger.info(
                    "【综艺正片守卫】已恢复默认关键词（强词 %d 项、歧义词 %d 项、白名单 %d 项）",
                    len(DEFAULT_EXCLUDE_KEYWORDS),
                    len(DEFAULT_AMBIGUOUS_KEYWORDS),
                    len(DEFAULT_ALLOW_KEYWORDS),
                )
            except Exception as err:  # noqa: BLE001 - 回写失败不影响本次运行
                logger.error("【综艺正片守卫】恢复默认关键词回写失败：%s", err)
        self._dry_run = bool(config.get("dry_run", True))
        self._exclude_keywords = self._normalize_keywords(
            config.get("exclude_keywords"), DEFAULT_EXCLUDE_KEYWORDS
        )
        self._ambiguous_keywords = self._parse_keywords(
            config.get("ambiguous_keywords"), DEFAULT_AMBIGUOUS_KEYWORDS
        )
        # 同一词可能被旧配置写进强词档（v1.0.x 只有一档），按内置歧义词表自动降档。
        self._exclude_keywords, self._ambiguous_keywords = self._split_keyword_tiers(
            self._exclude_keywords, self._ambiguous_keywords
        )
        self._allow_keywords = self._parse_keywords(
            config.get("allow_keywords"), DEFAULT_ALLOW_KEYWORDS
        )
        self._scope_media_types = self._split_list(
            config.get("scope_media_types"), DEFAULT_SCOPE_MEDIA_TYPES
        )
        self._scope_categories = self._split_list(
            config.get("scope_categories"), DEFAULT_SCOPE_CATEGORIES
        )
        self._match_full_path = bool(config.get("match_full_path", False))
        self._keep_numbered = bool(config.get("keep_numbered", True))
        self._notify = bool(config.get("notify", False))
        self._keep_records = self._coerce_int(config.get("keep_records"), 200, 0, 5000)
        self._sync_rule_id = str(config.get("sync_rule_id") or "").strip()
        # 词表同步与「是否启用」无关：规则是过滤链的前置条件，两份词表应始终一致。
        self._schedule_rule_sync()

        logger.info(
            "【综艺正片守卫】配置已加载：作用域=媒体类型[%s] 分类[%s]；强词 %d 项、歧义词 %d 项"
            "（歧义词遇集号保留=%s）；试运行=%s、启用=%s",
            "、".join(self._scope_media_types) or "全部",
            "、".join(self._scope_categories) or "全部",
            len(self._exclude_keywords),
            len(self._ambiguous_keywords),
            self._keep_numbered,
            self._dry_run,
            self._enabled,
        )
        if not self._enabled:
            logger.info("【综艺正片守卫】插件未启用，不做任何拦截")
            return
        self._install_patch()

    def get_state(self) -> bool:
        """返回插件启用状态。"""
        return self._enabled

    @staticmethod
    def get_notification_types() -> List[PluginNotificationType]:
        """声明插件会发送的通知类型与预览样本。"""
        skip_content = NotificationContent(
            title="【综艺正片守卫】已跳过 1 个非正片文件",
            fields=[
                NotificationField("媒体", "示例综艺 第1季", full_width=True),
                NotificationField("跳过非正片", "1 个"),
                NotificationField("保留正片", "2 个"),
            ],
            blocks=[NotificationBlock(title="示例综艺.先导片.S01E01.mkv", text="命中：先导")],
            footer="被跳过的文件留在下载目录，不影响做种",
        )
        full_skip_content = NotificationContent(
            title="【综艺正片守卫】本批次 2 个候选均为非正片，已跳过",
            fields=[
                NotificationField("媒体", "示例综艺 第1季", full_width=True),
                NotificationField("跳过非正片", "2 个"),
                NotificationField("保留正片", "0 个"),
            ],
            blocks=[
                NotificationBlock(
                    text="本批次 2 个候选全部命中非正片词，没有保留正片文件"
                    "（同一包内若有正片仍会正常入库）。如属误判，请调整词表或先开试运行。"
                ),
                NotificationBlock(title="示例综艺.先导片.S01E01.mkv", text="命中：先导"),
            ],
        )
        patch_degraded_content = _text_content(
            "【综艺正片守卫】已降级为整理计划过滤",
            "原因：宿主方法改名\n"
            "影响：非正片仍会被跳过、不会进片库；但每个被跳过的文件会在整理历史里各留一条失败记录，并计入失败重试计数。\n"
            "处理：多为 MoviePilot 升级后宿主方法改名所致，等插件适配更新即可；不想留下失败记录时可临时停用本插件。",
        )
        patch_failed_content = _text_content(
            "【综艺正片守卫】补丁未生效，非正片不会被跳过",
            "原因：宿主方法改名\n"
            "影响：过滤当前完全未生效，母带/陪看/特辑等非正片会被当正片入库，带集号的衍生文件还会抢占正片的集号。\n"
            "处理：请检查 MoviePilot 版本与插件详情页的补丁状态，确认后重装或回滚插件版本。",
        )
        stats_content = _text_content(
            "【综艺正片守卫】运行统计",
            "启用：是\n试运行：否\n累计跳过：12 个文件\n歧义词因集号保留：1 个文件",
        )
        reset_content = _text_content(
            "【综艺正片守卫】统计已重置", "跳过统计与记录已清空。"
        )
        return [
            PluginNotificationType(
                type="skip",
                name="跳过非正片",
                description="整理批次中跳过了部分非正片文件时发送。",
                sample=PluginNotificationSample(
                    title="【综艺正片守卫】已跳过 1 个非正片文件",
                    text="媒体：示例综艺 第1季\n跳过 1 个非正片文件、保留 2 个正片文件\n- 示例综艺.先导片.S01E01.mkv（命中：先导）",
                    content=skip_content,
                ),
            ),
            PluginNotificationType(
                type="full_skip",
                name="整批无正片",
                description="整理批次内所有候选均为非正片时强制发送。",
                sample=PluginNotificationSample(
                    title="【综艺正片守卫】本批次 2 个候选均为非正片，已跳过",
                    text="媒体：示例综艺 第1季\n本批次 2 个候选全部命中非正片词，没有保留正片文件\n"
                    "- 示例综艺.先导片.S01E01.mkv（命中：先导）",
                    content=full_skip_content,
                ),
            ),
            PluginNotificationType(
                type="patch_degraded",
                name="补丁降级告警",
                description="候选接缝不可用、回落到整理计划过滤时发送一次。",
                sample=PluginNotificationSample(
                    title="【综艺正片守卫】已降级为整理计划过滤",
                    text="原因：宿主方法改名\n影响：非正片仍会被跳过、不会进片库",
                    content=patch_degraded_content,
                ),
            ),
            PluginNotificationType(
                type="patch_failed",
                name="补丁失效告警",
                description="过滤补丁完全未生效时发送一次。",
                sample=PluginNotificationSample(
                    title="【综艺正片守卫】补丁未生效，非正片不会被跳过",
                    text="原因：宿主方法改名\n影响：过滤当前完全未生效",
                    content=patch_failed_content,
                ),
            ),
            PluginNotificationType(
                type="stats",
                name="运行统计",
                description="执行 /varietyguard_status 命令时发送。",
                sample=PluginNotificationSample(
                    title="【综艺正片守卫】运行统计",
                    text="启用：是\n试运行：否\n累计跳过：12 个文件",
                    content=stats_content,
                ),
            ),
            PluginNotificationType(
                type="stats_reset",
                name="统计已重置",
                description="执行 /varietyguard_reset 命令后发送。",
                sample=PluginNotificationSample(
                    title="【综艺正片守卫】统计已重置",
                    text="跳过统计与记录已清空。",
                    content=reset_content,
                ),
            ),
        ]

    def stop_service(self) -> None:
        """卸载候选过滤补丁，并让可能残留的补丁层失效。"""
        # 先关开关：即使补丁层因其它插件压在顶层而摘不下来，也不会继续过滤。
        self._enabled = False
        self._discard_pending_batches()
        self._remove_patch()

    def _reset_runtime_state(self) -> None:
        """重置运行期字段（不触碰补丁）。"""
        self._patch_state = ""
        self._patch_message = ""

    # ==================== 补丁安装 / 卸载 ====================

    def _install_patch(self) -> None:
        """安装过滤补丁：优先候选接缝，不可用时回落到整理计划接缝并明确告警。

        宿主在「下载器轮询 / 目录监控」下是**逐文件**建立整理任务的：挂在整理计划
        （plan_transfer）上时，每个文件都会独立成为一次「整季跳过」，于是逐条发通知、
        并在整理历史里留下失败记录。优先挂在建任务之前冻结的候选清单上，可以直接把
        非正片从本轮候选里摘掉——不建任务，也就没有历史记录与失败计数。

        候选接缝是宿主内部方法，升级后可能改名。届时自动回落到整理计划接缝：过滤
        仍然生效，代价是每个被跳过的文件各留一条失败记录。两种异常情形都会推一条
        一次性告警，避免「插件悄悄失效、片库悄悄变脏」。
        """
        with self._patch_lock:
            if self._patch_wrapper is not None:
                # 已安装，幂等返回，避免重复包装导致叠加调用
                return
            candidate_reason = self._install_candidate_patch()
            if candidate_reason is None:
                # 主接缝正常：清掉历史告警状态，下次失效仍会提醒
                self._clear_patch_alert()
                return
            plan_reason = self._install_plan_patch()
            if plan_reason is None:
                logger.warning(
                    "【综艺正片守卫】%s，已回落到整理计划过滤（仍会跳过非正片，"
                    "但被跳过的文件会各留一条整理失败记录）",
                    candidate_reason,
                )
                self._notify_patch_alert("degraded", candidate_reason)
                return
            self._mark_patch_failed(f"{candidate_reason}；{plan_reason}")

    def _install_candidate_patch(self) -> Optional[str]:
        """安装候选接缝补丁；成功返回 None，失败返回原因（不抛出）。"""
        try:
            from app.chain.transfer.workflow import TransferWorkflowOwner
        except Exception as err:
            return f"导入宿主整理流程失败：{err}"
        original = getattr(TransferWorkflowOwner, PATCH_TARGET_CANDIDATES, None)
        if original is None or not callable(original):
            return f"宿主 TransferWorkflowOwner.{PATCH_TARGET_CANDIDATES} 不存在"

        def patched_build_transfer_tasks(owner_self: Any, *args: Any, **kwargs: Any) -> Any:
            """宿主建任务入口的包装：先按配置摘掉非正片候选，再交给原方法。"""
            filtered = kwargs
            if self._enabled:
                try:
                    filtered = self._filter_candidates(kwargs)
                except Exception as err:  # pragma: no cover - 兜底防御
                    logger.error(
                        "【综艺正片守卫】过滤失败，按原候选放行：%s", err, exc_info=True
                    )
                    filtered = kwargs
            return original(owner_self, *args, **filtered)

        patched_build_transfer_tasks.__name__ = getattr(
            original, "__name__", PATCH_TARGET_CANDIDATES
        )
        patched_build_transfer_tasks.__doc__ = getattr(original, "__doc__", None)
        # 身份标记：卸载时按它只摘自己这一层，避免误删其它插件压在上面的包装
        setattr(patched_build_transfer_tasks, PATCH_TAG, PATCH_TAG_NAME)
        setattr(patched_build_transfer_tasks, PATCH_ORIGINAL_ATTR, original)
        try:
            setattr(
                TransferWorkflowOwner,
                PATCH_TARGET_CANDIDATES,
                patched_build_transfer_tasks,
            )
        except Exception as err:
            return f"替换宿主方法失败：{err}"
        self._patch_owner_cls = TransferWorkflowOwner
        self._patch_attr = PATCH_TARGET_CANDIDATES
        self._original_patched = original
        self._patch_wrapper = patched_build_transfer_tasks
        self._patch_mode = PATCH_MODE_CANDIDATES
        self._patch_state = PATCH_STATE_OK
        self._patch_message = "已安装整理候选过滤补丁"
        logger.info(
            "【综艺正片守卫】已安装候选过滤（作用域：媒体类型=%s 分类=%s，试运行=%s）",
            self._scope_media_types or "全部",
            self._scope_categories or "全部",
            self._dry_run,
        )
        return None

    def _install_plan_patch(self) -> Optional[str]:
        """回落接缝：挂宿主整理计划入口；成功返回 None，失败返回原因（不抛出）。"""
        try:
            from app.modules.filemanager.transhandler import TransHandler
        except Exception as err:
            return f"导入宿主整理处理器失败：{err}"
        original = getattr(TransHandler, PATCH_TARGET_PLAN, None)
        if original is None or not callable(original):
            return f"宿主 TransHandler.{PATCH_TARGET_PLAN} 不存在"

        def patched_plan_transfer(handler_self: Any, *args: Any, **kwargs: Any) -> Any:
            """宿主整理计划入口的包装：先执行原计划，再按配置过滤候选文件。"""
            checkpoint = original(handler_self, *args, **kwargs)
            return self._filter_plan(checkpoint, args, kwargs)

        patched_plan_transfer.__name__ = getattr(original, "__name__", PATCH_TARGET_PLAN)
        patched_plan_transfer.__doc__ = getattr(original, "__doc__", None)
        setattr(patched_plan_transfer, PATCH_TAG, PATCH_TAG_NAME)
        setattr(patched_plan_transfer, PATCH_ORIGINAL_ATTR, original)
        try:
            setattr(TransHandler, PATCH_TARGET_PLAN, patched_plan_transfer)
        except Exception as err:
            return f"替换宿主方法失败：{err}"
        self._patch_owner_cls = TransHandler
        self._patch_attr = PATCH_TARGET_PLAN
        self._original_patched = original
        self._patch_wrapper = patched_plan_transfer
        self._patch_mode = PATCH_MODE_PLAN
        self._patch_state = PATCH_STATE_OK
        self._patch_message = "已回落到整理计划过滤（被跳过的文件会各留一条整理失败记录）"
        logger.info(
            "【综艺正片守卫】已安装整理计划过滤（回落模式，作用域：媒体类型=%s 分类=%s，试运行=%s）",
            self._scope_media_types or "全部",
            self._scope_categories or "全部",
            self._dry_run,
        )
        return None

    def _remove_patch(self) -> None:
        """只摘下本插件压上去的补丁层（含旧实例残留的多层），不碰其它插件。

        判定依据是包装函数上的身份标记，而不是"这个函数有没有闭包"——后者对任何
        用闭包实现的插件包装都成立，会把别的插件一起摘掉。
        """
        with self._patch_lock:
            was_installed = self._patch_wrapper is not None
            owner_cls = self._patch_owner_cls
            attr = self._patch_attr
            self._patch_owner_cls = None
            self._patch_attr = ""
            self._patch_mode = ""
            self._original_patched = None
            self._patch_wrapper = None
            if not was_installed or owner_cls is None or not attr:
                return
            try:
                current = getattr(owner_cls, attr, None)
                layers = 0
                while (
                    getattr(current, PATCH_TAG, None) == PATCH_TAG_NAME
                    and layers < PATCH_MAX_LAYERS
                ):
                    current = getattr(current, PATCH_ORIGINAL_ATTR, None)
                    layers += 1
                if not layers:
                    logger.warning(
                        "【综艺正片守卫】宿主方法顶层是其它插件的包装，本插件的补丁层无法从调用链摘下"
                        "（已通过停用开关使其失效，重启后彻底消失）"
                    )
                    self._patch_state = PATCH_STATE_FOREIGN
                    self._patch_message = "补丁被其它插件覆盖在顶层：已停用但未能从调用链摘下"
                    return
                if current is None:
                    logger.error("【综艺正片守卫】补丁链缺少原始方法，跳过还原")
                    self._patch_state = PATCH_STATE_FOREIGN
                    self._patch_message = "补丁链缺少原始方法"
                    return
                setattr(owner_cls, attr, current)
                logger.info("【综艺正片守卫】已卸载过滤补丁（%d 层）", layers)
            except Exception as err:
                logger.error("【综艺正片守卫】卸载补丁失败：%s", err)
            self._patch_state = ""
            self._patch_message = ""

    def _mark_patch_failed(self, message: str) -> None:
        """记录补丁未生效的原因（不抛出，保证宿主照常整理）并推一次告警。"""
        self._patch_state = PATCH_STATE_FAILED
        self._patch_message = message
        self._patch_mode = ""
        logger.error("【综艺正片守卫】补丁未生效：%s", message)
        self._notify_patch_alert("failed", message)

    # ==================== 补丁告警（失效 / 降级各提醒一次） ====================

    def _notify_patch_alert(self, level: str, reason: str) -> None:
        """补丁未按预期生效时提醒一次；同一原因不重复打扰。"""
        try:
            last = self.get_data(DATA_KEY_PATCH_ALERT)
            if (
                isinstance(last, dict)
                and last.get("level") == level
                and last.get("reason") == reason
            ):
                return
        except Exception as err:  # pragma: no cover - 读取失败按首次处理
            logger.debug("【综艺正片守卫】读取补丁告警状态失败：%s", err)
            last = None
        try:
            self.save_data(
                DATA_KEY_PATCH_ALERT,
                {
                    "level": level,
                    "reason": reason,
                    "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                },
            )
        except Exception as err:  # pragma: no cover - 记账失败也要照常告警
            logger.error("【综艺正片守卫】记录补丁告警状态失败：%s", err)
        try:
            if level == "degraded":
                title = "【综艺正片守卫】已降级为整理计划过滤"
                text = (
                    f"原因：{reason}\n"
                    "影响：非正片仍会被跳过、不会进片库；但每个被跳过的文件会在整理历史里"
                    "各留一条失败记录，并计入失败重试计数。\n"
                    "处理：多为 MoviePilot 升级后宿主方法改名所致，等插件适配更新即可；"
                    "不想留下失败记录时可临时停用本插件。"
                )
            else:
                title = "【综艺正片守卫】补丁未生效，非正片不会被跳过"
                text = (
                    f"原因：{reason}\n"
                    "影响：过滤当前完全未生效，母带/陪看/特辑等非正片会被当正片入库，"
                    "带集号的衍生文件还会抢占正片的集号。\n"
                    "处理：请检查 MoviePilot 版本与插件详情页的补丁状态，"
                    "确认后重装或回滚插件版本。"
                )
            self.post_message(
                mtype=MessageType.Plugin,
                title=title,
                text=text,
                rich_content=_text_content(title, text),
                notice_type="patch_degraded" if level == "degraded" else "patch_failed",
            )
        except Exception as err:  # pragma: no cover - 通知失败不得影响整理
            logger.error("【综艺正片守卫】发送补丁告警失败：%s", err)

    def _clear_patch_alert(self) -> None:
        """过滤已回到主接缝时清除告警状态，使下次失效仍能提醒。"""
        try:
            if self.get_data(DATA_KEY_PATCH_ALERT) is not None:
                self.del_data(DATA_KEY_PATCH_ALERT)
        except Exception as err:  # pragma: no cover - 清理失败不影响过滤
            logger.debug("【综艺正片守卫】清理补丁告警状态失败：%s", err)

    # ==================== 核心过滤逻辑 ====================

    def _filter_candidates(self, kwargs: Dict[str, Any]) -> Dict[str, Any]:  # noqa: C901
        """按配置从本轮整理候选里摘掉非正片文件；异常一律放行原候选。

        宿主可能在一次调用里给出整包候选（目录整理），也可能逐文件调用（下载器
        轮询 / 目录监控）。这里只改写 ``file_items``：被摘掉的文件不会生成整理任务，
        因此既不会进片库，也不会在整理历史里留下失败记录。
        """
        file_items = kwargs.get("file_items")
        if not file_items:
            return kwargs
        mediainfo = kwargs.get("mediainfo")
        if not self._in_scope(mediainfo):
            logger.debug(
                "【综艺正片守卫】不在作用域内，放行：媒体类型=%s 分类=%s",
                getattr(getattr(mediainfo, "type", None), "value", None)
                or getattr(mediainfo, "type", None),
                getattr(mediainfo, "library_category", None)
                or getattr(mediainfo, "category", None),
            )
            return kwargs

        title = self._media_title(mediainfo)
        kept: List[Any] = []
        skipped: List[Tuple[str, str]] = []
        skipped_items: List[Any] = []
        kept_numbered: List[str] = []
        for entry in file_items:
            item = entry[0] if isinstance(entry, tuple) else entry
            text = self._candidate_text(item)
            if not text:
                kept.append(entry)
                continue
            action, keyword = self._decide(text)
            if action == ACTION_SKIP:
                skipped.append((text, keyword))
                skipped_items.append(item)
            else:
                kept.append(entry)
                if action == ACTION_KEEP_NUMBERED:
                    kept_numbered.append(keyword)

        if not skipped:
            if kept_numbered:
                self._record_numbered(title, kept_numbered)
            logger.debug(
                "【综艺正片守卫】%s 检查 %d 个候选：无命中（歧义词遇集号保留 %d 个）",
                title,
                len(file_items),
                len(kept_numbered),
            )
            return kwargs

        if kwargs.get("preview"):
            # 预览不产生副作用，只需要让预览结果与实际整理一致。
            return {**kwargs, "file_items": kept}

        self._stage_batch(
            kwargs, mediainfo, title, skipped, len(kept), kept_numbered
        )
        if self._dry_run:
            logger.info(
                "【综艺正片守卫】试运行：%s 本轮命中 %d 个非正片候选（未过滤）：%s",
                title,
                len(skipped),
                "、".join(name for name, _ in skipped[:5]),
            )
            return kwargs

        logger.info(
            "【综艺正片守卫】%s 本轮候选跳过 %d 个非正片文件、保留 %d 个正片文件"
            "（歧义词遇集号保留 %d 个；命中已并入批次，结算时统一记账与通知）",
            title,
            len(skipped),
            len(kept),
            len(kept_numbered),
        )
        self._settle_excluded_candidates(kwargs, skipped_items)
        return {**kwargs, "file_items": kept}

    def _settle_excluded_candidates(
        self, kwargs: Dict[str, Any], excluded: Iterable[Any]
    ) -> None:
        """把被摘掉的候选同步结算为「已跳过」，不改宿主任务与重试归属。

        MP 3.3.1 起，宿主在调用 ``_build_transfer_tasks`` 之前用
        ``submission.expect`` 冻结了完整候选清单。被插件移出 ``file_items``
        的文件不会产生任务回执，宿主收尾时会把它们兜底成「本次整理未执行」；
        若同一批里有别的失败，还会被一并记成整理失败。这里逐项补一条
        skipped 回执，让整理历史与 App 回执如实显示「非正片已跳过」。
        """
        submission = kwargs.get("submission")
        record = getattr(submission, "record", None)
        if not callable(record):
            return
        for item in excluded:
            try:
                record(item, "skipped", "综艺正片守卫：非正片，已静默跳过")
            except Exception as err:  # pragma: no cover - 宿主内部结构变化时保守放行
                logger.debug(
                    "【综艺正片守卫】写入跳过回执失败（不影响过滤）：%s", err
                )
                return

    # ==================== 回落模式：整理计划过滤（会留失败记录） ====================

    def _filter_plan(
        self, checkpoint: Any, args: Tuple[Any, ...], kwargs: Dict[str, Any]
    ) -> Any:
        """按配置过滤整理计划中的候选文件；异常一律放行原计划。

        这是主接缝不可用时的回落路径：宿主对 ``skip_reason`` 一律按整理失败处理，
        所以本路径只能保证「不进片库」，无法保证「不留失败记录」。
        """
        if not self._enabled:
            # 停用开关优先于补丁链：补丁层因外部原因没摘干净时也不再过滤。
            return checkpoint
        try:
            return self._filter_plan_inner(checkpoint, args, kwargs)
        except Exception as err:  # pragma: no cover - 兜底防御，定向测试覆盖
            logger.error("【综艺正片守卫】过滤失败，按原计划放行：%s", err, exc_info=True)
            return checkpoint

    def _filter_plan_inner(  # noqa: C901
        self, checkpoint: Any, args: Tuple[Any, ...], kwargs: Dict[str, Any]
    ) -> Any:
        """回落模式过滤主体：判定作用域 → 逐项匹配关键词 → 重建计划。"""
        items = getattr(checkpoint, "items", None)
        if not items:
            # 单片整理或预览计划：没有逐文件候选，无需处理
            return checkpoint
        if kwargs.get("preview"):
            # 预览不产生副作用，保持宿主原计划，避免预览与实际口径互相污染
            return checkpoint
        mediainfo = self._extract_mediainfo(args, kwargs)
        if not self._in_scope(mediainfo):
            return checkpoint

        title = self._media_title(mediainfo)
        kept: List[Any] = []
        skipped: List[Tuple[str, str]] = []
        kept_numbered: List[str] = []
        for item in items:
            text = self._item_text(item)
            if not text:
                kept.append(item)
                continue
            action, keyword = self._decide(text)
            if action == ACTION_SKIP:
                skipped.append((text, keyword))
            else:
                kept.append(item)
                if action == ACTION_KEEP_NUMBERED:
                    kept_numbered.append(keyword)

        if not skipped:
            if kept_numbered:
                self._record_numbered(title, kept_numbered)
            return checkpoint

        self._stage_batch(kwargs, mediainfo, title, skipped, len(kept), kept_numbered)
        if self._dry_run:
            logger.info(
                "【综艺正片守卫】试运行：%s 本轮命中 %d 个非正片候选（未过滤）",
                title,
                len(skipped),
            )
            return checkpoint

        if not kept:
            # 全为非正片：借宿主的 skip_reason 通道整体跳过（宿主会记一条失败）
            logger.warning(
                "【综艺正片守卫】%s 本轮 %d 个候选全部判为非正片，已整体跳过（回落模式）",
                title,
                len(skipped),
            )
            return dataclasses.replace(
                checkpoint,
                items=(),
                skip_reason=f"综艺非正片已全部跳过（{len(skipped)} 个文件）",
            )

        logger.info(
            "【综艺正片守卫】%s 本轮跳过 %d 个非正片、保留 %d 个正片（回落模式）",
            title,
            len(skipped),
            len(kept),
        )
        resequenced = [
            dataclasses.replace(item, sequence=index) for index, item in enumerate(kept)
        ]
        return dataclasses.replace(checkpoint, items=tuple(resequenced))

    @staticmethod
    def _extract_mediainfo(
        args: Tuple[Any, ...], kwargs: Dict[str, Any]
    ) -> Optional[Any]:
        """从调用参数里取出媒体信息对象（关键字优先，其次按鸭子类型扫描）。"""
        mediainfo = kwargs.get("mediainfo")
        if mediainfo is not None:
            return mediainfo
        for candidate in args:
            if hasattr(candidate, "type") and (
                hasattr(candidate, "library_category") or hasattr(candidate, "category")
            ):
                return candidate
        return None

    def _item_text(self, item: Any) -> str:
        """取出计划项用于匹配的文本：默认文件名，可选完整路径。"""
        source = getattr(item, "source_fileitem", None)
        if isinstance(source, dict):
            name = str(source.get("name") or source.get("basename") or "")
            if self._match_full_path:
                return str(source.get("path") or name)
            return name or str(source.get("path") or "")
        return str(getattr(item, "target_path", "") or "")

    # ==================== 批次汇总（一条通知 / 一次记账） ====================

    def _batch_key(
        self, kwargs: Dict[str, Any], mediainfo: Optional[Any], title: str
    ) -> str:
        """批次标识：优先用种子 hash；没有下载来源时退化成「媒体 + 日期」。"""
        download_hash = str(kwargs.get("download_hash") or "").strip()
        if download_hash:
            return f"torrent:{download_hash}"
        season = getattr(mediainfo, "season", None) or ""
        return f"media:{title}|{season}|{time.strftime('%Y-%m-%d')}"

    def _stage_batch(
        self,
        kwargs: Dict[str, Any],
        mediainfo: Optional[Any],
        title: str,
        skipped: List[Tuple[str, str]],
        kept_count: int,
        numbered: Iterable[str],
    ) -> None:
        """把本轮命中并入所属批次，并重排汇总计时器。"""
        key = self._batch_key(kwargs, mediainfo, title)
        now = time.monotonic()
        with _BATCH_LOCK:
            bucket = self._pending_batches.get(key)
            if bucket is None:
                bucket = {
                    "title": title,
                    "skipped": [],
                    "seen": set(),
                    "kept": 0,
                    "first": now,
                    "last": now,
                    "dry_run": self._dry_run,
                    "numbered": [],
                    "timer": None,
                }
                self._pending_batches[key] = bucket
            for name, keyword in skipped:
                if name in bucket["seen"]:
                    continue
                bucket["seen"].add(name)
                bucket["skipped"].append((name, keyword))
            bucket["kept"] = int(bucket.get("kept") or 0) + max(0, int(kept_count))
            bucket["numbered"].extend(keyword for keyword in numbered if keyword)
            bucket["last"] = now
            self._schedule_batch_flush(key, bucket, now)

    def _schedule_batch_flush(self, key: str, bucket: Dict[str, Any], now: float) -> None:
        """按「最后一条命中后静默 N 秒」重排计时器，并用最长等待兜底。"""
        timer = bucket.get("timer")
        if timer is not None:
            timer.cancel()
        age = now - float(bucket.get("first") or now)
        delay = max(
            0.0,
            min(BATCH_NOTIFY_DEBOUNCE_SECONDS, BATCH_NOTIFY_MAX_HOLD_SECONDS - age),
        )
        next_timer = threading.Timer(delay, self._flush_batch, args=(key,))
        next_timer.daemon = True
        bucket["timer"] = next_timer
        next_timer.start()

    def _discard_pending_batches(self) -> None:
        """丢弃未到期的批次缓冲（停用/重载时调用，不发通知）。"""
        with _BATCH_LOCK:
            for bucket in self._pending_batches.values():
                timer = bucket.get("timer")
                if timer is not None:
                    timer.cancel()
            self._pending_batches = {}

    def _flush_pending_batches(self) -> None:
        """立即结算所有未到期批次（供固定测试与手工排查使用）。"""
        with _BATCH_LOCK:
            keys = list(self._pending_batches)
        for key in keys:
            self._flush_batch(key)

    def _load_notified_files(self) -> Dict[str, float]:
        """从插件数据加载通知去重台账；TTL 为 0 时永久保留，否则丢弃已过期记录。"""
        try:
            raw = self.get_data(DATA_KEY_NOTIFIED_FILES)
        except Exception as err:  # pragma: no cover - 读失败不得影响过滤
            logger.error("【综艺正片守卫】读取通知去重台账失败：%s", err)
            return {}
        items = raw.get("items") if isinstance(raw, dict) else None
        if not isinstance(items, dict):
            return {}
        now = time.time()
        ledger: Dict[str, float] = {}
        for name, stamp in items.items():
            try:
                timestamp = float(stamp)
            except (TypeError, ValueError):
                continue
            if name and (
                NOTIFY_DEDUPE_TTL_SECONDS <= 0
                or now - timestamp <= NOTIFY_DEDUPE_TTL_SECONDS
            ):
                ledger[str(name)] = timestamp
        return ledger

    def _prune_notified_files(self, now: float) -> Dict[str, float]:
        """清理去重记录；TTL 为 0 时只受条数上限约束，否则丢弃过期记录。"""
        alive = {
            name: stamp
            for name, stamp in self._notified_files.items()
            if NOTIFY_DEDUPE_TTL_SECONDS <= 0
            or now - stamp <= NOTIFY_DEDUPE_TTL_SECONDS
        }
        if len(alive) > NOTIFY_DEDUPE_MAX_ENTRIES:
            newest = sorted(alive.items(), key=lambda item: item[1], reverse=True)
            alive = dict(newest[:NOTIFY_DEDUPE_MAX_ENTRIES])
        self._notified_files = alive
        return alive

    @staticmethod
    def _notify_ledger_key(name: str, dry_run: bool) -> str:
        """去重台账键：试运行与正式过滤各用一套命名空间，互不抑制。"""
        return f"dry:{name}" if dry_run else name

    def _recently_notified(self, name: str, now: float, dry_run: bool) -> bool:
        """判断该文件是否已在通知台账内（TTL 为 0 表示永久去重）。"""
        stamp = self._notified_files.get(self._notify_ledger_key(name, dry_run))
        if stamp is None:
            return False
        return (
            NOTIFY_DEDUPE_TTL_SECONDS <= 0
            or now - stamp <= NOTIFY_DEDUPE_TTL_SECONDS
        )

    def _remember_notified(self, names: Iterable[str], now: float, dry_run: bool) -> None:
        """把本次真正进入通知的文件写入去重台账并持久化。"""
        for name in names:
            if name:
                self._notified_files[self._notify_ledger_key(name, dry_run)] = now
        try:
            alive = self._prune_notified_files(now)
            self.save_data(
                DATA_KEY_NOTIFIED_FILES,
                {"updated": time.strftime("%Y-%m-%d %H:%M:%S"), "items": alive},
            )
        except Exception as err:  # pragma: no cover - 落盘失败不得影响过滤
            logger.error("【综艺正片守卫】保存通知去重台账失败：%s", err)

    def _flush_batch(self, key: str) -> None:
        """结算一个批次：一次记账 + 最多一条通知。"""
        with _BATCH_LOCK:
            bucket = self._pending_batches.pop(key, None)
            if bucket is None:
                return
            timer = bucket.get("timer")
            if timer is not None:
                timer.cancel()
        if not self._enabled:
            return
        skipped: List[Tuple[str, str]] = list(bucket.get("skipped") or [])
        if not skipped:
            return
        dry_run = bool(bucket.get("dry_run"))
        now = time.time()
        with _BATCH_LOCK:
            fresh = [
                (name, keyword)
                for name, keyword in skipped
                if not self._recently_notified(name, now, dry_run)
            ]
            if not fresh:
                logger.debug(
                    "【综艺正片守卫】%s 同批文件已在通知去重台账内通知过，跳过重复通知",
                    key,
                )
                return
            self._remember_notified(
                (name for name, _keyword in fresh), now, dry_run
            )

        title = str(bucket.get("title") or "未知媒体")
        kept = int(bucket.get("kept") or 0)
        # 「本批次没有正片」只是本次汇总窗口内的事实，不夸大成整季结论。
        full_skip = (not dry_run) and kept <= 0
        ignored = len(skipped) - len(fresh)
        self._record(
            title,
            fresh,
            applied=not dry_run,
            numbered=bucket.get("numbered") or (),
            full_skip=full_skip,
        )
        logger.info(
            "【综艺正片守卫】%s 汇总 %d 个新非正片文件（另有 %d 个已通知过；保留正片 %d 个，%s）",
            title,
            len(fresh),
            ignored,
            kept,
            "试运行，未过滤" if dry_run else ("该批次无正片" if full_skip else "部分跳过"),
        )
        if dry_run:
            return
        if not (self._notify or full_skip):
            return
        self._notify_skip(
            title, fresh, full_skip=full_skip, kept=kept, ignored=ignored
        )

    def _decide(self, text: str) -> Tuple[str, str]:
        """判定单个候选文件：返回（动作, 命中词）。

        顺序即优先级：正片白名单 → 强词（命中即跳过）→ 歧义词（带集号证据则视为正片）。
        """
        allowed = self._match_first(self._allow_keywords, text)
        if allowed:
            return ACTION_ALLOW, allowed
        strong = self._match_first(self._exclude_keywords, text)
        if strong:
            return ACTION_SKIP, strong
        ambiguous = self._match_first(self._ambiguous_keywords, text)
        if not ambiguous:
            return ACTION_KEEP, ""
        if self._keep_numbered and self._has_episode_evidence(text):
            return ACTION_KEEP_NUMBERED, ambiguous
        return ACTION_SKIP, ambiguous

    @staticmethod
    def _has_episode_evidence(text: str) -> bool:
        """文件名是否带「像一整集」的证据（季集号 / 第 N 期 / 播出日期 / E 编号）。"""
        if not text:
            return False
        return any(pattern.search(text) for pattern in _EPISODE_EVIDENCE)

    def _in_scope(self, mediainfo: Optional[Any]) -> bool:
        """判断本次整理是否落在插件作用域内（默认只认电视剧 + 综艺分类）。"""
        if mediainfo is None:
            return False
        if self._scope_media_types:
            media_type = getattr(getattr(mediainfo, "type", None), "value", None)
            if media_type is None:
                media_type = getattr(mediainfo, "type", None)
            if str(media_type or "") not in self._scope_media_types:
                return False
        if self._scope_categories:
            blob = " ".join(
                str(getattr(mediainfo, field, "") or "")
                for field in ("library_category", "category", "metadata_category")
            )
            return any(keyword and keyword in blob for keyword in self._scope_categories)
        return True

    def _candidate_text(self, item: Any) -> str:
        """取出用于匹配的文本：默认文件名，可选完整路径。"""
        name = str(getattr(item, "name", "") or "")
        path = str(getattr(item, "path", "") or "")
        if self._match_full_path:
            return path or name
        return name or path

    @staticmethod
    def _media_title(mediainfo: Optional[Any]) -> str:
        """拼出用于日志与统计的媒体标题。"""
        if mediainfo is None:
            return "未知媒体"
        title = str(getattr(mediainfo, "title", "") or "")
        year = str(getattr(mediainfo, "year", "") or "")
        return f"{title} ({year})" if title and year else (title or "未知媒体")

    def _match_first(self, patterns: Iterable[str], text: str) -> Optional[str]:
        """返回首个命中的模式；非法正则按不命中处理。"""
        for pattern in patterns:
            if not pattern:
                continue
            try:
                if re.search(pattern, text, re.IGNORECASE):
                    return pattern
            except re.error as err:
                logger.warning("【综艺正片守卫】关键词不是合法正则，已跳过：%s（%s）", pattern, err)
        return None

    # ==================== 记录与通知 ====================

    def _record(  # noqa: C901
        self,
        title: str,
        skipped: List[Tuple[str, str]],
        applied: bool,
        numbered: Iterable[str] = (),
        full_skip: bool = False,
    ) -> None:
        """累计统计并保留最近若干条跳过记录。

        - 试运行命中与实际跳过分开计数（``total_skipped`` 只统计真正过滤掉的）；
        - 整季整体跳过单独计数（``full_skip_runs``），便于在详情页一眼看到；
        - 统计是"读-改-写"，用进程内锁串行化，避免并发整理丢计数。
        """
        numbered_list = list(numbered or ())
        try:
            with _STATS_LOCK:
                stats = self._read_stats()
                stamp = time.strftime("%Y-%m-%d %H:%M:%S")
                counter_key = "total_skipped" if applied else "total_dry_run_hits"
                stats[counter_key] = int(stats.get(counter_key) or 0) + len(skipped)
                stats["last_run"] = stamp
                stats["dry_run"] = self._dry_run
                if applied:
                    by_keyword = stats.get("by_keyword")
                    if not isinstance(by_keyword, dict):
                        by_keyword = {}
                    for _, keyword in skipped:
                        by_keyword[keyword] = int(by_keyword.get(keyword) or 0) + 1
                    stats["by_keyword"] = by_keyword
                if numbered_list:
                    stats["kept_numbered"] = int(stats.get("kept_numbered") or 0) + len(
                        numbered_list
                    )
                    numbered_by_keyword = stats.get("kept_numbered_by_keyword")
                    if not isinstance(numbered_by_keyword, dict):
                        numbered_by_keyword = {}
                    for keyword in numbered_list:
                        numbered_by_keyword[keyword] = (
                            int(numbered_by_keyword.get(keyword) or 0) + 1
                        )
                    stats["kept_numbered_by_keyword"] = numbered_by_keyword
                if full_skip:
                    stats["full_skip_runs"] = int(stats.get("full_skip_runs") or 0) + 1
                    stats["last_full_skip"] = stamp
                    stats["last_full_skip_title"] = title
                self.save_data(DATA_KEY_STATS, stats)

                if self._keep_records <= 0 or not skipped:
                    return
                records = self.get_data(DATA_KEY_RECORDS) or []
                if not isinstance(records, list):
                    records = []
                scope = "all" if full_skip else "partial"
                for name, keyword in skipped:
                    records.insert(
                        0,
                        {
                            "time": stamp,
                            "title": title,
                            "keyword": keyword,
                            "name": name,
                            "applied": applied,
                            "scope": scope,
                        },
                    )
                self.save_data(DATA_KEY_RECORDS, records[: self._keep_records])
        except Exception as err:  # pragma: no cover - 统计失败不得影响整理
            logger.error("【综艺正片守卫】记录统计失败：%s", err)

    def _record_numbered(self, title: str, numbered: Iterable[str]) -> None:
        """只累计「歧义词因带集号被保留」的计数（没有任何跳过时也要留痕）。"""
        numbered_list = [keyword for keyword in numbered or () if keyword]
        if not numbered_list:
            return
        try:
            with _STATS_LOCK:
                stats = self._read_stats()
                stats["kept_numbered"] = int(stats.get("kept_numbered") or 0) + len(
                    numbered_list
                )
                numbered_by_keyword = stats.get("kept_numbered_by_keyword")
                if not isinstance(numbered_by_keyword, dict):
                    numbered_by_keyword = {}
                for keyword in numbered_list:
                    numbered_by_keyword[keyword] = (
                        int(numbered_by_keyword.get(keyword) or 0) + 1
                    )
                stats["kept_numbered_by_keyword"] = numbered_by_keyword
                stats["last_run"] = time.strftime("%Y-%m-%d %H:%M:%S")
                self.save_data(DATA_KEY_STATS, stats)
        except Exception as err:  # pragma: no cover - 统计失败不得影响整理
            logger.error("【综艺正片守卫】记录统计失败：%s", err)

    def _read_stats(self) -> Dict[str, Any]:
        """读取统计字典；数据损坏时返回空字典（不抛异常）。"""
        stats = self.get_data(DATA_KEY_STATS) or {}
        return stats if isinstance(stats, dict) else {}

    def _notify_skip(
        self,
        title: str,
        skipped: List[Tuple[str, str]],
        full_skip: bool = False,
        kept: int = 0,
        ignored: int = 0,
    ) -> None:
        """发送一条批次汇总通知（一次整理批次只发这一条）。

        普通跳过遵守 ``notify`` 开关；**本批次一个正片都没保留时强制发送**——这种情形
        会让片库缺内容，不能因为开关关闭而无声无息。措辞只描述本批次事实，不夸大成
        「整季」结论：宿主逐文件调用时，汇总窗口内看不到后续文件。``ignored`` 是
        本次因命中通知去重台账而未重复列出的文件数（只在正文补一句说明）。
        """
        if not skipped or not (self._notify or full_skip):
            return
        try:
            lines = [f"- {name}（命中：{keyword}）" for name, keyword in skipped[:10]]
            more = f"\n…另有 {len(skipped) - 10} 个文件" if len(skipped) > 10 else ""
            if ignored <= 0:
                dedupe_note = ""
            elif NOTIFY_DEDUPE_TTL_SECONDS <= 0:
                dedupe_note = f"\n（另有 {ignored} 个同一文件此前已通知过，未重复列出。）"
            else:
                dedupe_note = (
                    f"\n（另有 {ignored} 个同一文件已在 "
                    f"{NOTIFY_DEDUPE_TTL_SECONDS // 3600} 小时内通知过，未重复列出。）"
                )
            if full_skip:
                title_text = f"【综艺正片守卫】本批次 {len(skipped)} 个候选均为非正片，已跳过"
                head = (
                    f"媒体：{title}\n本批次 {len(skipped)} 个候选全部命中非正片词，"
                    "没有保留正片文件（同一包内若有正片仍会正常入库）。"
                    "如属误判，请调整词表或先开试运行。\n"
                )
            else:
                title_text = f"【综艺正片守卫】已跳过 {len(skipped)} 个非正片文件"
                head = (
                    f"媒体：{title}\n跳过 {len(skipped)} 个非正片文件、保留 {kept} 个正片文件"
                    "（被跳过的文件留在下载目录，不影响做种）：\n"
                )
            notice_text = head + "\n".join(lines) + more + dedupe_note
            blocks = [NotificationBlock(text=head.strip())]
            blocks.extend(
                NotificationBlock(title=name, text=f"命中：{keyword}")
                for name, keyword in skipped[:10]
            )
            footer_parts = [
                part.strip()
                for part in (more, dedupe_note)
                if part and part.strip()
            ]
            content = NotificationContent(
                title=title_text,
                blocks=blocks,
                fields=[
                    NotificationField("媒体", title, full_width=True),
                    NotificationField("跳过非正片", f"{len(skipped)} 个"),
                    NotificationField("保留正片", f"{0 if full_skip else kept} 个"),
                ],
                footer=" ".join(footer_parts) or None,
            )
            self.post_message(
                mtype=MessageType.Plugin,
                title=title_text,
                text=notice_text,
                rich_content=content,
                notice_type="full_skip" if full_skip else "skip",
            )
        except Exception as err:  # pragma: no cover - 通知失败不得影响整理
            logger.error("【综艺正片守卫】发送通知失败：%s", err)

    # ==================== 配置解析工具 ====================

    @classmethod
    def _parse_keywords(cls, raw: Any, default: Tuple[str, ...]) -> List[str]:
        """解析关键词配置：支持换行/逗号分隔的字符串与列表。"""
        values = cls._split_list(raw, ",".join(default))
        return [value for value in values if value]

    @classmethod
    def _normalize_keywords(cls, raw: Any, default: Tuple[str, ...]) -> List[str]:
        """解析词表并把旧配置里的字面量 E00 / EP00 迁移成「零集号」正则。

        v1.0.x 的 E00 / EP00 不带词边界，会命中 ``S04E0012`` / ``S01E0050`` 这类四位集号，
        把整季正片判成非正片；这里在加载时静默迁移，用户不必手工改配置。
        """
        migrated: List[str] = []
        for value in cls._parse_keywords(raw, default):
            replacement = _LEGACY_ZERO_EPISODE.get(value.strip().casefold())
            migrated.append(replacement or value)
        return _dedupe(migrated)

    @staticmethod
    def _split_keyword_tiers(
        exclude: Iterable[str], ambiguous: Iterable[str]
    ) -> Tuple[List[str], List[str]]:
        """把配置里的词分成「强词 / 歧义词」两档。

        - 用户显式写在歧义词框里的词一律算歧义；
        - 旧配置（v1.0.x 只有一档）里与内置歧义词同名的条目自动降档，避免升级后
          仍然把「…S04E01.巅峰对决…」这类正片当作衍生内容丢掉；
        - 两档去重，同一归一化词只保留第一次出现的位置。
        """
        ambiguous_list = _dedupe(str(word) for word in ambiguous if str(word or "").strip())
        ambiguous_canonical = {_canonical_keyword(word) for word in ambiguous_list}
        strong_list: List[str] = []
        for word in exclude:
            text = str(word or "").strip()
            if not text:
                continue
            canonical = _canonical_keyword(text)
            if canonical in ambiguous_canonical:
                continue
            strong_list.append(text)
        return _dedupe(strong_list), ambiguous_list

    @staticmethod
    def _split_list(raw: Any, default: str = "") -> List[str]:
        """把配置值归一化为字符串列表（兼容表单可能回传对象/列表）。"""
        if raw is None:
            raw = default
        if isinstance(raw, (list, tuple)):
            # 列表必须逐项归一化：整体套 _coerce_scalar 会被折叠成首项
            items = [VarietyGuard._coerce_scalar(item) for item in raw]
        else:
            text = str(VarietyGuard._coerce_scalar(raw))
            items = re.split(r"[\n,，;；]+", text)
        return [str(item).strip() for item in items if str(item).strip()]

    @staticmethod
    def _coerce_scalar(value: Any) -> Any:
        """把下拉等组件回传的对象归一化为标量（值形态可能是 {"title","value"}）。"""
        if isinstance(value, dict):
            for key in ("value", "title", "text"):
                if key in value:
                    return VarietyGuard._coerce_scalar(value[key])
            return ""
        if isinstance(value, (list, tuple)):
            for item in value:
                coerced = VarietyGuard._coerce_scalar(item)
                if coerced not in (None, ""):
                    return coerced
            return ""
        if isinstance(value, bool):
            return "true" if value else "false"
        return value

    @staticmethod
    def _coerce_int(value: Any, default: int, minimum: int, maximum: int) -> int:
        """把配置值归一化为区间内的整数。"""
        try:
            number = int(VarietyGuard._coerce_scalar(value))
        except (TypeError, ValueError):
            return default
        return max(minimum, min(maximum, number))

    # ==================== 词表同步（可选能力） ====================

    def _schedule_rule_sync(self) -> None:
        """安排一次词表镜像同步；未配置规则 ID 或宿主无调度门面时只记日志。"""
        if not self._sync_rule_id:
            return
        if add_plugin_once_job is None:
            logger.warning(
                "【综艺正片守卫】宿主未提供调度门面，无法同步词表到 %s", self._sync_rule_id
            )
            return
        scheduled = add_plugin_once_job(
            self.__class__.__name__,
            RULE_SYNC_JOB_ID,
            self._sync_rule_keywords,
            "同步非正片词表到自定义过滤规则",
            0,
        )
        if not scheduled:
            logger.warning(
                "【综艺正片守卫】调度器未运行，本次跳过词表同步（下次保存配置会自动重试）"
            )

    def _rule_target_keywords(self) -> List[str]:
        """返回本次应写入过滤规则的词表。

        强词始终写入；歧义词只在关闭「歧义词遇集号保留」时写入——规则层是单条正则，
        无法表达「歧义词遇到集号就保留」，开关开启时写进去等于在订阅搜索阶段就拒掉
        可能正确的正片。开关开启时，上一次同步进去的歧义词会被当作插件词清理掉。
        """
        words = list(self._exclude_keywords)
        if not self._keep_numbered:
            words.extend(self._ambiguous_keywords)
        return _dedupe(words)

    async def _sync_rule_keywords(self) -> None:
        """把生效词表写入目标自定义过滤规则（任何异常都只记日志）。

        强词始终同步；歧义词随「歧义词遇集号保留」开关决定是否同步（关闭时同步，
        开启时不同步并清理上次同步的歧义词）。用户手工加进该规则的条目会被保留，
        覆盖前的原文另存快照，便于回滚。
        """
        rule_id = self._sync_rule_id
        if not rule_id:
            return
        try:
            desired_words = self._rule_target_keywords()
            desired = "|".join(desired_words)
            rejected = self._rule_sync_guard(desired, desired_words)
            if rejected:
                logger.error("【综艺正片守卫】词表同步已跳过（安全闸）：%s", rejected)
                return
            if RuleHelper is None or SystemConfigKey is None or get_configured_system_config is None:
                logger.warning(
                    "【综艺正片守卫】宿主未提供规则服务，无法同步词表到 %s", rule_id
                )
                return
            rules = [rule.model_dump(exclude_none=True) for rule in RuleHelper.get_custom_rules()]
            target = next((rule for rule in rules if rule.get("id") == rule_id), None)
            if target is None:
                logger.warning(
                    "【综艺正片守卫】自定义过滤规则 %s 不存在，词表同步已跳过", rule_id
                )
                return
            current = str(target.get("exclude") or "")
            foreign = self._foreign_rule_entries(current, desired)
            merged = [item for item in foreign + desired_words if item]
            final = "|".join(merged)
            if current == final:
                return  # 已一致：静默
            if len(merged) > RULE_SYNC_MAX_TOTAL_ITEMS:
                logger.error(
                    "【综艺正片守卫】词表同步已跳过：合并后条目 %d 项超过上限 %d",
                    len(merged),
                    RULE_SYNC_MAX_TOTAL_ITEMS,
                )
                return
            try:
                re.compile(final)
            except re.error as err:
                logger.error("【综艺正片守卫】词表同步已跳过：合并后的正则不合法（%s）", err)
                return
            updated = [
                dict(rule, exclude=final) if rule.get("id") == rule_id else rule
                for rule in rules
            ]
            await get_configured_system_config().async_set_with_normalized_value(
                SystemConfigKey.CustomFilterRules, updated
            )
            added, removed = self._diff_rule_keywords(current, final)
            self._save_rule_snapshot(current)
            self.save_data(
                DATA_KEY_RULE_SYNC,
                {
                    "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "rule_id": rule_id,
                    "count": len(desired_words),
                    "strong_count": len(self._exclude_keywords),
                    "ambiguous_count": len(desired_words) - len(self._exclude_keywords),
                    "keep_numbered": self._keep_numbered,
                    "added": added,
                    "removed": removed,
                    "foreign_kept": foreign,
                    "desired": desired,
                },
            )
            if foreign:
                logger.warning(
                    "【综艺正片守卫】规则 %s 里有 %d 项不是本插件的词，已原样保留：%s",
                    rule_id,
                    len(foreign),
                    "、".join(foreign[:5]),
                )
            logger.info(
                "【综艺正片守卫】已同步 %d 项词（强词 %d、歧义词 %d）到过滤规则 %s"
                "（新增 %d、删除 %d、保留了 %d 项外部条目）",
                len(desired_words),
                len(self._exclude_keywords),
                len(desired_words) - len(self._exclude_keywords),
                rule_id,
                len(added),
                len(removed),
                len(foreign),
            )
        except Exception as err:  # noqa: BLE001 - 同步失败必须 fail-open
            logger.error(
                "【综艺正片守卫】词表同步失败（已忽略，不影响过滤）：%s", err, exc_info=True
            )

    def _foreign_rule_entries(self, current: str, desired: str) -> List[str]:
        """找出规则里「不属于本插件」的条目，供合并时原样保留。

        归属判定：上一次同步写入的词、本次期望词、内置默认词都算插件自己的；
        旧版本写入的字面量 ``E00`` / ``EP00`` 也算插件自己的（已被零集号正则取代，
        留在规则里会在搜索阶段误杀四位集号）；其余视为用户手工添加，必须保留
        （旧版本是整条覆盖，会无声抹掉用户改动）。
        """
        sync_data = self.get_data(DATA_KEY_RULE_SYNC)
        previous = ""
        if isinstance(sync_data, dict):
            previous = str(sync_data.get("desired") or "")
        owned = {_canonical_keyword(item) for item in previous.split("|") if item}
        owned |= {_canonical_keyword(item) for item in desired.split("|") if item}
        owned |= _BUILTIN_KEYWORD_CANONICAL
        owned |= set(_LEGACY_ZERO_EPISODE)
        foreign: List[str] = []
        for item in current.split("|"):
            if not item:
                continue
            if _canonical_keyword(item) in owned:
                continue
            foreign.append(item)
        return foreign

    def _save_rule_snapshot(self, exclude_text: str) -> None:
        """保存覆盖前的规则原文（保留最近若干份），供用户手工回滚。"""
        try:
            history = self.get_data(DATA_KEY_RULE_HISTORY) or []
            if not isinstance(history, list):
                history = []
            history.insert(
                0,
                {
                    "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "rule_id": self._sync_rule_id,
                    "exclude": str(exclude_text or "")[:4000],
                },
            )
            self.save_data(DATA_KEY_RULE_HISTORY, history[:RULE_SNAPSHOT_KEEP])
        except Exception as err:  # pragma: no cover - 留档失败不得阻断同步
            logger.error("【综艺正片守卫】规则原文留档失败：%s", err)

    def _rule_sync_guard(self, desired: str, words: Optional[List[str]] = None) -> str:
        """校验待写入的规则文本；返回非空字符串表示应当跳过本次同步。"""
        items = words if words is not None else self._exclude_keywords
        if not RULE_SYNC_MIN_ITEMS <= len(items) <= RULE_SYNC_MAX_ITEMS:
            return (
                f"词表项数 {len(items)} 超出安全区间 "
                f"[{RULE_SYNC_MIN_ITEMS}, {RULE_SYNC_MAX_ITEMS}]"
            )
        if any("|" in item or "\n" in item for item in items):
            return "词表存在含 | 或换行的条目（会破坏规则的单个正则结构）"
        try:
            re.compile(desired)
        except re.error as err:
            return f"拼接后的正则不合法：{err}"
        return ""

    @staticmethod
    def _diff_rule_keywords(current: str, desired: str) -> Tuple[List[str], List[str]]:
        """比较规则前后文本，返回（新增项、删除项）。"""
        before = {item for item in current.split("|") if item}
        after = {item for item in desired.split("|") if item}
        added = [item for item in after if item not in before]
        removed = [item for item in before if item not in after]
        return added, removed

    # ==================== 命令 ====================

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """注册远程命令：查询统计与重置统计。"""
        return [
            {
                "cmd": "/varietyguard_status",
                "event": EventType.PluginAction,
                "desc": "查看综艺正片守卫统计",
                "category": "插件",
                "data": {"action": "varietyguard_status"},
            },
            {
                "cmd": "/varietyguard_reset",
                "event": EventType.PluginAction,
                "desc": "重置综艺正片守卫统计",
                "category": "插件",
                "data": {"action": "varietyguard_reset"},
            },
        ]

    @eventmanager.register(EventType.PluginAction)
    def on_plugin_action(self, event: Event) -> None:
        """处理插件命令：输出统计或清空统计。"""
        event_data = getattr(event, "event_data", None) or {}
        action = event_data.get("action") if isinstance(event_data, dict) else None
        if action == "varietyguard_status":
            title = "【综艺正片守卫】运行统计"
            text = self._stats_text()
            self.post_message(
                mtype=MessageType.Plugin,
                title=title,
                text=text,
                rich_content=_text_content(title, text),
                notice_type="stats",
            )
        elif action == "varietyguard_reset":
            self.save_data(DATA_KEY_STATS, {})
            self.save_data(DATA_KEY_RECORDS, [])
            title = "【综艺正片守卫】统计已重置"
            text = "跳过统计与记录已清空。"
            self.post_message(
                mtype=MessageType.Plugin,
                title=title,
                text=text,
                rich_content=_text_content(title, text),
                notice_type="stats_reset",
            )

    def _stats_text(self) -> str:
        """生成统计文本（供命令与详情页复用）。"""
        stats = self._read_stats()
        by_keyword = stats.get("by_keyword") if isinstance(stats.get("by_keyword"), dict) else {}
        detail = "、".join(f"{k}×{v}" for k, v in list(by_keyword.items())[:10]) or "无"
        numbered_by_keyword = (
            stats.get("kept_numbered_by_keyword")
            if isinstance(stats.get("kept_numbered_by_keyword"), dict)
            else {}
        )
        numbered_detail = (
            "、".join(f"{k}×{v}" for k, v in list(numbered_by_keyword.items())[:5]) or "无"
        )
        full_skip_runs = int(stats.get("full_skip_runs") or 0)
        full_skip_line = (
            f"批次内无正片：{full_skip_runs} 次"
            f"（最近 {stats.get('last_full_skip') or '无'}"
            f"{('｜' + str(stats.get('last_full_skip_title'))) if stats.get('last_full_skip_title') else ''}）"
        )
        return (
            f"启用：{'是' if self._enabled else '否'}\n"
            f"试运行：{'是' if self._dry_run else '否'}\n"
            f"补丁状态：{self._patch_state or '未安装'}｜接缝：{self._patch_mode or '无'}"
            f"{('｜' + self._patch_message) if self._patch_message else ''}\n"
            f"词表：强词 {len(self._exclude_keywords)} 项、歧义词 {len(self._ambiguous_keywords)} 项"
            f"（歧义词遇集号保留={'是' if self._keep_numbered else '否'}）\n"
            f"累计跳过：{stats.get('total_skipped') or 0} 个文件\n"
            f"试运行命中：{stats.get('total_dry_run_hits') or 0} 个文件\n"
            f"歧义词因集号保留：{stats.get('kept_numbered') or 0} 个文件（{numbered_detail}）\n"
            f"通知去重台账：{len(self._notified_files)} 个文件"
            f"（同一文件名只通知一次，长期有效；跨种子与插件重载生效）\n"
            f"{full_skip_line}\n"
            f"最近执行：{stats.get('last_run') or '无'}\n"
            f"关键词命中：{detail}"
        )

    # ==================== API ====================

    def get_api(self) -> List[Dict[str, Any]]:
        """
        返回插件 API 列表（详情页按钮回调）。

        路由声明 ``auth="bear"``：详情页按钮面向前端发起，MP 前端每次请求自带
        ``Authorization`` 头；不声明 auth 会按默认 ``apikey`` 校验（只读 query /
        请求头），而前端把按钮参数放在请求体里 → 401「apikey 校验不通过」→ 前端
        清会话跳登录页，恢复动作根本没执行（2026-11-28 与 TgSignin 同批修复）。
        """
        return [
            {
                "path": "/restore_default_keywords",
                "endpoint": self.api_restore_default_keywords_http,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "恢复内置默认关键词",
                "description": (
                    "两阶段恢复（仅 POST，避免被预取/GET 触发）：先选中待确认，"
                    "再 confirm=1 才写回配置并立即生效"
                ),
            },
        ]

    # ==================== 默认词表与恢复 ====================

    @staticmethod
    def default_keywords() -> Dict[str, str]:
        """返回内置默认词表的文本形态（强词、歧义词、白名单），供「恢复默认」使用。

        多词表项以 LF（``chr(10)``）分隔，与配置表单默认值、文本框口径保持一致。
        """
        return {
            "exclude_keywords": chr(10).join(DEFAULT_EXCLUDE_KEYWORDS),
            "ambiguous_keywords": chr(10).join(DEFAULT_AMBIGUOUS_KEYWORDS),
            "allow_keywords": chr(10).join(DEFAULT_ALLOW_KEYWORDS),
        }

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

    def _restore_pending(self) -> Optional[Dict[str, Any]]:
        """读取待确认的「恢复默认关键词」请求；过期或形态损坏时自动作废。"""
        pending = self.get_data(DATA_KEY_RESTORE_PENDING)
        if not isinstance(pending, dict):
            return None
        stamp = pending.get("time")
        if (
            not isinstance(stamp, (int, float))
            or time.time() - stamp > RESTORE_PENDING_TTL_SECONDS
        ):
            logger.info("【综艺正片守卫】待确认的恢复默认请求已过期，自动作废")
            self._set_restore_pending(None)
            return None
        return pending

    def _set_restore_pending(self, data: Optional[Dict[str, Any]] = None) -> None:
        """写入或清除待确认状态（不传或传 None 即清除）。"""
        if not data:
            self.del_data(DATA_KEY_RESTORE_PENDING)
            return
        self.save_data(
            DATA_KEY_RESTORE_PENDING,
            {**data, "time": time.time(), "label": time.strftime("%Y-%m-%d %H:%M:%S")},
        )

    def _restore_action_nodes(self, pending: Optional[Dict[str, Any]]) -> List[dict]:
        """构造详情页的恢复入口：未选中时单按钮，已选中时「确认恢复 / 取消」两按钮。"""
        api_path = f"plugin/{self.__class__.__name__}/restore_default_keywords"

        def button(text: str, color: str, variant: str, icon: str, confirm: str) -> dict:
            """构造按钮节点：走当前登录会话，页面数据里不再携带宿主 API Token。"""
            params: Dict[str, Any] = {}
            if confirm:
                params["confirm"] = confirm
            return {
                "component": "VBtn",
                "props": {
                    "color": color,
                    "variant": variant,
                    "size": "small",
                    "class": "mr-2 mb-2",
                    "prepend-icon": icon,
                },
                "text": text,
                # 写操作只走 POST：GET 会被预取/爬虫误触发，也不该把参数留在访问日志里
                "events": {"click": {"api": api_path, "method": "post", "params": params}},
            }

        nodes: List[dict] = []
        if pending:
            nodes.append(
                {
                    "component": "VAlert",
                    "props": {
                        "type": "warning",
                        "variant": "tonal",
                        "class": "mb-3",
                        "text": (
                            "已选中待确认：恢复内置默认关键词"
                            f"（强词 {len(DEFAULT_EXCLUDE_KEYWORDS)} 项、"
                            f"歧义词 {len(DEFAULT_AMBIGUOUS_KEYWORDS)} 项），"
                            f"选中于 {pending.get('label') or '刚刚'}。"
                            "这会覆盖你手工加进「非正片关键词 / 歧义词」的词，"
                            "点「确认恢复」才会写入并生效；点「取消」放弃；"
                            f"{RESTORE_PENDING_TTL_SECONDS // 60} 分钟内未确认将自动作废。"
                        ),
                    },
                }
            )
            nodes.append(
                {
                    "component": "div",
                    # mp-action-grid：网页端无此 class（不生效）；App 端据此按自适应网格排，
                    # 避免容器被纵向堆叠。
                    "props": {"class": "d-flex align-center flex-wrap mp-action-grid"},
                    "content": [
                        button("确认恢复", "error", "flat", "mdi-check", "1"),
                        button("取消", "grey", "tonal", "mdi-close", "cancel"),
                    ],
                }
            )
            return nodes
        nodes.append(
            {
                "component": "div",
                # 同上：单个按钮也走网格，保持两端一致的按钮区语义。
                "props": {"class": "d-flex align-center flex-wrap mp-action-grid"},
                "content": [button("恢复默认关键词", "warning", "tonal", "mdi-restore", "")],
            }
        )
        return nodes

    async def api_restore_default_keywords_http(
        self, request: Request, confirm: str = ""
    ) -> Dict[str, Any]:
        """HTTP 入口：合并查询参数与 JSON 请求体后转交纯逻辑方法。

        **为什么需要这一层（2026-11-28 实测）**：MoviePilot 详情页按钮对 POST 动作把
        ``params`` 放进**请求体**，而 FastAPI 只把端点形参绑定到**查询参数**——直接在
        端点签名上写 ``confirm`` 会永远拿到空值，表现为「点确认恢复也只是重新选中」、
        恢复永不执行。此处显式读 body 后再判定，两种下发方式都能工作。

        :param request: FastAPI 请求对象（宿主注入）
        :param confirm: 兼容直接调用时显式传入的确认标记
        :return Dict[str, Any]: 与纯逻辑方法一致的响应信封
        """
        merged: Dict[str, Any] = {}
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - 空体 / 非 JSON 按无参数处理
            body = None
        if isinstance(body, dict):
            merged.update(
                {
                    str(key): value
                    for key, value in body.items()
                    if isinstance(value, (str, int, float, bool))
                }
            )
        # 查询参数优先：URL 里显式写的值与按钮参数不一致时，以可见的那个为准
        merged.update(dict(request.query_params))
        resolved = str(merged.get("confirm") if merged.get("confirm") is not None else confirm)
        return self.api_restore_default_keywords(confirm=resolved)

    def api_restore_default_keywords(self, confirm: str = "") -> Dict[str, Any]:
        """API：两阶段「恢复默认关键词」——先选中待确认，带 confirm=1 才真正写回。

        宿主详情页的按钮事件不支持确认弹窗，故用两阶段交互：第一次点击只写待确认状态
        （页面重载后出现「确认恢复 / 取消」），只有 confirm=1 且存在未过期请求时才写配置。
        """
        if confirm == "cancel":
            self._set_restore_pending(None)
            logger.info("【综艺正片守卫】已取消恢复默认关键词")
            return {"success": True, "message": "已取消恢复默认关键词", "data": None}
        if confirm != "1":
            self._set_restore_pending({"count": len(DEFAULT_EXCLUDE_KEYWORDS)})
            logger.info(
                "【综艺正片守卫】已选中待确认的恢复默认关键词（%d 项），等待确认",
                len(DEFAULT_EXCLUDE_KEYWORDS),
            )
            return {
                "success": True,
                "message": "已选中待确认，请点「确认恢复」执行",
                "data": None,
            }

        pending = self._restore_pending()
        if not pending:
            logger.warning("【综艺正片守卫】确认恢复被拒：没有未过期的待确认请求")
            return {
                "success": False,
                "message": "没有待确认的恢复请求（可能已过期），请重新点「恢复默认关键词」",
                "data": None,
            }

        patch = self.default_keywords()
        current = self.get_config() or {}
        if not isinstance(current, dict):
            current = {}
        merged = {**current, **patch}
        try:
            self.update_config(merged)
        except Exception as err:  # noqa: BLE001 - 保存失败必须回告调用方
            logger.error("【综艺正片守卫】恢复默认关键词保存失败：%s", err)
            return {"success": False, "message": f"保存失败：{err}", "data": None}
        try:
            self.init_plugin(merged)
        except Exception as err:  # noqa: BLE001 - 已保存，重载失败仅告警
            logger.error("【综艺正片守卫】恢复默认关键词后重载失败：%s", err)
            return {"success": False, "message": f"已保存但重载失败：{err}", "data": None}
        self._set_restore_pending(None)
        logger.info(
            "【综艺正片守卫】已恢复内置默认关键词：强词 %d 项、歧义词 %d 项、白名单 %d 项",
            len(DEFAULT_EXCLUDE_KEYWORDS),
            len(DEFAULT_AMBIGUOUS_KEYWORDS),
            len(DEFAULT_ALLOW_KEYWORDS),
        )
        return {
            "success": True,
            "message": (
                f"已恢复默认关键词（强词 {len(DEFAULT_EXCLUDE_KEYWORDS)} 项、"
                f"歧义词 {len(DEFAULT_AMBIGUOUS_KEYWORDS)} 项）"
            ),
            "data": None,
        }

    # ==================== 配置表单 ====================

    def get_form(self) -> Tuple[Optional[List[dict]], Dict[str, Any]]:
        """返回 Vuetify JSON 配置表单与默认值。"""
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
                                            "class": "mb-3",
                                            "text": (
                                                "整理综艺整季包时只保留正片、静默跳过非正片。"
                                                "插件只在「媒体类型=电视剧 且 分类含综艺」的整理中生效，"
                                                "被跳过的文件不会生成整理任务，因此不产生整理失败记录，"
                                                "也不移动或删除源文件（不影响做种）。"
                                                "同一整季包（同一种子）的命中会汇总成一条通知。"
                                                "首次使用建议先开试运行，观察日志确认命中范围后再关闭。"
                                            ),
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {"model": "enabled", "label": "启用插件"},
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "dry_run",
                                            "label": "试运行（只记录，不过滤）",
                                            "persistent-hint": True,
                                            "hint": "开启后仅在日志与统计里记录命中的非正片文件，不实际跳过。",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "notify",
                                            "label": "跳过时发送通知",
                                            "persistent-hint": True,
                                            "hint": "同一整季包（同一种子）的命中会汇总成一条通知；最后一条命中后再等 2 分钟发送。本批次一个正片都没保留时，即使关闭此开关也会发一条提醒。",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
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
                                            "type": "success",
                                            "variant": "tonal",
                                            "class": "mb-3",
                                            "text": "匹配规则",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextarea",
                                        "props": {
                                            "model": "exclude_keywords",
                                            "label": "非正片强词（每行一个，支持正则；命中即跳过）",
                                            "rows": 3,
                                            "auto-grow": True,
                                            "max-rows": 10,
                                        },
                                    },
                                    self._form_note(
                                        "只放「衍生内容专用词」：命中即跳过（正则、忽略大小写）。内置 40 项："
                                        "中文原样匹配，英文词自动包成「非字母边界」（多词短语可用 . _ - 空格分隔），"
                                        "零集号用 (?<![A-Za-z])E0+(?![0-9]) 只匹配 E00/E000，不会命中 S04E0012 这类四位集号。"
                                        "⚠️ 自己新增的英文词不会自动加边界，若要防误伤请照写 "
                                        "(?<![A-Za-z])Word(?![A-Za-z])；可能出现在正片标题里的词请放到下面的歧义词。"
                                    ),
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextarea",
                                        "props": {
                                            "model": "ambiguous_keywords",
                                            "label": "歧义词（每行一个；命中后再看有没有集号）",
                                            "rows": 3,
                                            "auto-grow": True,
                                            "max-rows": 10,
                                        },
                                    },
                                    self._form_note(
                                        "这些词同样会出现在正片标题/环节名里（巅峰、盛典、Live、Battle…）。"
                                        "命中后只有「文件名不带季集号、第 N 期、播出日期」时才跳过；"
                                        "带集号的一律按正片保留，避免把整集正片当成衍生内容丢掉。"
                                    ),
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "keep_numbered",
                                            "label": "歧义词遇到带集号的整集命名时保留",
                                            "persistent-hint": True,
                                            "hint": "默认开启。关闭后退回旧行为：歧义词命中即跳过（会重新出现「S04E01.巅峰对决」被误杀的情况）；"
                                            "同时把歧义词一并同步到下面指定的自定义过滤规则。",
                                        },
                                    },
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextarea",
                                        "props": {
                                            "model": "allow_keywords",
                                            "label": "正片白名单（每行一个，优先级更高）",
                                            "rows": 3,
                                            "auto-grow": True,
                                            "max-rows": 10,
                                            "persistent-hint": True,
                                            "hint": "命中白名单的文件一律保留，用于「正片花絮」这类混合命名。",
                                        },
                                    },
                                    {
                                        "component": "VCol",
                                        "props": {"cols": 12},
                                        "content": [
                                            {
                                                # 配置表单的按钮只能靠 props.onClick 的 JS 脚本，
                                                # App 原生渲染器不执行 JS，按钮会渲染成禁用态
                                                # （2026-11-26 用户实测）。改成纯数据开关：打开并保存
                                                # 即把三栏重置为内置默认词表，保存完成后开关自动复位。
                                                "component": "VSwitch",
                                                "props": {
                                                    "model": "restore_keywords",
                                                    "label": "恢复默认关键词（保存后覆盖上面三栏）",
                                                    "class": "mt-2",
                                                },
                                            },
                                            {
                                                "component": "p",
                                                "props": {"class": "text-caption text-medium-emphasis"},
                                                "text": (
                                                    f"打开开关并保存，会把上方三栏重置为内置默认词表"
                                                    f"（强词 {len(DEFAULT_EXCLUDE_KEYWORDS)} 项、"
                                                    f"歧义词 {len(DEFAULT_AMBIGUOUS_KEYWORDS)} 项、"
                                                    f"白名单 {len(DEFAULT_ALLOW_KEYWORDS)} 项）；"
                                                    "这会覆盖你手工加的词，保存完成后开关自动关闭。"
                                                    "也可以到插件详情页点「恢复默认关键词」走两阶段确认。"
                                                ),
                                            },
                                        ],
                                    },
                                ],
                            },
                        ],
                    },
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
                                            "type": "success",
                                            "variant": "tonal",
                                            "class": "mb-3",
                                            "text": "作用范围",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "scope_media_types",
                                            "label": "生效媒体类型（逗号分隔）",
                                            "persistent-hint": True,
                                            "hint": "默认「电视剧」。留空表示不限类型。",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "scope_categories",
                                            "label": "生效媒体分类（逗号分隔）",
                                            "persistent-hint": True,
                                            "hint": "默认「综艺」。只有分类包含该词的整理才会被过滤，其它内容一律放行。",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "match_full_path",
                                            "label": "匹配完整路径（默认只匹配文件名）",
                                            "persistent-hint": True,
                                            "hint": "整季包目录名常含「先导」等词，开启后会连正片一起跳过，谨慎使用。",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "keep_records",
                                            "label": "保留记录条数（0 表示不保留）",
                                            "persistent-hint": True,
                                            "hint": "仅影响详情页展示与统计记录，不影响过滤行为。",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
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
                                            "type": "success",
                                            "variant": "tonal",
                                            "class": "mb-3",
                                            "text": "词表同步（可选）",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "sync_rule_id",
                                            "label": "同步到自定义过滤规则（rule_id，留空=关闭）",
                                        },
                                    },
                                    self._form_note(
                                        "填写自定义过滤规则的 ID（如 RULE4）：插件在加载与保存配置时把生效词表写入该规则的「排除」项"
                                        "—— 强词始终同步；歧义词只在关闭「歧义词遇到带集号的整集命名时保留」时同步，"
                                        "开关开启时不同步并会清掉上次同步的歧义词（规则层无法表达「带集号保留」）。"
                                        "新增与删减都会同步、即时生效、不消耗模型额度。你手工加进该规则的条目会被保留，"
                                        "覆盖前的原文另存 5 份快照；停用插件不会自动复原规则。"
                                        "留空则完全不动作；规则不存在、词表项数超出 10~200、或拼接后的正则不合法时，"
                                        "只记日志、不改动规则。"
                                    ),
                                ],
                            },
                        ],
                    },
                ],
            }
        ], {
            "enabled": False,
            "dry_run": True,
            "notify": False,
            "exclude_keywords": "\n".join(DEFAULT_EXCLUDE_KEYWORDS),
            "ambiguous_keywords": "\n".join(DEFAULT_AMBIGUOUS_KEYWORDS),
            "allow_keywords": "\n".join(DEFAULT_ALLOW_KEYWORDS),
            "scope_media_types": DEFAULT_SCOPE_MEDIA_TYPES,
            "scope_categories": DEFAULT_SCOPE_CATEGORIES,
            "match_full_path": False,
            "keep_numbered": True,
            # 「恢复默认关键词」开关：保存时生效并自动复位（App 端替代 JS 按钮）
            "restore_keywords": False,
            "keep_records": 200,
            "sync_rule_id": "",
        }

    # ==================== 详情页 ====================

    def get_page(self) -> Optional[List[dict]]:
        """返回插件详情页（统计、恢复入口与最近记录）。"""
        records = self.get_data(DATA_KEY_RECORDS) or []
        if not isinstance(records, list):
            records = []
        pending = self._restore_pending()
        rows = []
        for record in records[:20]:
            if not isinstance(record, dict):
                continue
            rows.append(
                {
                    "component": "VAlert",
                    "props": {
                        "type": "warning" if record.get("applied") else "info",
                        "variant": "tonal",
                        "class": "mb-3",
                        "text": (
                            f"{record.get('time')}｜{record.get('title')}｜"
                            f"命中「{record.get('keyword')}」｜{record.get('name')}"
                            + ("" if record.get("applied") else "（试运行，未过滤）")
                            + ("（该批次无正片）" if record.get("scope") == "all" else "")
                        ),
                    },
                }
            )
        snapshot_nodes: List[dict] = []
        history = self.get_data(DATA_KEY_RULE_HISTORY) or []
        if isinstance(history, list) and history and isinstance(history[0], dict):
            latest = history[0]
            snapshot_nodes.append(
                {
                    "component": "VAlert",
                    "props": {
                        "type": "info",
                        "variant": "tonal",
                        "class": "mb-3",
                        "text": (
                            f"规则 {latest.get('rule_id')} 上次被覆盖前的「排除」内容"
                            f"（{latest.get('time')}，可直接复制回滚）：\n"
                            f"{(str(latest.get('exclude') or '')[:300] or '（原本为空）')}"
                        ),
                    },
                }
            )
        return [
            {
                "component": "VAlert",
                "props": {
                    "type": "info" if self._patch_state == PATCH_STATE_OK else "warning",
                    "variant": "tonal",
                    "class": "mb-3",
                    "text": self._stats_text(),
                },
            },
            *snapshot_nodes,
            {
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "variant": "tonal",
                    "class": "mb-3",
                    "text": (
                        "查看统计：远程命令 /varietyguard_status；"
                        "重置统计：远程命令 /varietyguard_reset。"
                    ),
                },
            },
            *self._restore_action_nodes(pending),
            *rows,
        ]
