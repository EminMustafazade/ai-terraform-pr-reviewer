import io
import json
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "reviewer"))
import review  # noqa: E402

FIX = Path(__file__).parent / "fixtures"

FAKE_AI = {
    "risk_level": "critical",
    "summary": "Opens RDP to the internet and adds a VM with a hardcoded password.",
    "findings": [
        {
            "title": "RDP open to the internet",
            "severity": "critical",
            "file": "infra/main.tf",
            "line": 36,
            "why": "Port 3389 from * is brute-forced within minutes.",
            "fix": 'source_address_prefix = "203.0.113.10/32"',
        },
        {
            "title": "Hardcoded admin password",
            "severity": "high",
            "file": "infra/vm.tf",
            "line": 46,
            "why": "The password is in git history.",
            "fix": "Remove the default and read it from Key Vault.",
        },
    ],
    "good_practices": ["Uses Standard SKU public IP"],
}


def args_for_fixtures(**over):
    base = dict(
        diff=str(FIX / "pr.diff"),
        checkov_json=str(FIX / "checkov.json"),
        tflint_json=str(FIX / "tflint.json"),
        validate_json=str(FIX / "validate.json"),
        fmt_output=str(FIX / "fmt.txt"),
        plan_json=None,
    )
    base.update(over)
    return type("A", (), base)


# ---------------- parsers ----------------
def test_parse_checkov_real_output():
    f = review.parse_checkov(json.loads((FIX / "checkov.json").read_text()))
    ids = {x.rule for x in f}
    assert "CKV_AZURE_9" in ids  # RDP from internet
    assert "CKV_AZURE_44" in ids  # old TLS
    assert all(x.tool == "checkov" for x in f)


def test_parse_checkov_list_form_and_empty():
    single = {"results": {"failed_checks": [{"check_id": "X", "check_name": "n", "file_path": "/a.tf", "file_line_range": [3, 9]}]}}
    out = review.parse_checkov([single, {"summary": {}}])
    assert len(out) == 1 and out[0].file == "a.tf" and out[0].line == 3
    assert review.parse_checkov(None) == []


def test_parse_tflint_real_output():
    f = review.parse_tflint(json.loads((FIX / "tflint.json").read_text()))
    assert f[0].rule == "terraform_unused_declarations"
    assert f[0].line == 50


def test_parse_validate_errors():
    data = {"valid": False, "diagnostics": [
        {"severity": "error", "summary": "Missing arg", "detail": "x", "range": {"filename": "m.tf", "start": {"line": 4}}},
        {"severity": "warning", "summary": "ignore me"},
    ]}
    ok, f = review.parse_validate(data)
    assert ok is False and len(f) == 1 and f[0].location() == "m.tf:4"


def test_parse_fmt():
    assert review.parse_fmt(str(FIX / "fmt.txt")) == ["main.tf", "vm.tf"]


def test_summarize_plan_flags_destructive():
    plan = {"resource_changes": [
        {"address": "a.new", "change": {"actions": ["create"]}},
        {"address": "b.db", "change": {"actions": ["delete", "create"]}},
        {"address": "c.old", "change": {"actions": ["delete"]}},
        {"address": "d.same", "change": {"actions": ["no-op"]}},
        {"address": "e.tag", "change": {"actions": ["update"]}},
    ]}
    s = review.summarize_plan(plan)
    assert s["counts"] == {"create": 1, "update": 1, "delete": 1, "replace": 1}
    assert "b.db (replace)" in s["destructive"] and "c.old (delete)" in s["destructive"]


# ---------------- model reply handling ----------------
def test_parse_model_json_with_fences_and_bad_risk():
    raw = "Sure!\n```json\n{\"risk_level\": \"scary\", \"summary\": \"s\"}\n```"
    d = review.parse_model_json(raw)
    assert d["risk_level"] == "medium" and d["findings"] == []


