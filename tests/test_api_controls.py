"""Controlled-API-run tests: Bedrock, usage and cost, spend cap, fail-closed prices, privacy flags.

No network: urllib and _post_json are mocked; no key values are used (dummy strings only).
"""
import io
import json

import pytest

from mgeval import cli, costs, providers
from mgeval.items import load_split
from mgeval.runner import run
from mgeval.scoring import MockJudge

FORBIDDEN_SUBSTRINGS = ("batch", "fine", "tuning", "cache", "cachepoint", "cachedcontent", "logging",
                        "guardrail", "trace", "metadata", "background")


def _all_keys(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield str(k).lower()
            yield from _all_keys(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _all_keys(v)


# ---------------------------------------------------------------- Bedrock
class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_bedrock_request_and_parse_with_mocked_urllib(monkeypatch):
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["url"] = req.full_url
        seen["headers"] = {k.lower(): v for k, v in req.header_items()}
        seen["body"] = json.loads(req.data.decode("utf-8"))
        payload = {"output": {"message": {"content": [{"text": "Hello "}, {"text": "world"}]}},
                   "usage": {"inputTokens": 11, "outputTokens": 7}}
        return _Resp(json.dumps(payload).encode("utf-8"))

    monkeypatch.setattr(providers.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "dummy-token")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
    prov = providers.make_provider("bedrock:anthropic.model-v1:0", 0.2)
    providers.pop_usage()
    assert prov.complete("sys", "hi", 50) == "Hello world"
    assert seen["url"] == ("https://bedrock-runtime.us-east-1.amazonaws.com/model/"
                           "anthropic.model-v1%3A0/converse")
    assert seen["headers"]["authorization"] == "Bearer dummy-token"
    assert seen["body"]["system"] == [{"text": "sys"}]
    assert seen["body"]["messages"][0]["content"] == [{"text": "hi"}]
    assert seen["body"]["inferenceConfig"] == {"maxTokens": 50, "temperature": 0.2}
    assert providers.pop_usage() == (11, 7)
    assert providers.pop_usage() is None  # cleared


def test_bedrock_region_fallback_and_errors(monkeypatch):
    prov = providers.make_provider("bedrock:m")
    monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK", raising=False)
    with pytest.raises(providers.ProviderError, match="SigV4 profiles are not supported yet"):
        prov.complete("s", "p", 5)
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "dummy")
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
    with pytest.raises(providers.ProviderError, match="AWS_REGION"):
        prov.complete("s", "p", 5)
    urls = []
    monkeypatch.setattr(providers, "_post_json", lambda url, h, b, **k: urls.append(url) or {"output": {}})
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-2")
    assert prov.complete("s", "p", 5) == ""
    assert "bedrock-runtime.eu-west-2." in urls[0]


# ---------------------------------------------------------------- usage capture, settings, privacy
def _fake_post_factory(calls):
    def fake_post(url, headers, body, **kw):
        calls.append((url, headers, body))
        if "anthropic" in url:
            return {"content": [{"type": "text", "text": "A"}], "usage": {"input_tokens": 1, "output_tokens": 2}}
        if "openai" in url:
            return {"choices": [{"message": {"content": "O"}}],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 4}}
        if "bedrock" in url:
            return {"output": {"message": {"content": [{"text": "B"}]}},
                    "usage": {"inputTokens": 7, "outputTokens": 8}}
        return {"candidates": [{"content": {"parts": [{"text": "G"}]}}],
                "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 6, "thoughtsTokenCount": 1}}
    return fake_post


def _call_all(monkeypatch, temperature=None, seed=None):
    calls = []
    monkeypatch.setattr(providers, "_post_json", _fake_post_factory(calls))
    for env in providers.KEY_ENV.values():
        monkeypatch.setenv(env, "dummy")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    usage = {}
    for spec in ("anthropic:m", "openai:m", "google:m", "bedrock:m"):
        providers.pop_usage()
        providers.make_provider(spec, temperature, seed).complete("s", "p", 10)
        usage[spec] = providers.pop_usage()
    return calls, usage


def test_usage_captured_for_every_api_provider(monkeypatch):
    _, usage = _call_all(monkeypatch)
    assert usage == {"anthropic:m": (1, 2), "openai:m": (3, 4), "google:m": (5, 7), "bedrock:m": (7, 8)}


def test_temperature_unset_by_default_and_seed_where_supported(monkeypatch):
    calls, _ = _call_all(monkeypatch)
    a, o, g, b = (c[2] for c in calls)
    assert "temperature" not in a and "temperature" not in o
    assert "temperature" not in g["generationConfig"] and "temperature" not in b["inferenceConfig"]
    calls, _ = _call_all(monkeypatch, temperature=0.3, seed=42)
    a, o, g, b = (c[2] for c in calls)
    assert a["temperature"] == 0.3 and o["temperature"] == 0.3
    assert g["generationConfig"]["temperature"] == 0.3 and b["inferenceConfig"]["temperature"] == 0.3
    assert o["seed"] == 42 and g["generationConfig"]["seed"] == 42


def test_openai_sends_store_false(monkeypatch):
    calls, _ = _call_all(monkeypatch, seed=1)
    openai_body = [c[2] for c in calls if "openai" in c[0]][0]
    assert openai_body["store"] is False


def test_no_batch_finetune_storage_caching_or_logging_fields(monkeypatch):
    calls, _ = _call_all(monkeypatch, temperature=0.1, seed=1)
    assert len(calls) == 4
    for url, headers, body in calls:
        low = url.lower()
        assert not any(w in low for w in ("batch", "tuning", "fine", "/files", "cache", "/responses"))
        for key in _all_keys(body):
            assert not any(w in key for w in FORBIDDEN_SUBSTRINGS), (url, key)
        for key in (h.lower() for h in headers):
            assert not any(w in key for w in ("cache", "log", "trace", "store")), (url, key)
    for _, _, body in calls:
        assert body.get("store", False) is False  # only OpenAI sets it, and only to False


# ---------------------------------------------------------------- cost accumulation and cap
class FakeAPI:
    """Candidate that records fixed token usage per call, like a real API provider."""

    def __init__(self, name="anthropic:fake", inp=1000, out=1000):
        self._name, self.inp, self.out, self.calls = name, inp, out, 0

    @property
    def name(self):
        return self._name

    def complete(self, system, prompt, max_tokens):
        self.calls += 1
        providers._set_usage(self.inp, self.out)
        return "an answer"


PRICES = {"fake": {"input": 1000.0, "output": 1000.0}}  # USD per million tokens -> $2.00 per call here


def test_cost_accumulation_and_row_fields(tmp_path):
    items = load_split("public")[:3]
    tracker = costs.SpendTracker(PRICES)
    summary = run(items, [FakeAPI()], MockJudge(), tmp_path, tracker=tracker, settings={"seed": 0},
                  log=lambda *a: None)
    assert summary["spend"]["total_usd"] == pytest.approx(6.0)
    assert summary["spend"]["by_provider_usd"] == {"anthropic:fake": pytest.approx(6.0)}
    assert summary["spend"]["tokens"]["anthropic:fake"] == {"input": 3000, "output": 3000}
    assert summary["settings"] == {"seed": 0}
    rows = [json.loads(line) for line in (tmp_path / "responses.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 3
    for r in rows:
        assert (r["input_tokens"], r["output_tokens"], r["cost_usd"]) == (1000, 1000, 2.0)
    assert json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))["spend"]["total_usd"] == pytest.approx(6.0)


def test_judge_cost_counts_toward_total(tmp_path):
    class APIJudge(MockJudge):
        name = "openai:judge"

        def grade(self, item, response):
            providers._set_usage(500, 0)
            return super().grade(item, response)

    tracker = costs.SpendTracker({"judge": {"input": 2000.0, "output": 0.0}})  # $1.00 per call
    summary = run(load_split("public")[:2], [providers.make_provider("mock:reference")], APIJudge(), tmp_path,
                  tracker=tracker, log=lambda *a: None)
    assert summary["spend"]["by_provider_usd"] == {"openai:judge": pytest.approx(2.0)}


def test_cap_stops_further_calls_and_records_errors(tmp_path):
    items = load_split("public")[:6]
    cand = FakeAPI()
    tracker = costs.SpendTracker(PRICES, cap=3.0)  # $2 per call: calls 1 and 2 run, then total 4 >= 3
    summary = run(items, [cand], MockJudge(), tmp_path, tracker=tracker, log=lambda *a: None)
    assert cand.calls == 2
    assert len(summary["errors"]) == 4
    assert all(e["error"] == "spend cap reached" for e in summary["errors"])
    assert summary["spend"]["cap_reached"] is True
    assert summary["spend"]["total_usd"] == pytest.approx(4.0)
    for f in ("responses.jsonl", "scores.csv", "summary.json", "results.md"):
        assert (tmp_path / f).exists()


def test_cap_is_thread_safe_under_workers(tmp_path):
    items = load_split("public")[:10]
    cand = FakeAPI()
    tracker = costs.SpendTracker(PRICES, cap=2.0)
    summary = run(items, [cand], MockJudge(), tmp_path, tracker=tracker, workers=4, log=lambda *a: None)
    assert 1 <= cand.calls <= 4  # in-flight calls may overshoot by at most workers - 1
    assert cand.calls + len(summary["errors"]) == 10


# ---------------------------------------------------------------- fail closed on unknown prices
def test_require_prices_fails_closed():
    with pytest.raises(costs.PriceError, match="anthropic:unknown"):
        costs.require_prices(["anthropic:unknown", "mock:reference"], PRICES)
    costs.require_prices(["anthropic:fake", "bedrock:fake", "mock:reference", "claude-cli:default"], PRICES)


def test_cli_refuses_to_start_with_cap_and_unknown_price(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(providers, "_post_json", lambda *a, **k: pytest.fail("a call was made"))
    monkeypatch.setattr(cli, "load_split", lambda split: load_split("public")[:2])
    pf = tmp_path / "prices.json"
    pf.write_text(json.dumps({"other-model": {"input": 1, "output": 2}}), encoding="utf-8")
    rc = cli.main(["--model", "anthropic:unknown", "--judge", "openai:judge", "--max-spend", "5",
                   "--prices", str(pf), "--allow-heldout", "--out", str(tmp_path / "o")])
    assert rc == 2
    assert "no price for" in capsys.readouterr().err
    assert not (tmp_path / "o").exists()
    rc = cli.main(["--model", "anthropic:unknown", "--judge", "openai:judge", "--max-spend", "5",
                   "--allow-heldout", "--out", str(tmp_path / "o")])  # no price file at all
    assert rc == 2


def test_load_prices_validates(tmp_path):
    pf = tmp_path / "p.json"
    pf.write_text(json.dumps({"m": {"input": 1}}), encoding="utf-8")
    with pytest.raises(costs.PriceError):
        costs.load_prices(str(pf))
    assert costs.load_prices(None) == {}


# ---------------------------------------------------------------- held-out gate
def _stub_run(monkeypatch):
    monkeypatch.setattr(cli, "run", lambda *a, **k: {"models": {}, "errors": [],
                                                      "spend": costs.SpendTracker().snapshot()})


def test_heldout_gate_blocks_api_providers_without_flag(tmp_path, monkeypatch, capsys):
    _stub_run(monkeypatch)
    monkeypatch.setattr(providers, "_post_json", lambda *a, **k: pytest.fail("a call was made"))
    pub = load_split("public")[:2]
    private = [dict(it, split="private") for it in pub]
    hard = [dict(it, tier="hard") for it in pub]
    visual = [dict(it, tier="visual") for it in pub]
    easy = [dict(it, difficulty=1) for it in pub]
    for bank, split in ((private, "private"), (hard, "public"), (visual, "public")):
        monkeypatch.setattr(cli, "load_split", lambda s, bank=bank: bank)
        monkeypatch.setattr(cli, "check_items", lambda items: [])
        for model in ("anthropic:m", "openai:m", "google:m", "bedrock:m"):
            rc = cli.main(["--split", split, "--model", model, "--judge", "mock:x", "--out", str(tmp_path / "o")])
            assert rc == 2, model
            assert "--allow-heldout" in capsys.readouterr().err
        # a held-out judge call is also an API call
        assert cli.main(["--split", split, "--model", "mock:reference", "--judge", "openai:j",
                         "--out", str(tmp_path / "o")]) == 2
        capsys.readouterr()
        # flag lifts the gate
        assert cli.main(["--split", split, "--model", "anthropic:m", "--judge", "openai:j", "--allow-heldout",
                         "--out", str(tmp_path / "o")]) == 0
        # mock and CLI providers are unaffected
        assert cli.main(["--split", split, "--model", "mock:reference", "--judge", "claude-cli:default",
                         "--out", str(tmp_path / "o")]) == 0
    # ordinary public easy items pass for API providers
    monkeypatch.setattr(cli, "load_split", lambda s: easy)
    assert cli.main(["--split", "public", "--model", "anthropic:m", "--judge", "openai:j",
                     "--out", str(tmp_path / "o")]) == 0


def test_check_keys_reports_bedrock_and_region_presence_only(monkeypatch, capsys):
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "SECRET-VALUE-XYZ")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    assert cli.main(["--check-keys"]) == 0
    out = capsys.readouterr().out
    assert "bedrock" in out and "aws-region" in out and "SECRET-VALUE-XYZ" not in out and "us-east-1" not in out
    monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK")
    monkeypatch.delenv("AWS_REGION")
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
    cli.main(["--check-keys"])
    out = capsys.readouterr().out
    assert "bedrock    not set" in out and "aws-region not set" in out
