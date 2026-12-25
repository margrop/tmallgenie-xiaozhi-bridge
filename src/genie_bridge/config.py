"""Configuration loader supporting YAML files with environment variable overrides."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


@dataclass
class GatewayConfig:
    host: str = "0.0.0.0"
    port: int = 8446
    control_host: str = "127.0.0.1"
    control_port: int = 8081
    tls_cert: str = "./certs/fullchain.pem"
    tls_key: str = "./certs/server.key"
    cloud_relay: bool = False
    public_ip: str = "192.168.1.1"
    wifi_ssid: str = "HomeWiFi"
    nearby_group_id: str = "00000000000000000000000000000001"
    nearby_window_ms: int = 150
    dedup_window_sec: float = 1.5
    log_dir: str = "./logs"
    max_log_bytes: int = 10 * 1024 * 1024
    save_debug_audio: bool = False


@dataclass
class XiaoZhiConfig:
    host: str = "192.168.1.100"
    port: int = 8000
    path: str = "/xiaozhi/v1/"
    stt_timeout: float = 5.0
    idle_timeout: float = 10.0
    total_timeout: float = 60.0
    prompt_skip_seconds: float = 0.8
    prompt_skip_min_remaining: float = 2.8
    mp3_bitrate: str = "64k"


@dataclass
class AppConfig:
    gateway: GatewayConfig = field(default_factory=GatewayConfig)
    xiaozhi: XiaoZhiConfig = field(default_factory=XiaoZhiConfig)


def _env_bool(name: str, default: bool) -> bool:
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def _apply_dict(obj: Any, data: dict[str, Any]):
    for k, v in (data or {}).items():
        if hasattr(obj, k) and v is not None:
            setattr(obj, k, v)


def load_config(config_path: str | Path | None = None) -> AppConfig:
    cfg = AppConfig()
    path = Path(config_path) if config_path else Path(os.environ.get("GENIE_CONFIG", "config.yaml"))
    if path.exists():
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        _apply_dict(cfg.gateway, raw.get("gateway"))
        _apply_dict(cfg.xiaozhi, raw.get("xiaozhi"))

    # Environment variable overrides
    g = cfg.gateway
    g.host = os.environ.get("GENIE_HOST", g.host)
    g.port = int(os.environ.get("GENIE_PORT", str(g.port)))
    g.control_host = os.environ.get("GENIE_CONTROL_HOST", g.control_host)
    g.control_port = int(os.environ.get("GENIE_CONTROL_PORT", str(g.control_port)))
    g.tls_cert = os.environ.get("GENIE_TLS_CERT", g.tls_cert)
    g.tls_key = os.environ.get("GENIE_TLS_KEY", g.tls_key)
    g.cloud_relay = _env_bool("GENIE_CLOUD_RELAY", g.cloud_relay)
    g.public_ip = os.environ.get("GENIE_PUBLIC_IP", g.public_ip)
    g.wifi_ssid = os.environ.get("GENIE_WIFI_SSID", g.wifi_ssid)
    g.nearby_group_id = os.environ.get("GENIE_NEARBY_GROUP_ID", g.nearby_group_id)
    g.log_dir = os.environ.get("GENIE_LOG_DIR", g.log_dir)
    g.save_debug_audio = _env_bool("GENIE_SAVE_DEBUG_AUDIO", g.save_debug_audio)

    x = cfg.xiaozhi
    x.host = os.environ.get("XIAOZHI_HOST", x.host)
    x.port = int(os.environ.get("XIAOZHI_PORT", str(x.port)))
    x.path = os.environ.get("XIAOZHI_PATH", x.path)

    return cfg