def test_parse_model_json_no_object():
    with pytest.raises(ValueError):
        review.parse_model_json("no json here")


def test_prompt_truncates_large_diff():
    res = review.ScanResults()
    p = review.build_user_prompt("x" * (review.MAX_DIFF_CHARS + 500), res)
    assert "(diff truncated)" in p


# ---------------- rendering ----------------
def test_render_comment_with_ai():
    res = review.collect(args_for_fixtures())
    body = review.render_comment(FAKE_AI, res, "openai/gpt-4o-mini")
    assert body.startswith(review.COMMENT_MARKER)
    assert "Risk level: CRITICAL" in body
    assert "RDP open to the internet" in body
    assert "```hcl" in body  # HCL fix rendered as code
    assert "| checkov | 8 failed check(s) |" in body
    assert "2 file(s) need formatting" in body


def test_render_comment_without_ai_falls_back():
    res = review.collect(args_for_fixtures())
    body = review.render_comment(None, res, "m", "model call failed (HTTP 429)")
    assert "AI summary unavailable: model call failed (HTTP 429)" in body
    assert "CKV_AZURE_9" in body


# ---------------- main flow ----------------
AZ = review.AIConfig("azure", "https://my-aoai.openai.azure.com/", "k", "gpt-5-mini")


@pytest.fixture(autouse=True)
def ai_env(monkeypatch):
    monkeypatch.setenv("AI_API_KEY", "k")
    monkeypatch.setenv("AI_ENDPOINT", "https://my-aoai.openai.azure.com/")
    monkeypatch.delenv("AI_PROVIDER", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)


