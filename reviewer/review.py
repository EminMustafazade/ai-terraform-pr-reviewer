#!/usr/bin/env python3
"""AI Terraform PR reviewer.

Collects the output of terraform fmt/validate, tflint, checkov and (optionally)
terraform plan, sends it with the PR diff to an LLM (Azure OpenAI or any
OpenAI-compatible API), and posts a single plain-English review comment on the pull request.

Only the Python standard library is used, so it runs on any GitHub runner
without a pip install.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

COMMENT_MARKER = "<!-- ai-terraform-pr-reviewer -->"
OPENAI_DEFAULT_BASE = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-5-mini"


@dataclass
class AIConfig:
    provider: str = "azure"  # "azure" (Azure OpenAI / AI Foundry) or "openai" (any OpenAI-compatible API)
    endpoint: str = ""
    api_key: str = ""
    model: str = DEFAULT_MODEL

    def missing(self) -> str:
        if not self.api_key:
            return "AI_API_KEY is not set"
        if self.provider == "azure" and not self.endpoint:
            return "AI_ENDPOINT is not set (needed for Azure OpenAI)"
        return ""

    def request_target(self) -> tuple[str, dict]:
        """Return the chat-completions URL and auth headers for this provider."""
        if self.provider == "azure":
            base = self.endpoint.rstrip("/")
            url = base if "/chat/completions" in base else f"{base}/openai/v1/chat/completions"
            return url, {"api-key": self.api_key}
        base = (self.endpoint or OPENAI_DEFAULT_BASE).rstrip("/")
        url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
        return url, {"Authorization": f"Bearer {self.api_key}"}
RISK_ORDER = ["none", "low", "medium", "high", "critical"]
MAX_DIFF_CHARS = 12000
MAX_FINDINGS_IN_PROMPT = 40


# --------------------------------------------------------------------------- #
# Finding model
# --------------------------------------------------------------------------- #
@dataclass
class Finding:
    tool: str
    rule: str
    message: str
    file: str = ""
    line: int | None = None
    resource: str = ""

    def location(self) -> str:
        if not self.file:
            return ""
        return f"{self.file}:{self.line}" if self.line else self.file


@dataclass
class ScanResults:
    findings: list[Finding] = field(default_factory=list)
    fmt_files: list[str] = field(default_factory=list)
    validate_ok: bool = True
    plan_summary: dict | None = None


# --------------------------------------------------------------------------- #
# Parsers for each tool's output
# --------------------------------------------------------------------------- #
def _load_json(path: str | None):
    if not path or not Path(path).is_file():
        return None
    text = Path(path).read_text(encoding="utf-8").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def parse_checkov(data) -> list[Finding]:
    """Checkov returns a dict for one framework, or a list for several."""
    if data is None:
        return []
    reports = data if isinstance(data, list) else [data]
    out: list[Finding] = []
    for report in reports:
        failed = (report.get("results") or {}).get("failed_checks") or []
        for c in failed:
            lines = c.get("file_line_range") or []
            out.append(
                Finding(
                    tool="checkov",
                    rule=c.get("check_id", ""),
                    message=c.get("check_name", ""),
                    file=(c.get("file_path") or "").lstrip("/"),
                    line=lines[0] if lines else None,
                    resource=c.get("resource", ""),
                )
            )
    return out


def parse_tflint(data) -> list[Finding]:
    if not data:
        return []
    out = []
    for issue in data.get("issues") or []:
        rng = issue.get("range") or {}
        out.append(
            Finding(
                tool="tflint",
                rule=(issue.get("rule") or {}).get("name", ""),
                message=issue.get("message", ""),
                file=rng.get("filename", ""),
                line=(rng.get("start") or {}).get("line"),
            )
        )
    return out


def parse_validate(data) -> tuple[bool, list[Finding]]:
    if not data:
        return True, []
    out = []
    for d in data.get("diagnostics") or []:
        if d.get("severity") != "error":
            continue
        rng = d.get("range") or {}
        out.append(
            Finding(
                tool="terraform validate",
                rule="validate",
                message=f"{d.get('summary', '')} {d.get('detail', '')}".strip(),
                file=rng.get("filename", ""),
                line=(rng.get("start") or {}).get("line"),
            )
        )
    return bool(data.get("valid", True)), out


def parse_fmt(path: str | None) -> list[str]:
    """`terraform fmt -check -recursive` prints one unformatted file per line."""
    if not path or not Path(path).is_file():
        return []
    return [l.strip() for l in Path(path).read_text().splitlines() if l.strip()]


def summarize_plan(data) -> dict | None:
    """Count planned actions and call out anything destructive."""
    if not data:
        return None
    counts = {"create": 0, "update": 0, "delete": 0, "replace": 0}
    destructive = []
    for rc in data.get("resource_changes") or []:
        actions = (rc.get("change") or {}).get("actions") or []
        if actions == ["no-op"] or actions == ["read"]:
            continue
        if "delete" in actions and "create" in actions:
            counts["replace"] += 1
            destructive.append(f"{rc.get('address')} (replace)")
        elif "delete" in actions:
            counts["delete"] += 1
            destructive.append(f"{rc.get('address')} (delete)")
        elif "create" in actions:
            counts["create"] += 1
        elif "update" in actions:
            counts["update"] += 1
    return {"counts": counts, "destructive": destructive}


def collect(args) -> ScanResults:
    res = ScanResults()
    res.findings += parse_checkov(_load_json(args.checkov_json))
    res.findings += parse_tflint(_load_json(args.tflint_json))
    ok, vfind = parse_validate(_load_json(args.validate_json))
    res.validate_ok = ok
    res.findings += vfind
    res.fmt_files = parse_fmt(args.fmt_output)
    res.plan_summary = summarize_plan(_load_json(args.plan_json))
    return res


# --------------------------------------------------------------------------- #
# Prompt + model call
# --------------------------------------------------------------------------- #
SYSTEM_PROMPT = """You are a senior Azure cloud and DevOps engineer reviewing a Terraform pull request.
You get the PR diff and the raw findings from terraform validate, tflint and checkov,
and sometimes a summary of terraform plan.

