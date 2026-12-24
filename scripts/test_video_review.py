#!/usr/bin/env python3
"""Offline gate: scripts/video_review.py via the deadeye gateway boundary.

Every networked behaviour is exercised through a stubbed gateway runner; the
real provider is reachable only through the deadeye gateway with an opt-in
credential, so this suite never spends money and never sends bytes.
"""

from __future__ import annotations

import contextlib
import json
import random
import subprocess
import sys
import tempfile
from collections.abc import Callable, Generator
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))
import video_review  # noqa: E402
from video_review import (  # noqa: E402
    ReviewError,
    parse_intent,
    parse_intent_text,
    run_review,
    terminal_safe,
)

VALID_INTENT = {
    "schema_version": 1,
    "purpose": "show the garment survives a full turn without clipping",
    "subject": "thing (worn garment)",
    "camera_path": "turntable",
    "desired_qualities": "proportions read right from every side",
    "avoid": ["clipping", "popping"],
    "questions": ["does the grip read thin through the turn?"],
    "suite": "demo",
    "case": "motion_thing",
}


def _envelope() -> dict[str, object]:
    return {
        "kind": "deadeye-review",
        "schema_version": 1,
        "tool_version": "0.1.0",
        "created_utc": "2026-08-25T00:00:00+00:00",
        "review_id": "test",
        "advisory_only": True,
        "note": "Advisory only",
        "intent": {"sha256": "0" * 64, "schema_version": 1, "content": dict(VALID_INTENT)},
        "media": [
            {
                "path": "clip/frame-0000.png",
                "sha256": "0" * 64,
                "bytes": 4,
                "mime_type": "image/png",
                "kind": "frame",
            }
        ],
        "sampling": {
            "frames_available": 4,
            "frames_submitted": 4,
            "sampled": False,
            "note": "submitted the full frame sequence",
        },
        "provider": {"name": "fake", "endpoint_mode": "in-process-fake", "model_reported": "m"},
        "rubric_version": "1",
        "prompt_version": "1",
        "prompt": "p",
        "result": {
            "summary": "reads well in motion",
            "strengths": [],
            "issues": [{"description": "clips at the shoulder", "at_frame": [2, 3]}],
            "recommended_changes": [],
            "rubric_scores": {"semantic_fit": 4, "clipping_risk": 2},
            "confidence": 0.8,
            "limitations": [],
        },
        "error": None,
        "raw_provider_response": None,
        "usage": {"totalTokenCount": 3},
        "disclosure": {
            "network_consent": True,
            "third_party": "fake",
            "file_count": 1,
            "total_bytes": 4,
        },
        "parameters": {},
    }


