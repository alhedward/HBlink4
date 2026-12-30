import struct

from hblink4 import parrot_voice as voice
from hblink4.parrot_rf_voice_assets import load_rf_assets


def test_missing_rf_archive_is_compatible_with_legacy_bank(tmp_path):
    assert load_rf_assets(tmp_path / "missing.tar.gz") == ({}, {})


def test_single_pass_uses_only_encoder_and_applies_gain(monkeypatch):
    calls = []
    canonical = bytes.fromhex("f002920e0b20000000")

    class EncoderSpy:
        def reset_encoder(self):
            calls.append("reset")

        def encode(self, pcm):
            calls.append(struct.unpack("<160h", pcm)[0])
            return canonical

        def close(self):
            calls.append("close")

        def decode(self, *_):
            raise AssertionError("RF path must never decode AMBE")

    monkeypatch.setattr(voice, "OpenDMRParrotCodec", EncoderSpy)
    pcm = struct.pack("<160h", *([1000] * 160))
    frames = voice._pcm_encode_frames(["one", "two"], {"one": pcm, "two": pcm * 2}, 6)
    assert calls == ["reset", 501, "reset", 501, 501, "close"]
    assert len(frames) == 15
    assert frames[6:9] == [voice._interleave_ambe_frame(canonical)] * 3


def test_encoder_unavailable_uses_direct_ambe_fallback(monkeypatch):
    canonical = bytes.fromhex("f002920e0b20000000")
    tokens = voice.telemetry_tokens({}, 1)
    assets = {token: canonical for token in tokens}
    pcm_assets = {token: b"\x00" * 320 for token in tokens}

    def unavailable():
        raise voice.ParrotCodecUnavailable("test")

    monkeypatch.setattr(voice, "OpenDMRParrotCodec", unavailable)
    args = dict(rf_quality={}, slot=1, dst_id=(9990).to_bytes(3, "big"),
                repeater_id=(5050001).to_bytes(4, "big"), colour_code=1,
                source_id=(9990).to_bytes(3, "big"), assets=assets,
                stream_id=b"\x12\x34\x56\x78")
    assert voice.build_telemetry_packets(**args, pcm_assets=pcm_assets) == voice.build_telemetry_packets(**args)


def test_rf_silent_frames_bypass_encoder_and_resume_cleanly(monkeypatch):
    calls = []
    canonical = bytes.fromhex("f002920e0b20000000")

    class EncoderSpy:
        def reset_encoder(self):
            calls.append("reset")
        def encode(self, pcm):
            assert any(pcm)
            calls.append("encode")
            return canonical
        def close(self):
            calls.append("close")

    monkeypatch.setattr(voice, "OpenDMRParrotCodec", EncoderSpy)
    speech = struct.pack("<160h", *([1000] * 160))
    frames = voice._pcm_encode_frames(["one"], {"one": speech + bytes(320) + speech}, 0)
    assert calls == ["reset", "encode", "reset", "encode", "close"]
    assert frames[7] == voice._SILENCE_AMBE_FRAMES[7 % 3]
    assert len(frames) == 15


def test_release_rf_archive_is_complete_and_pinned():
    import hashlib
    import json
    import tarfile
    from pathlib import Path
    from hblink4.parrot_voice_assets import AMBE_ASSETS
    archive = Path(__file__).resolve().parents[1] / "hblink4/parrot_rf_voice_assets.tar.gz"
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == (
        "5895f1485fe2a29f6f34313556fd24e9d7f1afe41a36cc90cb2398528f74862f"
    )
    pcm, ambe = load_rf_assets(archive)
    assert set(pcm) == set(ambe) == set(AMBE_ASSETS)
    assert len(pcm) == 210
    assert sum(len(v) // 320 for v in pcm.values()) == 11553
    assert sum(not any(v[i:i+320]) for v in pcm.values()
               for i in range(0, len(v), 320)) == 536
    with tarfile.open(archive) as tar:
        manifest = json.load(tar.extractfile("manifest.json"))
    assert manifest["build"]["filter"] == "highpass=f=250,lowpass=f=2800"
    assert manifest["build"]["rf_cleanup"] == {
        "fade_ms": 10, "gate_context_ms": 60, "gate_rms": 104,
        "silence": "canonical-dmr-silence-for-zero-pcm",
    }
    assert manifest["build"]["baseline_sha256"] == (
        "4228e17a9be82e9e6d08484e39eb172c728860116cda029d3ca0aacf906eb136"
    )
    canonical = bytes.fromhex("f002920e0b20000000")
    for name, data in pcm.items():
        for offset in range(0, len(data), 320):
            if not any(data[offset:offset+320]):
                i = offset // 320 * 9
                assert ambe[name][i:i+9] == canonical


def test_restored_rf_voice_bank_uses_original_ambe_without_codec(monkeypatch):
    from hblink4.parrot_rf_voice_assets import load_active_rf_assets
    from hblink4.parrot_voice_assets import AMBE_ASSETS
    pcm, original = load_active_rf_assets()
    assert not pcm
    assert set(original) == set(AMBE_ASSETS)
    assert len(original) == 210
    assert original["timeslot"] != AMBE_ASSETS["timeslot"]

    def forbidden(*args, **kwargs):
        raise AssertionError("Original RF telemetry must not invoke a vocoder")

    monkeypatch.setattr(voice, "OpenDMRParrotCodec", forbidden)
    args = dict(rf_quality={}, slot=1, dst_id=(9990).to_bytes(3, "big"),
                repeater_id=(5050001).to_bytes(4, "big"), colour_code=1,
                source_id=(9990).to_bytes(3, "big"),
                stream_id=bytes.fromhex("12345678"))
    assert voice.build_telemetry_packets(**args) == voice.build_telemetry_packets(
        **args, assets=original, pcm_assets={})
