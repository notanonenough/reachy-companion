# Legacy archive

The owner retired this development line on 3 December 2026. New work continues in
[Reachy Companion Platform](https://github.com/notanonenough/reachy-companion-platform).
The old backlog and scheduled checkpoints are historical, not instructions to
resume development. This repository is retained as a read-only migration reference.

## Final snapshot

All remaining pull requests are preserved in `main` at the owner's direction:

- [#53: streaming speech input](https://github.com/notanonenough/reachy-companion/pull/53).
  Experimental. Recorded-input testing did not demonstrate acceleration, and live
  microphone acceptance was not achieved. See [the evidence](docs/LOCAL-SPEECH-PATH.md).
- [#55: selected Xenia voice](https://github.com/notanonenough/reachy-companion/pull/55).
  The owner selected natural sample 5. A new phrase was verified on the speaker;
  the combined archived runtime was not deployed. See [voice choice](docs/VOICE-CHOICE-2026-12-03.md).
- [#56: transition and archive notice](https://github.com/notanonenough/reachy-companion/pull/56).
  Repository entry points direct agents to the new platform and mark the old plan
  as historical.

These archival merges preserve code and evidence. They do not constitute a new
release, independent product approval, completion of the physical acceptance gates,
or a deployment. The original limitations remain part of the snapshot.

The only source merge conflict was the exact module set in `code_identity.py`.
It retains `speech_input`, `local_speech_worker`, and `silero_tts`; 65 combined
identity, streaming, voice, and Silero tests passed locally after resolution.
CI results are attached to the PRs and final commits. The known local full-suite
caption-test failure documented in the PRs is not claimed resolved.

Full CI on the combined #55 source had mixed outcomes:
[push run 46995873772](https://github.com/notanonenough/reachy-companion/actions/runs/46995873772)
passed, while [PR run 46995885881](https://github.com/notanonenough/reachy-companion/actions/runs/46995885881)
ran 2001 tests with two failures and 30 skips:
`test_repeated_slow_success_keeps_one_actual_slot` (status freshness) and
`test_operator_privacy_fences_late_real_stt_content` (consumed frames 0 versus 160).
Their causes are not established or repaired by archival closure. Retain the
failed run as evidence; do not describe the full combined suite as consistently green.

The remaining unfinished issues #26, #30, and #52 are closed as superseded by
the new direction, not as successfully accepted results. Voice-choice issue #54
is retained with its completed work in #55. No legacy task is automatically
transferred into the new backlog.

## Using the archive

Start with the new project's
[targeted legacy index](https://github.com/notanonenough/reachy-companion-platform/blob/main/docs/LEGACY.md).
It links pinned files for memory, observations, cancellation, permissions,
measurement, and recovery. Consult those references for a specific gap in the
official platform; do not transplant the old runtime wholesale.

GitHub archival makes this repository read-only. It does not update, stop, or
remove installed services on the Mac, Hub, or robot. Their actual versions,
ownership, configuration, private data, and the temporary Xenia worker override
must be inventoried before the new platform uses the hardware. The installed Mac
checkout remains at its existing path; this archival snapshot was not installed.

Historical documents remain in their original language. Documentation, agent
memory, and new development in the replacement project use English.
