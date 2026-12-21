# docs/

Design and decision records for `7dtd-playtest`. The three feature documents
state their Status at the top: what is implemented, and which acceptance
criteria still need a real client or a human watching the evidence. The
in-game capture path ran live on a b18 client and again on a V3.4.0 b10
client on 2026-11-05, and produced clips; only the human-watch criterion
remains open there. The V3.5.0 b16 retarget did not re-run the live capture
because the Steam client is still V3.4.0 b10 and was not re-extracted, so it
is rejected by the V3.5.0 version gate.
[THREAT_MODEL.md](THREAT_MODEL.md) instead records its last-reviewed commit
and owner.

| Document | Subject |
|---|---|
| [INGAME_VIDEO_CAPTURE.md](INGAME_VIDEO_CAPTURE.md) | `CaseDef.StagedClip`, the on-demand clip recorder, and `scripts/capture_video.sh`: in-engine motion evidence, no desktop grab |
| [VIDEO_MODEL_FEEDBACK.md](VIDEO_MODEL_FEEDBACK.md) | `scripts/video_review.py` / `review_video.py`: an advisory vision-model critique of a clip, through the deadeye gateway |
| [ASSET_VIDEO_FEEDBACK_LOOP.md](ASSET_VIDEO_FEEDBACK_LOOP.md) | Routing a reviewed clip back to the asset iterator and to shamway's generation defaults |
| [THREAT_MODEL.md](THREAT_MODEL.md) | What the host scripts trust, and the gaps in that trust |

`DST.md` and `SCENARIOS.md` sit at the repo root and cover the lock's
deterministic simulation and the case catalog respectively.
