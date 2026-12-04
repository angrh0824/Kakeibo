"""同じ相手からの重い処理を、直近の一定時間の量で制限する。

人数が増えても「1人が発生させられる費用」に上限をつけるための部品。
インスタンスごとのメモリ内で数えるため、インスタンスが増えると上限もその分だけ緩くなる
（厳密な課金管理ではなく、暴走や連打を止めるための安全装置）。
"""

from __future__ import annotations

from collections import OrderedDict, deque
import math
import threading
import time
from typing import Deque, List, Optional, Tuple

# 小数の足し算の誤差で、上限ちょうどの判定がぶれないようにするための余裕。
_EPSILON = 1e-9


class SlidingWindowLimiter:
    """``window_seconds`` の間に、合計 ``limit`` 回分まで許可する。

    ふつうは1回の処理を1回分として数える（``check``）。重さが終わってみないと分からない処理
    （返す件数しだいの読み込みなど）は、始める前に1回分を確保し（``reserve``）、終わってから
    実際の重さに直す（``settle``）。先に確保するので、同時に届いた依頼が上限をすり抜けない。
    """

    def __init__(self, limit: int, window_seconds: float, max_keys: int = 20000):
        self.limit = int(limit)
        self.window_seconds = float(window_seconds)
        self.max_keys = max(1, int(max_keys))
        # 相手ごとの記録。1件は [時刻, 重さ]（settle で重さを書き換えるので、書き換えられる形にしている）。
        self._events: "OrderedDict[str, Deque[List[float]]]" = OrderedDict()
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return self.limit > 0 and self.window_seconds > 0

    def _wait_seconds(self, events: "Deque[List[float]]", current: float) -> int:
        """上限まで使っていれば「あと何秒で再開できるか」、余裕があれば0を返す（ロックを持った状態で呼ぶ）。"""
        oldest_allowed = current - self.window_seconds
        while events and events[0][0] <= oldest_allowed:
            events.popleft()
        used = sum(weight for _, weight in events)
        if used < self.limit - _EPSILON:
            return 0
        # 古い記録が窓の外へ出て、合計が上限を下回る時刻まで待つ。
        for at, weight in events:
            used -= weight
            if used < self.limit - _EPSILON:
                return max(1, math.ceil(at + self.window_seconds - current))
        return max(1, math.ceil(self.window_seconds))

    def reserve(
        self, key: str, weight: float = 1.0, now: Optional[float] = None
    ) -> Tuple[int, Optional[List[float]]]:
        """``weight`` 回分を記録する。許可なら (0, 記録)、断るなら (あと何秒で再開できるか, None) を返す。

        断るのは、すでに上限まで使っているときだけ（残りが ``weight`` に満たなくても、残っていれば許可する）。
        返した記録は ``settle`` に渡して、実際の重さに直す。
        """
        if not self.enabled:
            return 0, None
        current = time.monotonic() if now is None else float(now)
        with self._lock:
            events = self._events.get(key)
            if events is None:
                events = deque()
                self._events[key] = events
            else:
                self._events.move_to_end(key)
            wait = self._wait_seconds(events, current)
            if wait:
                return wait, None
            entry = [current, max(0.0, float(weight))]
            events.append(entry)
            # 覚えておく相手の数に上限をつける（長く使われていない相手から忘れる）。
            while len(self._events) > self.max_keys:
                self._events.popitem(last=False)
            return 0, entry

    def settle(self, key: str, entry: Optional[List[float]], weight: float) -> None:
        """``reserve`` で確保した分を、実際の重さに直す（確保した分より大きくはしない。0なら記録を消す）。"""
        if entry is None:
            return
        with self._lock:
            entry[1] = min(entry[1], max(0.0, float(weight)))
            if entry[1] > 0:
                return
            events = self._events.get(key)
            if events is None:
                return
            for index, candidate in enumerate(events):
                if candidate is entry:
                    del events[index]
                    break

    def check(self, key: str, now: Optional[float] = None) -> int:
        """1回分を記録する。許可なら0、断るなら「あと何秒で再開できるか」を返す。"""
        return self.reserve(key, 1.0, now)[0]

    def retry_after(self, key: str, now: Optional[float] = None) -> int:
        """記録はせずに調べる。すでに上限まで使っていれば「あと何秒で再開できるか」、余裕があれば0を返す。"""
        if not self.enabled:
            return 0
        current = time.monotonic() if now is None else float(now)
        with self._lock:
            events = self._events.get(key)
            if not events:
                return 0
            return self._wait_seconds(events, current)

    def reset(self) -> None:
        with self._lock:
            self._events.clear()
