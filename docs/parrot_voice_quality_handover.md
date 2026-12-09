# TG9990 parrot spoken-report voice quality — handover

Date: 2026-12-09  
Status: planning only; no replacement voice assets generated or deployed.

## Objective

Improve the clarity, crispness and intelligibility of the synthesised TG9990 spoken RF-quality report, especially on a physical DMR receiver after AMBE+2 encoding. The owner considers the existing synthesised voice unsatisfactory. Aim for a concise, natural Australian-English announcement in the style of a professional radio/ATIS voice. Voice selection and processing parameters are not yet approved.

## Existing implementation and baseline

- Canonical application repository: alhedward/HBlink4. Deployment repository: alhedward/hblink-website.
- At review, HBlink4 main and the deployment repository's configured HBlink4 revision both point to `f491acc3b54ba716c57d0e61af1a41ebfea7a369`. Live installed revision was not independently verified during this documentation task.
- `scripts/generate_parrot_voice_assets.py` defines the vocabulary and generates `hblink4/parrot_voice_assets.tar.gz` offline.
- The archive contains 210 pre-encoded AMBE+2 assets: fixed phrases and number clips 0–200, plus a manifest. A canonical AMBE frame is 9 bytes and represents 20 ms. The deployed archive is not a PCM or text-to-speech library. Text is defined in the generator; the original MP3 and PCM masters are not retained in the repository.
- Current source engine: gTTS / Google Translate speech, English, Australian TLD (`com.au`). The build converts MP3 to 8 kHz mono signed 16-bit little-endian PCM, trims/aligns samples to 160-sample frames, and invokes OpenDMR to encode.
- Runtime selects pre-encoded fragments and builds DMR voice bursts; no runtime TTS or AMBE encoder is needed for the RF report. Browser TG9990 uses a separate local PCM parrot and can decode the shared timeslot-report assets.
- Preserve the existing validated archive as the reference/rollback candidate. See `docs/parrot_voice_telemetry.md` and the root handover's historical 49-bit packing findings.

## Proposed build-time alternatives

First audition Amazon Polly Neural Australian-English Olivia, and suitable Australian male/female alternatives (e.g. Russell and Curtis where supported). Check current engine/voice availability in ap-southeast-2, pricing, synthesis options and asset reuse terms before calling the service. Polly Neural is the initial candidate, not an approved final choice. Other candidates include Polly Generative, an offline neural TTS engine such as Piper with an appropriate licensed voice, and a clean human recording. Do not use a paid service without owner approval where a charge would be incurred.

Prefer direct lossless PCM output (e.g. 16 kHz mono PCM from Polly) rather than a lossy MP3 intermediate. Retain lossless source masters with voice ID, engine, synthesis settings, source text, format and checksums in a reproducible, appropriately licensed build-artifact location; decide whether to commit masters or store them separately before implementation. Do not add these masters or speech synthesis dependencies to the EC2 runtime payload.

## Audition and processing experiment

Use the same representative full report across all candidates:

> Bit Error Rate zero point four percent. Received Signal Strength Indication minus seventy-two D B M. Timeslot two. Seventy threes.

Also test short phrases, isolated digits, whole numbers, decimal BER, negative RSSI, unavailable metrics, and both timeslots. Keep phrase boundaries and pauses natural and preserve existing report semantics.

Compare unprocessed source PCM, processed 8 kHz PCM, and actual AMBE encode/decode round-trip WAV audio. Include the existing voice as a baseline. Compare at matched listening levels, including realistic report attenuation. Choose the most intelligible voice after vocoding, not necessarily the most pleasant clean PCM voice.

Starting DSP candidates (not mandatory settings):
- Compare minimal processing with approximately 250 Hz high-pass and 3.4 kHz low-pass, gentle presence enhancement around 2 kHz, mild 2:1 compression, and peak normalisation near -3 dBFS.
- Evaluate natural speaking rate around 90–100% where supported. Avoid excessive compression, sibilance, clipping, aggressive filtering and unnatural cadence.
- Resample with proper anti-alias filtering to 8 kHz mono signed PCM16LE. Retain suitable silence padding and 160-sample/20 ms alignment.

Only regenerate the full 210-asset archive after the owner auditions and approves a voice and processing profile. Build offline; no TTS calls during a parrot session.

## Codec and validation requirements

- Retain the pinned OpenDMR revision `d28164b39ba4d91ad5948ff22707937f8944f70f` and the known-good DMR canonical packing/Golay corrections. Verify both the B-block alignment and the separate 49-bit parameter mapping issue documented in the root handover. Do not assume passing Golay validation alone proves correct speech parameter packing.
- Use the known-good patched encoder and independent DMR vectors; compare regenerated audio after AMBE round-trip and verify physical radio intelligibility.
- Preserve vocabulary keys, manifest schema/compatibility, canonical 9-byte frame format, frame counts, and deterministic archive packaging. Record new synthesis engine, voice, settings, DSP, source master hashes, codec provenance and asset checksums.
- Keep TG9990 local-only, existing report enable/disable, attenuation, pause, originating timeslot/colour code, slot safety, DMR framing and browser behaviour intact. Do not modify the browser RX buffering or TX gain as part of this voice refresh.
- Run the HBlink4 full regression suite with real dependencies; check generated assets with independent frame/packing regression tests and test the complete report on a real DMR radio. Keep rollback archive/revision available.

## Next session

1. Read project rules and current handovers; confirm current repository and production pin.
2. Confirm available voice candidates and build-time access/terms. Create short lossless PCM and AMBE round-trip audition samples, with no production changes.
3. Present matched-level samples to the owner for voice selection and processing approval.
4. Implement a reproducible offline generator on a feature branch, retain masters and generate the complete replacement archive only after approval.
5. Open a reviewed HBlink4 PR and require regression CI. After merge, separately pin the approved revision in hblink-website and follow normal deployment review/approval and live verification.

This handover is documentation only. No voice engine has been chosen definitively, no assets have been generated or replaced, no AWS spend authorised, and no production services or infrastructure changed.
