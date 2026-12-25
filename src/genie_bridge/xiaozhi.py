"""Async WebSocket client for XiaoZhiServer with per-sentence streaming callbacks."""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Awaitable, Callable

import websockets

from genie_bridge.audio import transcode_ogg_to_opus_packets
from genie_bridge.config import XiaoZhiConfig


class XiaoZhiClient:
    def __init__(self, device_id: str, cfg: XiaoZhiConfig | None = None):
        self.device_id = device_id or "tmall-genie"
        self.cfg = cfg or XiaoZhiConfig()
        self.ws = None

    async def connect(self):
        headers = {
            "device-id": self.device_id,
            "client-id": str(uuid.uuid4()),
            "protocol-version": "1",
        }
        uri = f"ws://{self.cfg.host}:{self.cfg.port}{self.cfg.path}"
        self.ws = await websockets.connect(uri, additional_headers=headers, max_size=10_000_000)
        hello = {
            "type": "hello",
            "version": 1,
            "transport": "websocket",
            "audio_params": {"format": "opus", "sample_rate": 16000, "channels": 1, "frame_duration": 60},
        }
        await self.ws.send(json.dumps(hello))
        deadline = time.time() + 5.0
        while time.time() < deadline:
            try:
                msg = await asyncio.wait_for(self.ws.recv(), max(0.1, deadline - time.time()))
            except asyncio.TimeoutError:
                break
            if isinstance(msg, str):
                try:
                    obj = json.loads(msg)
                except json.JSONDecodeError:
                    continue
                if obj.get("type") == "hello":
                    return

    async def close(self):
        if self.ws is not None:
            try:
                await self.ws.close()
            except Exception:
                pass
            self.ws = None

    async def _collect_response(
        self,
        stop_predicate: Callable[[str], bool] | None = None,
        on_stt: Callable[[str], Awaitable[None]] | None = None,
        on_sentence_packets: Callable[[list[bytes], str], Awaitable[None]] | None = None,
    ) -> dict:
        stt = ""
        texts: list[str] = []
        all_packets: list[bytes] = []
        cur_packets: list[bytes] = []
        cur_text = ""

        now = time.time()
        deadline = now + self.cfg.total_timeout
        stt_deadline = now + self.cfg.stt_timeout
        last_activity = now

        async def flush_sentence():
            nonlocal cur_packets, cur_text
            if cur_packets and on_sentence_packets is not None:
                batch = cur_packets
                seg = cur_text
                cur_packets = []
                cur_text = ""
                await on_sentence_packets(batch, seg)
            else:
                cur_packets = []
                cur_text = ""

        while time.time() < deadline:
            now = time.time()
            if not stt and now >= stt_deadline:
                break
            if stt and (now - last_activity) >= self.cfg.idle_timeout:
                break
            wait_cap = (
                (stt_deadline - now)
                if not stt
                else min(deadline - now, self.cfg.idle_timeout - (now - last_activity))
            )
            try:
                msg = await asyncio.wait_for(self.ws.recv(), max(0.05, wait_cap))
            except (asyncio.TimeoutError, Exception):
                break
            last_activity = time.time()

            if isinstance(msg, str):
                try:
                    obj = json.loads(msg)
                except json.JSONDecodeError:
                    continue
                mtype = obj.get("type")
                if mtype == "stt":
                    text = obj.get("text", "")
                    if not stt:
                        stt = text
                        if on_stt is not None:
                            await on_stt(stt)
                        if stop_predicate and stop_predicate(stt):
                            return {"stt": stt, "text": "", "packets": [], "early": True}
                elif mtype == "tts":
                    state = obj.get("state")
                    if state == "sentence_start":
                        if cur_packets:
                            await flush_sentence()
                        seg = obj.get("text") or ""
                        if seg:
                            texts.append(seg)
                            cur_text = seg
                    elif state == "sentence_end":
                        if cur_packets:
                            await flush_sentence()
                    elif state == "stop":
                        if cur_packets:
                            await flush_sentence()
                        break
            else:
                all_packets.append(msg)
                if on_sentence_packets is not None:
                    cur_packets.append(msg)

        if cur_packets:
            await flush_sentence()
        return {"stt": stt, "text": "".join(texts), "packets": all_packets}

    async def query_text(
        self,
        text: str,
        on_sentence_packets: Callable[[list[bytes], str], Awaitable[None]] | None = None,
    ) -> dict:
        await self.connect()
        try:
            await self.ws.send(json.dumps({"type": "listen", "state": "detect", "text": text}, ensure_ascii=False))
            return await self._collect_response(on_sentence_packets=on_sentence_packets)
        finally:
            await self.close()

    async def query_audio(
        self,
        ogg_bytes: bytes,
        skip_bytes: int = 0,
        stop_predicate: Callable[[str], bool] | None = None,
        on_stt: Callable[[str], Awaitable[None]] | None = None,
        on_sentence_packets: Callable[[list[bytes], str], Awaitable[None]] | None = None,
    ) -> dict:
        packets = await asyncio.to_thread(
            transcode_ogg_to_opus_packets,
            ogg_bytes,
            16000,
            skip_bytes,
            self.cfg.prompt_skip_seconds,
            self.cfg.prompt_skip_min_remaining,
        )
        if not packets:
            return {"stt": "", "text": "", "packets": []}
        await self.connect()
        try:
            await self.ws.send(json.dumps({"type": "listen", "state": "start", "mode": "manual"}))
            for p in packets:
                await self.ws.send(p)
            await asyncio.sleep(0.05)
            await self.ws.send(json.dumps({"type": "listen", "state": "stop"}))
            return await self._collect_response(
                stop_predicate=stop_predicate,
                on_stt=on_stt,
                on_sentence_packets=on_sentence_packets,
            )
        finally:
            await self.close()
