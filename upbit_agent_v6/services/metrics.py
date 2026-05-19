from __future__ import annotations

import time
from dataclasses import dataclass, field


@dataclass
class MetricsTracker:
    orders_sent: int = 0
    orders_cancelled: int = 0
    orders_filled: int = 0
    loop_latency_max: float = 0.0
    last_flush_ts: float = field(default_factory=time.time)

    def record_order(self) -> None:
        self.orders_sent += 1

    def record_cancel(self) -> None:
        self.orders_cancelled += 1

    def record_fill(self) -> None:
        self.orders_filled += 1

    def record_loop_latency(self, elapsed: float) -> None:
        if elapsed > self.loop_latency_max:
            self.loop_latency_max = elapsed

    def snapshot(self) -> dict:
        total = max(1, self.orders_sent)
        return {
            "orders_sent": self.orders_sent,
            "orders_cancelled": self.orders_cancelled,
            "orders_filled": self.orders_filled,
            "loop_latency_max": self.loop_latency_max,
            "cancel_rate": self.orders_cancelled / total,
            "fill_rate": self.orders_filled / total,
        }

    def should_flush(self, interval_sec: float) -> bool:
        return time.time() - self.last_flush_ts >= interval_sec

    def flush(self) -> dict:
        data = self.snapshot()
        self.orders_sent = 0
        self.orders_cancelled = 0
        self.orders_filled = 0
        self.loop_latency_max = 0.0
        self.last_flush_ts = time.time()
        return data

