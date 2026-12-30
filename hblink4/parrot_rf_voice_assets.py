"""Separate RF-only PCM vocabulary and pre-encoded fallback.

The browser continues loading parrot_voice_assets.tar.gz unchanged.
RF input already includes 30 dB of pre-encoder attenuation.
"""
from __future__ import annotations

import hashlib
import json
import tarfile
from pathlib import Path

from .parrot_voice_assets import OPENDMR_COMMIT, _EXPECTED_NAMES, _load_assets
from .parrot_ambe import repair_legacy_opendmr_parameter_packing, validate_canonical_frame

_ARCHIVE = Path(__file__).with_name("parrot_rf_voice_assets.tar.gz")


def load_rf_assets(path=None):
    """Return (PCM, canonical AMBE fallback); reject invalid present archives."""
    path = _ARCHIVE if path is None else Path(path)
    if not path.is_file():
        return {}, {}
    pcm, ambe = {}, {}
    with tarfile.open(path, "r:gz") as tar:
        manifest = json.load(tar.extractfile("manifest.json"))
        if (manifest.get("format") != "rf-pcm-and-ambe-plus-2-v1"
                or manifest.get("frame_bytes") != 9
                or manifest.get("frame_duration_ms") != 20
                or manifest.get("opendmr_commit") != OPENDMR_COMMIT
                or manifest.get("build", {}).get("input_attenuation_db") != 30
                or manifest.get("source_pcm") != {
                    "sample_rate_hz": 8000, "bits_per_sample": 16,
                    "channels": 1, "encoding": "signed little-endian"}
                or manifest.get("channel_coding", {}).get("b_block")
                != "golay23-right-aligned-before-prng"
                or manifest.get("voice_parameter_packing", {}).get("archive")
                != "legacy-opendmr-sequential-b-fields"):
            raise RuntimeError("Invalid RF PCM vocabulary format")
        entries = manifest["assets"]
        if set(entries) != _EXPECTED_NAMES:
            raise RuntimeError("Incomplete RF vocabulary")
        expected = {"manifest.json"} | {f"pcm/{n}.pcm" for n in entries} | {f"ambe/{n}.ambe" for n in entries}
        members = tar.getmembers()
        if len(members) != len(expected) or {m.name for m in members} != expected or not all(m.isfile() for m in members):
            raise RuntimeError("Unexpected RF archive members")
        for name, entry in entries.items():
            ppath, apath = f"pcm/{name}.pcm", f"ambe/{name}.ambe"
            if entry["pcm_file"] != ppath or entry["file"] != apath:
                raise RuntimeError(f"Invalid RF vocabulary path: {name}")
            frames = entry["frames"]
            if type(frames) is not int or not 0 < frames <= 1000:
                raise RuntimeError(f"Invalid RF frame count: {name}")
            def read_checked(member, length, digest):
                if tar.getmember(member).size != length:
                    raise RuntimeError(f"RF vocabulary size mismatch: {member}")
                raw = tar.extractfile(member).read()
                if len(raw) != length or hashlib.sha256(raw).hexdigest() != digest:
                    raise RuntimeError(f"RF vocabulary checksum mismatch: {member}")
                return raw
            if entry["pcm_bytes"] != frames * 320 or entry["bytes"] != frames * 9:
                raise RuntimeError(f"RF vocabulary frame alignment mismatch: {name}")
            pcm[name] = read_checked(ppath, frames * 320, entry["pcm_sha256"])
            raw = read_checked(apath, frames * 9, entry["sha256"])
            corrected = []
            for offset in range(0, len(raw), 9):
                frame = repair_legacy_opendmr_parameter_packing(raw[offset:offset+9])
                validate_canonical_frame(frame)
                # Fallback uses canonical silence for gated PCM too.
                pcm_offset = offset // 9 * 320
                if not any(pcm[name][pcm_offset:pcm_offset+320]):
                    frame = bytes.fromhex("f002920e0b20000000")
                corrected.append(frame)
            ambe[name] = b"".join(corrected)
    return pcm, ambe


_LEGACY_RF_ARCHIVE = Path(__file__).with_name("parrot_rf_legacy_assets.tar.gz")
_LEGACY_RF_SHA256 = "0b853269e9fbc148120f409ebded62fde9d6766694d2726b27fbb90dedda95b4"


def load_active_rf_assets():
    """Restore original RF speech directly, with the current lossless packing repair.

    No runtime PCM/AMBE conversion or gain is applied. The experimental PCM bank
    remains bundled for future offline investigation, not live RF playback.
    """
    if hashlib.sha256(_LEGACY_RF_ARCHIVE.read_bytes()).hexdigest() != _LEGACY_RF_SHA256:
        raise RuntimeError("Original RF voice archive checksum mismatch")
    assets, _ = _load_assets(_LEGACY_RF_ARCHIVE)
    return {}, assets
