# -*- coding: utf-8 -*-
"""
豆瓣开分通知：跟踪订阅资源的豆瓣评分，从「暂无评分」变为「有评分」时发送通知。

插件按豆瓣条目为追踪主键，支持一个媒体绑定多个豆瓣条目（豆瓣按季拆分的情况），
也支持多个订阅季共用同一个豆瓣条目（豆瓣整剧单条目的情况）。
"""

from __future__ import annotations

import random
import threading
import time
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from apscheduler.triggers.cron import CronTrigger

from app.plugins import _PluginBase
from app.runtime.log import logger
from app.schemas import MessageType
from app.sdk.notification import (
    NotificationBlock,
    NotificationContent,
    NotificationField,
    NotificationLink,
    PluginNotificationSample,
    PluginNotificationType,
)

from .douban_api import DoubanScoreClient
from .matcher import (
    build_ai_messages,
    episode_slot,
    narrow_by_season_year,
    normalize_title,
    parse_ai_bindings,
    season_marker,
    select_candidates,
    title_matches,
    title_pool,
)
from .version import VERSION


#: 开分通知类型
NOTICE_TYPE_OPEN = "score_open"
#: 评分变动通知类型
NOTICE_TYPE_CHANGE = "score_change"


def _text_content(title: str, text: str) -> NotificationContent:
    """
    把纯文本通知整理为结构化内容，保证纯文本回退与富文本信息量一致。

    :param title: 通知标题
    :param text: 通知正文
    :return: 结构化通知内容
    """
    blocks = [
        NotificationBlock(text=line)
        for line in str(text or "").splitlines()
        if line.strip()
    ]
    return NotificationContent(title=title, blocks=blocks)


def _content_from_dict(
    data: Any, title: str, text: str
) -> NotificationContent:
    """
    从队列持久化的结构化数据恢复通知内容，缺失时按纯文本回退。

    :param data: 队列中保存的 NotificationContent.to_dict() 结果
    :param title: 通知标题
    :param text: 通知纯文本正文
    :return: 结构化通知内容
    """
    if not isinstance(data, dict):
        return _text_content(title, text)
    blocks = [
        NotificationBlock(
            title=item.get("title"),
            text=item.get("text"),
            collapsed=bool(item.get("collapsed")),
        )
        for item in data.get("blocks") or []
        if isinstance(item, dict)
    ]
    fields = [
        NotificationField(
            label=str(item.get("label") or ""),
            value=str(item.get("value") or ""),
            full_width=bool(item.get("full_width")),
        )
        for item in data.get("fields") or []
        if isinstance(item, dict)
    ]
    links: List[NotificationLink] = []
    for item in data.get("links") or []:
        if not isinstance(item, dict):
            continue
        try:
            links.append(
                NotificationLink(
                    label=str(item.get("label") or ""),
                    url=str(item.get("url") or ""),
                )
            )
        except ValueError:
            continue
    return NotificationContent(
        title=data.get("title") or title,
        blocks=blocks,
        fields=fields,
        links=links,
        footer=data.get("footer"),
    )


