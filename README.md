# tmallgenie-xiaozhi-bridge

[English](README_EN.md) | 简体中文

面向**原厂未刷机天猫精灵音箱**（如 X1、方糖 C1 等）的本地 AliGenie 协议网关与 [XiaoZhiServer](https://github.com/xinnan-tech/xiaozhi-esp32-server) 语音桥接器。无需拆机、无需刷固件，在局域网内即可把旧天猫精灵接入你自己的私有 AI 语音后端，支持按句流式 MP3 播报、本地音量/静音指令与多设备就近唤醒仲裁。

> [!NOTE]
> **免责声明**：本项目仅用于个人自有硬件的协议研究、学习与局域网离线化改造。项目本身不包含任何第三方 CA 私钥或受版权保护的固件；请严格在自有网络与自有设备上合法使用。

## 核心特性

- **免拆机 / 免刷机**：完整实现 AliGenie v3.0 WebSocket 网关协议（`SynchronizeState`、`DataRequest`、`ListenStarted`/`Inactive`、`ListenResult`、`Speak`），彻底消除播报结束后的本地超时兜底提示音（“一走神，连您的吩咐都听岔了”）。
- **按句流式 MP3 TTS**：`ffmpeg` 异步线程转码（不阻塞事件循环），从 XiaoZhiServer 收到每句 Opus 后实时在内存中转为纯净无头 MP3 帧流，经 WebSocket 分片直推音箱，大幅降低首字发声延迟并保留原音色。
- **自适应唤醒词裁切**：依据 `wakeupWordAudioLength` 与整段录音时长动态跳过唤醒词及本地提示音，既兼容“喊完等提示音再问”，也兼容“一口气连说”（如“天猫精灵今天天气怎么样”）。
- **多设备就近唤醒仲裁**：自动向同组在线设备广播 `AliGenie.NearbyWakeUp / UpdateDeviceList`，叠加 `WakeUpEnergy` 能量仲裁与 `Inactive` 去重闸门，多台音箱放在一起也不会同时抢答。
- **本地快捷意图 & 控制 API**：语音音量/静音命令在 ASR 后直接本地下发指令；内置 `genie-ctl` CLI 与 HTTP 控制接口（`status` / `volume` / `play` / `pause` / `resume` / `stop` / `tts`）。

## 架构概览

```text
Tmall Genie (X1 / C1 / ...)
  │  TLS 443 -> g-aicloud.alibaba.com
  ▼
OpenWrt / ImmortalWrt 路由器 [nftables DNAT + SNAT]
  │  DNAT -> <PROXY_IP>:8446
  ▼
genie-gateway (:8446, 控制 API 127.0.0.1:8081)
  ├── AliGenie v3.0 状态机 (SynchronizeState / NearbyWakeUp / DataSync)
  ├── 本地意图解析 (intents.py: 音量 / 静音 / 提示词过滤)
  └── XiaoZhiClient (xiaozhi.py -> ws://<XIAOZHI_HOST>:8000/xiaozhi/v1/)
        ├── Ogg/Speex -> 自适应裁切 -> 16kHz Opus (asyncio.to_thread)
        └── 按句 Opus -> 无头 Raw MP3 -> WebSocket Binary 流式推送
```

## 快速开始

### 前置条件

1. 已部署可访问的 [XiaoZhiServer](https://github.com/xinnan-tech/xiaozhi-esp32-server)（默认端口 `8000`）。
2. 一台支持 `nftables`（如 OpenWrt / ImmortalWrt）的路由器，可将音箱的云端 443 流量重定向到本网关（详见 [docs/ROUTER_SETUP.md](docs/ROUTER_SETUP.md)）。
3. 音箱信任的 TLS 证书与私钥，放入 `./certs/fullchain.pem` 与 `./certs/server.key`（原理说明见 [docs/ROUTER_SETUP.md](docs/ROUTER_SETUP.md)）。
4. 本机运行需安装 `Python >= 3.10` 和 `ffmpeg`（支持 `libspeex`、`libopus`、`libmp3lame`）。

### 方式一：Docker Compose（推荐）

```sh
cp .env.example .env
cp config.example.yaml config.yaml
# 编辑 .env 和 config.yaml，填写 XiaoZhiServer 地址与证书路径

docker compose up -d --build
```

### 方式二：本地 Python 虚拟环境

```sh
python3 -m venv .venv
source .venv/bin/activate
pip install -e .

cp config.example.yaml config.yaml
# 编辑 config.yaml

genie-gateway -c config.yaml
```

### 配置路由器 DNAT / SNAT

```sh
ssh root@192.168.1.1 \
  'PROXY_IP=192.168.1.50 ROUTER_IP=192.168.1.1 DEVICES="192.168.1.73 192.168.1.74" sh -s' \
  < deploy/router_rules.sh
```

重启音箱或清理 conntrack 后，查看设备是否上线：

```sh
genie-ctl status
# {"clients": [{"uuid": "...", "bizGroup": "X1", "volume": 60}]}
```

## CLI 控制示例

```sh
genie-ctl status
genie-ctl volume <DEVICE_UUID> 50
genie-ctl play <DEVICE_UUID> http://192.168.1.50:9000/music.mp3 "Demo"
genie-ctl pause <DEVICE_UUID>
genie-ctl resume <DEVICE_UUID>
genie-ctl stop <DEVICE_UUID>
genie-ctl tts <DEVICE_UUID> ./hello.mp3
```

## 文档

- [AliGenie v3.0 协议与抓包真值分析](docs/PROTOCOL.md)
- [路由器拦截与 TLS 证书配置指南](docs/ROUTER_SETUP.md)

## 开发与测试

```sh
pip install -e ".[dev]"
pytest
```

## License

[MIT](LICENSE)
