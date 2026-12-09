"""Model providers.

Live providers call the vendor HTTP APIs with the standard library only (no SDKs), reading
API keys from environment variables at call time. Keys are never logged or written to disk.

Model ids are always supplied by the user (``provider:model_id``); none are hard-coded,
because vendor model names change faster than a benchmark does.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Protocol

KEY_ENV = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "google": "GOOGLE_API_KEY",
    "bedrock": "AWS_BEARER_TOKEN_BEDROCK",
}
REGION_ENVS = ("AWS_REGION", "AWS_DEFAULT_REGION")
API_PROVIDERS = ("anthropic", "openai", "google", "bedrock")

# Per-thread record of the token usage of the most recent API call. API providers set it;
# the runner reads and clears it with pop_usage(). Thread-local so parallel workers never mix.
_usage = threading.local()


def _set_usage(input_tokens, output_tokens) -> None:
    def _n(v):
        return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    _usage.last = (_n(input_tokens), _n(output_tokens))


def pop_usage():
    """Return (input_tokens, output_tokens) of this thread's last API call (or None), then clear."""
    val = getattr(_usage, "last", None)
    _usage.last = None
    return val


def is_api_spec(spec: str) -> bool:
    """True for provider specs that send data to a vendor API (not mock, replay or CLI agents)."""
    return spec.split(":", 1)[0] in API_PROVIDERS


class Provider(Protocol):
    name: str

    def complete(self, system: str, prompt: str, max_tokens: int) -> str: ...


class ProviderError(RuntimeError):
    pass


def _post_json(url: str, headers: dict[str, str], body: dict, timeout: float = 180.0, retries: int = 3) -> dict:
    data = json.dumps(body).encode("utf-8")
    last: Exception | None = None
    for attempt in range(retries):
        req = urllib.request.Request(url, data=data, headers={"content-type": "application/json", **headers})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            last = ProviderError(f"HTTP {exc.code}: {detail}")
            if exc.code not in (408, 429, 500, 502, 503, 504, 529):
                break
        except (urllib.error.URLError, TimeoutError) as exc:
            last = ProviderError(f"network error: {exc}")
        time.sleep(2 ** attempt * 2)
    raise last or ProviderError("request failed")


def _key(provider: str) -> str:
    env = KEY_ENV[provider]
    val = os.environ.get(env)
    if not val:
        raise ProviderError(f"{env} is not set")
    return val


@dataclass
class AnthropicProvider:
    model: str
    temperature: float | None = None
    seed: int | None = None  # the Messages API has no seed; accepted for a uniform interface

    @property
    def name(self) -> str:
        return f"anthropic:{self.model}"

    def complete(self, system: str, prompt: str, max_tokens: int) -> str:
        body: dict = {
            "model": self.model,
            "max_tokens": max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": prompt}],
        }
        if self.temperature is not None:
            body["temperature"] = self.temperature
        out = _post_json(
            "https://api.anthropic.com/v1/messages",
            {"x-api-key": _key("anthropic"), "anthropic-version": "2023-06-01"},
            body,
        )
        u = out.get("usage") or {}
        _set_usage(u.get("input_tokens"), u.get("output_tokens"))
        return "".join(b.get("text", "") for b in out.get("content", []) if b.get("type") == "text")


@dataclass
class OpenAIProvider:
    model: str
    temperature: float | None = None  # some reasoning models reject temperature
    seed: int | None = None

    @property
    def name(self) -> str:
        return f"openai:{self.model}"

    def complete(self, system: str, prompt: str, max_tokens: int) -> str:
        body: dict = {
            "model": self.model,
            "max_completion_tokens": max_tokens,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
            "store": False,  # never ask the provider to retain the request or response
        }
        if self.temperature is not None:
            body["temperature"] = self.temperature
        if self.seed is not None:
            body["seed"] = self.seed
        out = _post_json(
            "https://api.openai.com/v1/chat/completions",
            {"authorization": f"Bearer {_key('openai')}"},
            body,
        )
        u = out.get("usage") or {}
        _set_usage(u.get("prompt_tokens"), u.get("completion_tokens"))
        return out["choices"][0]["message"].get("content") or ""


