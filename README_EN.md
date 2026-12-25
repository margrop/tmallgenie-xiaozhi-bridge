# tmallgenie-xiaozhi-bridge

English | [简体中文](README.md)

A local AliGenie v3.0 WebSocket gateway and streaming [XiaoZhiServer](https://github.com/xinnan-tech/xiaozhi-esp32-server) voice bridge for **stock, unrooted Tmall Genie smart speakers** (tested on X1 and Fangtang C1). Turn closed smart speakers into private AI voice assistants on your LAN without hardware disassembly or firmware flashing.

> [!NOTE]
> **Disclaimer**: This project is intended strictly for protocol research, learning, and localizing devices you personally own. It does not bundle any third-party CA private keys or proprietary firmware.

## Features

- **No Root / No Flashing**: Implements the AliGenie v3.0 WebSocket protocol (`SynchronizeState`, `DataRequest`, `ListenStarted`/`Inactive`, `ListenResult`, `Speak`), eliminating local ASR timeout fallback prompts.
- **Per-Sentence Streaming MP3 TTS**: Offloads `ffmpeg` transcoding to worker threads (`asyncio.to_thread`) and streams headerless raw MP3 frames per sentence over WebSocket binary continuations for low first-byte latency.
- **Adaptive Wake-Word Trimming**: Dynamically skips wake-word audio (`wakeupWordAudioLength`) and optional local prompt chime without truncating short one-shot utterances.
- **Multi-Device NearbyWakeUp Arbitration**: Broadcasts `UpdateDeviceList` across online speakers and arbitrates `WakeUpEnergy` + `Inactive` dedup so only the closest speaker answers.
- **Local Fast-Path Intents & Control CLI**: Handles volume/mute voice commands locally and provides `genie-ctl` + HTTP control API (`status`, `volume`, `play`, `pause`, `resume`, `stop`, `tts`).

## Architecture

```text
Tmall Genie (X1 / C1 / ...)
  │  TLS 443 -> g-aicloud.alibaba.com
  ▼
OpenWrt / ImmortalWrt Router [nftables DNAT + SNAT]
  │  DNAT -> <PROXY_IP>:8446
  ▼
genie-gateway (:8446, Control API 127.0.0.1:8081)
  ├── AliGenie v3.0 State Machine (SynchronizeState / NearbyWakeUp / DataSync)
  ├── Local Intent Parser (intents.py: volume / mute / prompt-only filter)
  └── XiaoZhiClient (xiaozhi.py -> ws://<XIAOZHI_HOST>:8000/xiaozhi/v1/)
        ├── Ogg/Speex -> Adaptive Trim -> 16kHz Opus (asyncio.to_thread)
        └── Per-Sentence Opus -> Headerless Raw MP3 -> WS Binary Stream
```

## Quick Start

### Prerequisites

1. A running [XiaoZhiServer](https://github.com/xinnan-tech/xiaozhi-esp32-server) instance (default port `8000`).
2. A router with `nftables` (e.g. OpenWrt / ImmortalWrt) to redirect speaker port-443 gateway traffic (see [docs/ROUTER_SETUP.md](docs/ROUTER_SETUP.md)).
3. A TLS certificate chain & private key accepted by your speaker placed at `./certs/fullchain.pem` and `./certs/server.key`.
4. `Python >= 3.10` and `ffmpeg` (with `libspeex`, `libopus`, `libmp3lame`) when running natively.

### Docker Compose (Recommended)

```sh
cp .env.example .env
cp config.example.yaml config.yaml
# Edit .env and config.yaml with your XiaoZhiServer host and cert paths

docker compose up -d --build
```

### Local Python Install

```sh
python3 -m venv .venv
source .venv/bin/activate
pip install -e .

cp config.example.yaml config.yaml
genie-gateway -c config.yaml
```

### Apply Router DNAT / SNAT Rules

```sh
ssh root@192.168.1.1 \
  'PROXY_IP=192.168.1.50 ROUTER_IP=192.168.1.1 DEVICES="192.168.1.73 192.168.1.74" sh -s' \
  < deploy/router_rules.sh
```

Verify connected speakers:

```sh
genie-ctl status
```

## Documentation

- [AliGenie v3.0 Protocol Specification & Wire Format](docs/PROTOCOL.md)
- [Router Interception & TLS Certificate Setup](docs/ROUTER_SETUP.md)

## Development & Tests

```sh
pip install -e ".[dev]"
pytest
```

## License

[MIT](LICENSE)
