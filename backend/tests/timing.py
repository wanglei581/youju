"""耗时断言共用：只防平方级、回溯式的变慢，不让 CI 机器偶尔卡一下就判失败。"""

import time
from collections.abc import Callable
from typing import Any


def fastest[T](
    fn: Callable[..., T],
    *args: Any,
    limit: float,
    tries: int = 3,
    before: Callable[[], None] | None = None,
) -> tuple[T, float]:
    """跑 fn(*args)，超过 limit 秒就重跑，最多 tries 次；返回最后一次的结果和最快一次的耗时。

    真变慢（比如平方级）每次都慢，照样失败；CI 机器偶尔卡一下（11/24 main 上一次 0.95 秒），
    重跑就过。没超时只跑一次，平时不多花时间。before 在每次计时前调用（比如清缓存，让每次都是冷的）。
    """
    if tries < 1:
        raise ValueError("tries 至少是 1")
    best = float("inf")
    for _ in range(tries):
        if before is not None:
            before()
        started = time.perf_counter()
        out = fn(*args)
        best = min(best, time.perf_counter() - started)
        if best < limit:
            break
    return out, best