def test_main_dry_run_with_mocked_model(capsys, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    a = args_for_fixtures()
    with mock.patch.object(review, "ask_model", return_value=FAKE_AI) as m:
        rc = review.main([
            "--diff", a.diff, "--checkov-json", a.checkov_json, "--tflint-json", a.tflint_json,
            "--validate-json", a.validate_json, "--fmt-output", a.fmt_output, "--dry-run",
        ])
    assert rc == 0
    prompt = m.call_args.args[1]
    assert "allow-rdp-vendor" in prompt  # diff made it into the prompt
    assert "CKV_AZURE_9" in prompt
    assert "Risk level: CRITICAL" in capsys.readouterr().out


def test_main_fail_on_threshold(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    with mock.patch.object(review, "ask_model", return_value=FAKE_AI):
        assert review.main(["--dry-run", "--fail-on", "high"]) == 1
    with mock.patch.object(review, "ask_model", return_value={**FAKE_AI, "risk_level": "low"}):
        assert review.main(["--dry-run", "--fail-on", "high"]) == 0


def test_main_model_error_never_blocks(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    with mock.patch.object(review, "ask_model", side_effect=TimeoutError()):
        assert review.main(["--dry-run", "--fail-on", "low"]) == 0
    assert "AI summary unavailable" in capsys.readouterr().out


def test_upsert_updates_existing_comment(monkeypatch):
    calls = []

    def fake_http(method, url, token, body=None, timeout=60, headers=None):
        calls.append((method, url))
        if method == "GET":
            return [{"id": 1, "body": "other"}, {"id": 42, "body": review.COMMENT_MARKER + " old"}]
        return {}

    monkeypatch.setattr(review, "_http", fake_http)
    assert review.upsert_comment("o/r", 7, "t", "new") == "updated"
    assert calls[-1] == ("PATCH", "https://api.github.com/repos/o/r/issues/comments/42")


def test_upsert_creates_when_missing(monkeypatch):
    monkeypatch.setattr(review, "_http", lambda m, u, t, b=None, timeout=60, headers=None: [] if m == "GET" else {})
    assert review.upsert_comment("o/r", 7, "t", "new") == "created"


def test_ask_model_request_shape(monkeypatch):
    captured = {}

    class Resp(io.BytesIO):
        status = 200
        headers = {"Content-Type": "application/json"}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout):
        captured["url"] = req.full_url
        captured["auth"] = req.get_header("Authorization")
        captured["apikey"] = req.get_header("Api-key")
        captured["body"] = json.loads(req.data)
        reply = {"choices": [{"message": {"content": json.dumps(FAKE_AI)}}]}
        return Resp(json.dumps(reply).encode())

    monkeypatch.setattr(review.urllib.request, "urlopen", fake_urlopen)
    out = review.ask_model(AZ, "prompt")
    assert out["risk_level"] == "critical"
    assert captured["url"] == "https://my-aoai.openai.azure.com/openai/v1/chat/completions"
    assert captured["apikey"] == "k"
    assert captured["auth"] is None
    assert captured["body"]["model"] == "gpt-5-mini"
    assert captured["body"]["messages"][0]["role"] == "system"


def test_parse_model_json_raw_newlines_in_strings():
    raw = '{"risk_level": "high", "summary": "s", "findings": [{"title": "t", "fix": "resource \\"x\\" {\n  a = 1\n}"}]}'
    d = review.parse_model_json(raw)
    assert d["risk_level"] == "high"
    assert "a = 1" in d["findings"][0]["fix"]


def test_ask_model_retries_on_bad_json(monkeypatch):
    replies = iter(["not json at all", json.dumps(FAKE_AI)])
    sent = []

    def fake_http(method, url, token, body=None, timeout=60, headers=None):
        sent.append(body)
        return {"choices": [{"message": {"content": next(replies)}}]}

    monkeypatch.setattr(review, "_http", fake_http)
    out = review.ask_model(AZ, "p")
    assert out["risk_level"] == "critical"
    assert len(sent) == 2
    assert sent[1]["messages"][-1]["role"] == "user"
    assert sent[0]["response_format"] == {"type": "json_object"}


def test_http_handles_sse_stream(monkeypatch):
    class Resp(io.BytesIO):
        status = 200
        headers = {"Content-Type": "text/event-stream"}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    sse = (
        'data: {"choices":[{"delta":{"content":"{\\"risk_level\\":"}}]}\n\n'
        'data: {"choices":[{"delta":{"content":" \\"high\\"}"}}]}\n\n'
        "data: [DONE]\n"
    )
    monkeypatch.setattr(review.urllib.request, "urlopen", lambda req, timeout: Resp(sse.encode()))
    assert review.ask_model(AZ, "p")["risk_level"] == "high"


def test_http_non_json_raises_clear_error(monkeypatch):
    class Resp(io.BytesIO):
        status = 200
        headers = {"Content-Type": "text/html"}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(review.urllib.request, "urlopen", lambda req, timeout: Resp(b"<html>nope</html>"))
    with pytest.raises(RuntimeError, match="non-JSON response"):
        review._http("GET", "https://x", "t")


def test_openai_compatible_target():
    url, h = review.AIConfig("openai", "", "sk", "gpt-5-mini").request_target()
    assert url == "https://api.openai.com/v1/chat/completions" and h == {"Authorization": "Bearer sk"}
    url, _ = review.AIConfig("openai", "https://example.com/v1/", "sk").request_target()
    assert url == "https://example.com/v1/chat/completions"


def test_azure_full_url_is_used_as_is():
    full = "https://x.openai.azure.com/openai/deployments/d/chat/completions?api-version=2024-10-21"
    url, h = review.AIConfig("azure", full, "k").request_target()
    assert url == full and h == {"api-key": "k"}


def test_not_configured_skips_ai_and_never_fails(monkeypatch, capsys):
    monkeypatch.delenv("AI_API_KEY")
    with mock.patch.object(review, "ask_model") as m:
        assert review.main(["--dry-run", "--fail-on", "low"]) == 0
    m.assert_not_called()
    assert "AI not configured (AI_API_KEY is not set)" in capsys.readouterr().out
