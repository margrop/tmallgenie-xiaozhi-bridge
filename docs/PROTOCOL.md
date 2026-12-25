# AliGenie v3.0 Gateway Protocol Notes

This document summarizes the wire-level AliGenie v3.0 WebSocket protocol observed on stock Tmall Genie speakers (firmware `2.16.0-S`, e.g. X1 and Fangtang C1).

## 1. Transport & Endpoint

- Cloud host: `g-aicloud.alibaba.com` (typical IP block `59.82.112.0/23`, port `443`)
- Transport: TLS + HTTP/1.1 WebSocket Upgrade (HTTP/2 Extended CONNECT also supported by `genie-gateway`)
- Path format:
  `/ws/AILABS/{bizGroup}?uuid={uuid}&requestId={rid}&timestamp={ts}&digest={digest}&cmdReturnType=single&version=3.0`

## 2. SynchronizeState vs. Voice Query (Critical Distinction)

### 2.1 Connection Bootstrap (`AliGenie.System / SynchronizeState`)

Upon WebSocket connect/reconnect, the device sends `AliGenie.System / SynchronizeState` with its hardware/volume/network context and a `requestId`. The server responds with the **same `requestId`**:

1. `AliGenie.Network / NetworkConfig` (`isLast: false`)
2. `AliGenie.Light / Adjust` (`isLast: false`, `payload: {"lightStyle": "normal_connect"}`)
3. (Optional on cold boot) `AliGenie.Speaker / Speak` (`isLast: false`, `attachmentCount: 1`) + binary MP3 greeting
4. `AliGenie.System / Setting` (`isLast: true`, full `deviceSetting` payload including `connection.reconnectDelayInSeconds`)

### 2.2 Voice Query (`ListenStarted` -> Binary Ogg/Speex -> `Inactive`)

When woken up, the device sends:

1. `AliGenie.Microphone / Active`
2. `AliGenie.Microphone / ListenStarted` (`requestId = <LISTEN_RID>`, `logId = <LOG_ID>`, `attachmentCount = 1`, `payload.speechContexts.asr.wakeupWordAudioLength`)
3. Binary uplink frames (RFC 6455 fragmented message):
   - `op=2, FIN=0`: 2-byte ASCII start marker `"01"` (`30 31`)
   - `op=0, FIN=0`: one complete Ogg page per frame (Speex NB, 16 kHz, mono, 320-sample / 20 ms frames, ~70 bytes/packet)
   - `op=0, FIN=1`: trailing `UpdateContext` JSON (`binaryExtensions: "EOF_ACTION"`, **not** Ogg audio)
4. `AliGenie.Microphone / Inactive` (has its own `requestId`, which must **not** be used for the query response)

The server responds using **`requestId = <LISTEN_RID>`** (from `ListenStarted`):

1. Final ASR result — `AliGenie.Text / ListenResult`:
   ```json
   {
     "commandType": "response",
     "commandDomain": "AliGenie.Text",
     "commandName": "ListenResult",
     "requestId": "<LISTEN_RID>",
     "asrLogId": "<LOG_ID>",
     "isLast": false,
     "attachmentCount": 0,
     "payload": {
       "isLast": true,
       "outputText": "<asr_text>",
       "recordId": "<LOG_ID>",
       "isValid": false
     }
   }
   ```
2. TTS response header — `AliGenie.Speaker / Speak` (**`isLast: true`**):
   ```json
   {
     "commandType": "response",
     "commandDomain": "AliGenie.Speaker",
     "commandName": "Speak",
     "requestId": "<LISTEN_RID>",
     "asrLogId": "<LOG_ID>",
     "sessionId": "<uuid4>",
     "isLast": true,
     "attachmentCount": 1,
     "payload": {
       "needVoice": true,
       "expectSpeech": false,
       "format": "mp3",
       "needLight": true,
       "text": "<reply_text>",
       "type": "stream"
     }
   }
   ```
3. Downlink binary MP3 stream (RFC 6455 fragmented message):
   - `op=2, FIN=0`: 2-byte marker `"01"` (`30 31`)
   - `op=0, FIN=0`: arbitrary chunks (e.g. 2048 B) of headerless raw MP3 frames (`-write_xing 0 -id3v2_version 0`)
   - `op=0, FIN=1`: empty payload (`0` bytes) to terminate stream

> Using the wrong `requestId` (e.g. `SynchronizeState` or `Inactive`) or setting `Speak.isLast = false` leaves the firmware ASR timer running, causing the speaker to play its local timeout fallback prompt after TTS playback finishes.

## 3. Multi-Device `NearbyWakeUp` Arbitration

- Server pushes `AliGenie.NearbyWakeUp / UpdateDeviceList` (`commandType: "push"`, `isLast: true`) listing all online peers in the same `groupID` (`type: "server"` for one peer, `"client"` for others).
- On wakeup, peers send `AliGenie.NearbyWakeUp / WakeUpEnergy` with `payload.value` and `payload.snr_score_enh`.
- Server arbitrates within a short window (e.g. 150 ms) and replies `AliGenie.NearbyWakeUp / Judge` (`requestId = WakeUpEnergy.requestId`, `payload: {"wakeup": true|false}`).

## 4. Verified Server Directives

| Domain / Command | Payload | Observed Behavior |
|---|---|---|
| `AliGenie.System.Control` / `Volume` | `{"volumeValue": 0..100}` | Changes speaker volume, emits `VolumeChanged` |
| `AliGenie.Audio` / `Play` | `{"audioUrl": "http://...", ...}` | Fetches HTTP MP3, emits `PlaybackStarted` / `PlaybackFinished` |
| `AliGenie.System.Control` / `Pause` | `{}` | Pauses playback, emits `PlaybackPaused` |
| `AliGenie.System.Control` / `Resume` | `{}` | Resumes playback, emits `PlaybackStarted` |
| `AliGenie.System.Control` / `Exit` | `{}` | Stops playback, emits `PlaybackStopped` |
| `AliGenie.Speaker` / `Speak` (response) | `{"type":"stream","format":"mp3",...}` + binary | Streams MP3 TTS cleanly |
