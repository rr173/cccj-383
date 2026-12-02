"""本地数据目录持久化与请求号幂等流水（纯标准库）。

持久化策略（满足“重启后仍有效”与“中断后整笔生效或尚未生效”）：

- 全部巡展/保证金/请求状态序列化为**单个 JSON 快照**
  ``<data_dir>/tour_state.json``；
- 每次业务操作在服务锁内完成内存提交后，先写临时文件
  ``tour_state.json.tmp`` 并 ``fsync``，再用 :func:`os.replace`
  原子替换正式快照，最后 fsync 目录；
- 因此进程在处理交接/结算期间中断时，磁盘上要么是上一笔完整快照
  （新操作尚未生效），要么是新快照（整笔已生效）；残留 ``.tmp``
  永远不会被加载。

请求号流水 :class:`RequestRecord` 与业务状态在**同一份快照**内提交，
重送同一请求号时由 :class:`kiln_svc.tour_service.TourService`
回放原响应/原错误；同号改操作或内容在锁内被拒绝。
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, Optional

SNAPSHOT_FILENAME = "tour_state.json"
TMP_SUFFIX = ".tmp"
SNAPSHOT_FORMAT = "kiln-tour-state/2"


def fingerprint(operation: str, content: dict) -> str:
    """对“操作类型 + 规范化业务内容”取稳定 SHA-256 指纹。

    排除请求号本身（请求号是流水键，不是业务内容）；键排序、
    紧凑分隔保证等价 JSON 文本得到同一指纹。
    """
    raw = json.dumps(
        {"op": operation, "content": content},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass
class RequestRecord:
    """一个请求号的首次处理结果（成功响应或业务错误），随快照持久化。"""

    request_id: str
    operation: str
    fingerprint: str
    status: int
    response: dict
    error: bool
    code: Optional[str] = None
    detail: Optional[str] = None
    extra: Optional[dict] = None
    seq: int = 0
    clock: int = 0

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "RequestRecord":
        return cls(
            request_id=data["request_id"],
            operation=data["operation"],
            fingerprint=data["fingerprint"],
            status=data["status"],
            response=data.get("response") or {},
            error=bool(data.get("error", False)),
            code=data.get("code"),
            detail=data.get("detail"),
            extra=data.get("extra"),
            seq=data.get("seq", 0),
            clock=data.get("clock", 0),
        )


class TourStore:
    """单个数据目录的原子 JSON 快照读写。"""

    def __init__(self, data_dir: str | os.PathLike[str]) -> None:
        self.dir = Path(data_dir)
        self.path = self.dir / SNAPSHOT_FILENAME
        self.tmp_path = self.dir / (SNAPSHOT_FILENAME + TMP_SUFFIX)

    def load_snapshot(self) -> Optional[dict]:
        """读取正式快照；不存在返回 None。残留临时文件一律忽略。"""
        if not self.path.exists():
            return None
        with self.path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError(f"快照格式非法：{self.path}")
        return data

    def save_snapshot(self, data: dict) -> None:
        """原子写入整份快照（临时文件 + fsync + replace + 目录 fsync）。"""
        self.dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True)
        with self.tmp_path.open("w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(self.tmp_path, self.path)
        self._fsync_dir()

    def _fsync_dir(self) -> None:
        try:
            fd = os.open(str(self.dir), os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError:
            pass
        finally:
            os.close(fd)

    def leftover_temp_exists(self) -> bool:
        return self.tmp_path.exists()