@dataclass
class GoogleProvider:
    model: str
    temperature: float | None = None
    seed: int | None = None

    @property
    def name(self) -> str:
        return f"google:{self.model}"

    def complete(self, system: str, prompt: str, max_tokens: int) -> str:
        gen: dict = {"maxOutputTokens": max_tokens}
        if self.temperature is not None:
            gen["temperature"] = self.temperature
        if self.seed is not None:
            gen["seed"] = self.seed
        out = _post_json(
            f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent",
            {"x-goog-api-key": _key("google")},
            {
                "systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": gen,
            },
        )
        um = out.get("usageMetadata") or {}
        outt = um.get("candidatesTokenCount")
        think = um.get("thoughtsTokenCount")  # billed as output
        if isinstance(think, int) and not isinstance(think, bool):
            outt = (outt if isinstance(outt, int) else 0) + think
        _set_usage(um.get("promptTokenCount"), outt)
        cands = out.get("candidates") or []
        if not cands:
            raise ProviderError(f"no candidates returned: {str(out)[:200]}")
        return "".join(p.get("text", "") for p in cands[0].get("content", {}).get("parts", []))


@dataclass
class BedrockProvider:
    """Amazon Bedrock Runtime Converse API with a bearer token (AWS_BEARER_TOKEN_BEDROCK).
    Region from AWS_REGION or AWS_DEFAULT_REGION. SigV4 / profile auth is not supported yet."""

    model: str
    temperature: float | None = None
    seed: int | None = None  # Converse has no portable seed field

    @property
    def name(self) -> str:
        return f"bedrock:{self.model}"

    def complete(self, system: str, prompt: str, max_tokens: int) -> str:
        token = os.environ.get(KEY_ENV["bedrock"])
        if not token:
            raise ProviderError(f"{KEY_ENV['bedrock']} is not set; SigV4 profiles are not supported yet")
        region = next((os.environ[e] for e in REGION_ENVS if os.environ.get(e)), None)
        if not region:
            raise ProviderError("AWS_REGION (or AWS_DEFAULT_REGION) is not set")
        cfg: dict = {"maxTokens": max_tokens}
        if self.temperature is not None:
            cfg["temperature"] = self.temperature
        url = (f"https://bedrock-runtime.{region}.amazonaws.com/model/"
               f"{urllib.parse.quote(self.model, safe='')}/converse")
        out = _post_json(
            url,
            {"authorization": f"Bearer {token}"},
            {
                "system": [{"text": system}],
                "messages": [{"role": "user", "content": [{"text": prompt}]}],
                "inferenceConfig": cfg,
            },
        )
        u = out.get("usage") or {}
        _set_usage(u.get("inputTokens"), u.get("outputTokens"))
        blocks = ((out.get("output") or {}).get("message") or {}).get("content") or []
        return "".join(b.get("text", "") for b in blocks if isinstance(b, dict))


# --------------------------------------------------------------------------
# Subscription command-line agents (no API key; uses the CLI's own sign-in).
# Settings are less controlled than the APIs: the CLI's own system prompt,
# user-level instructions and default reasoning effort apply.
# --------------------------------------------------------------------------
@dataclass
class CodexCLIProvider:
    """OpenAI Codex CLI (`codex exec`), read-only sandbox, run in an empty directory."""

    model: str = "default"
    reasoning_effort: str | None = None
    binary: str | None = None
    reported_model: str | None = None

    @property
    def name(self) -> str:
        return f"codex-cli:{self.reported_model or self.model}"

    def complete(self, system: str, prompt: str, max_tokens: int) -> str:
        import re
        import shutil
        import subprocess
        import tempfile

        exe = self.binary or os.environ.get("MGEVAL_CODEX_BIN") or shutil.which("codex")
        if not exe:
            raise ProviderError("codex CLI not found (set MGEVAL_CODEX_BIN)")
        with tempfile.TemporaryDirectory() as work:
            last = os.path.join(work, "last.txt")
            cmd = [exe, "exec", "--skip-git-repo-check", "--sandbox", "read-only", "--ephemeral",
                   "-C", work, "-o", last]
            if self.model != "default":
                cmd += ["-m", self.model]
            if self.reasoning_effort:
                cmd += ["-c", f'model_reasoning_effort="{self.reasoning_effort}"']
            cmd.append("-")
            text = f"{system}\n\nDo not use any tools, files or web access. Answer directly.\n\n{prompt}"
            try:
                proc = subprocess.run(cmd, input=text, capture_output=True, text=True, encoding="utf-8",
                                      errors="replace", timeout=1800)
            except subprocess.TimeoutExpired as exc:
                raise ProviderError("codex CLI timed out") from exc
            m = re.search(r"^model:\s*(\S+)", proc.stdout + "\n" + proc.stderr, re.MULTILINE)
            if m:
                self.reported_model = m.group(1)
            if not os.path.exists(last):
                raise ProviderError(f"codex CLI failed (rc={proc.returncode}): {proc.stderr[-300:]}")
            with open(last, encoding="utf-8", errors="replace") as fh:
                return fh.read()


