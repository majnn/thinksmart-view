"""Contract tests for outgoing chat JSON. No saved keys, camera, or live network."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

DEVICE = Path(__file__).resolve().parents[1]
REPO = (DEVICE / "xiaozhi-hub").is_dir()
BIN = DEVICE / "system/bin" if REPO else Path("/usr/local/bin")
HUB = (
    DEVICE / "xiaozhi-hub/main/xiaozhi-server"
    if REPO
    else Path("/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server")
)
LUNA = "gateway/openai/gpt-6-luna"
TOOLS = [{"type": "function", "function": {"name": "sample", "parameters": {"type": "object"}}}]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class RequestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        imports = patch.dict(sys.modules)
        imports.start()
        cls.addClassCleanup(imports.stop)
        old_path = sys.path[:]
        cls.addClassCleanup(lambda: sys.path.__setitem__(slice(None), old_path))
        sys.path[:0] = [str(BIN), str(HUB)]
        for name in ("admin", "study", "tutor"):
            path = (DEVICE / name if REPO else BIN) / ("thinksmart-" + name + ".py")
            if not path.is_file():
                setattr(cls, name, None)
                continue
            try:
                setattr(cls, name, load("_chat_test_" + name, path))
            except ModuleNotFoundError:
                setattr(cls, name, None)
        # Only replace dependencies irrelevant to message serialization.
        sys.modules["config.logger"] = SimpleNamespace(setup_logging=Mock())
        sys.modules["core.utils.util"] = SimpleNamespace(check_model_key=Mock(return_value=None))
        sys.modules["openai"] = SimpleNamespace(OpenAI=Mock())
        sys.modules["openai.types"] = SimpleNamespace(CompletionUsage=object)
        sys.modules["httpx"] = SimpleNamespace(Timeout=Mock())
        cls.provider = load("_chat_provider", HUB / "core/providers/llm/openai/openai.py").LLMProvider

    def stream(self, model, tools=None, extra=None, limit=768, generation=None, **kwargs):
        with patch.object(sys.modules["openai"], "OpenAI") as factory:
            create = factory.return_value.chat.completions.create
            create.return_value = iter(())
            provider = self.provider(
                dict(
                    model_name=model, api_key="dummy", max_tokens=limit, extra_body=extra, **(generation or {})
                )
            )
            stream = (
                provider.response("turn", [], **kwargs)
                if tools is None
                else provider.response_with_functions("turn", [], tools, **kwargs)
            )
            list(stream)
            create.assert_called_once()
            body = dict(create.call_args.kwargs)
        body.update(body.pop("extra_body", {}))
        self.assertEqual(body["model"], model)
        self.assertTrue(body["stream"])
        return body

    def test_stream_model_and_call_override(self):
        for name in (LUNA, "gpt-5", "openai/GPT-5.2", "gpt-6.1-terra", "o1-mini", "o3", "openai/o4-mini"):
            with self.subTest(model=name):
                body = self.stream(name, max_tokens=401)
                self.assertNotIn("max_tokens", body)
                self.assertEqual(body["max_completion_tokens"], 401)
        for name in (
            "deepseek-v4.1-flash-sg",
            "gpt-4o",
            "gpt-oss",
            "o10",
            "custom/gpt-60",
            "gemini-4-hydrogen",
        ):
            with self.subTest(model=name):
                body = self.stream(name, tools=TOOLS)
                self.assertEqual(body["max_tokens"], 768)
                self.assertNotIn("max_completion_tokens", body)
                self.assertEqual(body["tools"], TOOLS)

    def test_luna_on_tools_only(self):
        for name in (LUNA, "gpt-6-luna", "openai/gpt-6-luna-2026-01-01"):
            with self.subTest(model=name):
                body = self.stream(name, TOOLS)
                self.assertEqual(body["tools"], TOOLS)
                self.assertEqual(body["reasoning_effort"], "none")
                self.assertEqual(body["max_completion_tokens"], 768)
                self.assertNotIn("max_tokens", body)
        self.assertEqual(self.stream(LUNA)["reasoning_effort"], "low")
        empty = self.stream(LUNA, [])
        self.assertNotIn("tools", empty)
        self.assertEqual(empty["reasoning_effort"], "low")
        self.assertEqual(self.stream("gpt-6.1-terra", TOOLS)["reasoning_effort"], "low")

    def test_no_limit_and_extra_options(self):
        for opts in ({"limit": ""}, {"limit": None}, {"max_tokens": None}):
            with self.subTest(opts=opts):
                b = self.stream(LUNA, TOOLS, **opts)
                self.assertFalse({"max_tokens", "max_completion_tokens"} & b.keys())
        extra = {"metadata": {"test": "yes"}}
        b = self.stream(LUNA, TOOLS, extra=extra)
        self.assertEqual(b["reasoning_effort"], "none")
        self.assertEqual(extra, {"metadata": {"test": "yes"}})
        self.assertEqual(b["metadata"], extra["metadata"])
        b = self.stream(LUNA, extra={"reasoning_effort": "medium"})
        self.assertEqual(b["reasoning_effort"], "medium")
        b = self.stream("gpt-5", extra={"max_completion_tokens": 999})
        self.assertNotIn("max_tokens", b)
        self.assertEqual(b["max_completion_tokens"], 999)

    def probe(self, **params):
        m = self.admin
        posted = []

        def post(url, *, json, **options):
            self.assertTrue(url.endswith("/chat/completions"))
            self.assertFalse(options["allow_redirects"])
            posted.append(json)
            response = AsyncMock()
            response.__aenter__.return_value = SimpleNamespace(status=200)
            return response

        fake = SimpleNamespace(sess=SimpleNamespace(post=post))
        with (
            patch.object(m, "json_body", return_value=params),
            patch.object(m, "load_hub_configs", return_value=({}, {})),
            patch.object(m, "read_json", return_value={}),
            patch.object(m, "_verify_outbound_url", return_value={}),
            patch.object(m, "_clash_proxy_for_url", return_value=None),
            patch.object(m, "read_resp_bounded", return_value=b'{"choices":[{"message":{"content":"OK"}}]}'),
        ):
            res = asyncio.run(m.Admin.test_settings(fake, object()))
        self.assertTrue(json.loads(res.body)["ok"])
        return posted

    def test_dashboard_probe(self):
        if self.admin is None:
            self.skipTest("admin module unavailable")
        for model, modern in (
            (LUNA, True),
            ("gpt-5-mini", True),
            ("openai/o3", True),
            ("gpt-4o", False),
            ("deepseek-chat", False),
        ):
            with self.subTest(model=model):
                (body,) = self.probe(
                    kind="llm",
                    vendor="openai",
                    base_url="https://example.org/v1",
                    model=model,
                    api_key="dummy",
                    max_tokens="",
                )
                self.assertEqual(body.get("max_completion_tokens" if modern else "max_tokens"), 128)
                self.assertNotIn("max_tokens" if modern else "max_completion_tokens", body)

    def test_tutor_mixed_probe(self):
        if self.admin is None or self.tutor is None:
            self.skipTest("admin or tutor module unavailable")
        drafts = {"openai": {"base_url": "https://example.org/v1", "api_key": "dummy"}}
        fast, deep, backup = self.probe(
            kind="tutor_llm",
            vendor_drafts=drafts,
            fast_model=LUNA,
            deep_model="gpt-6.2-sol",
            backup_model="deepseek-chat",
        )
        for item in (fast, deep):
            self.assertNotIn("max_tokens", item)
            self.assertEqual(item.get("max_completion_tokens"), 64)
        self.assertNotIn("max_completion_tokens", backup)
        self.assertEqual(backup["max_tokens"], 64)

    def test_luna_chat_constraints_and_existing_config(self):
        config = {"temperature": 0.3, "top_p": 0.4}
        plain = self.stream(LUNA, generation=config)
        self.assertNotIn("temperature", plain)
        self.assertNotIn("top_p", plain)
        extra = {"max_tokens": 220, "reasoning_effort": "low"}
        request = self.stream(LUNA, TOOLS, extra=extra, generation=config)
        self.assertEqual(request["max_completion_tokens"], 220)
        self.assertNotIn("max_tokens", request)
        self.assertEqual(request["reasoning_effort"], "none")
        self.assertEqual(request["temperature"], 0.3)
        self.assertEqual(request["top_p"], 0.4)
        self.assertEqual(extra, {"max_tokens": 220, "reasoning_effort": "low"})
        self.assertEqual(self.stream(LUNA, extra=extra)["reasoning_effort"], "low")

    def test_cloud_vision(self):
        if self.study is None:
            self.skipTest("study module unavailable")
        m = self.study
        for model, key in ((LUNA, "max_completion_tokens"), ("legacy", "max_tokens")):
            with self.subTest(model=model):
                obj = object.__new__(m.Companion)
                obj._bump_cloud_call_count = Mock()
                obj._post_cloud_chat = AsyncMock(return_value={"choices": [{"message": {"content": "OK"}}]})
                llm = {"entry": "OpenAILLM", "model": model}
                with (
                    patch.object(m, "resolve_cloud_llm", return_value=llm),
                    patch.object(m, "_encode_cloud_frames_b64", return_value=["AA=="]),
                    patch.object(m, "parse_result", return_value={}),
                ):
                    asyncio.run(obj.judge_cloud_llm({}, [], 0))
                    asyncio.run(obj.test_cloud_vision({}))
                calls = obj._post_cloud_chat.await_args_list
                self.assertEqual(len(calls), 2)
                for call, limit in zip(calls, (512, 256)):
                    body = call.args[1]
                    self.assertEqual(body.get(key), limit)
                    self.assertEqual(body.get("temperature"), None if model == LUNA else 0)
                    self.assertEqual(body["messages"][0]["content"][1]["type"], "image_url")

    def test_tutor_chat(self):
        if self.tutor is None:
            self.skipTest("tutor module unavailable")
        m = self.tutor
        for model in (LUNA, "deepseek-chat"):
            with self.subTest(model=model):
                obj = object.__new__(m.TutorEngine)
                obj._llm_timeouts = Mock(return_value={"chat_once_s": 12})
                obj._iter_llm_targets = Mock(return_value=[("https://example.org/v1", "dummy", model, {})])
                ctx = AsyncMock()
                ctx.__aenter__.return_value = SimpleNamespace(status=200)
                obj.http = SimpleNamespace(post=Mock(return_value=ctx))
                with patch.object(
                    m, "_read_resp_bounded", return_value=b'{"choices":[{"message":{"content":"OK"}}]}'
                ):
                    self.assertEqual(
                        asyncio.run(obj._post_chat_once("fast", [{"role": "user", "content": "OK"}])), "OK"
                    )
                body = obj.http.post.call_args.kwargs["json"]
                self.assertEqual(body.get("temperature"), None if model == LUNA else 0.25)
                if model == "deepseek-chat":
                    self.assertEqual(body["thinking"], {"type": "disabled"})
