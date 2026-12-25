"""Audio container & transcoding utilities (Ogg/Speex <-> Opus <-> raw MP3)."""
from __future__ import annotations

import os
import struct
import subprocess
import tempfile
import uuid
from functools import lru_cache


def _ogg_crc_table() -> list[int]:
    table = []
    for i in range(256):
        r = i << 24
        for _ in range(8):
            r = ((r << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if (r & 0x80000000) else ((r << 1) & 0xFFFFFFFF)
        table.append(r)
    return table


_CRC_TABLE = _ogg_crc_table()


def ogg_crc(data: bytes) -> int:
    crc = 0
    for b in data:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ _CRC_TABLE[((crc >> 24) & 0xFF) ^ b]
    return crc


def _lacing(length: int) -> list[int]:
    segs = [255] * (length // 255)
    segs.append(length % 255)
    return segs


def _ogg_page(header_type: int, granule: int, serial: int, seq: int, packets: list[bytes]) -> bytes:
    segs: list[int] = []
    body = bytearray()
    for p in packets:
        segs.extend(_lacing(len(p)))
        body.extend(p)
    header = bytearray()
    header += b"OggS"
    header.append(0)
    header.append(header_type)
    header += struct.pack("<q", granule)
    header += struct.pack("<I", serial)
    header += struct.pack("<I", seq)
    header += struct.pack("<I", 0)
    header.append(len(segs))
    header += bytes(segs)
    page = bytes(header) + bytes(body)
    crc = ogg_crc(page)
    return page[:22] + struct.pack("<I", crc) + page[26:]


def build_ogg_opus_bytes(packets: list[bytes], sample_rate: int = 16000, channels: int = 1) -> bytes:
    serial = uuid.uuid4().int & 0xFFFFFFFF
    opus_head = (
        b"OpusHead"
        + bytes([1, channels])
        + struct.pack("<H", 0)
        + struct.pack("<I", sample_rate)
        + struct.pack("<h", 0)
        + bytes([0])
    )
    vendor = b"genie-bridge"
    opus_tags = b"OpusTags" + struct.pack("<I", len(vendor)) + vendor + struct.pack("<I", 0)
    pages = [
        _ogg_page(0x02, 0, serial, 0, [opus_head]),
        _ogg_page(0x00, 0, serial, 1, [opus_tags]),
    ]
    granule = 0
    seq = 2
    for i, p in enumerate(packets):
        granule += 2880  # 60 ms at 48 kHz granule clock
        htype = 0x04 if i == len(packets) - 1 else 0x00
        pages.append(_ogg_page(htype, granule, serial, seq, [p]))
        seq += 1
    return b"".join(pages)


def parse_ogg_packets(data: bytes) -> list[bytes]:
    off = 0
    packets: list[bytes] = []
    cur = bytearray()
    while off + 27 <= len(data):
        if data[off:off + 4] != b"OggS":
            break
        nseg = data[off + 26]
        if off + 27 + nseg > len(data):
            break
        segs = data[off + 27:off + 27 + nseg]
        body_off = off + 27 + nseg
        body_len = sum(segs)
        body = data[body_off:body_off + body_len]
        pos = 0
        for seg_len in segs:
            cur += body[pos:pos + seg_len]
            pos += seg_len
            if seg_len < 255:
                packets.append(bytes(cur))
                cur = bytearray()
        off = body_off + body_len
    return packets


def wakeup_skip_seconds(ogg_bytes: bytes, skip_bytes: int) -> float:
    """Convert AliGenie wakeupWordAudioLength (compressed Speex bytes) to seconds."""
    if not skip_bytes or skip_bytes <= 0:
        return 0.0
    packets = parse_ogg_packets(ogg_bytes)
    audio_packets = [p for p in packets if not p.startswith((b"Speex", b"Encoded", b"OpusHead", b"OpusTags"))]
    if not audio_packets:
        return 0.0
    cum = 0
    skipped = 0
    for p in audio_packets:
        cum += len(p)
        skipped += 1
        if cum >= skip_bytes:
            break
    return skipped * 0.02  # 320 samples @ 16 kHz = 20 ms/frame


def compute_adaptive_skip_seconds(
    ogg_bytes: bytes,
    skip_bytes: int,
    prompt_skip_seconds: float = 0.8,
    min_remaining_for_prompt: float = 2.8,
) -> float:
    """Compute how many seconds to skip from the start of uplink Ogg/Speex audio."""
    packets = parse_ogg_packets(ogg_bytes)
    audio_packets = [p for p in packets if not p.startswith((b"Speex", b"Encoded", b"OpusHead", b"OpusTags"))]
    total_dur = len(audio_packets) * 0.02
    skip_sec = wakeup_skip_seconds(ogg_bytes, skip_bytes)
    if skip_bytes and skip_bytes > 0 and prompt_skip_seconds > 0:
        if (total_dur - skip_sec) >= min_remaining_for_prompt:
            skip_sec += prompt_skip_seconds
    if total_dur > 1.5 and skip_sec > total_dur - 1.2:
        skip_sec = max(0.0, total_dur - 1.5)
    return skip_sec


def has_speech_after_skip(tmp_in: str, skip_seconds: float, sample_rate: int = 16000) -> bool:
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    if skip_seconds > 0:
        cmd += ["-ss", f"{skip_seconds:.3f}"]
    cmd += ["-i", tmp_in, "-ar", str(sample_rate), "-ac", "1", "-f", "s16le", "-"]
    try:
        proc = subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except subprocess.CalledProcessError:
        return True
    raw = proc.stdout
    if len(raw) < 2:
        return False
    samples = struct.unpack("<%dh" % (len(raw) // 2), raw[:len(raw) // 2 * 2])
    step = int(sample_rate * 0.02)
    speech_frames = 0
    for i in range(0, len(samples), step):
        seg = samples[i:i + step]
        if not seg:
            continue
        rms = (sum(x * x for x in seg) / len(seg)) ** 0.5
        if rms > 150:
            speech_frames += 1
    return speech_frames * 0.02 >= 0.3


def transcode_ogg_to_opus_packets(
    ogg_bytes: bytes,
    sample_rate: int = 16000,
    skip_bytes: int = 0,
    prompt_skip_seconds: float = 0.8,
    min_remaining_for_prompt: float = 2.8,
) -> list[bytes]:
    """Transcode Ogg/Speex audio to 60ms 16kHz Opus packets (blocking; run in thread)."""
    if not ogg_bytes:
        return []
    skip_seconds = compute_adaptive_skip_seconds(
        ogg_bytes,
        skip_bytes=skip_bytes,
        prompt_skip_seconds=prompt_skip_seconds,
        min_remaining_for_prompt=min_remaining_for_prompt,
    )
    tmp_in = tempfile.NamedTemporaryFile(suffix=".ogg", delete=False)
    tmp_in.write(ogg_bytes)
    tmp_in.close()
    tmp_out = tempfile.NamedTemporaryFile(suffix=".opus", delete=False)
    tmp_out.close()
    try:
        if skip_seconds > 0 and not has_speech_after_skip(tmp_in.name, skip_seconds, sample_rate):
            return []
        cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
        if skip_seconds > 0:
            cmd += ["-ss", f"{skip_seconds:.3f}"]
        cmd += [
            "-i", tmp_in.name,
            "-ar", str(sample_rate), "-ac", "1",
            "-c:a", "libopus", "-b:a", "32k", "-frame_duration", "60",
            "-f", "opus", tmp_out.name,
        ]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        with open(tmp_out.name, "rb") as f:
            out_data = f.read()
        return [p for p in parse_ogg_packets(out_data) if not p.startswith((b"OpusHead", b"OpusTags"))]
    finally:
        for p in (tmp_in.name, tmp_out.name):
            try:
                os.unlink(p)
            except OSError:
                pass


def opus_packets_to_mp3_bytes(packets: list[bytes], sample_rate: int = 16000, bitrate: str = "64k") -> bytes:
    """Convert Opus packets directly into headerless raw MP3 frames in memory."""
    if not packets:
        return b""
    ogg_data = build_ogg_opus_bytes(packets, sample_rate=sample_rate)
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-f", "ogg", "-i", "pipe:0",
        "-ar", str(sample_rate), "-ac", "1",
        "-c:a", "libmp3lame", "-b:a", bitrate,
        "-write_xing", "0", "-id3v2_version", "0",
        "-f", "mp3", "pipe:1",
    ]
    proc = subprocess.run(cmd, input=ogg_data, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return proc.stdout


@lru_cache(maxsize=1)
def generate_short_silence_mp3(duration_sec: float = 0.25, sample_rate: int = 16000) -> bytes:
    """Generate a tiny headerless silent MP3 stream in memory (no static asset required)."""
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"anullsrc=r={sample_rate}:cl=mono",
        "-t", f"{duration_sec:.2f}",
        "-c:a", "libmp3lame", "-b:a", "64k",
        "-write_xing", "0", "-id3v2_version", "0",
        "-f", "mp3", "pipe:1",
    ]
    try:
        proc = subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return proc.stdout
    except Exception:
        return b""
