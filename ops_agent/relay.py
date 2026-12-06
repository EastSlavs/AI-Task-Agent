"""UTF-8 transport for an OpenAI-compatible model API and the legacy relay."""
from dataclasses import dataclass
import ipaddress
import http.client
import math
import json
import socket
import time
import urllib.error
import urllib.parse
import urllib.request


DEFAULT_URL = ""
API_MODES = {"openai": "OpenAI 兼容 API", "legacy": "旧版中转 /ask"}


class RelayFailure(RuntimeError):
    def __init__(self, code, message, status=None):
        super().__init__(message)
        self.code, self.status = code, status


@dataclass(frozen=True)
class ModelReply:
    request_id: str
    text: str
    elapsed_seconds: float | None = None


def _checked_url(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("请填写模型服务 API 地址（Base URL）。")
    value = value.strip().rstrip("/")
    try:
        parsed = urllib.parse.urlsplit(value)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("API 地址或端口无效。") from exc
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or
            parsed.username is not None or parsed.password is not None or
            parsed.query or parsed.fragment or any(ch.isspace() or ord(ch) < 32 for ch in value)
            or "\\" in value):
        raise ValueError("请输入有效的 API 地址，不要在地址里填写密钥、账号或请求参数。")
    return parsed


def is_lan_host(host):
    """Recognize local literal addresses without DNS/network probing."""
    if host.lower() == "localhost":
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    # is_private also includes reserved ranges; permit actual loopback,
    # RFC1918, ULA and link-local addresses only.
    if addr.is_loopback or addr.is_link_local:
        return True
    networks = (("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
                if addr.version == 4 else ("fc00::/7",))
    return any(addr in ipaddress.ip_network(net) for net in networks)


def normalise_url(value):
    parsed = _checked_url(value)
    path = parsed.path.rstrip("/")
    for suffix in ("/v1/chat/completions", "/v1/models", "/v1", "/ask"):
        if path.endswith(suffix):
            path = path[:-len(suffix)].rstrip("/")
            break
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def normalise_openai_url(value):
    parsed = _checked_url(value)
    path = parsed.path.rstrip("/")
    explicit_endpoint = False
    for suffix in ("/chat/completions", "/models"):
        if path.endswith(suffix):
            path = path[:-len(suffix)].rstrip("/")
            explicit_endpoint = True
            break
    if path.endswith("/ask"):
        path = path[:-4].rstrip("/") + "/v1"
    # A bare local relay address is the convenience shorthand for /v1.
    # Other providers can have unversioned bases (DeepSeek) or their own
    # path prefixes (Gemini). Do not silently append /v1 to those URLs.
    if not path and not explicit_endpoint and (is_lan_host(parsed.hostname) or parsed.hostname=="api.openai.com"):
        path = "/v1"
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward a model API key to a redirected host.
        return None


def _response_json(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON field")
            result[key] = value
        return result
    def reject_constant(value):
        raise ValueError("invalid JSON number")
    def finite_float(value):
        result = float(value)
        if not math.isfinite(result):
            raise ValueError("invalid JSON number")
        return result
    return json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique,
                      parse_constant=reject_constant, parse_float=finite_float)


class _JsonClient:
    def __init__(self, base, key, timeout, *, use_proxy=False, legacy=False):
        self.base = base
        if not isinstance(key, str) or any(c in key for c in "\r\n"):
            raise ValueError("API 密钥格式无效。")
        self.key = key.strip()
        parsed = _checked_url(base)
        self.lan = is_lan_host(parsed.hostname)
        if legacy and not self.key:
            raise ValueError("请填写中转服务 API 密钥。")
        if not legacy and not self.lan and parsed.scheme != "https":
            raise ValueError("外部模型服务必须使用 HTTPS，避免 API 密钥明文传输。")
        if not self.lan and not self.key:
            raise ValueError("请填写外部模型服务的 API 密钥。")
        self.timeout = timeout
        self.legacy = legacy
        # Preserve direct LAN access; external APIs may optionally use the
        # configured OS/environment proxy. No redirects, including same host.
        proxy = urllib.request.ProxyHandler() if use_proxy and not self.lan else urllib.request.ProxyHandler({})
        self.opener = urllib.request.build_opener(proxy, _NoRedirect())
        self.label = "中转服务" if legacy else "模型 API"

    def _clean(self, value):
        text = str(value)
        return text.replace(self.key, "[API 密钥]") if self.key else text

    def _request(self, path, body=None, timeout=None, *, extra_headers=None):
        payload = None if body is None else json.dumps(
            body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        headers = {"Accept": "application/json", "Content-Type": "application/json; charset=utf-8"}
        if self.key:
            headers["Authorization"] = "Bearer " + self.key
        if extra_headers:
            headers.update(extra_headers)
        request = urllib.request.Request(
            self.base+path, data=payload, method="GET" if body is None else "POST", headers=headers)
        try:
            with self.opener.open(request, timeout=self.timeout if timeout is None else timeout) as response:
                raw = response.read(2_000_001)
        except urllib.error.HTTPError as exc:
            code, message = ("relay_http_error" if self.legacy else "api_http_error",
                             f"{self.label}返回 HTTP {exc.code}。")
            try:
                value = _response_json(exc.read(32768))
                if isinstance(value, dict):
                    detail = value.get("error", value.get("detail", {}))
                    if isinstance(detail, dict):
                        code = str(detail.get("code") or detail.get("type") or code)
                        message = str(detail.get("message") or message)
                    elif isinstance(detail, str):
                        message = detail
            except (OSError, ValueError, UnicodeError, AttributeError, RecursionError, http.client.HTTPException):
                pass
            finally:
                exc.close()
            raise RelayFailure(self._clean(code), self._clean(message), exc.code) from exc
        except (TimeoutError, socket.timeout) as exc:
            raise RelayFailure("relay_timeout" if self.legacy else "api_timeout",
                               f"{self.label}请求超时；本次不自动重发，请检查后继续。") from exc
        except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
            if isinstance(getattr(exc, "reason", None), (socket.timeout, TimeoutError)):
                raise RelayFailure("relay_timeout" if self.legacy else "api_timeout",
                                   f"{self.label}请求超时；本次不自动重发。") from exc
            raise RelayFailure("relay_unreachable" if self.legacy else "api_unreachable",
                               f"无法连接{self.label}（{type(exc).__name__}）。") from exc
        if len(raw) > 2_000_000:
            raise RelayFailure("reply_too_large", f"{self.label}返回的数据超过限制。")
        try:
            value = _response_json(raw)
        except (ValueError, UnicodeError, RecursionError) as exc:
            raise RelayFailure("invalid_http_reply", f"{self.label}未返回有效 UTF-8 JSON。") from exc
        if not isinstance(value, dict):
            raise RelayFailure("invalid_http_reply", f"{self.label}响应不是 JSON 对象。")
        if isinstance(value.get("error"), dict):
            detail = value["error"]
            raise RelayFailure(self._clean(detail.get("code") or detail.get("type") or "api_error"),
                               self._clean(detail.get("message") or "模型 API 返回错误。"))
        return value


class RelayClient(_JsonClient):
    """Original /ask protocol; maintained for all older installations."""
    mode = "legacy"
    model_id = ""

    def __init__(self, url, key, timeout=390):
        super().__init__(normalise_url(url), key, timeout, legacy=True)

    def health(self):
        value = self._request("/health", timeout=min(12, self.timeout))
        if value.get("status") != "ok":
            raise RelayFailure("unhealthy", "中转服务状态异常。")
        return {**value, "protocol": "legacy"}

    def ask(self, prompt, *, expected_turn_id=None):
        headers = {"X-Expected-Turn-Id": expected_turn_id} if expected_turn_id is not None else None
        value = self._request("/ask", {"prompt": prompt}, extra_headers=headers)
        request_id, reply = value.get("request_id"), value.get("reply")
        if (value.get("ok") is not True or not isinstance(request_id, str) or not request_id.strip()
                or not isinstance(reply, str) or not reply.strip()):
            raise RelayFailure("invalid_http_reply", "中转响应缺少有效的请求 ID 或回复正文。")
        return ModelReply(request_id, reply, value.get("elapsed_seconds"))


class OpenAIClient(_JsonClient):
    """Standard, non-streaming Chat Completions; the existing agent owns tools.

    Uses only the standard library, with no new pip dependency or automatic
    fallback/resubmission. No model API receives local login credentials.
    """
    mode = "openai"

    def __init__(self, url, key="", timeout=390, *, model="", use_proxy=False):
        super().__init__(normalise_openai_url(url), key, timeout, use_proxy=use_proxy)
        if not isinstance(model, str) or len(model) > 256 or any(ord(c) < 32 for c in model):
            raise ValueError("模型名称格式无效。")
        self.model_id = model.strip()
        self.relay_detected = False

    def list_models(self):
        value = self._request("/models", timeout=min(20, self.timeout))
        rows = value.get("data")
        if not isinstance(rows, list):
            raise RelayFailure("invalid_models_reply", "模型 API 未返回标准的 data 模型列表。")
        models = []
        for row in rows:
            name = row.get("id") if isinstance(row, dict) else None
            if (not isinstance(name, str) or not name.strip() or len(name) > 256 or
                    any(ord(c) < 32 for c in name)):
                continue
            if name not in models:
                models.append(name)
            if row.get("owned_by") == "local-relay":
                self.relay_detected = True
        if not models:
            raise RelayFailure("empty_model_list", "该 API 未列出可用模型；请核对密钥，或手动填写已知模型。")
        return models

    def health(self):
        models = self.list_models()
        if not self.model_id and len(models) == 1:
            self.model_id = models[0]
        info = {"status": "ok", "protocol": "openai", "state": "available",
                "model_ids": models, "model_id": self.model_id,
                "listed_model": self.model_id in models}
        # Optional diagnostic only for our LAN relay; ordinary model APIs
        # never require or receive a private /health request.
        if self.lan and self.relay_detected and self.base.endswith("/v1") and self.key:
            try:
                status = RelayClient(self.base, self.key, self.timeout).health()
                info.update({k: status[k] for k in ("state", "version", "platform",
                            "profile_id", "calibrated", "pause_reason") if k in status})
                info["local_relay"] = True
            except (RelayFailure, ValueError):
                pass
        return info

    def ask(self, prompt, *, expected_turn_id=None):
        if not self.model_id:
            models = self.list_models()
            if len(models) != 1:
                raise RelayFailure("model_required", "该服务有多个模型。请通过测试连接获取列表并选择模型后继续。")
            self.model_id = models[0]
        body = {"model": self.model_id,
                "messages": [{"role": "user", "content": prompt}], "stream": False}
        # Our relay understands the optional correlation extension. The prompt
        # still contains the existing turn_id; official remote APIs need no
        # private transport header for the agent's independent verification.
        headers = ({"X-Expected-Turn-Id": expected_turn_id}
                   if expected_turn_id is not None and (self.lan or self.relay_detected) else None)
        started = time.monotonic()
        value = self._request("/chat/completions", body, extra_headers=headers)
        request_id = value.get("id")
        choices = value.get("choices")
        if (not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 512 or
                not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict)):
            raise RelayFailure("invalid_http_reply", "模型 API 缺少有效的 completion ID 或唯一回复。")
        choice = choices[0]
        finish = choice.get("finish_reason")
        message = choice.get("message")
        if finish == "length":
            raise RelayFailure("incomplete_reply", "模型输出达到长度限制；未执行截断的指令。")
        if finish == "content_filter" or isinstance(message, dict) and message.get("refusal"):
            raise RelayFailure("model_refusal", "模型明确拒绝或过滤了本轮请求；任务已保护性暂停。")
        if (finish != "stop" or not isinstance(message, dict) or message.get("role") != "assistant" or
                message.get("tool_calls") or message.get("function_call")):
            raise RelayFailure("invalid_http_reply", "模型没有返回本客户端要求的完整文字指令，未执行操作。")
        content = message.get("content")
        if isinstance(content, list):
            if not all(isinstance(part, dict) and part.get("type") == "text" and
                       isinstance(part.get("text"), str) for part in content):
                raise RelayFailure("invalid_http_reply", "不支持的模型输出类型。")
            content = "".join(part["text"] for part in content)
        if not isinstance(content, str) or not content.strip():
            raise RelayFailure("invalid_http_reply", "模型 API 回复正文为空。")
        try:
            content.encode("utf-8")
        except UnicodeError as exc:
            raise RelayFailure("invalid_http_reply", "模型回复含无效 Unicode。") from exc
        return ModelReply(request_id, content, round(time.monotonic()-started, 3))


def make_model_client(mode, url, key, timeout=390, *, model="", use_proxy=False):
    if mode == "legacy":
        return RelayClient(url, key, timeout)
    if mode == "openai":
        return OpenAIClient(url, key, timeout, model=model, use_proxy=use_proxy)
    raise ValueError("请选择支持的接口类型。")
