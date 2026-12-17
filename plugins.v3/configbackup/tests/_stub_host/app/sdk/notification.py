# -*- coding: utf-8 -*-
"""``app.sdk.notification`` 桩：与 MoviePilot 3.3.6 结构化通知契约一致的最小实现。"""

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

_NOTICE_TYPE = re.compile(r"[a-z][a-z0-9_]{0,31}")


@dataclass
class NotificationBlock:
    """通知段落。"""

    title: Optional[str] = None
    text: Optional[str] = None
    collapsed: bool = False


@dataclass
class NotificationField:
    """通知字段行。"""

    label: str
    value: str
    full_width: bool = False


@dataclass
class NotificationLink:
    """通知链接。"""

    label: str
    url: str

    def __post_init__(self) -> None:
        """拒绝非 http(s) 链接。"""
        if not isinstance(self.url, str) or not self.url.startswith(("http://", "https://")):
            raise ValueError("通知链接只支持不含凭据的 http(s) 地址")


@dataclass
class NotificationContent:
    """通用结构化通知。"""

    title: Optional[str] = None
    blocks: List[NotificationBlock] = field(default_factory=list)
    fields: List[NotificationField] = field(default_factory=list)
    links: List[NotificationLink] = field(default_factory=list)
    footer: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        """输出与宿主一致的普通数据。"""
        blocks = []
        for block in self.blocks:
            item = {"title": block.title, "text": block.text}
            if block.collapsed:
                item["collapsed"] = True
            blocks.append(item)
        payload: Dict[str, Any] = {"title": self.title, "blocks": blocks}
        if self.fields:
            payload["fields"] = [
                {"label": item.label, "value": item.value, "full_width": item.full_width}
                for item in self.fields
            ]
        if self.links:
            payload["links"] = [{"label": item.label, "url": item.url} for item in self.links]
        if self.footer is not None:
            payload["footer"] = self.footer
        return payload

    def plain_text(self) -> str:
        """生成不含标记的纯文本。"""
        lines = [f"{item.label}：{item.value}" for item in self.fields]
        lines.extend(f"{item.label}：{item.url}" for item in self.links)
        for block in self.blocks:
            if block.title:
                lines.append(block.title)
            if block.text:
                lines.append(block.text)
        if self.footer:
            lines.append(self.footer)
        return "\n".join(lines)


@dataclass
class PluginNotificationSample:
    """通知类型预览样本。"""

    title: str
    text: Optional[str] = None
    image: Optional[str] = None
    content: Optional[NotificationContent] = None
    variables: Dict[str, Any] = field(default_factory=dict)
    media_scene: Optional[Any] = None


@dataclass
class PluginNotificationType:
    """插件声明的通知类型。"""

    type: str
    name: str
    description: Optional[str] = None
    sample: Optional[PluginNotificationSample] = None

    def __post_init__(self) -> None:
        """校验类型标识。"""
        if not isinstance(self.type, str) or not _NOTICE_TYPE.fullmatch(self.type):
            raise ValueError("插件通知类型不合法")