Your job:
- Explain in plain English what this change actually does to the infrastructure.
- Pick out the findings that matter for THIS change (security exposure, data loss,
  cost, outages). Ignore noise and duplicates. Do not invent problems that are not
  supported by the diff or the findings.
- For each important issue, say why it matters in one or two sentences and give a
  concrete fix, ideally as a short HCL snippet.
- Rate overall risk: none, low, medium, high or critical. Anything that exposes
  management ports or data to the internet, or deletes/replaces stateful resources,
  is at least high.

Reply with JSON only, no markdown fences, in exactly this shape:
{
  "risk_level": "none|low|medium|high|critical",
  "summary": "2-4 sentences on what the PR changes and the main risk",
  "findings": [
    {"title": "short title", "severity": "low|medium|high|critical",
     "file": "path or empty", "line": 0,
     "why": "why it matters", "fix": "how to fix, HCL allowed"}
  ],
  "good_practices": ["things the PR does well, optional, max 3"]
}
Return at most 6 findings, most severe first."""


def build_user_prompt(diff: str, res: ScanResults) -> str:
    if len(diff) > MAX_DIFF_CHARS:
        diff = diff[:MAX_DIFF_CHARS] + "\n... (diff truncated)"
    findings = [
        {
            "tool": f.tool,
            "rule": f.rule,
            "message": f.message,
            "location": f.location(),
            "resource": f.resource,
        }
        for f in res.findings[:MAX_FINDINGS_IN_PROMPT]
    ]
    payload = {
        "terraform_validate_ok": res.validate_ok,
        "unformatted_files": res.fmt_files,
        "scanner_findings": findings,
        "scanner_findings_total": len(res.findings),
        "plan_summary": res.plan_summary,
    }
    return (
        "PR diff (Terraform files only):\n```diff\n"
        + (diff or "(no diff provided)")
        + "\n```\n\nTool results:\n```json\n"
        + json.dumps(payload, indent=2)
        + "\n```"
    )


def _http(method: str, url: str, token: str | None, body: dict | None = None, timeout=60,
          headers: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
        req.add_header("Accept", "application/vnd.github+json")
    else:
        req.add_header("Accept", "application/json")
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "ai-terraform-pr-reviewer")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8", errors="replace")
        status = getattr(r, "status", "?")
        ctype = r.headers.get("Content-Type", "")
    if not raw.strip():
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass
    # Some endpoints answer with server-sent events even without stream=true.
    if "data:" in raw:
        chunks = [l[5:].strip() for l in raw.splitlines() if l.startswith("data:")]
        chunks = [c for c in chunks if c and c != "[DONE]"]
        if chunks:
            try:
                parsed = [json.loads(c) for c in chunks]
                if len(parsed) == 1:
                    return parsed[0]
                text = "".join(
                    ((p.get("choices") or [{}])[0].get("delta") or {}).get("content") or "" for p in parsed
                )
                return {"choices": [{"message": {"content": text}}]}
            except json.JSONDecodeError:
                pass
    print(f"::group::Non-JSON response from {method} {url} (HTTP {status}, {ctype})", file=sys.stderr)
    print(raw[:1500], file=sys.stderr)
    print("::endgroup::", file=sys.stderr)
    raise RuntimeError(f"non-JSON response (HTTP {status}, {ctype or 'no content-type'})")


def _loads_lenient(text: str) -> dict:
    """json.loads that tolerates raw newlines/tabs inside strings (strict=False)."""
    return json.loads(text, strict=False)


def parse_model_json(text: str) -> dict:
    """Models sometimes wrap JSON in fences, add chatter, or put raw newlines
    in strings (multi-line HCL). Try progressively looser ways to read it."""
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    data = None
    try:
        data = _loads_lenient(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end == -1:
            raise ValueError("no JSON object in model reply")
        data = _loads_lenient(text[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError("model reply is not a JSON object")
    if data.get("risk_level") not in RISK_ORDER:
        data["risk_level"] = "medium"
    if not isinstance(data.get("findings"), list):
        data["findings"] = []
    data.setdefault("summary", "")
    return data


def ask_model(cfg: AIConfig, user_prompt: str, attempts: int = 2) -> dict:
    url, auth = cfg.request_target()
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt},
    ]
    last_err: Exception | None = None
    for attempt in range(1, attempts + 1):
        body = {
            "model": cfg.model,
            "response_format": {"type": "json_object"},
            "messages": messages,
        }
        resp = _http("POST", url, None, body, timeout=120, headers=auth)
        content = resp["choices"][0]["message"]["content"] or ""
        try:
            return parse_model_json(content)
        except (ValueError, json.JSONDecodeError) as e:
            last_err = e
            print(f"::warning::Model reply was not valid JSON (attempt {attempt}): {e}", file=sys.stderr)
            print("::group::Raw model reply", file=sys.stderr)
            print(content[:4000], file=sys.stderr)
            print("::endgroup::", file=sys.stderr)
            messages = messages + [
                {"role": "assistant", "content": content},
                {"role": "user", "content": "That was not valid JSON. Reply again with only the JSON object. "
                 "Escape newlines inside strings as \\n."},
            ]
    raise ValueError(f"invalid JSON from model after {attempts} attempts: {last_err}")


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #
BADGE = {
    "none": "NONE",
    "low": "LOW",
    "medium": "MEDIUM",
    "high": "HIGH",
    "critical": "CRITICAL",
}


def render_scan_table(res: ScanResults) -> str:
    by_tool: dict[str, int] = {}
    for f in res.findings:
        by_tool[f.tool] = by_tool.get(f.tool, 0) + 1
    rows = [
        "| Check | Result |",
        "|---|---|",
        f"| terraform validate | {'pass' if res.validate_ok else 'FAIL'} |",
        f"| terraform fmt | {'pass' if not res.fmt_files else f'{len(res.fmt_files)} file(s) need formatting'} |",
        f"| tflint | {by_tool.get('tflint', 0)} issue(s) |",
        f"| checkov | {by_tool.get('checkov', 0)} failed check(s) |",
    ]
    if res.plan_summary:
        c = res.plan_summary["counts"]
        rows.append(
            f"| terraform plan | +{c['create']} ~{c['update']} -{c['delete']} "
            f"replace {c['replace']} |"
        )
    return "\n".join(rows)


def render_raw_findings(res: ScanResults) -> str:
    if not res.findings:
        return ""
    lines = ["<details><summary>All scanner findings</summary>", ""]
    for f in res.findings:
        loc = f" `{f.location()}`" if f.location() else ""
        lines.append(f"- **{f.tool}** `{f.rule}`{loc}: {f.message}")
    lines += ["", "</details>"]
    return "\n".join(lines)


def render_comment(ai: dict | None, res: ScanResults, model: str, error: str = "",
                   provider: str = "azure") -> str:
    parts = [COMMENT_MARKER, "## AI Terraform Review", ""]
    if ai:
        parts.append(f"**Risk level: {BADGE[ai['risk_level']]}**")
        parts += ["", ai.get("summary", ""), ""]
        if res.plan_summary and res.plan_summary["destructive"]:
            parts.append("**Destructive changes in plan:** " + ", ".join(
                f"`{d}`" for d in res.plan_summary["destructive"]))
            parts.append("")
        if ai["findings"]:
            parts.append("### What to fix")
            for i, f in enumerate(ai["findings"], 1):
                loc = ""
                if f.get("file"):
                    loc = f" (`{f['file']}" + (f":{f['line']}" if f.get("line") else "") + "`)"
                sev = str(f.get("severity", "")).upper()
                parts.append(f"**{i}. {f.get('title', '')}** [{sev}]{loc}")
                parts.append("")
                parts.append(f"Why: {f.get('why', '')}")
                parts.append("")
                fix = f.get("fix", "")
                if fix:
                    if "\n" in fix or "=" in fix:
                        fix_body = fix.strip().strip("`")
                        fix_body = re.sub(r"^(hcl|terraform)\n", "", fix_body)
                        parts.append("Fix:\n```hcl\n" + fix_body + "\n```")
                    else:
                        parts.append(f"Fix: {fix}")
                parts.append("")
        good = ai.get("good_practices") or []
        if good:
            parts.append("### Looks good")
            parts += [f"- {g}" for g in good[:3]]
            parts.append("")
    else:
        parts.append("AI summary unavailable" + (f": {error}" if error else "") + ". Scanner results below.")
        parts.append("")

    parts += ["### Checks", render_scan_table(res), ""]
    raw = render_raw_findings(res)
    if raw:
        parts += [raw, ""]
    via = "Azure OpenAI" if provider == "azure" else "an OpenAI-compatible API"
    parts.append(f"<sub>Generated by ai-terraform-pr-reviewer using `{model}` via {via}. "
                 "AI output can be wrong, so treat it as a second pair of eyes, not an approval.</sub>")
    return "\n".join(parts)


# --------------------------------------------------------------------------- #
# GitHub comment upsert
# --------------------------------------------------------------------------- #
def pr_number_from_event() -> int | None:
    path = os.environ.get("GITHUB_EVENT_PATH")
    if not path or not Path(path).is_file():
        return None
    event = json.loads(Path(path).read_text())
    return (event.get("pull_request") or {}).get("number")


def upsert_comment(repo: str, pr: int, token: str, body: str) -> str:
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    url = f"{api}/repos/{repo}/issues/{pr}/comments?per_page=100"
    existing = _http("GET", url, token) or []
    for c in existing:
        if COMMENT_MARKER in (c.get("body") or ""):
            _http("PATCH", f"{api}/repos/{repo}/issues/comments/{c['id']}", token, {"body": body})
            return "updated"
    _http("POST", f"{api}/repos/{repo}/issues/{pr}/comments", token, {"body": body})
    return "created"


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--diff", help="file containing the PR diff")
    p.add_argument("--checkov-json")
    p.add_argument("--tflint-json")
    p.add_argument("--validate-json")
    p.add_argument("--fmt-output")
    p.add_argument("--plan-json")
    p.add_argument("--provider", default=os.environ.get("AI_PROVIDER") or "azure", choices=["azure", "openai"])
    p.add_argument("--endpoint", default=os.environ.get("AI_ENDPOINT", ""),
                   help="Azure OpenAI resource endpoint, or base URL of an OpenAI-compatible API")
    p.add_argument("--model", default=os.environ.get("AI_MODEL") or DEFAULT_MODEL,
                   help="model name (for Azure: the deployment name)")
    p.add_argument("--fail-on", default="none", choices=RISK_ORDER,
                   help="exit 1 if AI risk level is at or above this (none = never fail)")
    p.add_argument("--dry-run", action="store_true", help="print the comment instead of posting")
    p.add_argument("--no-ai", action="store_true", help="skip the model call")
    args = p.parse_args(argv)

    res = collect(args)
    diff = Path(args.diff).read_text() if args.diff and Path(args.diff).is_file() else ""
    token = os.environ.get("GITHUB_TOKEN", "")
    cfg = AIConfig(args.provider, args.endpoint, os.environ.get("AI_API_KEY", ""), args.model)

    ai, err = None, ""
    if not args.no_ai:
        if cfg.missing():
            err = f"AI not configured ({cfg.missing()})"
        else:
            try:
                ai = ask_model(cfg, build_user_prompt(diff, res))
            except urllib.error.HTTPError as e:
                detail = e.read().decode("utf-8", errors="replace")[:300] if e.fp else ""
                err = f"model call failed (HTTP {e.code})"
                print(f"::group::Model HTTP error body\n{detail}\n::endgroup::", file=sys.stderr)
            except Exception as e:  # noqa: BLE001 - never block the PR on the AI step
                err = f"model call failed ({type(e).__name__}: {str(e)[:200]})"
    if err:
        print(f"::warning::{err}", file=sys.stderr)

    body = render_comment(ai, res, args.model, err, args.provider)

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(body.replace(COMMENT_MARKER, "") + "\n")

    if args.dry_run:
        print(body)
    else:
        pr = pr_number_from_event()
        repo = os.environ.get("GITHUB_REPOSITORY")
        if pr and repo and token:
            print(f"PR comment {upsert_comment(repo, pr, token, body)} on #{pr}")
        else:
            print("Not running on a pull_request event; printing comment instead.\n")
            print(body)

    risk = ai["risk_level"] if ai else "none"
    if args.fail_on != "none" and RISK_ORDER.index(risk) >= RISK_ORDER.index(args.fail_on):
        print(f"::error::Risk level {risk} is at or above fail-on threshold {args.fail_on}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
