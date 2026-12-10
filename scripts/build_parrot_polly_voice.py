#!/usr/bin/env python3
"""Offline Polly voice build. Run on a local Linux workstation, never EC2.

The archive intentionally uses the legacy sequential AMBE parameter layout:
the existing HBlink4 loader repairs this layout once. The encoder is patched
ONLY for Golay alignment. Audition decoding explicitly applies the same
parameter repair. No tracked files are overwritten.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import math
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import wave
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "hblink4"))
from parrot_ambe import (  # noqa: E402
    repair_legacy_opendmr_parameter_packing as repair,
    validate_canonical_frame,
)
from parrot_pcm_codec import OpenDMRParrotCodec  # noqa: E402

COMMIT = "d28164b39ba4d91ad5948ff22707937f8944f70f"
# Verified mirror retains the exact pinned upstream commit.
UPSTREAM = "https://github.com/hicaoc/softdmr.git"
BASELINE = ROOT / "hblink4/parrot_voice_assets.tar.gz"
FIXED = {
    "bit_error_rate", "received_signal_strength_indication", "point",
    "percent", "minus", "dbm", "timeslot", "unavailable", "seventy_threes",
}
EXPECTED = FIXED | {f"number_{n}" for n in range(201)}
# Actual current RF report omits the old 73s sign-off, and BER <1 uses
# two fractional digits. Retain the unused vocabulary for compatibility.
REPORT = (
    "bit_error_rate", "number_0", "point", "number_4", "number_0",
    "percent", "received_signal_strength_indication", "minus", "number_72",
    "dbm", "timeslot", "number_2",
)
GOLAY_OLD = "    uint32_t b_codeword = CGolay24128::encode23127(c1);\n"
GOLAY_NEW = "    uint32_t b_codeword = CGolay24128::encode23127(c1) >> 1;\n"
LEGACY_ANCHOR = "static const int b_lengths[9] = {7, 5, 5, 9, 7, 5, 4, 4, 3};"
FILTER = "highpass=f=180,lowpass=f=3400"
RF_FILTER = "highpass=f=250,lowpass=f=2800"
RF_GATE_RMS = 104  # about -50 dBFS before the 30 dB reduction
RF_GATE_CONTEXT = 6  # 60 ms on either side of speech
RF_FADE_SAMPLES = 80  # 10 ms at 8 kHz
CANONICAL_SILENCE = bytes.fromhex("f002920e0b20000000")
PAD = 480
FRAME_BYTES = 320


def sha(data):
    return hashlib.sha256(data).hexdigest()


def log(message):
    print(message, flush=True)


def run(*args):
    return subprocess.run([str(a) for a in args], check=True)


def capture(*args):
    return subprocess.check_output([str(a) for a in args], text=True).strip()


def json_bytes(obj):
    return (json.dumps(obj, indent=2, sort_keys=True) + "\n").encode()


def read_baseline():
    with tarfile.open(BASELINE, "r:gz") as tar:
        manifest = json.load(tar.extractfile("manifest.json"))
        if (manifest["opendmr_commit"] != COMMIT or
                manifest["channel_coding"]["b_block"] != "golay23-right-aligned-before-prng" or
                set(manifest["assets"]) != EXPECTED):
            raise RuntimeError("Unexpected baseline archive; inspect before proceeding")
        words = {}
        baseline = {}
        for name, entry in manifest["assets"].items():
            words[name] = entry["text"]
            data = tar.extractfile(entry["file"]).read()
            if not data or len(data) % 9 or len(data) != entry["bytes"]:
                raise RuntimeError(f"Invalid baseline asset {name}")
            baseline[name] = data
    return words, baseline


def build_codec(work):
    # Always use a disposable source clone; never touch installed libraries.
    src = work / "opendmr"
    run("env", "GIT_TERMINAL_PROMPT=0", "git", "clone", "--no-checkout", UPSTREAM, src)
    run("git", "-C", src, "checkout", "--detach", COMMIT)
    if capture("git", "-C", src, "rev-parse", "HEAD") != COMMIT:
        raise RuntimeError("Unexpected OpenDMR revision")
    cpp = src / "opendmr.cpp"
    source = cpp.read_text()
    if source.count(GOLAY_OLD) != 1 or LEGACY_ANCHOR not in source:
        raise RuntimeError("Pinned encoder source no longer matches expected layout")
    cpp.write_text(source.replace(GOLAY_OLD, GOLAY_NEW, 1))
    run("make", "-C", src, "-j2")
    lib = src / "libopendmr.so"
    if not lib.is_file():
        raise RuntimeError("OpenDMR build did not produce libopendmr.so")
    return lib.resolve(), sha(cpp.read_bytes())


def write_wave(path, data, rate):
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(data)


def read_wave(path, rate):
    with wave.open(str(path), "rb") as wav:
        if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, rate):
            raise RuntimeError(f"Unexpected master format: {path}")
        data = wav.readframes(wav.getnframes())
    if not data or len(data) % 2:
        raise RuntimeError(f"Empty or malformed master: {path}")
    return data


def synthesize(args, text, target, work):
    if target.exists():
        read_wave(target, 16000)
        return
    raw = work / "polly.raw"
    raw.unlink(missing_ok=True)
    # Only the fixed, non-personal vocabulary is sent to AWS.
    run("aws", "polly", "synthesize-speech", "--region", args.region,
        "--engine", args.engine, "--voice-id", "Olivia", "--language-code",
        "en-AU", "--output-format", "pcm", "--sample-rate", "16000",
        "--text-type", "text", "--text", text, "--no-cli-pager", raw)
    data = raw.read_bytes()
    if not data or len(data) % 2:
        raise RuntimeError(f"Invalid Polly PCM output for {text!r}")
    tmp = target.with_suffix(".tmp")
    write_wave(tmp, data, 16000)
    tmp.replace(target)
    raw.unlink()


def unpack(data):
    return struct.unpack("<" + "h" * (len(data) // 2), data)


def pack(samples):
    return struct.pack("<" + "h" * len(samples), *samples)


def level(data, target_db=-20.0):
    """Active-sample RMS levelling with -3 dBFS peak ceiling."""
    samples = unpack(data)
    peak = max(map(abs, samples), default=0)
    if not peak:
        raise RuntimeError("Unexpected silent audio")
    active = [x for x in samples if abs(x) >= min(peak, max(100, peak * 0.03))]
    rms = math.sqrt(sum(x * x for x in active) / len(active))
    gain = min(32767 * 10 ** (target_db / 20) / rms,
               32767 * 10 ** (-3 / 20) / peak)
    return pack([round(x * gain) for x in samples])


def prepare_pcm(master, work, *, rf_cleanup=False):
    raw = work / "filtered.raw"
    run("ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-i", master, "-af", RF_FILTER if rf_cleanup else FILTER, "-ar", "8000", "-ac", "1",
        "-acodec", "pcm_s16le", "-f", "s16le", raw)
    samples = list(unpack(level(raw.read_bytes())))
    active = [i for i, x in enumerate(samples) if abs(x) >= 250]
    if not active:
        raise RuntimeError(f"No speech detected in {master}")
    samples = samples[max(0, active[0] - PAD):active[-1] + 1 + PAD]
    # Explicit frame alignment; retain 60 ms padding where present.
    samples.extend([0] * (-len(samples) % 160))
    pcm = pack(samples)
    return clean_rf_pcm(pcm) if rf_cleanup else pcm


def clean_rf_pcm(pcm):
    """Conservative offline gate with speech context and 10 ms boundary fades."""
    samples = list(unpack(pcm))
    window = RF_FADE_SAMPLES
    blocks = [samples[i:i+window] for i in range(0, len(samples), window)]
    active = [sum(x*x for x in block) >= RF_GATE_RMS**2 * len(block) for block in blocks]
    keep = [any(active[max(0, i-RF_GATE_CONTEXT):i+RF_GATE_CONTEXT+1])
            for i in range(len(blocks))]
    result = []
    for i, block in enumerate(blocks):
        if not keep[i]:
            result.extend([0] * len(block))
            continue
        fade_in = i == 0 or not keep[i-1]
        fade_out = i == len(blocks)-1 or not keep[i+1]
        for j, value in enumerate(block):
            gain = 1.0
            if fade_in:
                gain = min(gain, j / max(1, len(block)-1))
            if fade_out:
                gain = min(gain, (len(block)-1-j) / max(1, len(block)-1))
            result.append(round(value * gain))
    return pack(result)


def attenuate_input(pcm, db):
    """Apply amplitude reduction after trimming/normalising, before encoding."""
    if not 0 <= db <= 60:
        raise ValueError("input attenuation must be within 0–60 dB")
    gain = 10 ** (-db / 20)
    return pack([round(sample * gain) for sample in unpack(pcm)])


def chunks(data, size):
    if not data or len(data) % size:
        raise RuntimeError(f"Unexpected frame alignment: {len(data)} / {size}")
    for pos in range(0, len(data), size):
        yield data[pos:pos + size]


def encode(codec, pcm, *, clean_silence=False):
    codec.reset_encoder()
    output = []
    in_silence = False
    for frame in chunks(pcm, FRAME_BYTES):
        if clean_silence and not any(frame):
            # Legacy-packed archive: loader substitutes canonical silence
            # using corresponding zero PCM frames.
            in_silence = True
        elif clean_silence and in_silence:
            codec.reset_encoder()
            in_silence = False
        ambe = codec.encode(frame)
        validate_canonical_frame(ambe)
        validate_canonical_frame(repair(ambe))
        output.append(ambe)
    return b"".join(output)


def decode(codec, data):
    codec.reset_decoder()
    return b"".join(codec.decode(repair(frame)) for frame in chunks(data, 9))


def rf_roundtrip(codec, assets, attenuation):
    """Approximate actual RF gain path before DMR interleave, with no RF errors."""
    gain = 10 ** (-attenuation / 20)
    codec.reset_encoder()
    transmitted = []
    for token in REPORT:
        pcm = decode(codec, assets[token])
        for frame in chunks(pcm, FRAME_BYTES):
            adjusted = pack([round(x * gain) for x in unpack(frame)])
            transmitted.append(repair(codec.encode(adjusted)))
    codec.reset_decoder()
    return b"".join(codec.decode(frame) for frame in transmitted)


def write_archive(path, manifest, assets, pcm_assets=None):
    with path.open("wb") as out:
        with gzip.GzipFile(filename="", fileobj=out, mtime=0, compresslevel=9) as gz:
            with tarfile.open(fileobj=gz, mode="w") as tar:
                members = {"manifest.json": json_bytes(manifest)}
                members.update({f"ambe/{k}.ambe": v for k, v in assets.items()})
                if pcm_assets is not None:
                    members.update({f"pcm/{k}.pcm": v for k, v in pcm_assets.items()})
                for name, data in sorted(members.items()):
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    info.mode = 0o644
                    info.mtime = 0
                    tar.addfile(info, io.BytesIO(data))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--region", default="ap-southeast-2")
    parser.add_argument("--engine", choices=["neural", "generative"], default="neural")
    parser.add_argument("--attenuation", type=float, default=6.0)
    parser.add_argument("--input-attenuation", type=float, default=0.0)
    parser.add_argument("--reuse-masters", type=Path, help="Verified previous build; no Polly calls")
    parser.add_argument("--rf-only", action="store_true", help="Build separate RF PCM and AMBE fallback archive")
    args = parser.parse_args()
    if args.rf_only and (args.reuse_masters is None or args.input_attenuation != 30):
        parser.error("RF release requires verified cached masters and exactly 30 dB input attenuation")
    if not 0 <= args.input_attenuation <= 60:
        parser.error("input attenuation must be between 0 and 60 dB")
    if not 0 <= args.attenuation <= 60:
        parser.error("attenuation must be between 0 and 60 dB")
    if sys.byteorder != "little":
        parser.error("This build requires a little-endian host")
    for command in (("aws",) if args.reuse_masters is None else ()) + ("git", "make", "gcc", "g++", "ffmpeg", "env"):
        if not shutil.which(command):
            parser.error(f"Missing dependency: {command}")
    out = args.output.expanduser().resolve()
    if out == ROOT or ROOT in out.parents:
        parser.error("Choose an output directory outside the HBlink4 checkout")
    words, baseline = read_baseline()
    spec = {
        "voice_id": "Olivia", "engine": args.engine, "region": args.region,
        "language_code": "en-AU", "sample_rate": 16000, "words": words,
        "baseline_sha256": sha(BASELINE.read_bytes()),
    }
    spec["input_attenuation_db"] = args.input_attenuation
    spec["rf_only"] = args.rf_only
    if args.rf_only:
        spec["rf_cleanup"] = "250-2800hz-gate-fade-v1"
    previous_manifest = None
    if args.reuse_masters is not None:
        source = args.reuse_masters.expanduser().resolve()
        if source == out or source in out.parents or out in source.parents:
            parser.error("Reuse source and output must be separate")
        previous_manifest = json.loads((source / "manifest.json").read_text())
        if previous_manifest["source_tts"] != {
            "engine": f"Amazon Polly {args.engine}", "voice_id": "Olivia",
            "language_code": "en-AU", "region": args.region,
            "sample_rate_hz": 16000, "output_format": "pcm",
        } or set(previous_manifest["assets"]) != EXPECTED:
            parser.error("Reuse source has incompatible vocabulary or voice provenance")
        for name, text in words.items():
            entry = previous_manifest["assets"][name]
            master = source / "masters" / f"{name}.wav"
            if entry["text"] != text or sha(master.read_bytes()) != entry["source_master_sha256"]:
                parser.error(f"Master verification failed: {name}")
            read_wave(master, 16000)
        spec["reused_manifest_sha256"] = sha((source / "manifest.json").read_bytes())
    out.mkdir(parents=True, exist_ok=True)
    spec_path = out / "build_spec.json"
    if spec_path.exists():
        if json.loads(spec_path.read_text()) != spec:
            parser.error("Output directory belongs to a different build")
    else:
        if any(out.iterdir()):
            parser.error("Choose a new empty output directory")
        spec_path.write_bytes(json_bytes(spec))
    # Prevent a failed rerun leaving a previous successful-looking bundle.
    bundle = out / "parrot-olivia-return.zip"
    bundle.unlink(missing_ok=True)
    masters = out / "masters"
    masters.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="hblink-polly-") as tmp:
        work = Path(tmp)
        lib, patched_source_sha = build_codec(work)
        codec = OpenDMRParrotCodec(str(lib))
        try:
            if Path(codec.library_path).resolve() != lib:
                raise RuntimeError("Refusing to use a system-installed codec")
            if repair(bytes.fromhex("b40930d10843ce4769")).hex() != "b0357c6213d29f05c5":
                raise RuntimeError("Known AMBE packing regression vector failed")
            # Test real encoder/decoder before any synthesis charges.
            probe = pack([int(3000 * math.sin(2 * math.pi * 440 * i / 8000))
                          for i in range(1600)])
            if len(decode(codec, encode(codec, probe))) != len(probe):
                raise RuntimeError("Codec round-trip length mismatch")
            log(f"OpenDMR {codec.version}; patched source sha256={patched_source_sha}")
            assets, meta, processed_report, pcm_assets = {}, {}, {}, {}
            for index, (name, text) in enumerate(sorted(words.items()), 1):
                target = masters / f"{name}.wav"
                if previous_manifest is not None:
                    shutil.copyfile(source / "masters" / f"{name}.wav", target)
                    if sha(target.read_bytes()) != previous_manifest["assets"][name]["source_master_sha256"]:
                        raise RuntimeError(f"Copied master checksum mismatch: {name}")
                else:
                    synthesize(args, text, target, work)
                pcm = attenuate_input(prepare_pcm(target, work, rf_cleanup=args.rf_only), args.input_attenuation)
                ambe = encode(codec, pcm, clean_silence=args.rf_only)
                decoded = decode(codec, ambe)
                if len(decoded) != len(pcm) or not any(unpack(decoded)):
                    raise RuntimeError(f"Invalid decoded audio for {name}")
                assets[name] = ambe
                meta[name] = {
                    "text": text, "file": f"ambe/{name}.ambe",
                    "frames": len(ambe) // 9, "bytes": len(ambe),
                    "duration_seconds": len(ambe) // 9 * 0.02,
                    "sha256": sha(ambe), "source_master_sha256": sha(target.read_bytes()),
                }
                if args.rf_only:
                    pcm_assets[name] = pcm
                    meta[name].update(pcm_file=f"pcm/{name}.pcm", pcm_bytes=len(pcm), pcm_sha256=sha(pcm))
                if name in REPORT:
                    processed_report[name] = pcm
                log(f"[{index:03d}/210] {name}: {len(ambe)//9} frames")
            manifest = {
                "format": "raw-ambe-plus-2", "frame_bytes": 9,
                "frame_duration_ms": 20, "opendmr_commit": COMMIT,
                "channel_coding": {
                    "canonical_format": "A24+B23+C25",
                    "b_block": "golay23-right-aligned-before-prng",
                    "reference": "MMDVM-Host AMBEFEC.cpp: encode23127(datb) >> 1 before PRNG",
                },
                "voice_parameter_packing": {
                    "archive": "legacy-opendmr-sequential-b-fields",
                    "runtime": "op25-encode_49bit",
                    "migration": "lossless b[0..8] recovery and repack",
                },
                "source_tts": {
                    "engine": f"Amazon Polly {args.engine}", "voice_id": "Olivia",
                    "language_code": "en-AU", "region": args.region,
                    "sample_rate_hz": 16000, "output_format": "pcm",
                },
                "source_pcm": {"sample_rate_hz": 8000, "bits_per_sample": 16,
                               "channels": 1, "encoding": "signed little-endian"},
                "silence_trim": {"absolute_sample_threshold": 250,
                                 "retained_padding_ms": 60},
                "build": {"filter": RF_FILTER if args.rf_only else FILTER, "active_rms_dbfs": -20,
                          "peak_ceiling_dbfs": -3, "input_attenuation_db": args.input_attenuation,
                          "encoder_source_sha256": patched_source_sha,
                          "baseline_sha256": spec["baseline_sha256"],
                          "codec_version": codec.version, "encoder_source_repository": UPSTREAM,
                          "generator_sha256": sha(Path(__file__).read_bytes())},
                "assets": meta,
            }
            if args.rf_only:
                manifest["format"] = "rf-pcm-and-ambe-plus-2-v1"
                manifest["build"]["rf_cleanup"] = {"gate_rms": RF_GATE_RMS, "gate_context_ms": 60,
                    "fade_ms": 10, "silence": "canonical-dmr-silence-for-zero-pcm"}
            archive = out / ("parrot_rf_voice_assets.tar.gz" if args.rf_only else "parrot_voice_assets.tar.gz")
            write_archive(archive, manifest, assets, pcm_assets if args.rf_only else None)
            # Independently reread the actual archive and validate each frame.
            with tarfile.open(archive, "r:gz") as tar:
                if json.load(tar.extractfile("manifest.json")) != manifest:
                    raise RuntimeError("Archive manifest differs from build manifest")
                for name in EXPECTED:
                    data = tar.extractfile(f"ambe/{name}.ambe").read()
                    if data != assets[name]:
                        raise RuntimeError(f"Archive payload mismatch: {name}")
                    for frame in chunks(data, 9):
                        validate_canonical_frame(repair(frame))
                    if args.rf_only:
                        raw = tar.extractfile(f"pcm/{name}.pcm").read()
                        if raw != pcm_assets[name] or len(raw) != len(data) // 9 * 320:
                            raise RuntimeError(f"RF PCM archive mismatch: {name}")
            (out / "manifest.json").write_bytes(json_bytes(manifest))
            samples = out / "samples"
            samples.mkdir(exist_ok=True)
            write_wave(samples / "olivia_pcm.wav",
                       b"".join(processed_report[n] for n in REPORT), 8000)
            for label, bank in (("existing", baseline), ("olivia", assets)):
                first = b"".join(decode(codec, bank[n]) for n in REPORT)
                write_wave(samples / f"{label}_ambe.wav", first, 8000)
                rf = rf_roundtrip(codec, bank, args.attenuation)
                write_wave(samples / f"{label}_rf_attenuated.wav", rf, 8000)
                write_wave(samples / f"{label}_rf_matched.wav", level(rf), 8000)
            if args.rf_only:
                # Match live RF: reset for each prompt and after gated silence.
                # Canonical silence is never passed through the legacy repair.
                transmitted = []
                for name in REPORT:
                    codec.reset_encoder()
                    in_silence = False
                    for frame in chunks(attenuate_input(pcm_assets[name], args.attenuation), FRAME_BYTES):
                        if not any(frame):
                            transmitted.append(CANONICAL_SILENCE)
                            in_silence = True
                            continue
                        if in_silence:
                            codec.reset_encoder()
                            in_silence = False
                        canonical = repair(codec.encode(frame))
                        validate_canonical_frame(canonical)
                        transmitted.append(canonical)
                codec.reset_decoder()
                direct = b"".join(codec.decode(frame) for frame in transmitted)
                write_wave(samples / "rf_single_pass.wav", single, 8000)
                write_wave(samples / "rf_single_pass_matched.wav", level(single), 8000)
            summary = {"archive_sha256": sha(archive.read_bytes()), "assets": len(assets),
                       "frames": sum(len(v)//9 for v in assets.values()),
                       "characters": sum(len(t) for t in words.values()),
                       "attenuation_db_for_samples": args.attenuation,
                       "input_attenuation_db": args.input_attenuation,
                       "git_revision": capture("git", "-C", ROOT, "rev-parse", "HEAD"),
                       "status": "local codec and asset checks passed; CI and RF tests pending"}
            (out / "build_summary.json").write_bytes(json_bytes(summary))
            with zipfile.ZipFile(bundle.with_suffix(".tmp"), "w", zipfile.ZIP_DEFLATED) as z:
                files = [archive, spec_path, out / "manifest.json", out / "build_summary.json"]
                files += [masters / f"{name}.wav" for name in sorted(EXPECTED)]
                files += sorted(samples.glob("*.wav"))
                for path in files:
                    z.write(path, path.relative_to(out))
            bundle.with_suffix(".tmp").replace(bundle)
            log(json.dumps(summary, indent=2))
            log(f"UPLOAD: {bundle}")
        finally:
            codec.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
