"""Prometheus metrics with the names and labels from the observability contract (§7.2)."""

from __future__ import annotations

import resource
import sys

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest
from prometheus_client.exposition import CONTENT_TYPE_LATEST

LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)

REQUIRED_METRICS = (
    "http_requests_total",
    "http_request_duration_seconds",
    "dependency_requests_total",
    "dependency_request_duration_seconds",
    "db_pool_connections_in_use",
    "db_pool_connections_max",
    "disk_usage_ratio",
    "process_resident_memory_bytes",
    "service_info",
)


def status_class(status: int) -> str:
    return f"{status // 100}xx"


class Metrics:
    content_type = CONTENT_TYPE_LATEST

    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self._custom: dict[str, object] = {}
        self.http_requests_total = Counter(
            "http_requests_total", "Inbound HTTP requests", ["route", "method", "status_class"], registry=self.registry
        )
        self.http_request_duration_seconds = Histogram(
            "http_request_duration_seconds", "Inbound request latency", ["route"],
            buckets=LATENCY_BUCKETS, registry=self.registry,
        )
        self.dependency_requests_total = Counter(
            "dependency_requests_total", "Outbound dependency calls", ["dependency", "outcome"], registry=self.registry
        )
        self.dependency_request_duration_seconds = Histogram(
            "dependency_request_duration_seconds", "Outbound call latency", ["dependency"],
            buckets=LATENCY_BUCKETS, registry=self.registry,
        )
        self.db_pool_connections_in_use = Gauge(
            "db_pool_connections_in_use", "Database connections in use", registry=self.registry
        )
        self.db_pool_connections_max = Gauge(
            "db_pool_connections_max", "Database pool limit", registry=self.registry
        )
        self.disk_usage_ratio = Gauge("disk_usage_ratio", "Simulated disk usage", ["mount"], registry=self.registry)
        self.process_resident_memory_bytes = Gauge(
            "process_resident_memory_bytes", "Resident memory", registry=self.registry
        )
        self.service_info = Gauge("service_info", "Running version and config", ["version", "config_hash"], registry=self.registry)

    def counter(self, name: str, doc: str, labels: list[str] | tuple = ()) -> Counter:
        if name not in self._custom:
            self._custom[name] = Counter(name, doc, list(labels), registry=self.registry)
        return self._custom[name]  # type: ignore[return-value]

    def gauge(self, name: str, doc: str, labels: list[str] | tuple = ()) -> Gauge:
        if name not in self._custom:
            self._custom[name] = Gauge(name, doc, list(labels), registry=self.registry)
        return self._custom[name]  # type: ignore[return-value]

    def histogram(self, name: str, doc: str, labels: list[str] | tuple = ()) -> Histogram:
        if name not in self._custom:
            self._custom[name] = Histogram(name, doc, list(labels), buckets=LATENCY_BUCKETS, registry=self.registry)
        return self._custom[name]  # type: ignore[return-value]

    def set_info(self, version: str, config_hash: str) -> None:
        self.service_info.clear()
        self.service_info.labels(version=version, config_hash=config_hash).set(1)

    def refresh(self, memory_pressure_bytes: float = 0.0, disk_pressure_ratio: float = 0.0) -> None:
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        rss = rss if sys.platform == "darwin" else rss * 1024
        self.process_resident_memory_bytes.set(rss + memory_pressure_bytes)
        self.disk_usage_ratio.labels(mount="/").set(min(0.995, 0.42 + disk_pressure_ratio))
        self.disk_usage_ratio.labels(mount="/var/data").set(min(0.995, 0.31 + disk_pressure_ratio))

    def render(self) -> bytes:
        return generate_latest(self.registry)
