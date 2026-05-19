from __future__ import annotations

from typing import Optional

from prometheus_client import Counter, Gauge, start_http_server


class PrometheusExporter:
    def __init__(self, port: int) -> None:
        self._port = port
        self._started = False
        self._orders_sent = Counter("upbit_orders_sent_total", "Total orders sent")
        self._orders_cancelled = Counter(
            "upbit_orders_cancelled_total", "Total orders cancelled"
        )
        self._orders_filled = Counter("upbit_orders_filled_total", "Total orders filled")
        self._loop_latency = Gauge(
            "upbit_loop_latency_seconds", "Main loop latency seconds"
        )
        self._cancel_rate = Gauge("upbit_cancel_rate", "Cancel rate in window")
        self._fill_rate = Gauge("upbit_fill_rate", "Fill rate in window")

    def start(self) -> None:
        if self._started:
            return
        start_http_server(self._port)
        self._started = True

    def record_order(self) -> None:
        self._orders_sent.inc()

    def record_cancel(self) -> None:
        self._orders_cancelled.inc()

    def record_fill(self) -> None:
        self._orders_filled.inc()

    def observe_loop_latency(self, value: float) -> None:
        self._loop_latency.set(value)

    def set_rates(self, cancel_rate: float, fill_rate: float) -> None:
        self._cancel_rate.set(cancel_rate)
        self._fill_rate.set(fill_rate)