class DoubanScoreWatch(_PluginBase):
    """豆瓣开分通知插件。"""

    # 插件名称
    plugin_name = "豆瓣开分通知"
    # 插件描述
    plugin_desc = "跟踪订阅资源的豆瓣评分，从无分变为有分时推送分数、评价人数与首次观测日期。"
    # 插件图标
    plugin_icon = "doubanscorewatch.png"
    # 插件版本
    plugin_version = VERSION
    # 插件作者
    plugin_author = "zkmydgth"
    # 插件配置项前缀
    plugin_config_prefix = "doubanscorewatch_"
    # 加载顺序
    plugin_order = 62
    # 可使用的用户级别
    auth_level = 1

    #: 插件状态数据键
    _STATE_KEY = "track_state"
    #: 豆瓣条目链接前缀
    _DOUBAN_URL = "https://movie.douban.com/subject/{}/"
    #: 状态展示文案
    _STATUS_LABELS = {
        "pending": "待开分",
        "scored": "已开分",
        "unmatched": "未匹配",
        "ignored": "已忽略",
    }
    #: 状态标签颜色（详情页卡片用）
    _STATUS_COLORS = {
        "pending": "primary",
        "scored": "success",
        "unmatched": "warning",
        "ignored": "grey",
    }
    #: 连续失败多少条后结束本轮，避免风控下持续打接口
    _FAILURE_BREAKER = 5
    #: 单条通知最多尝试发送次数
    _NOTICE_MAX_ATTEMPTS = 5
    #: 单条绑定保留的评分历史条数
    _HISTORY_KEEP = 30

    # 运行配置
    _enabled = False
    _notify = True
    _vote_threshold = 50
    _window_start = "21:00"
    _window_end = "23:00"
    _rounds_per_day = 1
    _keep_tracking = False
    _change_delta = 0.5
    _track_days = 90
    _auto_delete_days = 3
    _ai_enabled = False
    _ai_auto_accept = False
    _ai_max_calls = 10
    _ai_timeout = 60
    _douban_cookie = ""
    _manual_bindings = ""
    _quiet_start = ""
    _quiet_end = ""

    # 运行时状态
    _state: Dict[str, Any] = {}
    _round_lock = threading.Lock()
    _notice_lock = threading.Lock()
    _stop_event: Optional[threading.Event] = None
    _last_error = ""

    def init_plugin(self, config: dict = None) -> None:
        """根据插件配置初始化运行状态。"""
        self.stop_service()
        config = config or {}
        self._enabled = bool(config.get("enabled"))
        self._notify = bool(config.get("notify", True))
        self._vote_threshold = self._to_int(config.get("vote_threshold"), 50, 0, 100000)
        self._window_start = self._to_clock(config.get("window_start"), "21:00")
        self._window_end = self._to_clock(config.get("window_end"), "23:00")
        self._rounds_per_day = self._to_int(config.get("rounds_per_day"), 1, 1, 4)
        self._keep_tracking = bool(config.get("keep_tracking"))
        self._change_delta = self._to_float(config.get("change_delta"), 0.5, 0.1, 5.0)
        self._track_days = self._to_int(config.get("track_days"), 90, 1, 3650)
        self._auto_delete_days = self._to_int(config.get("auto_delete_days"), 3, 0, 3650)
        self._ai_enabled = bool(config.get("ai_enabled"))
        self._ai_auto_accept = bool(config.get("ai_auto_accept"))
        self._ai_max_calls = self._to_int(config.get("ai_max_calls"), 10, 1, 50)
        self._ai_timeout = self._to_int(config.get("ai_timeout"), 60, 10, 300)
        self._douban_cookie = str(config.get("douban_cookie") or "").strip()
        self._manual_bindings = str(config.get("manual_bindings") or "").strip()
        self._quiet_start = self._to_clock(config.get("quiet_start"), "")
        self._quiet_end = self._to_clock(config.get("quiet_end"), "")
        self._stop_event = threading.Event()
        self._state = self._load_state()
        self._migrate_season_bindings()
        self._apply_manual_bindings()
        self._save_state()

    def get_state(self) -> bool:
        """获取插件启用状态。"""
        return self._enabled

    @staticmethod
    def get_notification_types() -> List[PluginNotificationType]:
        """声明插件会发送的通知类型与预览样本。"""
        sample_fields = [
            NotificationField("媒体", "示例剧集（2026，电视剧）", full_width=True),
            NotificationField("豆瓣条目", "示例剧集（2026）"),
            NotificationField("豆瓣评分", "8.1 分（1200 人评价）"),
            NotificationField(
                "首次观测",
                "2026-01-01（插件首次读到有效评分的日期，非豆瓣官方开分日）",
                full_width=True,
            ),
            NotificationField("关联订阅季", "S1"),
        ]
        sample_text = (
            "媒体：示例剧集（2026，电视剧）\n"
            "豆瓣条目：示例剧集（2026）\n"
            "豆瓣评分：8.1 分（1200 人评价）\n"
            "首次观测：2026-01-01（插件首次读到有效评分的日期，非豆瓣官方开分日）\n"
            "关联订阅季：S1\n"
            "豆瓣链接：https://movie.douban.com/subject/1000001/"
        )
        open_content = NotificationContent(
            title="【豆瓣开分】示例剧集 8.1 分",
            fields=sample_fields,
            links=[NotificationLink("豆瓣链接", "https://movie.douban.com/subject/1000001/")],
        )
        change_content = NotificationContent(
            title="【豆瓣评分变动】示例剧集 7.9 → 8.3 分",
            blocks=[NotificationBlock(text="豆瓣评分发生变化：7.9 → 8.3 分（+0.4）")],
            fields=[
                NotificationField("媒体", "示例剧集（2026，电视剧）", full_width=True),
                NotificationField("豆瓣条目", "示例剧集（2026）"),
                NotificationField("豆瓣评分", "7.9 → 8.3 分（1500 人评价）"),
                NotificationField(
                    "首次观测",
                    "2026-01-01（插件首次读到有效评分的日期，非豆瓣官方开分日）",
                    full_width=True,
                ),
                NotificationField("关联订阅季", "S1"),
            ],
            links=[NotificationLink("豆瓣链接", "https://movie.douban.com/subject/1000001/")],
        )
        return [
            PluginNotificationType(
                type=NOTICE_TYPE_OPEN,
                name="豆瓣开分",
                description="追踪资源首次读到有效评分时发送。",
                sample=PluginNotificationSample(
                    title="【豆瓣开分】示例剧集 8.1 分",
                    text=sample_text,
                    content=open_content,
                ),
            ),
            PluginNotificationType(
                type=NOTICE_TYPE_CHANGE,
                name="评分变动",
                description="已开分资源的豆瓣评分变动超过阈值时发送。",
                sample=PluginNotificationSample(
                    title="【豆瓣评分变动】示例剧集 7.9 → 8.3 分",
                    text="豆瓣评分发生变化：7.9 → 8.3 分（+0.4）\n"
                    + sample_text.replace("豆瓣评分：8.1 分（1200 人评价）", "豆瓣评分：7.9 → 8.3 分（1500 人评价）"),
                    content=change_content,
                ),
            ),
        ]

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """返回插件远程命令列表。"""
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        """返回插件 API 列表。"""
        # 全部路由都面向前端详情页按钮，必须显式声明 auth="bear"：未声明时 MP 按默认
        # apikey 校验且只从 query / 请求头取 key，前端点按钮只会拿到 401 → 前端清会话
        # 跳登录页。verify_token 同时接受 JWT、X-API-KEY 与 ?apikey=，带 API Token
        # 的直连脚本不受影响。
        return [
            {
                "path": "/check_now",
                "endpoint": self.api_check_now,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "立即检查一轮豆瓣评分",
                "description": "跳过时间窗口限制，立即执行一次评分检查",
            },
            {
                "path": "/retry",
                "endpoint": self.api_retry,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "重新匹配豆瓣条目",
                "description": "清空该媒体的候选与绑定结果，下一轮重新匹配",
            },
            {
                "path": "/ignore",
                "endpoint": self.api_ignore,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "忽略该媒体",
                "description": "停止追踪指定媒体，不再检查与通知",
            },
            {
                "path": "/restore",
                "endpoint": self.api_restore,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "恢复追踪该媒体",
                "description": "把已忽略的媒体恢复为待开分状态",
            },
            {
                "path": "/bind",
                "endpoint": self.api_bind,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "手动绑定豆瓣条目",
                "description": "把指定媒体绑定到给定的豆瓣 ID，并立即检查一次",
            },
            {
                "path": "/unbind",
                "endpoint": self.api_unbind,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "解除豆瓣条目绑定",
                "description": "删除该媒体下指定豆瓣条目的绑定",
            },
            {
                "path": "/test",
                "endpoint": self.api_test,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "测试豆瓣接口",
                "description": "按豆瓣 ID 读取一次评分，验证接口与 Cookie 是否可用",
            },
        ]

    def get_service(self) -> List[Dict[str, Any]]:
        """注册插件定时服务。"""
        if not self._enabled:
            return []
        return [
            {
                "id": "DoubanScoreWatch",
                "name": "豆瓣开分检查",
                "trigger": CronTrigger.from_crontab("*/10 * * * *"),
                "func": self._tick,
                "kwargs": {},
            }
        ]

    def stop_service(self) -> None:
        """停止插件后台服务并释放运行时状态。"""
        if self._stop_event is not None:
            self._stop_event.set()
        self._last_error = ""

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """返回插件配置表单与默认配置。"""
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
                                            "text": "跟踪订阅资源的豆瓣评分：只追当前无分的条目，评分人数达到门槛后"
                                                    "视为「开分」并推送一次通知。默认每天一轮，可手动调整时段与轮数。"
                                                    "豆瓣条目不提供开分日期，通知中的日期为插件首次观测到有效评分的日期。"
                                                    "删除订阅会在下一轮同步时移除对应追踪条目；订阅完结的不删，继续追开分。",
                                        },
                                    }
                                ],
                            }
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
                                        "props": {"model": "notify", "label": "发送通知"},
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {"model": "keep_tracking", "label": "开分后继续追评分变化"},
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
                                            "model": "vote_threshold",
                                            "label": "评价人数门槛",
                                            "type": "number",
                                            "hint": "评分人数达到该值才算开分",
                                            "persistent-hint": True,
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
                                        "component": "VTextField",
                                        "props": {
                                            "model": "window_start",
                                            "label": "检查窗口开始",
                                            "type": "time",
                                            "hint": "只在这个时段内查豆瓣，轮次在窗口内随机",
                                            "persistent-hint": True,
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
                                            "model": "window_end",
                                            "label": "检查窗口结束",
                                            "type": "time",
                                            "hint": "与开始时间共同构成每天的检查时段",
                                            "persistent-hint": True,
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
                                            "model": "rounds_per_day",
                                            "label": "每天轮数",
                                            "type": "number",
                                            "hint": "1-4，轮次在窗口内随机分布",
                                            "persistent-hint": True,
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
                                            "model": "track_days",
                                            "label": "最长追踪天数",
                                            "type": "number",
                                            "hint": "仅继续追变化时生效",
                                            "persistent-hint": True,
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
                                            "model": "auto_delete_days",
                                            "label": "已开分自动删除天数",
                                            "type": "number",
                                            "hint": "已开分满 N 天后自动从列表移除，只删条目、数据保留；"
                                                    "移出后在评分变化监控期内仍会查分，评分变化照常通知并重新展示，"
                                                    "之后重新计时；0 表示不自动删除",
                                            "persistent-hint": True,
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
                                        "component": "VTextField",
                                        "props": {
                                            "model": "change_delta",
                                            "label": "评分变动提醒阈值",
                                            "type": "number",
                                            "hint": "继续追变化时，分差达到该值才提醒",
                                            "persistent-hint": True,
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
                                            "model": "quiet_start",
                                            "label": "静默开始",
                                            "type": "time",
                                            "clearable": True,
                                            "hint": "只推迟通知，不停止检查；两个框都留空即关闭，"
                                                    "只填一侧时另一侧按 00:00 / 23:59 处理",
                                            "persistent-hint": True,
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
                                            "model": "quiet_end",
                                            "label": "静默结束",
                                            "type": "time",
                                            "clearable": True,
                                            "hint": "结束早于开始表示跨零点，例如 23:00 到 08:00",
                                            "persistent-hint": True,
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
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": "静默时段说明：它只影响通知的发送时间，不影响检查。"
                                                    "静默期间插件照常查豆瓣、照常记录开分，只是把通知攒在队列里，"
                                                    "等静默结束后下一次轮询（最多 10 分钟）补发，不会丢通知。"
                                                    "两个时间都留空即关闭静默。",
                                        },
                                    }
                                ],
                            }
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
                                        "component": "VSwitch",
                                        "props": {"model": "ai_enabled", "label": "AI 介入季映射"},
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {"model": "ai_auto_accept", "label": "AI 高置信度自动绑定"},
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {"model": "ai_max_calls", "label": "每轮 AI 调用上限", "type": "number"},
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {"model": "ai_timeout", "label": "AI 超时秒数", "type": "number"},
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
                                        "component": "VTextarea",
                                        "props": {
                                            "model": "douban_cookie",
                                            "label": "自定义豆瓣 Cookie",
                                            "rows": 2,
                                            "hint": "留空则只走匿名接口；接口被风控时可用 Cookie 抓网页兜底",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            }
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
                                        "component": "VTextarea",
                                        "props": {
                                            "model": "manual_bindings",
                                            "label": "手动绑定（每行一条）",
                                            "rows": 3,
                                            "hint": "格式：媒体来源:媒体ID=豆瓣ID，例如 themoviedb:12345=34925294",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                ],
            }
        ], {
            "enabled": False,
            "notify": True,
            "keep_tracking": False,
            "vote_threshold": 50,
            "window_start": "21:00",
            "window_end": "23:00",
            "rounds_per_day": 1,
            "track_days": 90,
            "auto_delete_days": 3,
            "change_delta": 0.5,
            "quiet_start": "",
            "quiet_end": "",
            "ai_enabled": False,
            "ai_auto_accept": False,
            "ai_max_calls": 10,
            "ai_timeout": 60,
            "douban_cookie": "",
            "manual_bindings": "",
        }

    def get_page(self) -> Optional[List[dict]]:
        """返回插件详情页面：统计、操作入口与追踪列表。"""
        if not self._enabled:
            return [
                {
                    "component": "VAlert",
                    "props": {"type": "info", "text": "插件未启用，请先在设置中启用并保存配置。"},
                }
            ]
        all_entries = list((self._state.get("entries") or {}).values())
        # 自动移出列表的已开分条目不再展示，也不计入状态统计
        entries = [entry for entry in all_entries if not entry.get("archived")]
        counts = {"pending": 0, "scored": 0, "unmatched": 0, "ignored": 0}
        for entry in entries:
            status = str(entry.get("status") or "pending")
            if status in counts:
                counts[status] += 1
        header: List[dict] = [
            {
                "component": "div",
                "props": {"class": "d-flex align-center flex-wrap mb-2"},
                "content": [
                    {
                        "component": "VBtn",
                        "props": {
                            "color": "primary",
                            "variant": "flat",
                            "size": "small",
                            "prependIcon": "mdi-refresh",
                        },
                        "text": "立即检查",
                        "events": {
                            "click": {
                                "api": f"plugin/{self.__class__.__name__}/check_now",
                                "method": "get",
                                "params": {},
                            }
                        },
                    }
                ],
            },
            {
                # VChipGroup：网页端仍是横向排布的 Chip 组；App 端原生渲染为可横滑的
                # Chip 行，避免普通 div 容器被纵向堆叠成 4 行。
                "component": "VChipGroup",
                "props": {"class": "mb-2"},
                "content": [
                    self._chip(f"待开分 {counts['pending']}", "primary"),
                    self._chip(f"已开分 {counts['scored']}", "success"),
                    self._chip(f"未匹配 {counts['unmatched']}", "warning"),
                    self._chip(f"已忽略 {counts['ignored']}", "grey"),
                ],
            },
            {
                "component": "p",
                "props": {"class": "text-caption"},
                "text": self._summary_text(),
            },
        ]
        if not entries:
            header.append(
                {
                    "component": "VAlert",
                    "props": {
                        "type": "info",
                        "variant": "tonal",
                        "text": "还没有追踪记录。插件会按订阅自动建立追踪，也可以在下一轮检查前点【立即检查】。",
                    },
                }
            )
            return header
        for entry in sorted(entries, key=lambda item: str(item.get("title") or "")):
            group = [self._row_entry(entry)]
            suggested_ids = {
                str(item.get("douban_id")) for item in entry.get("ai_suggestions") or []
            }
            for suggestion in entry.get("ai_suggestions") or []:
                group.append(self._row_ai_suggestion(entry, suggestion))
            # 未匹配条目把豆瓣候选也列出来，页面可直接点选绑定
            for candidate in (entry.get("candidates") or [])[:5]:
                if str(candidate.get("douban_id")) in suggested_ids:
                    continue
                group.append(self._row_candidate(entry, candidate))
            if entry.get("status") == "unmatched" and not (entry.get("candidates") or []):
                group.append(self._row_hint(entry))
            # 条目之间加分隔线，候选 / AI 建议行留在本条目的分组内
            group[-1] = self._with_divider(group[-1])
            header.extend(group)
        return header

    @staticmethod
    def _chip(text: str, color: str) -> dict:
        """构造统计用标签组件。"""
        return {
            "component": "VChip",
            "props": {"color": color, "size": "small", "variant": "tonal"},
            "text": text,
        }

    @staticmethod
    def _short(value: Any, limit: int = 40) -> str:
        """
        压成单行并按字符数截断。

        App 端不执行 CSS 的 ``max-width`` / ``text-truncate``（2026-11-26 实测），
        7 列宽表里长文本会把后续列整体挤歪，只能在数据侧收窄。

        :param value: 原始文本
        :param limit: 最大字符数（超出补省略号）
        :return str: 单行短文本
        """

        flat = " ".join(str(value or "").split())
        if len(flat) <= limit:
            return flat
        return flat[: max(1, limit - 1)] + "…"

    def _card(self, children: List[dict], indent: bool = False) -> dict:
        """
        构造一条记录的卡片块。

        2026-11-26 由 7 列表格行改为纵向卡片：App 端按行内容自适应列宽、又不认
        ``max-width``，宽表里同一列在不同行会左右漂移。

        :param children: 卡片内的节点
        :param indent: 是否缩进（候选 / AI 建议行用）
        :return dict: div 节点
        """

        return {
            "component": "div",
            "props": {"class": "ml-4 mb-2 pb-2" if indent else "mb-2 pb-2"},
            "content": children,
        }

    @staticmethod
    def _head_line(text: str, chip: str = "", color: str = "secondary") -> dict:
        """
        构造记录标题行：左侧标题 + 可选状态标签。

        :param text: 标题文字
        :param chip: 状态标签文字（空则不渲染）
        :param color: 状态标签颜色
        :return dict: div 节点
        """

        content = [
            {"component": "p", "props": {"class": "mb-0 mr-2 font-weight-medium"}, "text": text}
        ]
        if chip:
            content.append(DoubanScoreWatch._chip(chip, color))
        return {
            "component": "div",
            "props": {"class": "d-flex align-center flex-wrap"},
            "content": content,
        }

    @staticmethod
    def _caption(text: str) -> dict:
        """
        构造次要信息行（小号灰字）。

        :param text: 文字内容
        :return dict: p 节点
        """

        return {
            "component": "p",
            "props": {"class": "mb-0 text-caption text-medium-emphasis"},
            "text": text,
        }

    def _row_entry(self, entry: Dict[str, Any]) -> dict:
        """构造单个媒体的记录卡片（原 7 列表格行，2026-11-26 改）。"""
        bindings = entry.get("bindings") or []
        binding = bindings[0] if bindings else {}
        title = str(entry.get("title") or "")
        meta = " / ".join(
            part
            for part in [
                str(entry.get("type") or ""),
                str(entry.get("year") or ""),
                ("S" + ",".join(str(s) for s in entry.get("seasons") or [])) if entry.get("seasons") else "",
            ]
            if part
        )
        status_key = str(entry.get("status") or "pending")
        status_text = self._STATUS_LABELS.get(status_key, status_key)
        douban_text = "豆瓣：未绑定"
        if binding:
            douban_text = "豆瓣：" + self._short(binding.get("title") or binding.get("douban_id") or "-", 32)
            if len(bindings) > 1:
                douban_text += f" 等 {len(bindings)} 个条目"
        rating = binding.get("rating")
        score_text = f"评分 {float(rating):.1f}" if rating else "暂无评分"
        votes_text = f"{binding.get('votes')} 人" if binding.get("votes") else "人数未计"
        children: List[dict] = [
            self._head_line(
                self._short(title, 30),
                status_text,
                self._STATUS_COLORS.get(status_key, "primary"),
            )
        ]
        if meta:
            children.append(self._caption(meta))
        children.append({"component": "p", "props": {"class": "mb-0 mt-1"}, "text": douban_text})
        children.append(
            self._caption(
                f"{score_text} · {votes_text} · 最后检查 {self._short(entry.get('last_check') or '-', 20)}"
            )
        )
        if binding.get("match_note"):
            children.append(self._caption(f"匹配依据：{self._short(binding.get('match_note'), 40)}"))
        notes = self._entry_notes(entry, binding)
        if notes:
            children.append(self._caption("；".join(notes)))
        children.append(
            {
                "component": "div",
                "props": {"class": "d-flex align-center flex-wrap mt-1 mp-action-grid"},
                "content": self._entry_actions(entry),
            }
        )
        return self._card(children)

    def _entry_notes(self, entry: Dict[str, Any], binding: Dict[str, Any]) -> List[str]:
        """
        汇总条目卡片的补充说明（未匹配原因、退避、完结等）。

        :param entry: 追踪条目
        :param binding: 首个豆瓣绑定（无绑定时为空字典）
        :return List[str]: 说明片段
        """

        unmatched = entry.get("status") == "unmatched"
        notes: List[str] = []
        if unmatched and entry.get("match_reason"):
            notes.append(f"未匹配：{self._short(entry.get('match_reason'), 30)}")
        if unmatched and entry.get("next_try"):
            notes.append(f"{str(entry.get('next_try'))[:16]} 后重试")
        if binding.get("pre_scored"):
            notes.append("绑定前已有评分")
        if entry.get("sub_completed"):
            notes.append("订阅已完结")
        return notes

    def _entry_actions(self, entry: Dict[str, Any]) -> List[dict]:
        """
        构造条目卡片的操作按钮（忽略态只给「恢复」）。

        :param entry: 追踪条目
        :return List[dict]: 按钮节点
        """

        key = str(entry.get("key") or "")
        if entry.get("status") == "ignored":
            return [self._action_button("恢复", "success", "restore", {"key": key}, "mdi-restore")]
        return [
            self._action_button("重匹配", "primary", "retry", {"key": key}, "mdi-magnify"),
            self._action_button("忽略", "grey", "ignore", {"key": key}, "mdi-eye-off"),
        ]

    def _row_ai_suggestion(self, entry: Dict[str, Any], suggestion: Dict[str, Any]) -> dict:
        """构造 AI 建议绑定卡片，供人工一键确认。"""
        key = str(entry.get("key") or "")
        douban_id = str(suggestion.get("douban_id") or "")
        text = (
            f"AI 建议：{self._short(suggestion.get('title') or douban_id, 26)}"
            f"（{suggestion.get('year') or '年份未知'}，置信度 {suggestion.get('confidence', 0)}）"
        )
        return self._card(
            [
                self._caption(text),
                {
                    "component": "div",
                    "props": {"class": "d-flex align-center flex-wrap mp-action-grid"},
                    "content": [
                        self._action_button(
                            "确认绑定",
                            "warning",
                            "bind",
                            {"key": key, "douban_id": douban_id},
                            "mdi-link-variant",
                        )
                    ],
                },
            ],
            indent=True,
        )

    def _row_candidate(self, entry: Dict[str, Any], candidate: Dict[str, Any]) -> dict:
        """
        构造豆瓣候选卡片，供人工点选绑定。

        :param entry: 追踪条目
        :param candidate: 豆瓣候选
        :return: 卡片节点
        """
        key = str(entry.get("key") or "")
        douban_id = str(candidate.get("douban_id") or "")
        rating = candidate.get("rating") or 0
        votes = candidate.get("votes") or 0
        score_text = f"{rating} 分 / {votes} 人" if rating else "暂无评分"
        text = (
            f"候选：{self._short(candidate.get('title') or douban_id, 26)}"
            f"（{candidate.get('year') or '年份未知'}，{score_text}，豆瓣 {douban_id}）"
        )
        return self._card(
            [
                self._caption(text),
                {
                    "component": "div",
                    "props": {"class": "d-flex align-center flex-wrap mp-action-grid"},
                    "content": [
                        self._action_button(
                            "绑定",
                            "primary",
                            "bind",
                            {"key": key, "douban_id": douban_id},
                            "mdi-link-variant",
                        )
                    ],
                },
            ],
            indent=True,
        )

    def _row_hint(self, entry: Dict[str, Any]) -> dict:
        """
        构造未搜到条目时的提示卡片。

        :param entry: 追踪条目
        :return: 卡片节点
        """
        text = (
            f"未搜到豆瓣条目：{entry.get('title')}（{entry.get('year') or '年份未知'}）。"
            "可点该行【重匹配】再试，或在设置页「手动绑定」里填「媒体来源:媒体ID=豆瓣ID」。"
        )
        return self._card([self._caption(text)], indent=True)

    @staticmethod
    def _with_divider(card: dict) -> dict:
        """
        给条目分组的最后一张卡片加分隔线，避免相邻条目在列表里粘连。

        :param card: 卡片节点
        :return: 同一个卡片节点
        """
        border = "border-bottom: 1px solid rgba(var(--v-border-color, 0, 0, 0), var(--v-border-opacity, 0.12));"
        props = card.setdefault("props", {})
        style = str(props.get("style") or "").strip()
        props["style"] = f"{style} {border}".strip()
        return card

    def _action_button(self, text: str, color: str, action: str, params: Dict[str, Any], icon: str) -> dict:
        """
        构造行内操作按钮。

        不再携带 ``apikey``：插件接口已改用 Bearer 鉴权，前端每次请求自带
        ``Authorization`` 头。旧实现把管理员 API Token 写进页面 JSON，等于让令牌
        明文出现在页面响应、浏览器缓存与开发者工具里（2026-11-28 移除）。
        """
        payload: Dict[str, Any] = {}
        payload.update(params)
        return {
            "component": "VBtn",
            "props": {
                "color": color,
                "variant": "text",
                "size": "x-small",
                "prependIcon": icon,
            },
            "text": text,
            "events": {
                "click": {
                    "api": f"plugin/{self.__class__.__name__}/{action}",
                    "method": "get",
                    "params": payload,
                }
            },
        }

    def _summary_text(self) -> str:
        """生成页面顶部的运行摘要。"""
        state = self._state or {}
        last_round = state.get("last_round") or "尚未执行"
        last_result = state.get("last_result") or "无"
        plan = state.get("plan") or {}
        times = "、".join(plan.get("times") or []) or "待生成"
        lines = [
            f"上次检查：{last_round}｜结果：{last_result}｜今日计划：{times}｜"
            f"评价人数门槛：{self._vote_threshold}｜AI 季映射：{'开' if self._ai_enabled else '关'}"
        ]
        sync_error = str(state.get("last_sync_error") or "")
        if sync_error:
            at = state.get("last_sync_error_at") or "时间未知"
            lines.append(f"订阅同步异常：{sync_error}（{at}）")
        if self._last_error:
            lines.append(f"上一轮异常：{self._last_error}")
        zero_rounds = int(state.get("zero_match_rounds") or 0)
        if zero_rounds >= 2:
            lines.append(f"已连续 {zero_rounds} 轮没有任何新匹配，请检查豆瓣接口或手动绑定")
        archived_count = sum(
            1
            for item in (state.get("entries") or {}).values()
            if isinstance(item, dict) and item.get("archived")
        )
        if archived_count:
            lines.append(f"已自动移出列表的已开分记录：{archived_count} 条（数据保留）")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # 调度与检查
    # ------------------------------------------------------------------

    def _tick(self) -> None:
        """定时入口：判断是否到点，满足条件时执行一轮检查。"""
        if not self._enabled:
            return
        now = datetime.now()
        state = self._state or self._load_state()
        self._ensure_plan(state, now)
        self._state = state
        done = self._rounds_done(state, now.date())
        if done >= self._rounds_per_day:
            self._note_once(
                state,
                "done",
                f"今日定时检查已完成 {done}/{self._rounds_per_day} 轮，跳过",
            )
            self._flush_notices(state)
            return
        if not self._in_window(now, self._window_start, self._window_end):
            self._note_once(
                state,
                "outside",
                f"当前 {now:%H:%M} 不在检查窗口 {self._window_start}-{self._window_end}，跳过",
            )
            self._flush_notices(state)
            return
        planned = self._next_plan_time(state, now)
        if planned is None:
            self._note_once(state, "noplan", "今日没有待执行计划，跳过")
            self._flush_notices(state)
            return
        if now < planned:
            self._note_once(state, "wait", f"等待今日计划时间 {planned:%H:%M}（当前 {now:%H:%M}）")
            self._flush_notices(state)
            return
        self._run_round(state, now)
        self._flush_notices(state)

    def _note_once(self, state: Dict[str, Any], key: str, message: str) -> None:
        """
        同一自然日、同一原因只记一次 INFO 日志，避免每十分钟刷屏。

        :param state: 插件状态字典
        :param key: 原因标识
        :param message: 日志正文
        """
        today = date.today().isoformat()
        logged = state.setdefault("logged_reasons", {})
        if logged.get(key) == today:
            return
        logged[key] = today
        state["logged_reasons"] = {name: day for name, day in logged.items() if day == today}
        self._save_state(state)
        logger.info(f"【豆瓣开分】{message}")

    def _run_round(
        self,
        state: Dict[str, Any],
        now: Optional[datetime] = None,
        scheduled: bool = True,
    ) -> str:
        """
        执行一轮完整检查。

        :param state: 插件状态字典
        :param now: 当前时间，缺省取系统时间
        :param scheduled: 是否为定时轮次；手动检查不占用当天轮次
        :return: 本轮结果摘要
        """
        if not self._round_lock.acquire(blocking=False):
            return "上一轮仍在执行"
        try:
            now = now or datetime.now()
            self._state = state
            client = DoubanScoreClient(cookie=self._douban_cookie)
            entries = state.setdefault("entries", {})
            synced, removed = self._sync_subscriptions(entries)
            # 订阅同步后条目才存在，此时再应用一次配置里的手动绑定
            self._apply_manual_bindings()
            # 已开分超过自动删除天数的条目移出列表，数据仍保留在状态里
            archived = self._archive_scored_entries(state, now)
            ai_budget = [self._ai_max_calls]
            matched = 0
            checked = 0
            aborted = False
            notices_before = len(state.get("pending_notices") or [])
            for entry in entries.values():
                if self._should_stop():
                    aborted = True
                    break
                # 已移出列表的条目仍在监控期内继续查分，评分变化会通知并重新展示
                if entry.get("status") in ("ignored",):
                    continue
                try:
                    if not entry.get("bindings"):
                        if entry.get("archived"):
                            continue
                        # 匹配失败过的条目按退避间隔重试，避免每轮都打豆瓣
                        if not self._match_due(entry, now):
                            continue
                        if self._match_entry(entry, client, ai_budget):
                            matched += 1
                        # 刚绑定成功的条目同一轮就查一次分，避免手动检查要等下一轮
                        if not entry.get("bindings"):
                            continue
                    self._check_entry(entry, client, state)
                    checked += 1
                except Exception as error:  # noqa: BLE001 - 单条媒体失败不影响其它条目
                    logger.warning(f"【豆瓣开分】处理 {entry.get('title')} 失败：{error}")
                    continue
                failures = int(getattr(client, "consecutive_failures", 0) or 0)
                if failures >= self._FAILURE_BREAKER:
                    aborted = True
                    logger.warning(f"【豆瓣开分】豆瓣连续 {failures} 次请求失败，本轮提前结束")
                    break
                # 豆瓣接口没有公开配额，逐条降速避免连续请求触发风控
                time.sleep(random.uniform(1.0, 2.0))
            if self._should_stop():
                logger.info("【豆瓣开分】插件已停用或重载，本轮中止")
                return "插件已停用或重载，本轮中止"
            # 只统计本轮真正入队的开分通知，预开分与评分不足都不算
            opened = max(0, len(state.get("pending_notices") or []) - notices_before)
            unmatched = sum(1 for item in entries.values() if item.get("status") == "unmatched")
            if unmatched and not matched:
                state["zero_match_rounds"] = int(state.get("zero_match_rounds") or 0) + 1
            else:
                state["zero_match_rounds"] = 0
            state["last_round"] = now.strftime("%Y-%m-%d %H:%M")
            if scheduled:
                self._mark_round_done(state, now.date())
            summary = (
                f"同步 {synced} 条订阅，删除 {removed} 条已退订，"
                f"匹配 {matched} 条，检查 {checked} 条，开分 {opened} 条"
            )
            if archived:
                summary = f"{summary}，自动移出已开分 {archived} 条"
            if aborted:
                summary = f"{summary}（豆瓣连续失败，提前结束）"
            state["last_result"] = summary
            self._save_state(state)
            logger.info(f"【豆瓣开分】本轮完成：{summary}")
            return summary
        except Exception as error:  # noqa: BLE001 - 单轮失败不打断定时服务
            self._last_error = str(error)
            logger.error(f"【豆瓣开分】检查失败：{error}")
            return f"检查失败：{error}"
        finally:
            self._round_lock.release()

    def _sync_subscriptions(self, entries: Dict[str, Any]) -> tuple[int, int]:
        """
        按订阅表建立或更新追踪条目。

        订阅被删除后同步移除对应条目；因订阅完结而消失的条目保留下来继续追开分，
        因为宿主完成订阅时只写订阅历史并删除订阅记录。

        :param entries: 追踪条目字典
        :return: (本次涉及的订阅数量, 本轮删除的已退订条目数量)
        """
        try:
            subscriptions = self._load_subscriptions()
        except Exception as error:  # noqa: BLE001 - 订阅读取失败时保留既有追踪
            logger.warning(f"【豆瓣开分】读取订阅失败：{error}")
            self._record_sync_error(f"读取订阅失败：{error}")
            return 0, 0
        self._record_sync_error("")
        seen_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        seen: set[str] = set()
        seasons_seen: Dict[str, set] = {}
        for sub in subscriptions:
            media_type = str(getattr(sub, "type", "") or "")
            if media_type not in ("电影", "电视剧"):
                continue
            media_source = str(getattr(sub, "media_source", "") or "")
            media_id = str(getattr(sub, "media_id", "") or "")
            if not media_id:
                continue
            key = f"{media_source}:{media_id}"
            seen.add(key)
            entry = entries.get(key)
            if entry is None:
                entry = {
                    "key": key,
                    "media_source": media_source,
                    "media_id": media_id,
                    "type": media_type,
                    "title": str(getattr(sub, "name", "") or ""),
                    "year": str(getattr(sub, "year", "") or ""),
                    "episode_group": getattr(sub, "episode_group", None),
                    "seasons": [],
                    "status": "pending",
                    "bindings": [],
                    "candidates": [],
                    "ai_suggestions": [],
                    "sub_seen_at": seen_at,
                    "tries": 0,
                    "last_check": "",
                }
                entries[key] = entry
            season = getattr(sub, "season", None)
            if isinstance(season, int):
                seasons_seen.setdefault(key, set()).add(season)
            entry["total_episode"] = getattr(sub, "total_episode", None)
            entry["lack_episode"] = getattr(sub, "lack_episode", None)
            entry["sub_state"] = str(getattr(sub, "state", "") or "")
            entry["episode_group"] = getattr(sub, "episode_group", None)
            # 记录最后一次看到该订阅的时间，用于区分「完结」和「删除」
            entry["sub_seen_at"] = seen_at
            # 重新订阅后回到活动订阅，原先的完结标记不再生效
            entry["sub_completed"] = False
        # 季号按当前订阅重建，退订某一季不再残留在关联季里
        for key, seasons in seasons_seen.items():
            entries[key]["seasons"] = sorted(seasons)
        removed = 0
        for key in list(entries):
            if key in seen:
                continue
            entry = entries[key]
            if self._is_subscription_completed(entry):
                entry["sub_completed"] = True
                continue
            if entry.get("archived"):
                # 已自动移出列表的条目保留数据，不随退订删除
                continue
            entries.pop(key, None)
            removed += 1
        return len(seen), removed

    def _record_sync_error(self, message: str) -> None:
        """
        记录最近一次订阅同步结果，供页面与排查使用。

        :param message: 失败原因；空字符串表示本次成功
        """
        state = self._state
        if not isinstance(state, dict):
            return
        if not message:
            state.pop("last_sync_error", None)
            state.pop("last_sync_error_at", None)
            return
        state["last_sync_error"] = message
        state["last_sync_error_at"] = datetime.now().strftime("%Y-%m-%d %H:%M")

    @staticmethod
    def _load_subscriptions() -> List[Any]:
        """读取宿主订阅表。"""
        from app.db.subscribe_oper import SubscribeOper

        return SubscribeOper().list() or []

    def _is_subscription_completed(self, entry: Dict[str, Any]) -> bool:
        """
        判断已消失的订阅是「完结」还是「被删除」。

        宿主完成订阅时写订阅历史并删除订阅记录，普通删除不写历史。只看「有没有
        历史」会把「完结后又重新订阅、再手动删除」误判成完结，所以再比对完结时间
        与最后一次看到该订阅的时间：完结时间更早说明那条历史属于上一轮订阅。
        读历史失败时按完结处理，宁可保留也不误删仍在用的条目。

        :param entry: 追踪条目
        :return: 是否按完结保留条目
        """
        if entry.get("sub_completed"):
            return True
        try:
            finished_at = self._completion_finished_at(entry)
        except Exception as error:  # noqa: BLE001 - 历史不可读时保守保留
            logger.warning(f"【豆瓣开分】读取订阅完成历史失败，保留 {entry.get('title')}：{error}")
            return True
        if finished_at is None:
            return False
        seen_at = self._parse_timestamp(entry.get("sub_seen_at"))
        if seen_at is None:
            return True
        return finished_at >= seen_at

    @staticmethod
    def _completion_finished_at(entry: Dict[str, Any]) -> Optional[datetime]:
        """
        读取该媒体最近一次订阅完结时间。

        :param entry: 追踪条目
        :return: 完结时间；没有任何完结记录时为 None
        """
        from app.db.oper.subscribehistory import SubscribeHistoryOper
        from app.schemas.query import QueryPageRequest, SubscriptionHistoryFilter

        oper = SubscribeHistoryOper()
        seasons = [season for season in entry.get("seasons") or [] if isinstance(season, int)]
        finished_at: Optional[datetime] = None
        for season in seasons or [None]:
            records, _total = oper.query(
                SubscriptionHistoryFilter(
                    media_source=str(entry.get("media_source") or ""),
                    media_id=str(entry.get("media_id") or ""),
                    season=season,
                    episode_group=entry.get("episode_group") or None,
                ),
                QueryPageRequest(page=1, count=1),
            )
            for record in records or []:
                moment = DoubanScoreWatch._parse_timestamp(getattr(record, "date", None))
                if moment and (finished_at is None or moment > finished_at):
                    finished_at = moment
        return finished_at

    @staticmethod
    def _parse_timestamp(value: Any) -> Optional[datetime]:
        """
        解析宿主历史与插件状态里的时间文本。

        :param value: 时间文本
        :return: 解析结果；无法解析时为 None
        """
        text = str(value or "").strip()
        if not text:
            return None
        for pattern in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                return datetime.strptime(text, pattern)
            except ValueError:
                continue
        return None

    def _should_stop(self) -> bool:
        """判断插件是否已被停用或重载。"""
        return bool(self._stop_event is not None and self._stop_event.is_set())

    def _match_due(self, entry: Dict[str, Any], now: Optional[datetime] = None) -> bool:
        """
        判断未匹配条目是否到了重试时间。

        :param entry: 追踪条目
        :param now: 当前时间，缺省取系统时间
        :return: 可以重试时为 True
        """
        planned = self._parse_timestamp(entry.get("next_try"))
        if planned is None:
            return True
        return (now or datetime.now()) >= planned

    def _defer_match(self, entry: Dict[str, Any]) -> None:
        """
        匹配失败后按次数退避，避免每轮都重复搜索豆瓣。

        :param entry: 追踪条目
        """
        tries = int(entry.get("tries") or 0) + 1
        entry["tries"] = tries
        moment = datetime.now() + timedelta(days=min(tries, 3))
        entry["next_try"] = moment.strftime("%Y-%m-%d %H:%M:%S")

    def _match_entry(
        self,
        entry: Dict[str, Any],
        client: DoubanScoreClient,
        ai_budget: List[int],
    ) -> bool:
        """
        为尚未绑定豆瓣条目的媒体尝试匹配。

        :param entry: 追踪条目
        :param client: 豆瓣查询客户端
        :param ai_budget: 本轮剩余 AI 调用次数
        :return: 是否成功绑定
        """
        if entry.get("manual_skip"):
            return False
        if str(entry.get("media_source")) == "douban":
            douban_id = str(entry.get("media_id") or "")
            detail = client.detail(douban_id, str(entry.get("type") or ""))
            candidate: Dict[str, Any] = {
                "douban_id": douban_id,
                "title": entry.get("title"),
                "year": entry.get("year"),
                "type": entry.get("type"),
            }
            if detail:
                # 豆瓣来源的订阅本身就带分，先读现状避免误判成刚开分
                candidate.update(
                    {
                        "rating": detail.get("rating") or 0,
                        "votes": detail.get("votes") or 0,
                    }
                )
            self._bind(entry, candidate, "id")
            return True
        candidates = client.search(str(entry.get("title") or ""), str(entry.get("type") or ""))
        seasons = entry.get("seasons") or []
        # 单季订阅按季对齐豆瓣条目；多季订阅按整剧条目处理
        wanted_season = seasons[0] if len(seasons) == 1 else None
        aliases = self._entry_aliases(entry, allow_fetch=False)
        auto, pool, note = self._resolve_candidates(
            entry, candidates, client, wanted_season, aliases
        )
        if (
            not auto
            and candidates
            and not any(
                title_matches(item.get("title"), title_pool(entry.get("title"), aliases))
                for item in candidates
            )
        ):
            # 豆瓣用的是另一套译名（如「航海王重制版」vs「海贼王 重制版」）：
            # 取 TMDB 别名再匹配一次，别名只在首次需要时拉取并缓存到条目
            fetched = self._entry_aliases(entry, allow_fetch=True)
            if fetched:
                auto, pool, note = self._resolve_candidates(
                    entry, candidates, client, wanted_season, fetched
                )
        if auto:
            self._bind(entry, auto, "search")
            entry["bindings"][-1]["match_note"] = note
            return True
        entry["candidates"] = pool
        if pool and self._ai_enabled and ai_budget[0] > 0:
            ai_budget[0] -= 1
            suggestions = self._ai_bind(entry, pool, client)
            if suggestions:
                if self._ai_auto_accept and max(s.get("confidence", 0) for s in suggestions) >= 0.8:
                    pool_map = {str(item.get("douban_id")): item for item in pool}
                    for suggestion in suggestions:
                        candidate = pool_map.get(str(suggestion.get("douban_id")))
                        if candidate:
                            self._bind(entry, candidate, "ai", suggestion.get("seasons"))
                    return bool(entry.get("bindings"))
                entry["ai_suggestions"] = suggestions
        # 搜不到条目也算未匹配：页面要能看到并手动处理，而不是误显示成「待开分」
        entry["status"] = "unmatched"
        entry["match_reason"] = (
            f"{len(pool)} 个候选待确认" if pool else (note or "豆瓣未搜到条目")
        )
        entry["last_check"] = datetime.now().strftime("%Y-%m-%d %H:%M")
        self._defer_match(entry)
        return False

    def _entry_aliases(self, entry: Dict[str, Any], allow_fetch: bool = True) -> List[str]:
        """
        取得媒体的 TMDB 别名，用于比对豆瓣采用的另一套译名。

        同一部作品常有多套中文译名（如「航海王重制版」与「海贼王 重制版」），
        豆瓣条目可能只用其中一套，只按订阅标题比对会漏掉正确条目。
        别名只在该条目首次需要时拉取一次并缓存，取不到时不写缓存，下一轮再试。

        :param entry: 追踪条目
        :param allow_fetch: 为 False 时只读已缓存的别名，不发请求
        :return: 别名列表（不含与订阅标题相同的项）；非 TMDB 来源或获取失败时返回空列表
        """
        cached = entry.get("aliases")
        if isinstance(cached, list) and cached:
            return [str(item) for item in cached if str(item or "").strip()]
        if not allow_fetch:
            return []
        media_source = str(entry.get("media_source") or "").strip()
        media_id = str(entry.get("media_id") or "").strip()
        if media_source != "themoviedb" or not media_id.isdigit():
            return []
        try:
            from app.modules.themoviedb.tmdbapi import TmdbApi
            from app.schemas.types import MediaType

            meta_type = (
                MediaType.TV if str(entry.get("type") or "") == "电视剧" else MediaType.MOVIE
            )
            info = TmdbApi().get_info(meta_type, int(media_id)) or {}
            names = [
                str(name).strip()
                for name in (info.get("names") or [])
                if str(name or "").strip()
            ]
        except Exception as error:  # noqa: BLE001 - 别名仅辅助匹配，失败不阻断匹配流程
            logger.warning(f"【豆瓣开分】读取 {entry.get('key')} 的 TMDB 别名失败：{error}")
            return []
        title_norm = normalize_title(entry.get("title"))
        aliases: List[str] = []
        for name in names:
            normalized = normalize_title(name)
            if not normalized or normalized == title_norm:
                continue
            if all(normalize_title(existing) != normalized for existing in aliases):
                aliases.append(name)
        if aliases:
            entry["aliases"] = aliases[:12]
        return aliases

    def _resolve_candidates(
        self,
        entry: Dict[str, Any],
        candidates: List[Dict[str, Any]],
        client: DoubanScoreClient,
        wanted_season: Optional[int],
        aliases: Optional[List[str]] = None,
    ) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]], str]:
        """
        在候选中确定要绑定的豆瓣条目。

        优先级：季标记且集数能覆盖当前进度 → 按累计集数区间定位 → 标题与年份。
        长篇动画常见「TMDB 一季、豆瓣拆成第一季/年番1/年番2」，必须按集数区间落位。

        :param entry: 追踪条目
        :param candidates: 豆瓣候选
        :param client: 豆瓣查询客户端，用于补齐条目集数
        :param wanted_season: 单季订阅的季号
        :param aliases: 订阅媒体的别名（TMDB 译名）
        :return: (自动绑定条目或 None, 候选列表, 判定说明)
        """
        if not candidates:
            return None, [], "豆瓣未搜到条目"
        titles = title_pool(entry.get("title"), aliases)
        narrowed = self._narrow_by_season_year(entry, candidates, wanted_season, titles)
        if candidates and not narrowed:
            # 同名条目都早于当季：豆瓣还没有该季条目，不能退回绑旧季
            return None, [], f"豆瓣暂无第{wanted_season}季条目，未绑定旧季条目"
        candidates = narrowed
        current_episode = self._current_episode(entry)
        # 没有集数信息时退回纯标题/年份匹配
        if not current_episode:
            result = select_candidates(
                candidates,
                str(entry.get("title") or ""),
                entry.get("year"),
                wanted_season,
                aliases=aliases,
            )
            return result.get("auto"), result.get("candidates") or [], str(result.get("reason") or "")
        enriched = self._enrich_candidates(entry, candidates, client)
        if wanted_season:
            same = [
                item
                for item in enriched
                if season_marker(item.get("title")) == wanted_season
                and title_matches(item.get("title"), titles)
            ]
            if len(same) == 1:
                episodes = same[0].get("episodes")
                if not episodes or episodes >= current_episode:
                    return same[0], [], f"第{wanted_season}季命中（{episodes or '集数未知'}集）"
            if len(same) > 1:
                return None, same[:5], f"豆瓣有多个第{wanted_season}季候选"
        # 累计集数落位只对首季或未知季成立：订阅第 N 季时 current_episode 是季内集号，
        # 从第 1 集开始累加会把它落进第一季条目
        if not wanted_season or wanted_season <= 1:
            hit = episode_slot(enriched, current_episode)
            if hit:
                return (
                    hit,
                    [],
                    f"按集数区间匹配：第 {hit.get('episode_start')}-{hit.get('episode_end')} 集 → "
                    f"{hit.get('title')}（当前第 {current_episode} 集）",
                )
        result = select_candidates(
            enriched,
            str(entry.get("title") or ""),
            entry.get("year"),
            wanted_season,
            aliases=aliases,
        )
        if result.get("auto"):
            return result.get("auto"), [], str(result.get("reason") or "")
        return None, (result.get("candidates") or enriched)[:5], str(result.get("reason") or "")

    def _narrow_by_season_year(
        self,
        entry: Dict[str, Any],
        candidates: List[Dict[str, Any]],
        wanted_season: Optional[int],
        titles: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """
        单季订阅第 2 季及以后时，排除明显属于前几季的同名条目。

        订阅里的 year 是整剧首播年，而豆瓣条目年份是该条目首播年。同一基名下
        存在多条候选时，早于「整剧首播年 + 季号 - 1」的条目基本是前几季，
        保留它们会让「标题完全一致 + 年份接近」的旧季条目被误判为唯一命中。
        收窄后为空表示豆瓣还没有当季条目，上层据此停止绑定，而不是退回旧季。

        :param entry: 追踪条目
        :param candidates: 豆瓣候选
        :param wanted_season: 单季订阅的季号
        :param titles: 待比对标题池（订阅标题与别名），缺省只用订阅标题
        :return: 收窄后的候选；条件不适用时原样返回，收窄后可能为空列表
        """
        if not wanted_season or wanted_season < 2 or len(candidates) < 2:
            return candidates
        return narrow_by_season_year(
            candidates,
            str(entry.get("title") or ""),
            entry.get("year"),
            wanted_season,
            titles,
        )

    def _current_episode(self, entry: Dict[str, Any]) -> int:
        """
        计算订阅当前进度到第几集。

        :param entry: 追踪条目
        :return: 集号；信息不足时返回 0
        """
        total = entry.get("total_episode")
        lack = entry.get("lack_episode")
        if isinstance(total, int) and isinstance(lack, int) and total > 0 and 0 <= lack <= total:
            return total - lack
        return 0

    def _enrich_candidates(
        self,
        entry: Dict[str, Any],
        candidates: List[Dict[str, Any]],
        client: DoubanScoreClient,
    ) -> List[Dict[str, Any]]:
        """
        为候选补充豆瓣条目的集数与年份。

        :param entry: 追踪条目
        :param candidates: 豆瓣候选
        :param client: 豆瓣查询客户端
        :return: 补充后的候选列表
        """
        enriched: List[Dict[str, Any]] = []
        for item in candidates[:8]:
            detail = client.detail(str(item.get("douban_id")), str(entry.get("type") or "")) or {}
            merged = dict(item)
            if detail.get("episodes"):
                merged["episodes"] = detail["episodes"]
            if detail.get("year"):
                merged["year"] = detail["year"]
            enriched.append(merged)
            # 逐条补齐，避免连续请求触发豆瓣风控
            time.sleep(0.8)
        return enriched

    def _check_entry(
        self,
        entry: Dict[str, Any],
        client: DoubanScoreClient,
        state: Dict[str, Any],
    ) -> None:
        """
        检查一个媒体下所有绑定的豆瓣条目评分。

        :param entry: 追踪条目
        :param client: 豆瓣查询客户端
        :param state: 插件状态字典
        """
        entry["last_check"] = datetime.now().strftime("%Y-%m-%d %H:%M")
        all_scored = True
        examined = 0
        for binding in entry.get("bindings") or []:
            # 已开分且不再追变化、或超过最长追踪天数的绑定不再请求豆瓣
            if not self._keep_tracking and binding.get("closed"):
                continue
            if self._keep_tracking and self._expired(binding):
                continue
            examined += 1
            detail = client.detail(str(binding.get("douban_id")), str(entry.get("type") or ""))
            if not detail:
                all_scored = False
                continue
            binding["title"] = detail.get("title") or binding.get("title")
            binding["year"] = detail.get("year") or binding.get("year")
            binding["rating"] = detail.get("rating") or 0
            binding["votes"] = detail.get("votes") or 0
            if not (binding["rating"] > 0 and binding["votes"] >= self._vote_threshold):
                # 当前没有有效评分：基线确认完成，之后出现评分就按开分通知
                binding.pop("baseline_pending", None)
                all_scored = False
                continue
            today = date.today().isoformat()
            if binding.get("baseline_pending"):
                # 绑定时拿不到分数，现在已有有效评分：按「绑定前就已开分」处理，不补发
                binding.pop("baseline_pending", None)
                self._mark_pre_scored(binding, today)
                continue
            if not binding.get("first_seen"):
                already_scored = float(binding.get("initial_rating") or 0) > 0 and int(
                    binding.get("initial_votes") or 0
                ) >= self._vote_threshold
                if already_scored:
                    self._mark_pre_scored(binding, today)
                    continue
                binding["first_seen"] = today
                binding["history"] = [{"date": today, "rating": binding["rating"], "votes": binding["votes"]}]
                binding["notified"] = False
            if not binding.get("notified"):
                self._queue_open_notice(state, entry, binding)
                binding["notified"] = True
                binding["last_notified_rating"] = binding["rating"]
                self._stamp_notice(binding)
                if not self._keep_tracking:
                    binding["closed"] = True
                continue
            if not self._keep_tracking:
                binding["closed"] = True
                continue
            last_rating = float(binding.get("last_notified_rating") or binding["rating"])
            if abs(binding["rating"] - last_rating) >= self._change_delta and not self._expired(binding):
                history = list(binding.get("history") or [])
                history.append({"date": today, "rating": binding["rating"], "votes": binding["votes"]})
                binding["history"] = history[-self._HISTORY_KEEP:]
                binding["last_notified_rating"] = binding["rating"]
                self._queue_change_notice(state, entry, binding, previous=last_rating)
                self._stamp_notice(binding)
                if self._unarchive_entry(entry):
                    logger.info(f"【豆瓣开分】{entry.get('title')} 评分变化，已移出列表的条目重新展示")
        if all_scored and examined:
            entry["status"] = "scored"

    def _mark_pre_scored(self, binding: Dict[str, Any], today: str) -> None:
        """
        把绑定登记为「订阅前就已开分」，避免补发开分通知。

        幂等：已登记过的绑定只补写缺失的首次观测日期，不再刷新通知时间与评分历史；
        否则每轮检查都会把自动移出计时起点重置成当前时间，已开分条目永远不到期。

        :param binding: 豆瓣绑定
        :param today: 当天日期文本
        """
        already = bool(binding.get("pre_scored"))
        binding["pre_scored"] = True
        binding["notified"] = True
        binding["last_notified_rating"] = binding["rating"]
        if not binding.get("first_seen"):
            binding["first_seen"] = today
        if not already:
            binding["history"] = [{"date": today, "rating": binding["rating"], "votes": binding["votes"]}]
            self._stamp_notice(binding)
        if not self._keep_tracking:
            binding["closed"] = True

    def _expired(self, binding: Dict[str, Any]) -> bool:
        """判断绑定是否超过最长追踪天数。"""
        first_seen = str(binding.get("first_seen") or "")
        if not first_seen:
            return False
        try:
            start = date.fromisoformat(first_seen)
        except ValueError:
            return False
        return (date.today() - start).days > self._track_days

    @staticmethod
    def _stamp_notice(binding: Dict[str, Any]) -> None:
        """
        记录绑定的开分时间与最近一次评分通知时间。

        :param binding: 豆瓣绑定
        """
        moment = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if not binding.get("scored_at"):
            binding["scored_at"] = moment
        binding["last_notice_at"] = moment

    @staticmethod
    def _unarchive_entry(entry: Dict[str, Any]) -> bool:
        """
        把已自动移出列表的条目重新放回列表（评分变化后重新展示）。

        :param entry: 追踪条目
        :return: 本次是否确实从归档状态恢复
        """
        if not entry.get("archived"):
            return False
        for field in ("archived", "archived_at", "archived_reason"):
            entry.pop(field, None)
        return True

    @staticmethod
    def _scored_anchor(entry: Dict[str, Any]) -> Optional[datetime]:
        """
        计算已开分条目的自动删除计时起点。

        取各绑定里「最近一次通知时间 / 开分时间 / 首次观测日期 / 评分历史」
        中最晚的一个；全部缺失时返回 None，不参与自动删除。

        :param entry: 追踪条目
        :return: 计时起点；无法判断时为 None
        """
        latest: Optional[datetime] = None
        for binding in entry.get("bindings") or []:
            if not isinstance(binding, dict):
                continue
            moments: List[datetime] = []
            for field in ("last_notice_at", "scored_at", "first_seen"):
                moment = DoubanScoreWatch._parse_timestamp(binding.get(field))
                if moment:
                    moments.append(moment)
            for item in binding.get("history") or []:
                if isinstance(item, dict):
                    moment = DoubanScoreWatch._parse_timestamp(item.get("date"))
                    if moment:
                        moments.append(moment)
            if moments:
                binding_latest = max(moments)
                if latest is None or binding_latest > latest:
                    latest = binding_latest
        return latest

    def _archive_scored_entries(self, state: Dict[str, Any], now: datetime) -> int:
        """
        把超过自动删除天数的已开分条目移出列表（只打归档标记，数据保留）。

        :param state: 插件状态字典
        :param now: 当前时间
        :return: 本次新归档的条目数量
        """
        if self._auto_delete_days <= 0:
            return 0
        cutoff = now - timedelta(days=self._auto_delete_days)
        archived = 0
        for entry in (state.get("entries") or {}).values():
            if not isinstance(entry, dict) or entry.get("archived"):
                continue
            if entry.get("status") != "scored":
                continue
            anchor = self._scored_anchor(entry)
            if anchor is None or anchor > cutoff:
                continue
            entry["archived"] = True
            entry["archived_at"] = now.strftime("%Y-%m-%d %H:%M:%S")
            entry["archived_reason"] = "auto_delete"
            archived += 1
        if archived:
            logger.info(f"【豆瓣开分】自动移出 {archived} 条已开分条目（数据保留）")
        return archived

    def _bind(
        self,
        entry: Dict[str, Any],
        candidate: Dict[str, Any],
        source: str,
        seasons: Optional[List[int]] = None,
        config_key: Optional[str] = None,
    ) -> None:
        """
        把一个豆瓣条目绑定到媒体上。

        :param entry: 追踪条目
        :param candidate: 豆瓣候选
        :param source: 绑定来源（id/search/ai/manual）
        :param seasons: 该条目覆盖的季号，缺省沿用订阅季
        :param config_key: 来自设置页手动绑定时记录的媒体键
        """
        douban_id = str(candidate.get("douban_id") or "").strip()
        if not douban_id:
            return
        for binding in entry.get("bindings") or []:
            if str(binding.get("douban_id")) == douban_id:
                return
        entry.setdefault("bindings", []).append(
            {
                "douban_id": douban_id,
                "title": str(candidate.get("title") or ""),
                "year": str(candidate.get("year") or ""),
                "seasons": list(seasons or entry.get("seasons") or []),
                "match_source": source,
                "rating": 0,
                "votes": 0,
                # 绑定时豆瓣已有的分数：命中说明「订阅前就已开分」，不再补发开分通知
                "initial_rating": float(candidate.get("rating") or 0),
                "initial_votes": int(candidate.get("votes") or 0),
                # 候选没带分数（手动绑定）时先记基线待确认，读到评分再判断是否补发
                "baseline_pending": candidate.get("rating") is None,
                "config_key": config_key,
                "first_seen": "",
                "last_check": "",
                "notified": False,
                "closed": False,
                "history": [],
            }
        )
        entry.pop("next_try", None)
        entry["tries"] = 0
        entry["status"] = "pending"
        entry["candidates"] = []
        entry["ai_suggestions"] = []

    def _ai_bind(
        self,
        entry: Dict[str, Any],
        candidates: List[Dict[str, Any]],
        client: DoubanScoreClient,
    ) -> List[Dict[str, Any]]:
        """
        调用宿主 LLM 完成季映射，返回通过校验的建议绑定。

        :param entry: 追踪条目
        :param candidates: 豆瓣候选
        :param client: 豆瓣客户端（预留，便于补充详情）
        :return: 建议绑定列表
        """
        del client
        seasons = [int(item) for item in entry.get("seasons") or [] if isinstance(item, int)]
        messages = build_ai_messages(
            str(entry.get("title") or ""),
            entry.get("year"),
            str(entry.get("type") or ""),
            seasons,
            candidates,
        )
        try:
            text = self._invoke_llm(messages)
        except Exception as error:  # noqa: BLE001 - AI 失败不影响主流程
            logger.warning(f"【豆瓣开分】AI 季映射失败：{error}")
            return []
        bindings = parse_ai_bindings(text, candidates, seasons, 0.6)
        suggestions: List[Dict[str, Any]] = []
        for item in bindings:
            candidate = item.get("candidate") or {}
            suggestions.append(
                {
                    "douban_id": str(candidate.get("douban_id")),
                    "title": candidate.get("title"),
                    "year": candidate.get("year"),
                    "seasons": item.get("seasons") or seasons,
                    "confidence": round(float(item.get("confidence") or 0), 2),
                    "reason": item.get("reason") or "",
                }
            )
        return suggestions

    def _invoke_llm(self, messages: List[Dict[str, str]]) -> str:
        """
        同步调用宿主配置的 LLM 并返回文本内容。

        :param messages: 对话消息列表
        :return: 模型输出文本
        """
        from app.agent.llm.helper import LLMHelper

        llm = self._run_async(LLMHelper.get_llm(streaming=False))
        response = llm.invoke(messages, config={"configurable": {"timeout": self._ai_timeout}})
        return self._extract_content(response)

    @staticmethod
    def _run_async(value: Any) -> Any:
        """
        兼容宿主 get_llm 的同步/异步返回。

        :param value: 可能的 awaitable
        :return: 实际结果
        """
        import asyncio
        import inspect
        import threading as _threading

        if not inspect.isawaitable(value):
            return value
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(value)
        box: Dict[str, Any] = {}

        def worker() -> None:
            """在独立线程中执行协程。"""
            try:
                box["value"] = asyncio.run(value)
            except BaseException as error:  # noqa: BLE001 - 原样抛回调用方
                box["error"] = error

        thread = _threading.Thread(target=worker, daemon=True)
        thread.start()
        thread.join()
        if "error" in box:
            raise box["error"]
        return box.get("value")

    @staticmethod
    def _extract_content(response: Any) -> str:
        """把模型响应统一转换为文本。"""
        content = getattr(response, "content", response)
        if isinstance(content, list):
            parts = []
            for item in content:
                if isinstance(item, dict):
                    parts.append(str(item.get("text") or ""))
                else:
                    parts.append(str(item))
            return "".join(parts)
        return str(content or "")

    # ------------------------------------------------------------------
    # 通知
    # ------------------------------------------------------------------

    def _queue_open_notice(self, state: Dict[str, Any], entry: Dict[str, Any], binding: Dict[str, Any]) -> None:
        """把开分通知放入待发送队列。"""
        title = f"【豆瓣开分】{entry.get('title')} {binding.get('rating')} 分"
        text = self._notice_text(entry, binding, change=False)
        content = self._notice_content(title, entry, binding, change=False)
        self._enqueue(
            state, title, text, notice_type=NOTICE_TYPE_OPEN, content=content
        )

    def _queue_change_notice(
        self,
        state: Dict[str, Any],
        entry: Dict[str, Any],
        binding: Dict[str, Any],
        previous: Optional[float] = None,
    ) -> None:
        """把评分变化通知放入待发送队列，标题与正文带上变化前后的分数。"""
        title = f"【豆瓣评分变动】{entry.get('title')} {self._change_rating_text(binding, previous)}"
        text = self._notice_text(entry, binding, change=True, previous=previous)
        content = self._notice_content(title, entry, binding, change=True, previous=previous)
        self._enqueue(
            state, title, text, notice_type=NOTICE_TYPE_CHANGE, content=content
        )

    def _enqueue(
        self,
        state: Dict[str, Any],
        title: str,
        text: str,
        notice_type: str = NOTICE_TYPE_OPEN,
        content: Optional[NotificationContent] = None,
    ) -> None:
        """
        写入待发送通知队列。

        :param state: 插件状态
        :param title: 通知标题
        :param text: 通知纯文本正文
        :param notice_type: 通知类型，供插件通知模板区分场景
        :param content: 可选结构化内容，省略时由纯文本逐行生成
        """
        notice = {
            "title": title,
            "text": text,
            "notice_type": notice_type,
            "content": (content or _text_content(title, text)).to_dict(),
            "time": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "attempts": 0,
            "next_try": "",
        }
        with self._notice_lock:
            queue = list(state.get("pending_notices") or [])
            queue.append(notice)
            state["pending_notices"] = queue[-100:]
            self._save_state(state)

    def _flush_notices(self, state: Dict[str, Any]) -> None:
        """
        在非静默时段发送队列中的通知。

        先在锁内把待发通知整体取出，再在锁外逐条发送，避免多个线程同时冲刷
        造成重复发送；发送失败的通知按次数退避重试，超过上限后丢弃并记错误日志。
        """
        if not self._notify:
            return
        now = datetime.now()
        if self._in_quiet(now):
            return
        with self._notice_lock:
            queue = list(state.get("pending_notices") or [])
            if not queue:
                return
            ready = [notice for notice in queue if self._notice_ready(notice, now)]
            state["pending_notices"] = [notice for notice in queue if not self._notice_ready(notice, now)]
        failed: List[Dict[str, Any]] = []
        for notice in ready:
            try:
                notice_title = str(notice.get("title") or "豆瓣开分通知")
                notice_text = str(notice.get("text") or "")
                notice_type = str(notice.get("notice_type") or NOTICE_TYPE_OPEN)
                content = _content_from_dict(
                    notice.get("content"), notice_title, notice_text
                )
                self.post_message(
                    mtype=MessageType.Plugin,
                    title=notice_title,
                    text=notice_text,
                    rich_content=content,
                    notice_type=notice_type,
                )
            except Exception as error:  # noqa: BLE001 - 单条失败按退避重试
                logger.warning(f"【豆瓣开分】通知发送失败：{error}")
                attempts = int(notice.get("attempts") or 0) + 1
                notice["attempts"] = attempts
                if attempts >= self._NOTICE_MAX_ATTEMPTS:
                    logger.error(
                        f"【豆瓣开分】通知连续 {attempts} 次发送失败，已丢弃：{notice.get('title')}"
                    )
                    continue
                notice["next_try"] = (now + timedelta(minutes=10 * attempts)).strftime(
                    "%Y-%m-%d %H:%M:%S"
                )
                failed.append(notice)
        with self._notice_lock:
            pending = list(state.get("pending_notices") or [])
            state["pending_notices"] = (failed + pending)[-100:]
            self._save_state(state)

    @staticmethod
    def _notice_ready(notice: Dict[str, Any], now: datetime) -> bool:
        """
        判断通知是否到了可发送时间。

        :param notice: 队列中的通知
        :param now: 当前时间
        :return: 可以尝试发送时为 True
        """
        planned = DoubanScoreWatch._parse_timestamp(notice.get("next_try"))
        if planned is None:
            return True
        return now >= planned

    def _notice_text(
        self,
        entry: Dict[str, Any],
        binding: Dict[str, Any],
        change: bool,
        previous: Optional[float] = None,
    ) -> str:
        """生成通知正文；评分变动时展示变化前后的分数。"""
        seasons = "、".join(f"S{item}" for item in entry.get("seasons") or []) or "未知"
        rating_text = self._change_rating_text(binding, previous) if change else f"{binding.get('rating')} 分"
        lines = [
            f"媒体：{entry.get('title')}（{entry.get('year') or '年份未知'}，{entry.get('type')}）",
            f"豆瓣条目：{binding.get('title') or binding.get('douban_id')}"
            + (f"（{binding.get('year')}）" if binding.get("year") else ""),
            f"豆瓣评分：{rating_text}（{binding.get('votes')} 人评价）",
            f"首次观测：{binding.get('first_seen') or '未知'}（插件首次读到有效评分的日期，非豆瓣官方开分日）",
            f"关联订阅季：{seasons}",
            f"豆瓣链接：{self._DOUBAN_URL.format(binding.get('douban_id'))}",
        ]
        if change:
            detail = f"豆瓣评分发生变化：{rating_text}"
            delta = self._delta_text(previous, binding.get("rating"))
            if previous is not None and delta:
                detail = f"{detail}（{delta}）"
            lines.insert(0, detail)
        return "\n".join(lines)

    def _notice_content(
        self,
        title: str,
        entry: Dict[str, Any],
        binding: Dict[str, Any],
        change: bool,
        previous: Optional[float] = None,
    ) -> NotificationContent:
        """
        生成通知的结构化内容，字段与纯文本正文一一对应。

        :param title: 通知标题
        :param entry: 追踪条目
        :param binding: 豆瓣绑定
        :param change: 是否为评分变动通知
        :param previous: 变动前的评分；缺省时只显示当前评分
        :return: 结构化通知内容
        """
        seasons = "、".join(f"S{item}" for item in entry.get("seasons") or []) or "未知"
        douban_title = str(binding.get("title") or binding.get("douban_id"))
        if binding.get("year"):
            douban_title = f"{douban_title}（{binding.get('year')}）"
        rating_text = self._change_rating_text(binding, previous) if change else f"{binding.get('rating')} 分"
        blocks: List[NotificationBlock] = []
        if change:
            head = f"豆瓣评分发生变化：{rating_text}"
            delta = self._delta_text(previous, binding.get("rating"))
            if previous is not None and delta:
                head = f"{head}（{delta}）"
            blocks = [NotificationBlock(text=head)]
        return NotificationContent(
            title=title,
            blocks=blocks,
            fields=[
                NotificationField(
                    "媒体",
                    f"{entry.get('title')}（{entry.get('year') or '年份未知'}，{entry.get('type')}）",
                    full_width=True,
                ),
                NotificationField("豆瓣条目", douban_title),
                NotificationField(
                    "豆瓣评分",
                    f"{rating_text}（{binding.get('votes')} 人评价）",
                ),
                NotificationField(
                    "首次观测",
                    f"{binding.get('first_seen') or '未知'}"
                    "（插件首次读到有效评分的日期，非豆瓣官方开分日）",
                    full_width=True,
                ),
                NotificationField("关联订阅季", seasons),
            ],
            links=[
                NotificationLink(
                    "豆瓣链接", self._DOUBAN_URL.format(binding.get("douban_id"))
                )
            ],
        )

    def _change_rating_text(self, binding: Dict[str, Any], previous: Optional[float]) -> str:
        """
        生成评分变动通知里的分数文本。

        :param binding: 豆瓣绑定
        :param previous: 变动前的评分；None 时只显示当前评分
        :return: 如「7.9 → 8.3 分」；无变动前评分时为「8.3 分」
        """
        current = self._score_text(binding.get("rating"))
        if previous is None:
            return f"{current} 分"
        return f"{self._score_text(previous)} → {current} 分"

    @staticmethod
    def _score_text(value: Any) -> str:
        """把评分格式化为一位小数的文本。"""
        try:
            return f"{float(value):.1f}"
        except (TypeError, ValueError):
            return str(value or "")

    @staticmethod
    def _delta_text(previous: Any, current: Any) -> str:
        """生成带正负号的评分变化幅度文本。"""
        if previous is None:
            return ""
        try:
            delta = float(current) - float(previous)
        except (TypeError, ValueError):
            return ""
        return f"{delta:+.1f}"

    def _in_quiet(self, now: datetime) -> bool:
        """判断当前是否处于静默时段；只填一侧时，另一侧按 00:00 / 23:59 处理。"""
        if not self._quiet_start and not self._quiet_end:
            return False
        return self._in_window(now, self._quiet_start or "00:00", self._quiet_end or "23:59")

    # ------------------------------------------------------------------
    # 计划与时间
    # ------------------------------------------------------------------

    def _ensure_plan(self, state: Dict[str, Any], now: datetime) -> None:
        """确保当天已生成随机的检查时间点。"""
        plan = state.get("plan") or {}
        today = now.date().isoformat()
        if plan.get("date") == today and plan.get("times"):
            return
        times = self._build_plan(now.date())
        state["plan"] = {"date": today, "times": times, "done": 0}
        self._save_state(state)

    def _build_plan(self, day: date) -> List[str]:
        """在检查窗口内随机生成当天的轮次时间。"""
        start = self._clock_minutes(self._window_start, 21 * 60)
        end = self._clock_minutes(self._window_end, 23 * 60)
        if end <= start:
            end = start + 60
        span = max(1, end - start)
        minutes = sorted(random.sample(range(span), min(self._rounds_per_day, span)))
        return [
            f"{(start + offset) // 60:02d}:{(start + offset) % 60:02d}"
            for offset in minutes
        ]

    def _next_plan_time(self, state: Dict[str, Any], now: datetime) -> Optional[datetime]:
        """返回当天下一个尚未执行的计划时间。"""
        plan = state.get("plan") or {}
        times = plan.get("times") or []
        done = int(plan.get("done") or 0)
        if done >= len(times):
            return None
        try:
            hour, minute = [int(part) for part in str(times[done]).split(":", 1)]
        except (TypeError, ValueError):
            return None
        return now.replace(hour=hour, minute=minute, second=0, microsecond=0)

    def _rounds_done(self, state: Dict[str, Any], day: date) -> int:
        """返回当天已完成的轮数。"""
        plan = state.get("plan") or {}
        if plan.get("date") != day.isoformat():
            return 0
        return int(plan.get("done") or 0)

    def _mark_round_done(self, state: Dict[str, Any], day: date) -> None:
        """记录当天完成一轮。"""
        plan = state.setdefault("plan", {})
        if plan.get("date") != day.isoformat():
            plan.update({"date": day.isoformat(), "times": self._build_plan(day), "done": 0})
        plan["done"] = int(plan.get("done") or 0) + 1

    @staticmethod
    def _clock_minutes(value: str, default: int) -> int:
        """把 HH:MM 或 HH:MM:SS 文本转换为当天分钟数。"""
        try:
            parts = str(value).strip().split(":")
            hour, minute = int(parts[0]), int(parts[1])
            return hour * 60 + minute
        except (IndexError, TypeError, ValueError):
            return default

    def _in_window(self, now: datetime, start: str, end: str) -> bool:
        """判断当前时间是否落在指定窗口内，支持跨零点。"""
        if not start or not end:
            return True
        start_minutes = self._clock_minutes(start, 0)
        end_minutes = self._clock_minutes(end, 24 * 60 - 1)
        current = now.hour * 60 + now.minute
        if start_minutes <= end_minutes:
            return start_minutes <= current <= end_minutes
        return current >= start_minutes or current <= end_minutes

    # ------------------------------------------------------------------
    # 配置与状态
    # ------------------------------------------------------------------

    def _load_state(self) -> Dict[str, Any]:
        """读取插件持久化状态。"""
        data = self.get_data(self._STATE_KEY)
        if isinstance(data, dict):
            data.setdefault("entries", {})
            data.setdefault("pending_notices", [])
            return data
        return {"version": 1, "entries": {}, "pending_notices": [], "plan": {}, "last_round": "", "last_result": ""}

    def _save_state(self, state: Optional[Dict[str, Any]] = None) -> None:
        """保存插件持久化状态。"""
        self._state = state or self._state or {}
        self.save_data(self._STATE_KEY, self._state)

    def _apply_manual_bindings(self) -> None:
        """
        把配置中的手动绑定应用到追踪条目。

        配置里删掉的行会解绑对应豆瓣条目；页面手点出来的绑定不受影响。
        """
        entries = (self._state or {}).get("entries") or {}
        desired: Dict[str, set] = {}
        for line in (self._manual_bindings or "").splitlines():
            text = line.strip()
            if not text or "=" not in text:
                continue
            left, right = text.split("=", 1)
            key = left.strip()
            douban_id = right.strip().rstrip("/").rsplit("/", 1)[-1]
            if not key or not douban_id.isdigit():
                continue
            desired.setdefault(key, set()).add(douban_id)
        for key, douban_ids in desired.items():
            entry = entries.get(key)
            if not entry or entry.get("archived"):
                continue
            for douban_id in sorted(douban_ids):
                self._bind(
                    entry,
                    {"douban_id": douban_id, "title": "", "year": ""},
                    "manual",
                    config_key=key,
                )
        for key, entry in entries.items():
            wanted = desired.get(key) or set()
            if entry.get("archived"):
                continue
            bindings = entry.get("bindings") or []
            kept = [
                binding
                for binding in bindings
                if not binding.get("config_key") or str(binding.get("douban_id")) in wanted
            ]
            if len(kept) == len(bindings):
                continue
            entry["bindings"] = kept
            if not kept and entry.get("status") == "scored":
                entry["status"] = "pending"

    def _migrate_season_bindings(self) -> None:
        """
        清理旧版本的错误绑定。

        v1：单季订阅且季号大于 1 时，绑定标题不带该季标记（或是别的季）的一律解绑。
        v2：单季订阅（S1）却绑到带「第X季 / 年番X」标记的条目时也解绑，
            让下一轮按累计集数区间重新落位（长篇动画常见这种拆分）。
        v3：单季第 2 季及以后却绑到无季标记、年份早于当季的同名条目时解绑，
            对应「订阅时豆瓣还没有该季条目，先错绑到第一季」的情况。
        """
        state = self._state or {}
        # 旧版本会把已退订条目留在 state 里，这里一次性清掉
        for key in list(state.get("entries") or {}):
            if (state["entries"][key] or {}).get("status") == "removed":
                state["entries"].pop(key, None)
        if not state.get("season_migrated_v1"):
            for entry in (state.get("entries") or {}).values():
                seasons = entry.get("seasons") or []
                if len(seasons) != 1:
                    continue
                wanted = seasons[0]
                if not isinstance(wanted, int) or wanted <= 1:
                    continue
                bindings = entry.get("bindings") or []
                kept = [
                    binding
                    for binding in bindings
                    if season_marker(binding.get("title") or "") == wanted
                ]
                if len(kept) != len(bindings):
                    entry["bindings"] = kept
                    entry["candidates"] = []
                    if not kept:
                        entry["status"] = "pending"
            state["season_migrated_v1"] = True
        if not state.get("episode_migrated_v1"):
            for entry in (state.get("entries") or {}).values():
                seasons = entry.get("seasons") or []
                if seasons != [1]:
                    continue
                bindings = entry.get("bindings") or []
                kept = [
                    binding
                    for binding in bindings
                    if season_marker(binding.get("title") or "") is None
                ]
                if len(kept) != len(bindings):
                    entry["bindings"] = kept
                    entry["candidates"] = []
                    if not kept:
                        entry["status"] = "pending"
            state["episode_migrated_v1"] = True
        if not state.get("season_migrated_v3"):
            for entry in (state.get("entries") or {}).values():
                seasons = entry.get("seasons") or []
                if len(seasons) != 1:
                    continue
                wanted = seasons[0]
                if not isinstance(wanted, int) or wanted < 2:
                    continue
                try:
                    floor = int(str(entry.get("year") or "").strip()) + wanted - 1
                except (TypeError, ValueError):
                    continue
                bindings = entry.get("bindings") or []
                kept = []
                for binding in bindings:
                    if season_marker(binding.get("title") or "") is not None:
                        kept.append(binding)
                        continue
                    try:
                        binding_year = int(str(binding.get("year") or "").strip())
                    except (TypeError, ValueError):
                        kept.append(binding)
                        continue
                    if binding_year >= floor:
                        kept.append(binding)
                if len(kept) != len(bindings):
                    entry["bindings"] = kept
                    entry["candidates"] = []
                    entry["ai_suggestions"] = []
                    if not kept:
                        entry["status"] = "pending"
            state["season_migrated_v3"] = True
        self._save_state(state)

    @staticmethod
    def _to_int(value: Any, default: int, minimum: int, maximum: int) -> int:
        """转换为区间内的整数。"""
        try:
            result = int(value)
        except (TypeError, ValueError):
            return default
        return max(minimum, min(maximum, result))

    @staticmethod
    def _to_float(value: Any, default: float, minimum: float, maximum: float) -> float:
        """转换为区间内的浮点数。"""
        try:
            result = float(value)
        except (TypeError, ValueError):
            return default
        return max(minimum, min(maximum, result))

    @staticmethod
    def _to_clock(value: Any, default: str) -> str:
        """校验 HH:MM 格式文本，非法时返回默认值。"""
        text = str(value or "").strip()
        if not text:
            return default
        try:
            parts = text.split(":")
            hour, minute = int(parts[0]), int(parts[1])
        except (IndexError, TypeError, ValueError):
            return default
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return f"{hour:02d}:{minute:02d}"
        return default

    # ------------------------------------------------------------------
    # API
    # ------------------------------------------------------------------

    def api_check_now(self) -> Dict[str, Any]:
        """API：在后台立即执行一轮检查。"""
        if not self._enabled:
            return {"success": False, "message": "插件未启用", "data": None}
        if self._state is None:
            self._state = self._load_state()
        if self._round_lock.locked():
            return {"success": True, "message": "上一轮仍在执行，请稍后刷新", "data": None}

        def worker() -> None:
            """后台执行检查并发送通知。"""
            state = self._state
            result = self._run_round(state, scheduled=False)
            self._flush_notices(state)
            logger.info(f"【豆瓣开分】手动检查完成：{result}")

        threading.Thread(target=worker, daemon=True).start()
        return {"success": True, "message": "已在后台开始检查，稍后刷新查看结果", "data": None}

    def api_retry(self, key: str = "") -> Dict[str, Any]:
        """API：重置指定媒体的匹配状态。"""
        entry = self._find_entry(key)
        if not entry:
            return {"success": False, "message": "未找到该追踪记录", "data": None}
        entry["bindings"] = []
        entry["candidates"] = []
        entry["ai_suggestions"] = []
        entry["status"] = "pending"
        entry["manual_skip"] = False
        entry["tries"] = 0
        entry.pop("next_try", None)
        self._save_state()
        return {"success": True, "message": "已重置，下一轮重新匹配", "data": None}

    def api_ignore(self, key: str = "") -> Dict[str, Any]:
        """API：忽略指定媒体。"""
        entry = self._find_entry(key)
        if not entry:
            return {"success": False, "message": "未找到该追踪记录", "data": None}
        entry["status"] = "ignored"
        self._save_state()
        return {"success": True, "message": "已忽略", "data": None}

    def api_restore(self, key: str = "") -> Dict[str, Any]:
        """API：恢复指定媒体的追踪。"""
        entry = self._find_entry(key)
        if not entry:
            return {"success": False, "message": "未找到该追踪记录", "data": None}
        entry["status"] = "pending"
        self._save_state()
        return {"success": True, "message": "已恢复追踪", "data": None}

    def api_bind(self, key: str = "", douban_id: str = "") -> Dict[str, Any]:
        """API：手动绑定豆瓣条目。"""
        entry = self._find_entry(key)
        if not entry:
            return {"success": False, "message": "未找到该追踪记录", "data": None}
        douban_id = str(douban_id or "").strip()
        if not douban_id.isdigit():
            return {"success": False, "message": "豆瓣 ID 必须是数字", "data": None}
        # 不在请求线程里访问豆瓣：先记基线待确认，下一轮读到评分再判断是否补发
        self._bind(entry, {"douban_id": douban_id, "title": "", "year": ""}, "manual")
        entry["ai_suggestions"] = []
        self._save_state()
        return {
            "success": True,
            "message": f"已绑定豆瓣 {douban_id}，下一轮读取评分（绑定前已有分的不补发开分通知）",
            "data": None,
        }

    def api_unbind(self, key: str = "", douban_id: str = "") -> Dict[str, Any]:
        """API：解除指定豆瓣条目绑定。"""
        entry = self._find_entry(key)
        if not entry:
            return {"success": False, "message": "未找到该追踪记录", "data": None}
        bindings = [
            item for item in entry.get("bindings") or [] if str(item.get("douban_id")) != str(douban_id)
        ]
        entry["bindings"] = bindings
        if not bindings:
            entry["status"] = "pending"
        self._save_state()
        return {"success": True, "message": "已解除绑定", "data": None}

    def api_test(self, douban_id: str = "", type_name: str = "电视剧") -> Dict[str, Any]:
        """API：测试豆瓣接口与 Cookie。"""
        douban_id = str(douban_id or "").strip()
        if not douban_id.isdigit():
            return {"success": False, "message": "请填写数字豆瓣 ID", "data": None}
        client = DoubanScoreClient(cookie=self._douban_cookie, timeout=8)
        return client.test(douban_id, type_name or "电视剧")

    def _find_entry(self, key: str) -> Optional[Dict[str, Any]]:
        """按媒体键查找追踪条目。"""
        if not key:
            return None
        entries = (self._state or {}).get("entries") or {}
        entry = entries.get(key)
        return entry if isinstance(entry, dict) else None