@dataclass
class ClaudeCLIProvider:
    """Claude Code headless mode (`claude -p`), all built-in tools disabled."""

    model: str = "default"
    binary: str | None = None

    @property
    def name(self) -> str:
        return f"claude-cli:{self.model}"

    def complete(self, system: str, prompt: str, max_tokens: int) -> str:
        import shutil
        import subprocess
        import tempfile

        exe = self.binary or os.environ.get("MGEVAL_CLAUDE_BIN") or shutil.which("claude")
        if not exe:
            raise ProviderError("claude CLI not found (set MGEVAL_CLAUDE_BIN)")
        cmd = [exe, "-p", "--tools", "", "--system-prompt", system, "--output-format", "json"]
        if self.model != "default":
            cmd += ["--model", self.model]
        with tempfile.TemporaryDirectory() as work:
            proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", timeout=1800, cwd=work)
        try:
            out = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise ProviderError(f"claude CLI gave no JSON (rc={proc.returncode})") from exc
        if out.get("is_error"):
            raise ProviderError(f"claude CLI error: {str(out.get('result'))[:200]}")
        return out.get("result", "")


# --------------------------------------------------------------------------
# Offline mock providers for dry runs (no keys, no network)
# --------------------------------------------------------------------------
@dataclass
class MockProvider:
    """Deterministic offline candidate.

    mode="reference": returns the item's reference answer plus correct FINAL_JSON (should
    score close to 100%).
    mode="garbage": returns fluent but irrelevant text and wrong numbers (should score close
    to 0%). Together they show the scorer discriminates.
    """

    mode: str = "reference"
    _item: dict | None = None

    @property
    def name(self) -> str:
        return f"mock:{self.mode}"

    def bind(self, item: dict) -> None:
        self._item = item

    def complete(self, system: str, prompt: str, max_tokens: int) -> str:
        return self.respond_item(self._item or {})

    def respond_item(self, item: dict) -> str:
        checks = item.get("numeric_checks", [])
        if self.mode == "reference":
            final = {c["name"]: c["value"] for c in checks}
            return item.get("reference_answer", "") + "\n\nFINAL_JSON: " + json.dumps(final)
        if self.mode == "garbage":
            final = {c["name"]: -999999 for c in checks}
            return (
                "Thank you for the question. Market sentiment remains constructive and the team "
                "is experienced, so the outlook is positive overall.\n\nFINAL_JSON: " + json.dumps(final)
            )
        raise ValueError(f"unknown mock mode {self.mode}")


@dataclass
class ReplayProvider:
    """Replays answers collected elsewhere (for example from an agent session), so they can be
    scored with the same judge and numeric checks. File: JSONL with item_id and response."""

    path: str
    label: str

    def __post_init__(self) -> None:
        self._answers: dict[str, str] = {}
        with open(self.path, encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    rec = json.loads(line)
                    self._answers[rec["item_id"]] = rec["response"]

    @property
    def name(self) -> str:
        return self.label

    def respond_item(self, item: dict) -> str:
        if item["id"] not in self._answers:
            raise ProviderError(f"no recorded answer for {item['id']}")
        return self._answers[item["id"]]

    def complete(self, system: str, prompt: str, max_tokens: int) -> str:
        raise ProviderError("replay provider answers per item only")


def make_provider(spec: str, temperature: float | None = None, seed: int | None = None) -> Provider:
    """Build a provider from ``provider:model_id`` (e.g. ``openai:<model-id>``) or ``mock:reference``."""
    if ":" not in spec:
        raise ValueError(f"model spec must be provider:model_id, got {spec!r}")
    prov, model = spec.split(":", 1)
    if prov == "mock":
        return MockProvider(mode=model)
    if prov == "anthropic":
        return AnthropicProvider(model, temperature, seed)
    if prov == "openai":
        return OpenAIProvider(model, temperature, seed)
    if prov == "google":
        return GoogleProvider(model, temperature, seed)
    if prov == "bedrock":
        return BedrockProvider(model, temperature, seed)
    if prov == "codex-cli":
        name, _, effort = model.partition("@")  # e.g. codex-cli:default@medium
        return CodexCLIProvider(name or "default", effort or None)
    if prov == "claude-cli":
        return ClaudeCLIProvider(model or "default")
    raise ValueError(f"unknown provider {prov!r}; use anthropic, openai, google, bedrock, codex-cli, claude-cli or mock")


def available_keys() -> dict[str, bool]:
    """Which provider keys are present (booleans only; values are never read out)."""
    return {p: bool(os.environ.get(env)) for p, env in KEY_ENV.items()}


def region_present() -> bool:
    """Whether an AWS region env var is set (boolean only)."""
    return any(bool(os.environ.get(e)) for e in REGION_ENVS)
