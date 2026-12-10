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