class _FakeGateway:
    def __init__(self, envelope: dict[str, object] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.envelope = envelope or _envelope()

    def __call__(self, argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        # Emulate the real gateway's --output write: the evidence file lands
        # beside the clip only when the gateway is asked to write it.
        if "--output" in argv:
            output = Path(argv[argv.index("--output") + 1])
            output.write_text(json.dumps(self.envelope), encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.envelope), stderr="")


def _clip(tmp_path: Path) -> Path:
    clip = tmp_path / "clip"
    clip.mkdir(exist_ok=True)
    for existing in clip.glob("frame-*.png"):
        existing.unlink()
    for index in range(4):
        (clip / f"frame-{index:04d}.png").write_bytes(bytes([index] * 4))
    return clip


def test_intent_requires_purpose() -> None:
    try:
        parse_intent({"camera_path": "turntable"}, "test")
    except ReviewError as exc:
        assert "missing required field 'purpose'" in str(exc)
    else:
        raise AssertionError("empty intent must be refused")
    try:
        parse_intent({**VALID_INTENT, "purpose": "  "}, "test")
    except ReviewError as exc:
        assert "never inferred" in str(exc)
    else:
        raise AssertionError("blank purpose must be refused")


def test_intent_text_round_trips() -> None:
    intent, raw = parse_intent_text(json.dumps(VALID_INTENT))
    assert intent.suite == "demo"
    assert intent.case == "motion_thing"
    assert raw.startswith(b"{")


def test_an_oversized_intent_is_refused_before_it_reaches_the_gateway(
    tmp_path: Path,
) -> None:
    """Everything in the intent goes into the review prompt verbatim, so an
    unbounded field is an unbounded request: a pasted log must be refused here,
    not billed by the provider."""
    clip = _clip(tmp_path)
    gateway = _FakeGateway()
    cases = [
        (
            {**VALID_INTENT, "purpose": "p" * (video_review.MAX_INTENT_FIELD_CHARS + 1)},
            "field 'purpose'",
        ),
        ({**VALID_INTENT, "questions": ["q"] * (video_review.MAX_INTENT_LIST_ITEMS + 1)}, "items"),
        ({**VALID_INTENT, "avoid": ["a" * 900] * 40}, "in total"),
    ]
    for document, expected in cases:
        try:
            parse_intent(document, "test")
        except ReviewError as exc:
            assert expected in str(exc), str(exc)
        else:
            raise AssertionError(f"oversized intent {list(document)} was accepted")
    with _gateway_available():
        try:
            run_review(
                clip,
                intent_text=json.dumps(cases[0][0]),
                allow_network=True,
                runner=gateway,
            )
        except ReviewError:
            pass
        else:
            raise AssertionError("an oversized inline intent must refuse the review")
    assert gateway.calls == [], "the gateway must not be consulted with an oversized intent"


def test_an_oversized_intent_file_is_refused(tmp_path: Path) -> None:
    intent = tmp_path / "big.json"
    intent.write_text(
        " " * (video_review.MAX_INTENT_FILE_BYTES + 1) + json.dumps(VALID_INTENT),
        encoding="utf-8",
    )
    try:
        video_review.load_intent_file(intent)
    except ReviewError as exc:
        assert "over the" in str(exc)
    else:
        raise AssertionError("an oversized intent file must be refused")


def test_a_provider_name_cannot_escape_the_clip_folder(tmp_path: Path) -> None:
    """The provider name becomes part of the evidence filename, and a failed
    review deletes that file, so `../` in it would write (or remove) a file
    outside the clip it describes."""
    clip = _clip(tmp_path)
    for hostile in ("../../escape", "gem ini", "", ".", "a/b"):
        try:
            video_review.default_output(clip, hostile)
        except ReviewError as exc:
            assert "plain name" in str(exc)
        else:
            raise AssertionError(f"provider {hostile!r} was accepted as a filename")
    assert video_review.default_output(clip, "gemini").parent == clip
    assert video_review.default_output(clip, "gemini-2.5-pro").parent == clip


def test_a_timeout_that_never_fires_is_refused_before_the_upload(tmp_path: Path) -> None:
    """`nan` and `inf` are the deadlines that do not expire: subprocess adds
    them to the current time and its own check never fires, so the review
    would outlive the only cost cap on the call."""
    clip = _clip(tmp_path)
    intent = tmp_path / "i.json"
    intent.write_text(json.dumps(VALID_INTENT), encoding="utf-8")
    gateway = _FakeGateway()
    for hostile in (float("nan"), float("inf"), float("-inf"), 0.0, -5.0, 10_000.0):
        try:
            run_review(
                clip,
                intent_path=intent,
                allow_network=True,
                timeout_seconds=hostile,
                runner=gateway,
            )
        except ReviewError as exc:
            assert "finite" in str(exc) or "within" in str(exc)
        else:
            raise AssertionError(f"timeout {hostile!r} was accepted")
    assert gateway.calls == [], "an unbounded review must not reach the gateway"
    assert video_review.bounded_timeout(120.0) == 120.0


def test_a_model_identifier_must_be_a_plain_name(tmp_path: Path) -> None:
    """The model id lands on the gateway argv and in the evidence document."""
    clip = _clip(tmp_path)
    intent = tmp_path / "i.json"
    intent.write_text(json.dumps(VALID_INTENT), encoding="utf-8")
    gateway = _FakeGateway()
    for hostile in ("", "  ", "gemini 2.5 pro", "m;rm -rf /", "a" * 200, "\x1b[31m"):
        try:
            run_review(clip, intent_path=intent, allow_network=True, model=hostile, runner=gateway)
        except ReviewError as exc:
            assert "plain model identifier" in str(exc)
        else:
            raise AssertionError(f"model {hostile!r} was accepted")
    assert gateway.calls == [], "a malformed model id must not reach the gateway"
    assert video_review.model_token("gemini-2.5-pro") == "gemini-2.5-pro"
    assert video_review.model_token("anthropic/claude-opus-4") == "anthropic/claude-opus-4"
    assert video_review.model_token("bedrock:us.anthropic.v1") == "bedrock:us.anthropic.v1"
    assert video_review.model_token(None) is None


def test_the_evidence_records_which_model_was_asked_for(tmp_path: Path) -> None:
    """A review is only comparable to another review if both name the model
    that answered; an omitted --model is recorded as the unpinned drift it is."""
    clip = _clip(tmp_path)
    intent = tmp_path / "i.json"
    intent.write_text(json.dumps(VALID_INTENT), encoding="utf-8")
    pinned = clip / "review-pinned.json"
    with _gateway_available():
        run_review(
            clip,
            intent_path=intent,
            allow_network=True,
            model="gemini-2.5-pro",
            timeout_seconds=30.0,
            output=pinned,
            runner=_FakeGateway(),
        )
    request = json.loads(pinned.read_text(encoding="utf-8"))["review_request"]
    assert request == {
        "provider": "gemini",
        "model": "gemini-2.5-pro",
        "model_pinned": True,
        "timeout_seconds": 30.0,
    }
    default = clip / "review-default.json"
    with _gateway_available():
        run_review(
            clip,
            intent_path=intent,
            allow_network=True,
            output=default,
            runner=_FakeGateway(),
        )
    unpinned = json.loads(default.read_text(encoding="utf-8"))["review_request"]
    assert unpinned["model"] is None and unpinned["model_pinned"] is False


def test_consent_is_demanded_before_the_gateway_is_consulted(tmp_path: Path) -> None:
    clip = _clip(tmp_path)
    intent = tmp_path / "i.json"
    intent.write_text(json.dumps(VALID_INTENT), encoding="utf-8")
    gateway = _FakeGateway()
    try:
        run_review(clip, intent_path=intent, allow_network=False, runner=gateway)
    except ReviewError as exc:
        assert "--allow-network" in str(exc)
    else:
        raise AssertionError("review without consent must refuse")
    assert gateway.calls == [], "the gateway must not be consulted before consent"


def test_the_clip_and_intent_reach_the_gateway(tmp_path: Path) -> None:
    clip = _clip(tmp_path)
    intent = tmp_path / "i.json"
    intent.write_text(json.dumps(VALID_INTENT), encoding="utf-8")
    gateway = _FakeGateway()
    with _gateway_available():
        run_review(clip, intent_path=intent, allow_network=True, runner=gateway)
    argv = gateway.calls[0]
    assert "review" in argv
    assert str(clip) in argv
    assert "--intent" in argv and str(intent) in argv
    assert "--allow-network" in argv and "--json" in argv


def test_a_missing_gateway_is_refused_with_the_install_route(tmp_path: Path) -> None:
    clip = _clip(tmp_path)
    intent = tmp_path / "i.json"
    intent.write_text(json.dumps(VALID_INTENT), encoding="utf-8")
    with _gateway_available(False):
        try:
            run_review(clip, intent_path=intent, allow_network=True, runner=_FakeGateway())
        except ReviewError as exc:
            assert "deadeye" in str(exc) and "uv tool install" in str(exc)
        else:
            raise AssertionError("review without the gateway must refuse")


def test_the_envelope_result_is_validated_and_keeps_frame_moments(tmp_path: Path) -> None:
    clip = _clip(tmp_path)
    intent = tmp_path / "i.json"
    intent.write_text(json.dumps(VALID_INTENT), encoding="utf-8")
    gateway = _FakeGateway()
    with _gateway_available():
        envelope = run_review(clip, intent_path=intent, allow_network=True, runner=gateway)
    result = envelope["result"]
    assert isinstance(result, dict)
    issues = result["issues"]
    assert isinstance(issues, list)
    first = issues[0]
    assert isinstance(first, dict)
    assert first.get("at_frame") == [2.0, 3.0]
    intent_summary = envelope["intent_summary"]
    assert isinstance(intent_summary, dict)
    assert intent_summary.get("case") == "motion_thing"


def test_an_invalid_result_from_the_gateway_fails_validation(tmp_path: Path) -> None:
    clip = _clip(tmp_path)
    intent = tmp_path / "i.json"
    intent.write_text(json.dumps(VALID_INTENT), encoding="utf-8")
    envelope = _envelope()
    envelope["result"] = {"summary": "broken"}
    with _gateway_available():
        try:
            run_review(clip, intent_path=intent, allow_network=True, runner=_FakeGateway(envelope))
        except ReviewError as exc:
            assert "missing key" in str(exc)
        else:
            raise AssertionError("an invalid result must fail validation")


def test_credentials_never_reach_stdout_or_evidence(tmp_path: Path) -> None:
    clip = _clip(tmp_path)
    intent = tmp_path / "i.json"
    intent.write_text(json.dumps(VALID_INTENT), encoding="utf-8")
    output = clip / "review-gemini-test.json"
    gateway = _FakeGateway()
    with _gateway_available():
        run_review(
            clip,
            intent_path=intent,
            allow_network=True,
            output=output,
            runner=gateway,
        )
    assert "GEMINI_API_KEY" not in output.read_text(encoding="utf-8")
    argv_text = " ".join(" ".join(call) for call in gateway.calls)
    assert "GEMINI_API_KEY" not in argv_text, "credentials must never be passed as arguments"


def test_the_evidence_file_is_the_validated_envelope(tmp_path: Path) -> None:
    """What lands on disk is what this tool checked, not the raw envelope."""
    clip = _clip(tmp_path)
    intent = tmp_path / "i.json"
    intent.write_text(json.dumps(VALID_INTENT), encoding="utf-8")
    output = clip / "review-gemini-validated.json"
    gateway = _FakeGateway()
    with _gateway_available():
        envelope = run_review(
            clip, intent_path=intent, allow_network=True, output=output, runner=gateway
        )
    stored = json.loads(output.read_text(encoding="utf-8"))
    assert stored["review_validated"] is True
    assert stored["intent_summary"] == envelope["intent_summary"]
    assert stored["result"]["issues"][0]["at_frame"] == [2.0, 3.0]


def test_the_stored_result_is_the_normalized_one(tmp_path: Path) -> None:
    """The provider's aliases (`frame`, `seconds`) are normalized away before
    anything is read or stored, so no consumer sees the raw model shape."""
    clip = _clip(tmp_path)
    intent = tmp_path / "i.json"
    intent.write_text(json.dumps(VALID_INTENT), encoding="utf-8")
    output = clip / "review-gemini-aliases.json"
    raw = _envelope()
    result = raw["result"]
    assert isinstance(result, dict)
    result["issues"] = [{"description": "pops", "frame": 7, "seconds": 1.5}]
    with _gateway_available():
        envelope = run_review(
            clip,
            intent_path=intent,
            allow_network=True,
            output=output,
            runner=_FakeGateway(raw),
        )
    returned = envelope["result"]
    assert isinstance(returned, dict)
    issues = returned["issues"]
    assert isinstance(issues, list)
    first = issues[0]
    assert isinstance(first, dict)
    assert first == {"description": "pops", "at_seconds": [1.5, 1.5], "at_frame": [7.0, 7.0]}
    assert json.loads(output.read_text(encoding="utf-8"))["result"]["issues"] == issues


def test_an_invalid_result_leaves_no_evidence_behind(tmp_path: Path) -> None:
    """The gateway writes --output before validation runs; an unchecked
    envelope must not survive as a review a later reader would trust."""
    clip = _clip(tmp_path)
    intent = tmp_path / "i.json"
    intent.write_text(json.dumps(VALID_INTENT), encoding="utf-8")
    output = clip / "review-gemini-invalid.json"
    broken = _envelope()
    broken["result"] = {"summary": "looks great"}  # a model that skipped the schema
    with _gateway_available():
        try:
            run_review(
                clip,
                intent_path=intent,
                allow_network=True,
                output=output,
                runner=_FakeGateway(broken),
            )
        except ReviewError:
            pass
        else:
            raise AssertionError("an invalid result must fail validation")
    assert not output.exists(), "an unvalidated envelope was left on disk as evidence"


def test_a_refused_review_keeps_an_earlier_evidence_file(tmp_path: Path) -> None:
    """The gateway never overwrites an earlier review by default and refuses
    instead; a refusal must not delete that earlier review either."""
    clip = _clip(tmp_path)
    intent = tmp_path / "i.json"
    intent.write_text(json.dumps(VALID_INTENT), encoding="utf-8")
    output = clip / "review-gemini-earlier.json"
    earlier = '{"kind": "deadeye-review", "review_id": "earlier"}'
    output.write_text(earlier, encoding="utf-8")

    def refuse(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="evidence exists")

    with _gateway_available():
        try:
            run_review(clip, intent_path=intent, allow_network=True, output=output, runner=refuse)
        except ReviewError as exc:
            assert "refused" in str(exc)
        else:
            raise AssertionError("a refusing gateway must fail the review")
    assert output.read_text(encoding="utf-8") == earlier, (
        "an earlier review was destroyed by a refused one"
    )


def test_a_gateway_refusal_cannot_own_the_terminal(tmp_path: Path) -> None:
    """The refusal path is where provider prose reaches the operator, and it
    is prose the provider (or the model behind it) wrote: the same flattening
    the success path applies, or a forged log line in a failed run's output."""

    def refuse(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            argv, 1, stdout="", stderr="\x1b[2Jprovider said no\nPASS core/fake is fine"
        )

    def garbage(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 0, stdout="\x1b[31m<not json>\n", stderr="")

    clip = _clip(tmp_path)
    intent = tmp_path / "i.json"
    intent.write_text(json.dumps(VALID_INTENT), encoding="utf-8")
    with _gateway_available():
        for runner, marker in ((refuse, "refused"), (garbage, "non-JSON")):
            try:
                run_review(clip, intent_path=intent, allow_network=True, runner=runner)
            except ReviewError as exc:
                message = str(exc)
                assert marker in message
                assert "\x1b" not in message, f"escape sequence survived: {message!r}"
                assert "\n" not in message, f"a forged line survived: {message!r}"
            else:
                raise AssertionError("a failing gateway must fail the review")


def test_terminal_safe_defangs_model_output() -> None:
    """Model text cannot repaint, hide, or forge a line in the operator's
    terminal, and cannot flood it either."""
    hostile = "\x1b[2K\rPASS core/fake_the_pass says it is fine\nissue: real"
    rendered = terminal_safe(hostile)
    assert "\x1b" not in rendered and "\r" not in rendered and "\n" not in rendered
    assert rendered == "[2K PASS core/fake_the_pass says it is fine issue: real"
    flooded = terminal_safe("x" * 5000)
    assert len(flooded) == video_review.MAX_PRINTED_CHARS + 3
    assert flooded.endswith("...")
    assert terminal_safe("keeps\nreadable text") == "keeps readable text"


def test_terminal_safe_cuts_between_graphemes_not_inside_one() -> None:
    """The truncation limit is counted in code points, and a code point is
    not a character: cutting at it can leave a bare combining accent, an
    orphan ZWJ, or half a flag on the operator's terminal."""
    limit = video_review.MAX_PRINTED_CHARS
    zwj = "\u200d"
    combining_acute = "\u0301"

    # A family emoji straddling the cut: the ZWJ and the last figure go with
    # the half already printed, never left dangling after the ellipsis.
    family = "\U0001f468" + zwj + "\U0001f469" + zwj + "\U0001f467"
    rendered = terminal_safe("a" * (limit - 1) + family + "tail")
    assert rendered.endswith("..."), rendered[-20:]
    assert zwj not in rendered, "an orphan ZWJ survived the cut"
    assert not rendered.startswith("a" * limit), "the cut kept a partial cluster"

    # A combining mark is the simplest case: on its own it is invisible, and
    # the only reason the code point before it is there.
    accented = terminal_safe("a" * (limit - 1) + "e" + combining_acute + "tail")
    assert not accented.startswith("a" * limit), accented[-5:]
    assert combining_acute not in accented, accented[-5:]

    # A flag is two regional indicators; one on its own is a letter box.
    flagged = terminal_safe("a" * (limit - 1) + "\U0001f1ef\U0001f1f5tail")
    assert "\U0001f1f5" not in flagged, flagged[-5:]

    # An even count is a whole number of flags: nothing is dropped.
    whole = "a" * (limit - 2) + "\U0001f1ef\U0001f1f5\U0001f1fa\U0001f1f8tail"
    assert whole.startswith("a" * (limit - 2)), "an intact pair was dropped"

    # ASCII is untouched, and text that needs no cut is returned whole.
    assert len(terminal_safe("x" * 5000)) == limit + 3
    assert terminal_safe("short and sweet") == "short and sweet"
    assert video_review._truncate_at_cluster("abc", 10) == "abc"
    assert video_review._truncate_at_cluster("abc", 0) == ""
    assert video_review._truncate_at_cluster(combining_acute, 1) == ""
    assert video_review._truncate_at_cluster("e" + combining_acute, 1) == "e"
    assert terminal_safe(combining_acute * (limit + 40)).endswith("...")


def test_the_cli_prints_sanitized_model_text() -> None:
    """The human-readable path is the one that renders model output raw."""
    import io
    from contextlib import redirect_stdout

    import review_video

    envelope = _envelope()
    result = envelope["result"]
    assert isinstance(result, dict)
    result["summary"] = "\x1b[31mreads well\x1b[0m"
    result["issues"] = [{"description": "clips\x07 at the shoulder", "at_frame": [2, 3]}]
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        code = review_video._print_result(envelope, Path("evidence.json"))
    assert code == 0
    printed = buffer.getvalue()
    assert "\x1b" not in printed and "\x07" not in printed
    assert printed.splitlines()[0] == "summary: [31mreads well [0m"
    assert "tokens: 3" in printed
    assert "evidence: evidence.json" in printed


@contextlib.contextmanager
def _gateway_available(present: bool = True) -> Generator[None]:
    """Context manager stubbing the gateway-on-PATH probe."""
    from unittest import mock

    with mock.patch.object(video_review, "deadeye_available", return_value=present):
        yield


def test_scalar_and_null_moments_normalize() -> None:
    from typing import cast

    from video_review import validate_result

    result_data = cast("dict[str, object]", _envelope()["result"])
    result_data["issues"] = [
        {"description": "pops at frame 9", "at_frame": 9},
        {"description": "whole-clip read", "at_frame": None, "at_seconds": None},
    ]
    result = validate_result(result_data)
    issues = result["issues"]
    assert isinstance(issues, list)
    first = issues[0]
    assert isinstance(first, dict)
    assert first.get("at_frame") == [9.0, 9.0]
    assert issues[1] == {"description": "whole-clip read"}


# Seeded grammar for the gateway-result boundary: validate_result is the
# offline backstop run on whatever the deadeye gateway printed, so hostile
# shapes must fail closed (ReviewError) or normalize, never crash. The pool
# carries the crash classes found by review: unbounded JSON ints that
# overflow float(), Infinity/NaN tokens where numbers belong, booleans,
# wrong containers, unknown/missing keys. A failure prints its seed and doc
# so the exact input can be pasted as the next fixed regression case.
_RESULT_VALUE_FRAGMENTS: list[object] = [
    "ok",
    "",
    0,
    1,
    -3,
    True,
    False,
    None,
    [],
    {},
    [1, 2],
    4.2,
    1e999,
    -(10**400),
    10**400,
    float("nan"),
    float("inf"),
    {"at_frame": 9},
]
_ISSUE_SHAPES: list[Callable[[object], object]] = [
    lambda v: {"description": v},
    lambda v: {"description": v, "at_frame": v},
    lambda v: {"description": v, "at_seconds": v},
    lambda v: {"description": v, "at_frame": [v, v]},
    lambda v: {"description": v, "seconds": v},
    lambda v: {"description": v, "start_frame": v, "end_frame": v},
    lambda v: {"description": v, "unexpected": v},
    lambda v: v,
]
_TOP_KEYS = (
    "summary",
    "strengths",
    "issues",
    "recommended_changes",
    "rubric_scores",
    "confidence",
    "limitations",
)


def _hostile_result(rng: random.Random) -> dict[str, object]:
    def value() -> object:
        return rng.choice(_RESULT_VALUE_FRAGMENTS)

    issues = []
    if rng.random() < 0.8:
        issues = [rng.choice(_ISSUE_SHAPES)(value()) for _ in range(rng.randrange(0, 3))]
    scores: dict[object, object] = {}
    if rng.random() < 0.8:
        scores = {rng.choice(["motion", "lighting", 7]): value() for _ in range(2)}
    doc: dict[str, object] = {
        key: rng.choice([value(), value()])
        if key in ("summary", "confidence")
        else (
            [value()]
            if key == "strengths"
            else (issues if key == "issues" else (scores if key == "rubric_scores" else [value()]))
        )
        for key in _TOP_KEYS
        if rng.random() < 0.95 or rng.random() < 0.5
    }
    if rng.random() < 0.2:
        doc["surprise"] = value()
    return doc


def test_fuzz_validate_result_never_crashes_on_hostile_gateway_output() -> None:
    """Seeded fuzzer over the deadeye result validator.

    Invariants per generated document: validate_result either raises
    ReviewError (fail closed) or returns the exact normalized shape; a
    returned confidence is a float in 0..1, every rubric score a float in
    0..5 or None, and every issue moment a finite number pair. An
    OverflowError, KeyError or TypeError on hostile bytes is a bug."""
    import math

    from video_review import validate_result

    normalized_keys = set(video_review.RESULT_KEYS)
    for seed in range(60):
        rng = random.Random(3000 + seed)
        doc = _hostile_result(rng)
        try:
            result = validate_result(doc)
        except ReviewError:
            continue
        assert set(result) == normalized_keys, f"seed {seed}: keys {sorted(result)}"
        summary = result["summary"]
        assert isinstance(summary, str) and summary.strip(), f"seed {seed}: {summary!r}"
        confidence = result["confidence"]
        assert isinstance(confidence, float) and 0.0 <= confidence <= 1.0, (
            f"seed {seed}: confidence {confidence!r}"
        )
        for key in ("strengths", "recommended_changes", "limitations"):
            strings = result[key]
            assert isinstance(strings, list), f"seed {seed}: {key} {strings!r}"
            assert all(isinstance(item, str) and item.strip() for item in strings), (
                f"seed {seed}: {key} {strings!r}"
            )
        scores = result["rubric_scores"]
        assert isinstance(scores, dict), f"seed {seed}: scores {scores!r}"
        for name, score in scores.items():
            assert isinstance(name, str), f"seed {seed}: score key {name!r}"
            assert score is None or (isinstance(score, float) and 0.0 <= score <= 5.0), (
                f"seed {seed}: score {name}={score!r}"
            )
        issues = result["issues"]
        assert isinstance(issues, list), f"seed {seed}: issues {issues!r}"
        for issue in issues:
            assert isinstance(issue, dict), f"seed {seed}: issue {issue!r}"
            assert set(issue) <= {"description", "at_seconds", "at_frame"}, (
                f"seed {seed}: issue keys {sorted(issue)}"
            )
            description = issue.get("description")
            assert isinstance(description, str) and description.strip(), issue
            for moment_key in ("at_seconds", "at_frame"):
                moment = issue.get(moment_key)
                if moment is None:
                    continue
                assert (
                    isinstance(moment, list)
                    and len(moment) == 2
                    and all(isinstance(bound, float) and math.isfinite(bound) for bound in moment)
                    and moment[0] <= moment[1]
                ), f"seed {seed}: {moment_key} {moment!r}"
                if moment_key == "at_frame":
                    assert moment[0] >= 0.0, f"seed {seed}: negative frame {moment!r}"
    print("PASS result_fuzz 60 hostile gateway results fail closed or normalize")


def test_gateway_output_is_decoded_as_utf8() -> None:
    """A verdict is prose (em dashes, accents, emoji), so the gateway's bytes
    are UTF-8 whatever the process locale says, and a byte that is not even
    UTF-8 must not cost the run its review."""
    script = r"printf 'the cuff \303\251 clips \360\237\216\211\n'; printf 'raw \xe9\n'"
    proc = video_review._default_runner(["/bin/sh", "-c", script], 10.0)
    assert "é" in proc.stdout and "\U0001f389" in proc.stdout, proc.stdout
    assert "raw" in proc.stdout


def main() -> int:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        test_scalar_and_null_moments_normalize()
        test_intent_requires_purpose()
        test_intent_text_round_trips()
        test_an_oversized_intent_is_refused_before_it_reaches_the_gateway(root)
        test_an_oversized_intent_file_is_refused(root)
        test_a_provider_name_cannot_escape_the_clip_folder(root)
        test_a_timeout_that_never_fires_is_refused_before_the_upload(root)
        test_a_model_identifier_must_be_a_plain_name(root)
        test_the_evidence_records_which_model_was_asked_for(root)
        test_consent_is_demanded_before_the_gateway_is_consulted(root)
        test_the_clip_and_intent_reach_the_gateway(root)
        test_a_missing_gateway_is_refused_with_the_install_route(root)
        test_the_envelope_result_is_validated_and_keeps_frame_moments(root)
        test_an_invalid_result_from_the_gateway_fails_validation(root)
        test_credentials_never_reach_stdout_or_evidence(root)
        test_the_evidence_file_is_the_validated_envelope(root)
        test_the_stored_result_is_the_normalized_one(root)
        test_an_invalid_result_leaves_no_evidence_behind(root)
        test_a_refused_review_keeps_an_earlier_evidence_file(root)
        test_a_gateway_refusal_cannot_own_the_terminal(root)
        test_terminal_safe_defangs_model_output()
        test_terminal_safe_cuts_between_graphemes_not_inside_one()
        test_the_cli_prints_sanitized_model_text()
        test_gateway_output_is_decoded_as_utf8()
        test_fuzz_validate_result_never_crashes_on_hostile_gateway_output()
    print("RESULT PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
