"""drpys 直链数据模型（与脚本输出字段保持兼容）。"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field


@dataclass
class DirectPlayLink:
    """一条已解析出的可直接播放链接（parse=0）。"""

    source: str = ""          # drpys 源名
    title: str = ""           # 搜索结果标题
    vod_id: str = ""
    play_from: str = ""       # 播放线路（vod_play_from）
    play_title: str = ""      # 分集名
    play_id: str = ""
    parse: object = 0
    url: str = ""
    headers: dict = field(default_factory=dict)
    meta: dict = field(default_factory=dict)   # 影片元数据（时长/大小/清晰度等，尽力提取）
    check: dict | None = None  # 可达性检查结果（可选）

    def to_dict(self) -> dict:
        return asdict(self)
