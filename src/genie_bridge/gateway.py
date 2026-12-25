"""Local AliGenie WebSocket gateway (HTTP/1.1 & HTTP/2) bridged to XiaoZhiServer."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import importlib.resources
import json
import re
import ssl
import struct
import time
import uuid
from pathlib import Path

import websockets
from h2.config import H2Configuration
from h2.connection import H2Connection
from h2.events import DataReceived, RequestReceived, StreamEnded, StreamReset

from genie_bridge.audio import generate_short_silence_mp3, opus_packets_to_mp3_bytes
from genie_bridge.config import AppConfig
from genie_bridge.intents import is_prompt_only, parse_volume_command
from genie_bridge.xiaozhi import XiaoZhiClient


def _ts_ms() -> str:
    now = time.time()
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)) + f".{int((now % 1) * 1000):03d}"


def ws_frame(opcode: int, payload: bytes, mask: bool = False, fin: bool = True) -> bytes:
    b0 = (0x80 if fin else 0) | (opcode & 0x0F)
    n = len(payload)
    if n < 126:
        hdr = bytes([b0, n | (0x80 if mask else 0)])
    elif n < 65536:
        hdr = bytes([b0, 126 | (0x80 if mask else 0)]) + struct.pack("!H", n)
    else:
        hdr = bytes([b0, 127 | (0x80 if mask else 0)]) + struct.pack("!Q", n)
    if mask:
        m = b"\x12\x34\x56\x78"
        payload = bytes(c ^ m[i % 4] for i, c in enumerate(payload))
        return hdr + m + payload
    return hdr + payload


def _load_default_setting() -> dict:
    ref = importlib.resources.files("genie_bridge.assets").joinpath("setting_default.json")
    return json.loads(ref.read_text(encoding="utf-8"))


class WSStream:
    def __init__(self, stream_id=None, writer=None, uuid_: str | None = None, biz_group: str | None = None):
        self.stream_id = stream_id
        self.writer = writer
        self.buf = b""
        self.open = True
        self.uuid = uuid_
        self.biz_group = biz_group
        self.upstream = None
        self.upstream_task: asyncio.Task | None = None
        self.send_raw = None
        self.send_lock = asyncio.Lock()
        self.path: str | None = None
        self.frag_opcode: int | None = None
        self.frag_buf = b""
        # Voice capture state
        self.audio_buf = bytearray()
        self.audio_active = False
        self.audio_wakeup = ""
        self.audio_done = False
        self.wakeup_audio_bytes = 0
        self.listen_request_id = ""
        self.listen_log_id = ""
        self.listen_confidence = 0.0
        self.listen_started_at = 0.0
        self.ip = ""
        self.mac = ""
        self.wifi_ssid = ""
        self.sync_request_id = ""
        self.query_task: asyncio.Task | None = None

    def feed(self, data: bytes) -> list[tuple[bool, int, bytes]]:
        self.buf += data
        frames: list[tuple[bool, int, bytes]] = []
        while True:
            if len(self.buf) < 2:
                break
            b0, b1 = self.buf[0], self.buf[1]
            fin = b0 & 0x80
            opcode = b0 & 0x0F
            masked = b1 & 0x80
            ln = b1 & 0x7F
            off = 2
            if ln == 126:
                if len(self.buf) < 4:
                    break
                ln = struct.unpack("!H", self.buf[2:4])[0]
                off = 4
            elif ln == 127:
                if len(self.buf) < 10:
                    break
                ln = struct.unpack("!Q", self.buf[2:10])[0]
                off = 10
            if masked:
                if len(self.buf) < off + 4:
                    break
                mask = self.buf[off:off + 4]
                off += 4
            else:
                mask = None
            if len(self.buf) < off + ln:
                break
            payload = self.buf[off:off + ln]
            if mask:
                payload = bytes(c ^ mask[i % 4] for i, c in enumerate(payload))
            self.buf = self.buf[off + ln:]
            frames.append((bool(fin), opcode, payload))
        return frames

    async def send_frame(self, opcode: int, payload: bytes, fin: bool = True):
        if not self.open or self.send_raw is None:
            return
        await self.send_raw(ws_frame(opcode, payload, fin=fin))


class GenieGateway:
    """Stateful AliGenie gateway server with XiaoZhi streaming TTS and NearbyWakeUp arbitration."""

    def __init__(self, cfg: AppConfig):
        self.cfg = cfg
        self.clients: list[WSStream] = []
        self.device_volume: dict[str, int] = {}
        self.setting_payload = _load_default_setting()
        self.log_dir = Path(cfg.gateway.log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.frames_log = self.log_dir / "frames.log"
        # NearbyWakeUp arbitration state
        self._wakeup_batch: list[tuple[WSStream, str, str, int, int]] = []
        self._wakeup_task: asyncio.Task | None = None
        self._last_query_ts: float = 0.0
        self._last_query_uuid: str = ""

    def log_frame(self, direction: str, opcode: int, payload: bytes):
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        if opcode in (0, 2):
            text = f"<binary len={len(payload)} head={payload[:16].hex()}>"
        else:
            text = payload.decode("utf-8", errors="replace")
        print(f"[{ts}] {direction} op={opcode} len={len(payload)} {text[:500]}", flush=True)
        try:
            if self.frames_log.exists() and self.frames_log.stat().st_size > self.cfg.gateway.max_log_bytes:
                self.frames_log.replace(self.frames_log.with_suffix(".log.1"))
            with open(self.frames_log, "a", encoding="utf-8") as f:
                f.write(f"[{ts}] {direction} op={opcode} len={len(payload)} {text}\n")
        except OSError:
            pass

    async def send_json(self, ws: WSStream, obj: dict):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        async with ws.send_lock:
            self.log_frame("S>", 1, data)
            await ws.send_frame(1, data, fin=True)

    def _remove_client(self, ws: WSStream):
        ws.open = False
        if ws.query_task and not ws.query_task.done():
            ws.query_task.cancel()
        if ws.upstream_task and not ws.upstream_task.done():
            ws.upstream_task.cancel()
        try:
            self.clients.remove(ws)
        except ValueError:
            pass

    def _response_envelope(self, ws: WSStream, request_id: str = "", session_id: str = "", asr_log_id: str = "") -> dict:
        ts = _ts_ms()
        env = {
            "version": "3.0",
            "bizType": "AILABS",
            "bizGroup": ws.biz_group or "X1",
            "uuid": ws.uuid or "",
            "requestId": request_id or uuid.uuid4().hex[:32],
            "timestamp": ts,
            "traceId": uuid.uuid4().hex[:30],
            "asrLogId": asr_log_id or "",
            "attachmentCount": 0,
        }
        if session_id:
            env["sessionId"] = session_id
            env["timestampReceived"] = ts
            env["userMemberId"] = "nomatch"
        return env

    async def send_listen_result(self, ws: WSStream, request_id: str, log_id: str, output_text: str):
        obj = self._response_envelope(ws, request_id=request_id, asr_log_id=log_id)
        obj.update({
            "commandType": "response",
            "commandDomain": "AliGenie.Text",
            "commandName": "ListenResult",
            "commandId": uuid.uuid4().hex[:32],
            "isLast": False,
            "payload": {
                "isLast": True,
                "outputText": output_text or "",
                "recordId": log_id or "",
                "isValid": False,
            },
        })
        await self.send_json(ws, obj)

    async def send_speak_header(
        self,
        ws: WSStream,
        request_id: str,
        log_id: str,
        text: str = "",
        session_id: str = "",
        is_last: bool = True,
    ) -> str:
        session_id = session_id or str(uuid.uuid4())
        obj = self._response_envelope(ws, request_id=request_id, session_id=session_id, asr_log_id=log_id)
        obj.update({
            "commandType": "response",
            "commandDomain": "AliGenie.Speaker",
            "commandName": "Speak",
            "commandId": uuid.uuid4().hex[:32],
            "attachmentCount": 1,
            "isLast": is_last,
            "payload": {
                "needVoice": True,
                "expectSpeech": False,
                "format": "mp3",
                "needLight": True,
                "text": text or "",
                "type": "stream",
            },
        })
        await self.send_json(ws, obj)
        return session_id

    async def send_tts_complete(self, ws: WSStream, mp3_bytes: bytes, chunk_size: int = 2048):
        async with ws.send_lock:
            await ws.send_frame(2, b"01", fin=False)
            for i in range(0, len(mp3_bytes), chunk_size):
                await ws.send_frame(0, mp3_bytes[i:i + chunk_size], fin=False)
            await ws.send_frame(0, b"", fin=True)

    async def send_volume(self, ws: WSStream, intent: dict):
        action = intent.get("action")
        if action in ("mute", "unmute"):
            obj = {
                "version": "3.0",
                "bizType": "AILABS",
                "bizGroup": ws.biz_group or "X1",
                "commandType": "directive",
                "commandDomain": "AliGenie.Speaker",
                "commandName": "SetMute",
                "commandId": uuid.uuid4().hex[:32],
                "payload": {"mute": action == "mute"},
                "requestId": uuid.uuid4().hex[:32],
                "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
                "isLast": True,
            }
            await self.send_json(ws, obj)
            return
        current = self.device_volume.get(ws.uuid or "", 50)
        value = intent.get("value", current) if action == "set" else current + intent.get("delta", 0)
        value = max(0, min(100, int(value)))
        if ws.uuid:
            self.device_volume[ws.uuid] = value
        obj = {
            "version": "3.0",
            "bizType": "AILABS",
            "bizGroup": ws.biz_group or "X1",
            "commandType": "directive",
            "commandDomain": "AliGenie.System.Control",
            "commandName": "Volume",
            "commandId": uuid.uuid4().hex[:32],
            "payload": {"volumeValue": value},
            "requestId": uuid.uuid4().hex[:32],
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "isLast": True,
        }
        await self.send_json(ws, obj)

    async def broadcast_nearby_device_list(self):
        online = [c for c in list(self.clients) if c.open and c.uuid]
        if not online:
            return
        dev_list = []
        for idx, c in enumerate(online):
            dev_list.append({
                "productId": 12 if c.biz_group == "X1" else 32,
                "groupID": self.cfg.gateway.nearby_group_id,
                "ip": c.ip or "",
                "wifiSSID": c.wifi_ssid or self.cfg.gateway.wifi_ssid,
                "online": 1,
                "type": "server" if idx == 0 else "client",
                "uuid": c.uuid,
                "mac": c.mac or "",
                "supportMultiWifi": True,
            })
        for c in online:
            push = {
                "version": "3.0",
                "bizType": "AILABS",
                "bizGroup": c.biz_group or "X1",
                "uuid": c.uuid,
                "commandType": "push",
                "commandDomain": "AliGenie.NearbyWakeUp",
                "commandName": "UpdateDeviceList",
                "commandId": uuid.uuid4().hex[:32],
                "requestId": str(uuid.uuid4()),
                "timestamp": _ts_ms(),
                "attachmentCount": 0,
                "isLast": True,
                "payload": {"reason": "change", "deviceList": dev_list},
            }
            await self.send_json(c, push)
        print(f"[NEARBY] broadcasted UpdateDeviceList ({len(dev_list)} devices)", flush=True)

    async def _resolve_wakeup_batch(self):
        await asyncio.sleep(self.cfg.gateway.nearby_window_ms / 1000.0)
        batch = list(self._wakeup_batch)
        self._wakeup_batch.clear()
        self._wakeup_task = None
        if not batch:
            return
        now = time.time()
        batch_uuids = {x[0].uuid for x in batch}
        peer_listening = any(
            c.open and c.uuid not in batch_uuids and (now - c.listen_started_at) < 0.5
            for c in list(self.clients)
        )
        winner = None if peer_listening else max(batch, key=lambda x: (x[3], x[4]))
        for ws, request_id, log_id, val, snr in batch:
            is_winner = winner is not None and ws is winner[0] and request_id == winner[1]
            resp = self._response_envelope(ws, request_id, str(uuid.uuid4()), asr_log_id=log_id)
            resp.update({
                "commandType": "response",
                "commandDomain": "AliGenie.NearbyWakeUp",
                "commandName": "Judge",
                "commandId": uuid.uuid4().hex[:32],
                "payload": {"wakeup": is_winner},
                "isLast": True,
            })
            await self.send_json(ws, resp)
            print(f"[NEARBY] dev={ws.biz_group} val={val} snr={snr} -> wakeup={is_winner}", flush=True)

    async def handle_audio_query(
        self,
        ws: WSStream,
        ogg_bytes: bytes,
        skip_bytes: int,
        request_id: str,
        log_id: str,
    ):
        t0 = time.time()
        if self.cfg.gateway.save_debug_audio:
            audio_dir = self.log_dir / "audio"
            audio_dir.mkdir(parents=True, exist_ok=True)
            safe = re.sub(r"[^A-Za-z0-9_.-]", "_", ws.uuid or ws.biz_group or "dev")
            (audio_dir / f"{safe}_{int(t0)}.ogg").write_bytes(ogg_bytes)

        print(f"[XIAOZHI] query start dev={ws.biz_group} bytes={len(ogg_bytes)} rid={request_id}", flush=True)
        listen_result_sent = False
        stream_started = False
        total_mp3_bytes = 0
        chunk_size = 2048

        async def ensure_stream_started(stt_text: str = "", reply_text: str = ""):
            nonlocal listen_result_sent, stream_started
            if not listen_result_sent:
                await self.send_listen_result(ws, request_id, log_id, stt_text)
                listen_result_sent = True
            if not stream_started:
                await self.send_speak_header(ws, request_id, log_id, text=reply_text, is_last=True)
                async with ws.send_lock:
                    await ws.send_frame(2, b"01", fin=False)
                stream_started = True
                print(f"[TTS] stream opened in {time.time() - t0:.2f}s dev={ws.biz_group}", flush=True)

        async def on_stt(stt_text: str):
            nonlocal listen_result_sent
            print(f"[XIAOZHI] stt={stt_text!r} ({time.time() - t0:.2f}s)", flush=True)
            if not listen_result_sent:
                await self.send_listen_result(ws, request_id, log_id, stt_text)
                listen_result_sent = True

        async def on_sentence_packets(opus_batch: list[bytes], seg_text: str):
            nonlocal total_mp3_bytes
            if not ws.open:
                return
            mp3_chunk = await asyncio.to_thread(
                opus_packets_to_mp3_bytes,
                opus_batch,
                16000,
                self.cfg.xiaozhi.mp3_bitrate,
            )
            if not mp3_chunk:
                return
            await ensure_stream_started(reply_text=seg_text)
            async with ws.send_lock:
                for i in range(0, len(mp3_chunk), chunk_size):
                    await ws.send_frame(0, mp3_chunk[i:i + chunk_size], fin=False)
            total_mp3_bytes += len(mp3_chunk)
            print(f"[TTS] sentence +{len(mp3_chunk)}B total={total_mp3_bytes}B ({time.time() - t0:.2f}s)", flush=True)

        try:
            client = XiaoZhiClient(ws.uuid or ws.biz_group or "tmall-genie", cfg=self.cfg.xiaozhi)
            stop_pred = lambda text: (parse_volume_command(text) is not None) or is_prompt_only(text)
            res = await client.query_audio(
                ogg_bytes,
                skip_bytes=skip_bytes,
                stop_predicate=stop_pred,
                on_stt=on_stt,
                on_sentence_packets=on_sentence_packets,
            )
            stt = res.get("stt", "")
            intent = parse_volume_command(stt)
            if intent:
                await ensure_stream_started(stt_text=stt)
                sil = generate_short_silence_mp3()
                async with ws.send_lock:
                    for i in range(0, len(sil), chunk_size):
                        await ws.send_frame(0, sil[i:i + chunk_size], fin=False)
                    await ws.send_frame(0, b"", fin=True)
                await self.send_volume(ws, intent)
                print(f"[VOLUME] intent={intent} stt={stt!r} ({time.time() - t0:.2f}s)", flush=True)
                return

            if not stream_started:
                await ensure_stream_started(stt_text=stt)
                sil = generate_short_silence_mp3()
                async with ws.send_lock:
                    for i in range(0, len(sil), chunk_size):
                        await ws.send_frame(0, sil[i:i + chunk_size], fin=False)
                    await ws.send_frame(0, b"", fin=True)
                print(f"[XIAOZHI] empty/prompt-only stt={stt!r} ({time.time() - t0:.2f}s)", flush=True)
                return

            async with ws.send_lock:
                await ws.send_frame(0, b"", fin=True)
            print(f"[TTS] finished total={total_mp3_bytes}B ({time.time() - t0:.2f}s)", flush=True)
        except asyncio.CancelledError:
            if stream_started and ws.open:
                async with ws.send_lock:
                    await ws.send_frame(0, b"", fin=True)
            raise
        except Exception as e:
            print(f"[XIAOZHI ERR] audio query: {type(e).__name__}: {e}", flush=True)
            try:
                await ensure_stream_started()
                if total_mp3_bytes == 0:
                    sil = generate_short_silence_mp3()
                    async with ws.send_lock:
                        for i in range(0, len(sil), chunk_size):
                            await ws.send_frame(0, sil[i:i + chunk_size], fin=False)
                async with ws.send_lock:
                    await ws.send_frame(0, b"", fin=True)
            except Exception:
                pass

    async def handle_text_query(self, ws: WSStream, text: str, request_id: str = ""):
        intent = parse_volume_command(text)
        if intent:
            await self.send_volume(ws, intent)
            return
        try:
            client = XiaoZhiClient(ws.uuid or ws.biz_group or "tmall-genie", cfg=self.cfg.xiaozhi)
            res = await client.query_text(text)
            packets = res.get("packets") or []
            if not packets:
                return
            mp3_bytes = await asyncio.to_thread(
                opus_packets_to_mp3_bytes,
                packets,
                16000,
                self.cfg.xiaozhi.mp3_bitrate,
            )
            await self.send_speak_header(ws, request_id or uuid.uuid4().hex[:32], "", text=res.get("text", ""), is_last=True)
            await self.send_tts_complete(ws, mp3_bytes)
        except Exception as e:
            print(f"[XIAOZHI ERR] text query: {type(e).__name__}: {e}", flush=True)

    async def handle_ws(self, ws: WSStream, fin: bool, opcode: int, payload: bytes):
        if opcode == 8:
            ws.open = False
            if ws.upstream:
                try:
                    await ws.upstream.close()
                except Exception:
                    pass
            return
        if opcode == 9:
            async with ws.send_lock:
                await ws.send_frame(10, payload, fin=True)
            return
        if opcode not in (0, 1, 2):
            return

        self.log_frame("C>", opcode, payload)

        if ws.upstream is not None:
            try:
                if opcode == 0:
                    ws.frag_buf += payload
                    if fin and ws.frag_opcode is not None:
                        await ws.upstream.send(ws.frag_buf.decode("utf-8") if ws.frag_opcode == 1 else ws.frag_buf)
                        ws.frag_opcode = None
                        ws.frag_buf = b""
                elif opcode == 1:
                    if fin:
                        await ws.upstream.send(payload.decode("utf-8"))
                    else:
                        ws.frag_opcode = 1
                        ws.frag_buf = payload
                elif opcode == 2:
                    if fin:
                        await ws.upstream.send(payload)
                    else:
                        ws.frag_opcode = 2
                        ws.frag_buf = payload
            except Exception as e:
                print(f"[UP SEND ERR] {type(e).__name__}: {e}", flush=True)
            return

        if opcode in (0, 2):
            if ws.audio_active:
                if payload[:4] == b"OggS":
                    ws.audio_buf += payload
                if fin:
                    ws.audio_done = True
            return

        try:
            obj = json.loads(payload.decode("utf-8"))
        except Exception:
            return

        ev = obj.get("eventName") or obj.get("commandName")
        ns = obj.get("eventNs") or obj.get("commandDomain")

        if ns == "AliGenie.System" and ev == "SynchronizeState":
            request_id = obj.get("requestId") or ""
            ws.sync_request_id = request_id
            session_id = str(uuid.uuid4())
            try:
                ctxs = obj["payload"]["contexts"]
                vol = ctxs["speaker"]["volume"]
                if isinstance(vol, int) and ws.uuid:
                    self.device_volume[ws.uuid] = max(0, min(100, vol))
                net = ctxs.get("network") or {}
                if net.get("intranetIP"):
                    ws.ip = net["intranetIP"]
                if net.get("macAddress"):
                    ws.mac = net["macAddress"].lower()
                if net.get("name"):
                    ws.wifi_ssid = net["name"]
            except Exception:
                pass
            for domain, name, pl, last in (
                ("AliGenie.Network", "NetworkConfig", {"publicNetworkIp": self.cfg.gateway.public_ip}, False),
                ("AliGenie.Light", "Adjust", {"lightStyle": "normal_connect"}, False),
                ("AliGenie.System", "Setting", self.setting_payload, True),
            ):
                resp = self._response_envelope(ws, request_id, session_id)
                resp.update({
                    "commandType": "response",
                    "commandDomain": domain,
                    "commandName": name,
                    "commandId": uuid.uuid4().hex[:32],
                    "payload": pl,
                    "isLast": last,
                })
                await self.send_json(ws, resp)
            print(f"[SYNC] responded SynchronizeState dev={ws.biz_group} rid={request_id}", flush=True)
            await self.broadcast_nearby_device_list()

        elif ns == "AliGenie.NearbyWakeUp" and ev == "WakeUpEnergy":
            request_id = obj.get("requestId") or ""
            log_id = obj.get("logId") or ""
            pl = obj.get("payload") or {}
            val = int(pl.get("value") or 0)
            snr = int(pl.get("snr_score_enh") or pl.get("snr_score") or 0)
            self._wakeup_batch.append((ws, request_id, log_id, val, snr))
            if self._wakeup_task is None or self._wakeup_task.done():
                self._wakeup_task = asyncio.create_task(self._resolve_wakeup_batch())

        elif ns == "AliGenie.Data" and ev == "DataRequest":
            request_id = obj.get("requestId") or ""
            session_id = str(uuid.uuid4())
            req_arr = (obj.get("payload") or {}).get("requestArray") or []
            for idx, item in enumerate(req_arr):
                resp = self._response_envelope(ws, request_id, session_id)
                resp.update({
                    "commandType": "response",
                    "commandDomain": "AliGenie.Data",
                    "commandName": "DataSync",
                    "commandId": uuid.uuid4().hex[:32],
                    "payload": {"dataContent": [], "dataType": item.get("requestType") or "", "dataSyncType": "fullsync"},
                    "isLast": idx == len(req_arr) - 1,
                })
                await self.send_json(ws, resp)

        elif ns == "AliGenie.Microphone" and ev == "ListenStarted":
            ws.audio_buf = bytearray()
            ws.audio_active = True
            ws.audio_done = False
            ws.audio_wakeup = obj.get("wakeupId") or obj.get("logId") or ""
            ws.listen_request_id = obj.get("requestId") or ""
            ws.listen_log_id = obj.get("logId") or ""
            ws.listen_started_at = time.time()
            ws.listen_confidence = 0.0
            ws.wakeup_audio_bytes = 0
            try:
                sc = obj["payload"]["speechContexts"]
                ws.listen_confidence = float(sc.get("confidence") or 0.0)
                ws.wakeup_audio_bytes = int(sc["asr"]["wakeupWordAudioLength"])
            except Exception:
                pass

        elif ns == "AliGenie.Microphone" and ev == "Inactive":
            if ws.audio_active and len(ws.audio_buf) > 0:
                buf = bytes(ws.audio_buf)
                skip_bytes = ws.wakeup_audio_bytes
                req_id = ws.listen_request_id or obj.get("requestId") or ""
                log_id = ws.listen_log_id or obj.get("logId") or ""
                ws.audio_active = False
                ws.audio_buf = bytearray()
                now = time.time()
                if (
                    self._last_query_uuid
                    and self._last_query_uuid != ws.uuid
                    and (now - self._last_query_ts) < self.cfg.gateway.dedup_window_sec
                ):
                    print(f"[NEARBY] dedup suppressed duplicate query dev={ws.biz_group}", flush=True)

                    async def _silent_close():
                        await self.send_listen_result(ws, req_id, log_id, "")
                        await self.send_speak_header(ws, req_id, log_id, text="", is_last=True)
                        await self.send_tts_complete(ws, generate_short_silence_mp3())

                    asyncio.create_task(_silent_close())
                    return
                self._last_query_ts = now
                self._last_query_uuid = ws.uuid or ""
                if ws.query_task and not ws.query_task.done():
                    ws.query_task.cancel()
                ws.query_task = asyncio.create_task(
                    self.handle_audio_query(ws, buf, skip_bytes, req_id, log_id)
                )
            else:
                ws.audio_active = False

        elif ns == "AliGenie.Text" and ev == "Recognize":
            text = (obj.get("payload") or {}).get("inputText", "")
            if text:
                asyncio.create_task(self.handle_text_query(ws, text, obj.get("requestId") or ""))

        elif ns == "AliGenie.Account" and ev in ("GuestDeviceActivate", "MemberDeviceActivate"):
            resp = {
                "commandDomain": "AliGenie.Account",
                "commandName": "GuestDeviceActivateResp" if ev == "GuestDeviceActivate" else "MemberDeviceActivateResp",
                "payload": {
                    "data": {
                        "uuid": obj.get("payload", {}).get("uuid", ws.uuid or "local-device"),
                        "accessToken": "local-token",
                    }
                },
            }
            await self.send_json(ws, resp)

        elif ns == "AliGenie.Speaker" and ev == "VolumeChanged":
            v = (obj.get("payload") or {}).get("volume")
            if isinstance(v, int) and ws.uuid:
                self.device_volume[ws.uuid] = max(0, min(100, v))

    async def open_upstream(self, ws: WSStream, path: str | None):
        if not self.cfg.gateway.cloud_relay or not path:
            return
        try:
            upstream = await websockets.connect(
                "wss://g-aicloud.alibaba.com" + path,
                ssl=ssl.create_default_context(),
                max_size=10_000_000,
                ping_interval=None,
            )
            ws.upstream = upstream

            async def pump():
                try:
                    async for msg in upstream:
                        if not ws.open:
                            break
                        if isinstance(msg, str):
                            b = msg.encode("utf-8")
                            async with ws.send_lock:
                                self.log_frame("S>", 1, b)
                                await ws.send_frame(1, b, fin=True)
                        else:
                            async with ws.send_lock:
                                self.log_frame("S>", 2, msg)
                                await ws.send_frame(2, msg, fin=True)
                except Exception as e:
                    print(f"[UP ERR] {type(e).__name__}: {e}", flush=True)
                finally:
                    ws.open = False

            ws.upstream_task = asyncio.create_task(pump())
        except Exception as e:
            print(f"[UP CONNECT ERR] {type(e).__name__}: {e}", flush=True)

    async def _h2_connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        config = H2Configuration(client_side=False, header_encoding="utf-8")
        conn = H2Connection(config=config)
        conn.initiate_connection()
        writer.write(conn.data_to_send())
        await writer.drain()
        ws_streams: dict[int, WSStream] = {}

        def make_sender(sid: int):
            async def send_raw(data: bytes):
                conn.send_data(sid, data)
                writer.write(conn.data_to_send())
                await writer.drain()
            return send_raw

        try:
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                for ev in conn.receive_data(data):
                    if isinstance(ev, RequestReceived):
                        headers = dict(ev.headers)
                        if headers.get(":method") == "CONNECT" and headers.get(":protocol") == "websocket":
                            conn.send_headers(ev.stream_id, [(":status", "200")])
                            path = headers.get(":path", "")
                            m = re.search(r"/ws/[^/]+/([^?]+)\?.*?uuid=([^&]+)", path)
                            ws = WSStream(ev.stream_id, writer, m.group(2) if m else None, m.group(1) if m else None)
                            ws.path = path
                            ws.send_raw = make_sender(ev.stream_id)
                            ws_streams[ev.stream_id] = ws
                            self.clients.append(ws)
                            asyncio.create_task(self.open_upstream(ws, path))
                        else:
                            conn.send_headers(ev.stream_id, [(":status", "200"), ("content-type", "application/json")])
                            conn.send_data(ev.stream_id, b"{}", end_stream=True)
                        writer.write(conn.data_to_send())
                        await writer.drain()
                    elif isinstance(ev, DataReceived):
                        ws = ws_streams.get(ev.stream_id)
                        if ws:
                            for fin, opcode, payload in ws.feed(ev.data):
                                await self.handle_ws(ws, fin, opcode, payload)
                            conn.acknowledge_received_data(ev.flow_controlled_length, ev.stream_id)
                            writer.write(conn.data_to_send())
                            await writer.drain()
                    elif isinstance(ev, (StreamEnded, StreamReset)):
                        ws = ws_streams.pop(ev.stream_id, None)
                        if ws:
                            self._remove_client(ws)
                writer.write(conn.data_to_send())
                await writer.drain()
        except Exception as e:
            print(f"[H2 ERR] {type(e).__name__}: {e}", flush=True)
        finally:
            for ws in list(ws_streams.values()):
                self._remove_client(ws)
            try:
                writer.close()
            except Exception:
                pass

    async def _http1_connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            buf = await reader.readuntil(b"\r\n\r\n")
        except Exception:
            writer.close()
            return
        req_line = buf.split(b"\r\n", 1)[0].decode(errors="replace")
        m = re.search(r"/ws/[^/]+/([^?]+)\?.*?uuid=([^&]+)", req_line)
        req_uuid = m.group(2) if m else None
        req_biz = m.group(1) if m else None
        if b"upgrade: websocket" in buf.lower() or b"upgrade:websocket" in buf.lower():
            key = None
            for line in buf.split(b"\r\n"):
                if line.lower().startswith(b"sec-websocket-key:"):
                    key = line.split(b":", 1)[1].strip()
            if not key:
                writer.close()
                return
            accept = base64.b64encode(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest()).decode()
            writer.write(
                b"HTTP/1.1 101 Switching Protocols\r\n"
                b"Upgrade: websocket\r\n"
                b"Connection: Upgrade\r\n"
                b"Sec-WebSocket-Accept: " + accept.encode() + b"\r\n\r\n"
            )
            await writer.drain()

            async def send_raw(data: bytes):
                writer.write(data)
                await writer.drain()

            path = req_line.split(" ")[1] if len(req_line.split(" ")) >= 2 else None
            ws = WSStream(None, writer, req_uuid, req_biz)
            ws.path = path
            ws.send_raw = send_raw
            self.clients.append(ws)
            await self.open_upstream(ws, path)
            try:
                while ws.open:
                    data = await reader.read(65536)
                    if not data:
                        break
                    for fin, opcode, payload in ws.feed(data):
                        await self.handle_ws(ws, fin, opcode, payload)
            except Exception as e:
                print(f"[H1 WS ERR] {type(e).__name__}: {e}", flush=True)
            finally:
                if ws.upstream:
                    try:
                        await ws.upstream.close()
                    except Exception:
                        pass
                self._remove_client(ws)
                try:
                    writer.close()
                except Exception:
                    pass
        else:
            writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            writer.close()

    async def _dispatch(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        sslobj = writer.get_extra_info("ssl_object")
        alpn = sslobj.selected_alpn_protocol() if sslobj else None
        if alpn == "h2":
            await self._h2_connection(reader, writer)
        else:
            await self._http1_connection(reader, writer)

    async def _control_server(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            req = await reader.readuntil(b"\r\n\r\n")
        except Exception:
            writer.close()
            return
        headers, _, rest = req.partition(b"\r\n\r\n")
        lines = headers.split(b"\r\n")
        _, path, _ = lines[0].split(b" ", 2)
        clen = 0
        for line in lines[1:]:
            if line.lower().startswith(b"content-length:"):
                clen = int(line.split(b":", 1)[1].strip())
        body = rest
        while len(body) < clen:
            chunk = await reader.read(clen - len(body))
            if not chunk:
                break
            body += chunk

        target_uuid = None
        target_biz = None
        if b"?" in path:
            base, q = path.split(b"?", 1)
            for kv in q.split(b"&"):
                if kv.startswith(b"uuid="):
                    target_uuid = kv[5:].decode()
                if kv.startswith(b"bizGroup="):
                    target_biz = kv[9:].decode()
            path = base

        def matching():
            return [
                ws for ws in list(self.clients)
                if ws.open
                and (not target_uuid or ws.uuid == target_uuid)
                and (not target_biz or ws.biz_group == target_biz)
            ]

        def http_json(obj: dict) -> bytes:
            resp = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            return (
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                + str(len(resp)).encode()
                + b"\r\n\r\n"
                + resp
            )

        if path == b"/send":
            try:
                obj = json.loads(body.decode("utf-8"))
            except Exception:
                writer.write(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
                await writer.drain()
                writer.close()
                return
            n = 0
            for ws in matching():
                await self.send_json(ws, obj)
                n += 1
            writer.write(http_json({"sent": n}))
        elif path == b"/tts":
            n = 0
            for ws in matching():
                await self.send_speak_header(ws, uuid.uuid4().hex[:32], "", is_last=True)
                await self.send_tts_complete(ws, body)
                n += 1
            writer.write(http_json({"tts": n, "bytes": len(body)}))
        elif path == b"/ping":
            n = 0
            for ws in matching():
                async with ws.send_lock:
                    await ws.send_frame(9, b"ping", fin=True)
                n += 1
            writer.write(http_json({"pinged": n}))
        elif path == b"/status":
            writer.write(
                http_json({
                    "clients": [
                        {"uuid": ws.uuid, "bizGroup": ws.biz_group, "volume": self.device_volume.get(ws.uuid or "")}
                        for ws in list(self.clients)
                        if ws.open
                    ]
                })
            )
        else:
            writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()
        writer.close()

    async def serve(self):
        cert = Path(self.cfg.gateway.tls_cert)
        key = Path(self.cfg.gateway.tls_key)
        if not cert.exists() or not key.exists():
            raise FileNotFoundError(
                f"TLS certificate/key not found ({cert}, {key}). "
                "See docs/ROUTER_SETUP.md to configure your TLS certificate chain."
            )
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(cert), str(key))
        ctx.set_alpn_protocols(["h2", "http/1.1"])
        srv = await asyncio.start_server(self._dispatch, self.cfg.gateway.host, self.cfg.gateway.port, ssl=ctx)
        ctl = await asyncio.start_server(
            self._control_server, self.cfg.gateway.control_host, self.cfg.gateway.control_port
        )
        print(
            f"genie-gateway listening on {self.cfg.gateway.host}:{self.cfg.gateway.port}, "
            f"control API on {self.cfg.gateway.control_host}:{self.cfg.gateway.control_port}",
            flush=True,
        )
        async with srv, ctl:
            await asyncio.gather(srv.serve_forever(), ctl.serve_forever())
