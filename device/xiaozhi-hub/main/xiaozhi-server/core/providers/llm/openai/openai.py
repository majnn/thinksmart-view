import socket
import threading

import httpx
import openai
from openai.types import CompletionUsage
from config.logger import setup_logging
from core.utils.util import check_model_key
from core.providers.llm.base import LLMProviderBase
from urllib.parse import urlparse

TAG = __name__
logger = setup_logging()
_ORIG_OPENAI_CLS = openai.OpenAI

# 需要禁用思考模式的平台域名及其对应参数（默认关闭思考模式）
THINKING_DISABLED_DOMAINS = {
    "aliyuncs.com": {"enable_thinking": False},
    "deepseek.com": {"thinking": {"type": "disabled"}},
    "bigmodel.cn": {"thinking": {"type": "disabled"}},
    "moonshot.cn": {"thinking": {"type": "disabled"}},
    "volces.com": {"thinking": {"type": "disabled"}},
    # [xiaozhi-hub] Claude 5 默认开启思考：首字延迟 3~6 秒且可能耗尽 max_tokens。
    # 官方兼容接口会忽略 reasoning_effort，要用 thinking 参数关闭（经第三方代理时可在配置里写 extra_body）
    "anthropic.com": {"thinking": {"type": "disabled"}},
}


