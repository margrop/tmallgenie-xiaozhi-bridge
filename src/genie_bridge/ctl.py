"""CLI control client for genie-gateway (genie-ctl)."""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.parse
import urllib.request
import uuid

BASE = os.environ.get("GENIE_CONTROL_URL", "http://127.0.0.1:8081")


def _req(path: str, data=None, raw: bool = False) -> str:
    if data is None:
        r = urllib.request.Request(BASE + path)
    elif raw:
        r = urllib.request.Request(BASE + path, data=data, method="POST")
    else:
        if not isinstance(data, (bytes, bytearray)):
            data = json.dumps(data, ensure_ascii=False).encode("utf-8")
        r = urllib.request.Request(BASE + path, data=data, method="POST")
    with urllib.request.urlopen(r, timeout=10) as resp:
        return resp.read().decode("utf-8")


def _biz_group_for(uuid_: str) -> str:
    try:
        st = json.loads(_req("/status"))
        for c in st.get("clients", []):
            if c.get("uuid") == uuid_:
                return c.get("bizGroup") or "X1"
    except Exception:
        pass
    return "X1"


def send_directive(uuid_: str, domain: str, name: str, payload: dict) -> str:
    obj = {
        "version": "3.0",
        "bizType": "AILABS",
        "bizGroup": _biz_group_for(uuid_),
        "commandType": "directive",
        "commandDomain": domain,
        "commandName": name,
        "commandId": uuid.uuid4().hex[:32],
        "payload": payload,
        "requestId": uuid.uuid4().hex[:32],
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "isLast": True,
    }
    return _req("/send?" + urllib.parse.urlencode({"uuid": uuid_}), obj)


def main():
    usage = (
        "Usage:\n"
        "  genie-ctl status\n"
        "  genie-ctl volume <uuid> <0-100>\n"
        "  genie-ctl play <uuid> <http_mp3_url> [title]\n"
        "  genie-ctl pause|resume|stop|standby <uuid>\n"
        "  genie-ctl tts <uuid> <mp3_file>\n"
        "  genie-ctl send <uuid> '<json>'\n"
    )
    if len(sys.argv) < 2:
        print(usage)
        sys.exit(1)
    cmd = sys.argv[1]
    if cmd == "status":
        print(_req("/status"))
    elif cmd == "volume":
        print(send_directive(sys.argv[2], "AliGenie.System.Control", "Volume", {"volumeValue": int(sys.argv[3])}))
    elif cmd == "play":
        title = sys.argv[4] if len(sys.argv) > 4 else "audio"
        print(
            send_directive(
                sys.argv[2],
                "AliGenie.Audio",
                "Play",
                {
                    "audioUrl": sys.argv[3],
                    "audioId": uuid.uuid4().hex[:12],
                    "audioName": title,
                    "audioType": "music",
                    "audioSource": "local",
                    "audioAlbum": title,
                    "audioAnchor": "",
                    "audioExt": "",
                },
            )
        )
    elif cmd in ("pause", "resume", "stop", "standby"):
        mapping = {"pause": "Pause", "resume": "Resume", "stop": "Exit", "standby": "Standby"}
        print(send_directive(sys.argv[2], "AliGenie.System.Control", mapping[cmd], {}))
    elif cmd == "tts":
        with open(sys.argv[3], "rb") as f:
            mp3 = f.read()
        print(_req("/tts?" + urllib.parse.urlencode({"uuid": sys.argv[2]}), mp3, raw=True))
    elif cmd == "send":
        obj = json.loads(sys.argv[3])
        print(_req("/send?" + urllib.parse.urlencode({"uuid": sys.argv[2]}), obj))
    else:
        print(usage)
        sys.exit(1)


if __name__ == "__main__":
    main()
