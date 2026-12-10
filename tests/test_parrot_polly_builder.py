"""Offline builder invariants. No AWS calls or codec stubs in CI."""
import importlib.util
import math
from pathlib import Path
import tarfile
import json

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/build_parrot_polly_voice.py"
spec = importlib.util.spec_from_file_location("polly_builder", SCRIPT)
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)


def test_existing_vocabulary_and_packing_oracle():
    words, assets = builder.read_baseline()
    assert set(words) == set(assets) == builder.EXPECTED
    assert len(words) == 210
    assert set(builder.REPORT) <= set(words)
    assert builder.repair(bytes.fromhex("b40930d10843ce4769")).hex() == "b0357c6213d29f05c5"


def test_level_never_exceeds_peak_ceiling_and_handles_quiet_samples():
    samples = [round(32000 * math.sin(i / 10)) for i in range(1600)]
    result = builder.unpack(builder.level(builder.pack(samples)))
    assert len(result) == len(samples)
    assert max(map(abs, result)) <= round(32767 * 10 ** (-3 / 20))
    assert any(builder.unpack(builder.level(builder.pack([0, 1, -1, 0]))))
    with pytest.raises(RuntimeError, match="silent"):
        builder.level(builder.pack([0] * 160))


def test_archive_deterministic_and_payload_unchanged(tmp_path):
    _, baseline = builder.read_baseline()
    manifest = {"assets": {"number_0": {"file": "ambe/number_0.ambe"}}}
    data = {"number_0": baseline["number_0"]}
    first, second = tmp_path / "first.tar.gz", tmp_path / "second.tar.gz"
    builder.write_archive(first, manifest, data)
    builder.write_archive(second, manifest, data)
    assert first.read_bytes() == second.read_bytes()
    with tarfile.open(first, "r:gz") as tar:
        assert json.load(tar.extractfile("manifest.json")) == manifest
        assert tar.extractfile("ambe/number_0.ambe").read() == data["number_0"]


def test_wave_and_frame_alignment(tmp_path):
    pcm = builder.pack([0, 1, -1, 0] * 40)
    path = tmp_path / "master.wav"
    builder.write_wave(path, pcm, 16000)
    assert builder.read_wave(path, 16000) == pcm
    with pytest.raises(RuntimeError):
        builder.read_wave(path, 8000)
    assert list(builder.chunks(pcm, 320)) == [pcm]
    with pytest.raises(RuntimeError):
        list(builder.chunks(pcm + b"x", 320))


def test_input_attenuation_is_applied_without_renormalisation():
    samples = [0, 1000, -1000, 10000, -10000, 32767, -32768]
    data = builder.pack(samples)
    assert builder.attenuate_input(data, 0) == data
    reduced = builder.unpack(builder.attenuate_input(data, 30))
    assert reduced == (0, 32, -32, 316, -316, 1036, -1036)
    with pytest.raises(ValueError):
        builder.attenuate_input(data, -1)


def test_rf_archive_contains_separate_pcm_bank(tmp_path):
    pcm = builder.pack([1, -1] * 80)
    _, baseline = builder.read_baseline()
    ambe = baseline["number_0"][:9]
    path = tmp_path / "rf.tar.gz"
    builder.write_archive(path, {"format": "rf-pcm-and-ambe-plus-2-v1"},
                          {"number_0": ambe}, {"number_0": pcm})
    with tarfile.open(path, "r:gz") as tar:
        assert tar.extractfile("pcm/number_0.pcm").read() == pcm
        assert tar.extractfile("ambe/number_0.ambe").read() == ambe


def test_rf_cleanup_suppresses_only_quiet_gaps_and_fades_edges():
    quiet = [12] * 1600
    speech = [2000, -2000] * 800
    result = builder.unpack(builder.clean_rf_pcm(builder.pack(quiet + speech + quiet)))
    assert len(result) == 4800
    assert result[:800] == (0,) * 800
    assert result[-800:] == (0,) * 800
    assert result[1600:3200] == tuple(speech)
    assert result[0] == result[-1] == 0
    assert not any(builder.clean_rf_pcm(bytes(320)))
    tail = [60, -60] * 160
    result = builder.unpack(builder.clean_rf_pcm(builder.pack(speech + tail + quiet)))
    assert result[1600:1920] == tuple(tail)