class LLMProvider(LLMProviderBase):
    def __init__(self, config):
        self.model_name = config.get("model_name")
        self.api_key = config.get("api_key")
        if "base_url" in config:
            self.base_url = config.get("base_url")
        else:
            self.base_url = config.get("url")
        self.extra_body = config.get("extra_body")  # [xiaozhi-hub]

        timeout_config = config.get("timeout")
        if isinstance(timeout_config, dict):
            # 细粒度超时配置
            custom_timeout = httpx.Timeout(
                pool=timeout_config.get("pool", 2.0),
                connect=timeout_config.get("connect", 3.0),
                write=timeout_config.get("write", 5.0),
                read=timeout_config.get("read", 60.0)
            )
        elif isinstance(timeout_config, (int, float)) and timeout_config > 0:
            # 兼容旧的单一超时配置（整数或浮点数）
            custom_timeout = httpx.Timeout(timeout_config)
        else:
            # 未配置或配置无效，使用默认值
            # [ThinkSmart 2026-11-30 Claude] 连接超时 5 秒（原来 300 秒）：Mac 那边断了时不会卡住几分钟，好及时改用备用
            custom_timeout = httpx.Timeout(300, connect=5.0)
            custom_timeout = httpx.Timeout(connect=5.0, read=55.0, write=10.0, pool=5.0)

        param_defaults = {
            "max_tokens": int,
            "temperature": lambda x: round(float(x), 1),
            "top_p": lambda x: round(float(x), 1),
            "frequency_penalty": lambda x: round(float(x), 1),
        }

        for param, converter in param_defaults.items():
            value = config.get(param)
            try:
                setattr(
                    self,
                    param,
                    converter(value) if value not in (None, "") else None,
                )
            except (ValueError, TypeError):
                setattr(self, param, None)

        logger.debug(
            f"意图识别参数初始化: {self.temperature}, {self.max_tokens}, {self.top_p}, {self.frequency_penalty}"
        )

        model_key_msg = check_model_key("LLM", self.api_key)
        if model_key_msg:
            logger.bind(tag=TAG).error(model_key_msg)
        if openai.OpenAI is _ORIG_OPENAI_CLS:
            self._http_client = httpx.Client(
                timeout=custom_timeout,
                trust_env=bool(config.get("use_proxy", True)),
                limits=httpx.Limits(max_connections=16, max_keepalive_connections=8, keepalive_expiry=90.0),
            )
            self.client = openai.OpenAI(
                api_key=self.api_key,
                base_url=self.base_url,
                timeout=custom_timeout,
                max_retries=int(config.get("max_retries", 0)),
                http_client=self._http_client,
            )
        else:
            self._http_client = None
            self.client = openai.OpenAI(api_key=self.api_key, base_url=self.base_url, timeout=custom_timeout)
        # [xiaozhi-hub] 每个连接正在读的流式响应，打断时断开（abort）
        self._streams = {}
        self._streams_lock = threading.Lock()
        self._closing = False

    def _track(self, session_id, stream, on=True):
        hc_to_close = None
        with self._streams_lock:
            streams = self._streams.setdefault(session_id, set())
            (streams.add if on else streams.discard)(stream)
            if not streams:
                del self._streams[session_id]
            if not on and not self._streams and getattr(self, "_closing", False):
                hc_to_close = getattr(self, "_http_client", None)
                self._http_client = None
        if hc_to_close is not None:
            try:
                hc_to_close.close()
            except Exception:
                pass

    def shutdown(self) -> None:
        hc = getattr(self, "_http_client", None)
        if hc is None:
            return
        with self._streams_lock:
            if self._streams:
                self._closing = True
                return
            self._http_client = None
        try:
            hc.close()
        except Exception:
            pass

    def abort(self, conn) -> None:
        """[xiaozhi-hub] 设备打断：立刻断开这个连接正在读的流式响应，模型不再接着生成。
        读流的线程卡在收数据上，从这边关连接对象叫不醒它（Linux 上 close 不会打断另一个线程的 recv），
        要对底层 socket 做 shutdown，读的那边马上报错退出（chat 里被打断时不播报错误）。
        还在等响应头的请求断不了，等它回来后第一块数据就会因为这一轮已被打断而丢掉。"""
        with self._streams_lock:
            streams = list(self._streams.get(conn.session_id, ()))
        for stream in streams:
            try:
                network = stream.response.extensions.get("network_stream")
                sock = network.get_extra_info("socket") if network else None
                if sock is not None:
                    sock.shutdown(socket.SHUT_RDWR)
                    logger.bind(tag=TAG).info("打断：已断开模型的流式响应")
            except Exception as e:
                logger.bind(tag=TAG).debug(f"断开流式响应失败: {e}")

    @staticmethod
    def normalize_dialogue(dialogue):
        """自动修复 dialogue 中缺失或为 None 的 content（不含 tool_calls 的普通消息）"""
        for msg in dialogue:
            if "role" in msg and ("content" not in msg or (msg["content"] is None and not msg.get("tool_calls"))):
                msg["content"] = ""
        return dialogue

    _DOMAIN_CACHE = {}

    def _apply_thinking_disabled(self, request_params: dict):
        """根据域名或模型名自动禁用语音对话思考模式（减少首字延迟与冗余推理 token）"""
        raw_url = str(getattr(self, "base_url", "") or "")
        domain = self._DOMAIN_CACHE.get(raw_url)
        if domain is None:
            domain = urlparse(raw_url).netloc
            if len(self._DOMAIN_CACHE) < 64:
                self._DOMAIN_CACHE[raw_url] = domain
        matched_domain = False
        for disabled_domain, params in THINKING_DISABLED_DOMAINS.items():
            if disabled_domain in domain:
                request_params.setdefault("extra_body", {}).update(params)
                logger.bind(tag=TAG).info(f"为域名 {domain} 禁用思考模式，参数: {params}")
                matched_domain = True
                break
        has_user_extra = isinstance(getattr(self, "extra_body", None), dict) and bool(self.extra_body)
        if not matched_domain and not has_user_extra:
            m_raw = str(getattr(self, "model_name", "") or "").strip().lower()
            m_leaf = m_raw.rsplit("/", 1)[-1]
            if "deepseek" in m_leaf and "reasoner" not in m_leaf and "-r1" not in m_leaf:
                request_params.setdefault("extra_body", {}).update({"thinking": {"type": "disabled"}})
            elif m_leaf.startswith(("gpt-5", "gpt-6", "o1", "o3", "o4")):
                request_params.setdefault("extra_body", {}).update({"reasoning_effort": "low"})
            elif m_leaf.startswith("qwen3") and "thinking" not in m_leaf and "qwq" not in m_leaf:
                request_params.setdefault("extra_body", {}).update({"chat_template_kwargs": {"enable_thinking": False}})
            elif m_leaf.startswith(("claude-", "glm-", "doubao-", "kimi-")) and "thinking" not in m_leaf:
                request_params.setdefault("extra_body", {}).update({"thinking": {"type": "disabled"}})
        # [xiaozhi-hub] 配置里的 extra_body 原样附加到请求体，例如经代理访问 Claude 时设置 reasoning_effort: none
        if has_user_extra:
            request_params.setdefault("extra_body", {}).update(self.extra_body)

    def response(self, session_id, dialogue, **kwargs):
        dialogue = self.normalize_dialogue(dialogue)

        request_params = {
            "model": self.model_name,
            "messages": dialogue,
            "stream": True,
        }

        # 添加可选参数,只有当参数不为None时才添加
        optional_params = {
            "max_tokens": kwargs.get("max_tokens", self.max_tokens),
            "temperature": kwargs.get("temperature", self.temperature),
            "top_p": kwargs.get("top_p", self.top_p),
            "frequency_penalty": kwargs.get("frequency_penalty", self.frequency_penalty),
        }

        for key, value in optional_params.items():
            if value is not None:
                request_params[key] = value

        # 禁用思考模式
        self._apply_thinking_disabled(request_params)

        responses = self.client.chat.completions.create(**request_params)

        def _holdback_tag_prefix(txt: str, tag: str):
            max_k = min(len(txt), len(tag) - 1)
            for k in range(max_k, 0, -1):
                if txt.endswith(tag[:k]):
                    return txt[:-k], txt[-k:]
            return txt, ""

        is_active = True
        pending_tag = ""
        try:
            self._track(session_id, responses)
            for chunk in responses:
                try:
                    delta = chunk.choices[0].delta if getattr(chunk, "choices", None) else None
                    content = getattr(delta, "content", "") if delta else ""
                except IndexError:
                    content = ""
                if content:
                    if is_active and not pending_tag and "<" not in content:
                        yield content
                        continue
                    out_parts = []
                    rem = pending_tag + content
                    pending_tag = ""
                    while rem:
                        if is_active:
                            idx_open = rem.find("<think>")
                            if idx_open < 0:
                                safe_txt, pending_tag = _holdback_tag_prefix(rem, "<think>")
                                if safe_txt:
                                    out_parts.append(safe_txt)
                                break
                            if idx_open > 0:
                                out_parts.append(rem[:idx_open])
                            is_active = False
                            rem = rem[idx_open + len("<think>"):]
                        else:
                            idx_close = rem.find("</think>")
                            if idx_close < 0:
                                _, pending_tag = _holdback_tag_prefix(rem, "</think>")
                                break
                            is_active = True
                            rem = rem[idx_close + len("</think>"):]
                    cleaned_out = "".join(out_parts)
                    if cleaned_out:
                        yield cleaned_out
            if is_active and pending_tag:
                yield pending_tag
        finally:
            try:
                self._track(session_id, responses, False)
            except Exception:
                pass
            close_fn = getattr(responses, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

    def response_with_functions(self, session_id, dialogue, functions=None, **kwargs):
        dialogue = self.normalize_dialogue(dialogue)

        request_params = {
            "model": self.model_name,
            "messages": dialogue,
            "stream": True,
        }
        if functions:
            request_params["tools"] = functions

        optional_params = {
            "max_tokens": kwargs.get("max_tokens", self.max_tokens),
            "temperature": kwargs.get("temperature", self.temperature),
            "top_p": kwargs.get("top_p", self.top_p),
            "frequency_penalty": kwargs.get("frequency_penalty", self.frequency_penalty),
        }

        for key, value in optional_params.items():
            if value is not None:
                request_params[key] = value

        # 禁用思考模式
        self._apply_thinking_disabled(request_params)

        stream = self.client.chat.completions.create(**request_params)

        def _holdback_tag_prefix(txt: str, tag: str):
            max_k = min(len(txt), len(tag) - 1)
            for k in range(max_k, 0, -1):
                if txt.endswith(tag[:k]):
                    return txt[:-k], txt[-k:]
            return txt, ""

        is_active = True
        pending_tag = ""
        try:
            self._track(session_id, stream)
            for chunk in stream:
                if getattr(chunk, "choices", None):
                    delta = chunk.choices[0].delta
                    raw_content = getattr(delta, "content", "") or ""
                    tool_calls = getattr(delta, "tool_calls", None)
                    cleaned_content = ""
                    if raw_content:
                        if is_active and not pending_tag and "<" not in raw_content:
                            cleaned_content = raw_content
                        else:
                            out_parts = []
                            rem = pending_tag + raw_content
                            pending_tag = ""
                            while rem:
                                if is_active:
                                    idx_open = rem.find("<think>")
                                    if idx_open < 0:
                                        safe_txt, pending_tag = _holdback_tag_prefix(rem, "<think>")
                                        if safe_txt:
                                            out_parts.append(safe_txt)
                                        break
                                    if idx_open > 0:
                                        out_parts.append(rem[:idx_open])
                                    is_active = False
                                    rem = rem[idx_open + len("<think>"):]
                                else:
                                    idx_close = rem.find("</think>")
                                    if idx_close < 0:
                                        _, pending_tag = _holdback_tag_prefix(rem, "</think>")
                                        break
                                    is_active = True
                                    rem = rem[idx_close + len("</think>"):]
                            cleaned_content = "".join(out_parts)
                    if tool_calls and not raw_content and is_active and pending_tag:
                        cleaned_content, pending_tag = pending_tag, ""
                    if cleaned_content or tool_calls:
                        yield cleaned_content, tool_calls
                elif isinstance(getattr(chunk, "usage", None), CompletionUsage):
                    usage_info = getattr(chunk, "usage", None)
                    p_det = getattr(usage_info, "prompt_tokens_details", None)
                    cached_t = getattr(usage_info, "prompt_cache_hit_tokens", None)
                    if cached_t is None and p_det is not None:
                        cached_t = getattr(p_det, "cached_tokens", None)
                    cache_note = f"（缓存命中 {cached_t}）" if cached_t is not None else ""
                    logger.bind(tag=TAG).info(
                        f"Token 消耗：输入 {getattr(usage_info, 'prompt_tokens', '未知')}{cache_note}，"
                        f"输出 {getattr(usage_info, 'completion_tokens', '未知')}，"
                        f"共计 {getattr(usage_info, 'total_tokens', '未知')}"
                    )
            if is_active and pending_tag:
                yield pending_tag, None
        finally:
            try:
                self._track(session_id, stream, False)
            except Exception:
                pass
            close_fn = getattr(stream, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
