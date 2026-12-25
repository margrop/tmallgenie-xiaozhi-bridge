"""Unit tests for genie_bridge core modules."""
from __future__ import annotations

import asyncio
import json

import pytest

from genie_bridge.audio import (
    build_ogg_opus_bytes,
    compute_adaptive_skip_seconds,
    parse_ogg_packets,
)
from genie_bridge.config import AppConfig, load_config
from genie_bridge.gateway import GenieGateway, WSStream, ws_frame
from genie_bridge.intents import is_prompt_only, parse_volume_command


def test_volume_intents():
    assert parse_volume_command("天猫精灵把音量调到50") == {"action": "set", "value": 50}
    assert parse_volume_command("声音调为三十五") == {"action": "set", "value": 35}
    assert parse_volume_command("音量大一点") == {"action": "adjust", "delta": 10}
    assert parse_volume_command("声音调小") == {"action": "adjust", "delta": -10}
    assert parse_volume_command("声音最大") == {"action": "set", "value": 100}
    assert parse_volume_command("静音") == {"action": "mute"}
    assert parse_volume_command("取消静音") == {"action": "unmute"}
    assert parse_volume_command("今天天气怎么样") is None


def test_prompt_only_filter():
    assert is_prompt_only("你好，主人") is True
    assert is_prompt_only("天猫精灵") is True
    assert is_prompt_only("今天天气怎么样") is False


def test_ogg_roundtrip_and_adaptive_skip():
    # 200 packets * 20ms = 4.0s (one-shot utterance, should NOT add 0.8s prompt skip)
    pkts_short = [b"x" * 70 for _ in range(200)]
    ogg_short = build_ogg_opus_bytes(pkts_short)
    parsed = [p for p in parse_ogg_packets(ogg_short) if not p.startswith((b"OpusHead", b"OpusTags"))]
    assert len(parsed) == 200
    skip_short = compute_adaptive_skip_seconds(ogg_short, skip_bytes=6500, prompt_skip_seconds=0.8)
    assert 1.8 <= skip_short <= 2.0

    # 300 packets * 20ms = 6.0s (wakeword + prompt + question, SHOULD add 0.8s prompt skip)
    pkts_long = [b"x" * 70 for _ in range(300)]
    ogg_long = build_ogg_opus_bytes(pkts_long)
    skip_long = compute_adaptive_skip_seconds(ogg_long, skip_bytes=6500, prompt_skip_seconds=0.8)
    assert 2.6 <= skip_long <= 2.8


def test_ws_frame_roundtrip():
    raw = ws_frame(1, b'{"hello":"world"}', mask=True, fin=True)
    stream = WSStream()
    frames = stream.feed(raw)
    assert frames == [(True, 1, b'{"hello":"world"}')]


def test_config_env_override(monkeypatch, tmp_path):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("gateway:\n  port: 9446\nxiaozhi:\n  host: 10.0.0.2\n", encoding="utf-8")
    monkeypatch.setenv("GENIE_PORT", "9447")
    cfg = load_config(cfg_file)
    assert cfg.gateway.port == 9447
    assert cfg.xiaozhi.host == "10.0.0.2"


@pytest.mark.asyncio
async def test_nearby_wakeup_arbitration(tmp_path):
    cfg = AppConfig()
    cfg.gateway.log_dir = str(tmp_path)
    cfg.gateway.nearby_window_ms = 30
    gw = GenieGateway(cfg)

    sent_a: list[dict] = []
    sent_b: list[dict] = []

    async def capture(target: list[dict]):
        async def send_raw(data: bytes):
            s = WSStream()
            for _, op, pl in s.feed(data):
                if op == 1:
                    target.append(json.loads(pl.decode("utf-8")))
        return send_raw

    ws_a = WSStream(uuid_="DEV_A", biz_group="X1")
    ws_a.send_raw = await capture(sent_a)
    ws_b = WSStream(uuid_="DEV_B", biz_group="C1")
    ws_b.send_raw = await capture(sent_b)
    gw.clients.extend([ws_a, ws_b])

    await gw.handle_ws(
        ws_a,
        True,
        1,
        json.dumps({
            "eventNs": "AliGenie.NearbyWakeUp",
            "eventName": "WakeUpEnergy",
            "requestId": "R_A",
            "payload": {"value": 40, "snr_score_enh": 500},
        }).encode(),
    )
    await gw.handle_ws(
        ws_b,
        True,
        1,
        json.dumps({
            "eventNs": "AliGenie.NearbyWakeUp",
            "eventName": "WakeUpEnergy",
            "requestId": "R_B",
            "payload": {"value": 60, "snr_score_enh": 900},
        }).encode(),
    )
    await asyncio.sleep(0.08)

    assert len(sent_a) == 1 and sent_a[0]["commandName"] == "Judge" and sent_a[0]["payload"]["wakeup"] is False
    assert len(sent_b) == 1 and sent_b[0]["commandName"] == "Judge" and sent_b[0]["payload"]["wakeup"] is True
