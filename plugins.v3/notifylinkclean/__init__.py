"""
通知去链接插件。

在通知进入渠道发送前，移除 MoviePilot 为下载、入库、订阅通知自动追加的
「查看详情」链接，让自定义富文本通知保持完整、简洁，不再跳转 MP 详情页。
"""

from typing import Any, Dict, List, Optional, Tuple

from app.log import logger
from app.plugins import _PluginBase
from app.schemas.types import ContentType

from .version import VERSION


class NotifyLinkClean(_PluginBase):
    """发送前清除指定通知场景的详情链接。"""

    plugin_name = "通知去链接"
    plugin_desc = "移除下载、入库、订阅通知末尾自动追加的「查看详情」链接，保留自定义通知正文，不跳转 MP 详情页。"
    plugin_icon = "notifylinkclean.png"
    plugin_version = VERSION
    plugin_label = "通知,工具"
    plugin_author = "zkmydgth"
    plugin_config_prefix = "notifylinkclean_"
    plugin_order = 1
    auth_level = 1

    # 场景名到配置键的映射，键名与通知模板场景保持一致
    _SCENE_KEYS = {
        ContentType.DownloadAdded: "download_added",
        ContentType.OrganizeSuccess: "organize_success",
        ContentType.SubscribeAdded: "subscribe_added",
        ContentType.SubscribeComplete: "subscribe_complete",
    }

    def __init__(self) -> None:
        """初始化插件运行状态与场景开关。"""
        super().__init__()
        self._enabled = False
        self._scene_switches: Dict[str, bool] = {
            key: True for key in self._SCENE_KEYS.values()
        }

    def init_plugin(self, config: dict = None) -> None:
        """
        读取插件配置并保持运行状态。

        :param config: 插件配置；为空时使用全开的默认值
        """
        self.stop_service()
        if not config:
            self._enabled = False
            return
        self._enabled = bool(config.get("enabled", False))
        self._scene_switches = {
            key: bool(config.get(key, True))
            for key in self._SCENE_KEYS.values()
        }

    def get_state(self) -> bool:
        """返回插件是否启用。"""
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """本插件不注册远程命令。"""
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        """本插件不提供外部 API。"""
        return []

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """返回 iOS App 兼容的 JSON 配置表单与默认值。"""
        switches = [
            {
                "component": "VSwitch",
                "props": {
                    "model": "enabled",
                    "label": "启用插件",
                    "hint": "关闭后保留现有通知的「查看详情」链接。",
                },
            }
        ]
        labels = {
            "download_added": "开始下载通知",
            "organize_success": "入库完成通知",
            "subscribe_added": "添加订阅通知",
            "subscribe_complete": "订阅完成通知",
        }
        for key, label in labels.items():
            switches.append(
                {
                    "component": "VSwitch",
                    "props": {
                        "model": key,
                        "label": f"移除「{label}」的详情链接",
                    },
                }
            )
        return [{"component": "VForm", "content": switches}], {
            "enabled": True,
            **{key: True for key in labels},
        }

    def get_page(self) -> Optional[List[dict]]:
        """返回只读的当前生效范围说明。"""
        if not self._enabled:
            return None
        active = [
            name for ctype, name in (
                (ContentType.DownloadAdded, "开始下载"),
                (ContentType.OrganizeSuccess, "入库完成"),
                (ContentType.SubscribeAdded, "添加订阅"),
                (ContentType.SubscribeComplete, "订阅完成"),
            )
            if self._scene_switches.get(self._SCENE_KEYS[ctype])
        ]
        return [
            {
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "variant": "tonal",
                    "text": "当前移除详情链接的通知：" + ("、".join(active) if active else "无"),
                },
            }
        ]

    def get_module(self) -> Dict[str, Any]:
        """把发送前清理方法注册为通知模块扩展。"""
        return {"post_message": self.post_message}

    def post_message(self, message: Any = None, **kwargs: Any) -> None:
        """
        在宿主发送前清除已启用场景的详情链接。

        :param message: 待发送的通知消息
        :param kwargs: 宿主模块调度的附加参数，当前不使用
        :return: 始终返回 None，交由宿主继续发送
        """
        if not self._enabled or message is None:
            return None
        ctype = getattr(message, "ctype", None)
        config_key = self._SCENE_KEYS.get(ctype)
        if not config_key or not self._scene_switches.get(config_key):
            return None
        if getattr(message, "link", None):
            message.link = None
            logger.debug(f"通知去链接：已移除 {ctype.value} 通知的详情链接")
        return None

    def stop_service(self) -> None:
        """停止插件时无需释放后台资源。"""
        return None
