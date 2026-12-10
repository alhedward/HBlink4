#!/usr/bin/env python3
"""Offline Olivia pre-encoder attenuation experiment; never deploy or call Polly."""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import tempfile

from build_parrot_polly_voice import (
    ROOT, REPORT, build_codec, prepare_pcm, encode, decode, rf_roundtrip,
    unpack, pack, write_wave, sha, OpenDMRParrotCodec,
)


def attenuate(pcm, db):
    return pack([round(x * 10 ** (-db / 20)) for x in unpack(pcm)])


def measure(pcm):
    x = unpack(pcm)
    peak = max(map(abs, x))
    rms = math.sqrt(sum(v * v for v in x) / len(x))
    return {
        "samples": len(x),
        "rms_dbfs": round(20 * math.log10(rms / 32768), 2) if rms else None,
        "peak_dbfs": round(20 * math.log10(peak / 32768), 2) if peak else None,
        "peak_samples": sum(abs(v) == peak for v in x),
        "decoder_ceiling_percent": round(100 * sum(abs(v) >= 31128 for v in x) / len(x), 3),
        "zero_percent": round(100 * sum(v == 0 for v in x) / len(x), 3),
    }


def matched(pcm):
    x = unpack(pcm)
    peak = max(map(abs, x))
    rms = math.sqrt(sum(v * v for v in x) / len(x))
    if not rms:
        return pcm
    gain = min(32767 * 10 ** (-22 / 20) / rms,
               32767 * 10 ** (-3 / 20) / peak)
    return pack([round(v * gain) for v in x])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build", type=Path, required=True,
                        help="Existing Olivia build directory containing masters and manifest")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--attenuation", type=float, default=30)
    parser.add_argument("--rf-attenuation", type=float, default=6)
    args = parser.parse_args()
    if not 0 <= args.attenuation <= 60 or not 0 <= args.rf_attenuation <= 60:
        parser.error("Attenuation must be within 0–60 dB")
    build = args.build.expanduser().resolve()
    out = args.output.expanduser().resolve()
    if out == ROOT or ROOT in out.parents or out == build or build in out.parents:
        parser.error("Choose a separate output directory outside the checkout and build")
    if out.exists() and any(out.iterdir()):
        parser.error("Choose a new or empty output directory")
    manifest = json.loads((build / "manifest.json").read_text())
    pcm = {}
    out.mkdir(parents=True, exist_ok=True)
    results = {"input_attenuation_db": args.attenuation,
               "rf_attenuation_db": args.rf_attenuation, "recordings": {}}

    def save(label, data, audition=False):
        write_wave(out / (label + ".wav"), data, 8000)
        results["recordings"][label] = measure(data)
        if audition:
            normalized = matched(data)
            write_wave(out / (label + "_matched.wav"), normalized, 8000)
            results["recordings"][label + "_matched"] = measure(normalized)

    with tempfile.TemporaryDirectory(prefix="hblink-olivia-gain-") as temp:
        work = Path(temp)
        for name in dict.fromkeys(REPORT):
            master = build / "masters" / (name + ".wav")
            if sha(master.read_bytes()) != manifest["assets"][name]["source_master_sha256"]:
                raise RuntimeError(f"Master checksum mismatch: {name}")
            pcm[name] = prepare_pcm(master, work)
        reference = b"".join(pcm[n] for n in REPORT)
        quiet = {n: attenuate(data, args.attenuation) for n, data in pcm.items()}
        save("reference_pcm", reference)
        save("reduced_pcm", b"".join(quiet[n] for n in REPORT))
        lib, source_sha = build_codec(work)
        codec = OpenDMRParrotCodec(str(lib))
        try:
            if Path(codec.library_path).resolve() != lib:
                raise RuntimeError("Refusing system-installed codec")
            results["codec_version"] = codec.version
            results["encoder_source_sha256"] = source_sha
            for label, bank in (("reference", pcm), ("reduced", quiet)):
                assets = {name: encode(codec, data) for name, data in bank.items()}
                save(label + "_ambe", b"".join(decode(codec, assets[n]) for n in REPORT), True)
                save(label + "_rf", rf_roundtrip(codec, assets, args.rf_attenuation), True)
        finally:
            codec.close()
    (out / "measurements.json").write_text(json.dumps(results, indent=2) + "\n")
    print(json.dumps(results, indent=2))
    print("Audition the *_matched.wav recordings. Raw files retain actual decoded levels.")
    print(f"Results: {out}")


if __name__ == "__main__":
    main()
