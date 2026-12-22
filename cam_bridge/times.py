"""解析 Backend 给的时间。Bridge 里所有读时间的地方都用这一个函数。"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

# Go 的 time.Time 序列化：秒的小数部分长度不定（0–9 位，省掉末尾的零），一定带时区。
_RFC3339 = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.([0-9]{1,9}))?(Z|[+-][0-9]{2}:[0-5][0-9])"
)


def parse_time(value: Any) -> datetime | None:
    """返回带时区的时间；格式不对或没有时区返回 None。

    Python 3.10 的 fromisoformat 不认识结尾的 Z，小数也只认 3 位或 6 位，所以先补成 6 位再解析。
    """
    found = _RFC3339.fullmatch(value) if isinstance(value, str) else None
    if found is None:
        return None
    seconds, fraction, zone = found.groups()
    try:
        return datetime.fromisoformat(f"{seconds}.{(fraction or '')[:6]:0<6}{'+00:00' if zone == 'Z' else zone}")
    except ValueError:
        return None
