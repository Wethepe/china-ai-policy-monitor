# -*- coding: utf-8 -*-
"""飞书开放平台REST客户端（本项目独立实现）。

只封装两个调用：tenant_access_token 获取 + im/v1 消息发送。
纪律：
- app_secret / token / receive_id 绝不出现在日志、异常与打印中；
- 网络异常只保留异常类型名，不携带URL与凭据；
- 429/5xx 与指定业务码指数退避重试；
- --mock 模式通过注入 MockTransport 在无网络下测试完整发送链路。
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Optional, Protocol

TENANT_TOKEN_URL = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
SEND_MESSAGE_URL = "https://open.feishu.cn/open-apis/im/v1/messages"

RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
RETRYABLE_BIZ_CODES = frozenset({99991663, 99991664, 99991668, 99991661})
DEFAULT_TIMEOUT = 15
DEFAULT_RETRIES = 3
BASE_BACKOFF_SECONDS = 2.0


class FeishuError(RuntimeError):
    pass


class AuthError(FeishuError):
    pass


class TransientError(FeishuError):
    pass


class PermanentError(FeishuError):
    pass


@dataclass(frozen=True)
class FeishuResponse:
    code: int
    msg: str
    message_id: Optional[str]


class Transport(Protocol):
    """HTTP传输抽象：requests.Session 与 MockTransport 均可实现。"""

    def post(self, url: str, *, params=None, headers=None, json=None,
             timeout: int) -> "object":  # noqa: D401 - requests.Response 兼容
        ...


class MockTransport:
    """模拟HTTP：不联网。默认全部成功；raise_on 可模拟指定URL失败。"""

    def __init__(self, fail_first: int = 0):
        self.calls: list[dict] = []
        self.fail_first = fail_first  # 前N次调用抛网络异常
        self._seq_message_id = 0

    def post(self, url, *, params=None, headers=None, json=None, timeout=0):
        self.calls.append({"url": url, "params": params,
                           "body_keys": sorted((json or {}).keys())})
        if self.fail_first > 0:
            self.fail_first -= 1
            raise MockNetworkError("mock network failure")

        class _Resp:
            def __init__(self, status, payload):
                self.status_code = status
                self._payload = payload

            def json(self):
                return self._payload

        if "tenant_access_token" in url:
            return _Resp(200, {"code": 0, "msg": "ok",
                               "tenant_access_token": "mock-token"})
        self._seq_message_id += 1
        receive = (json or {}).get("receive_id") or ""
        return _Resp(200, {
            "code": 0, "msg": "success",
            "data": {"message_id": f"mock_msg_{self._seq_message_id:06d}",
                     "receive_id": receive}})


class MockNetworkError(Exception):
    pass


def _redact(exc: BaseException) -> str:
    return type(exc).__name__


def _retry_delay(attempt: int, response) -> float:
    if response is not None:
        ra = response.headers.get("Retry-After") if hasattr(response, "headers") else None
        if ra and str(ra).isdigit():
            return min(float(ra), 60.0)
    return min(BASE_BACKOFF_SECONDS * (2 ** attempt), 60.0)


def _biz(payload) -> tuple:
    if not isinstance(payload, dict):
        return -1, "non-dict Feishu response"
    return int(payload.get("code", -1)), str(payload.get("msg") or "")


def fetch_tenant_token(transport: Transport, app_id: str, app_secret: str, *,
                       timeout: int = DEFAULT_TIMEOUT,
                       retries: int = DEFAULT_RETRIES) -> str:
    payload = {"app_id": app_id, "app_secret": app_secret}
    for attempt in range(retries):
        try:
            response = transport.post(TENANT_TOKEN_URL, json=payload, timeout=timeout)
        except Exception as error:  # noqa: BLE001 - 仅保留类型名
            if attempt < retries - 1:
                time.sleep(_retry_delay(attempt, None))
                continue
            raise AuthError(f"获取tenant token网络错误: {_redact(error)}") from error
        if response.status_code in RETRYABLE_STATUS:
            if attempt < retries - 1:
                time.sleep(_retry_delay(attempt, response))
                continue
            raise AuthError(f"tenant token HTTP {response.status_code} 重试{retries}次后仍失败")
        if response.status_code >= 400:
            raise AuthError(f"tenant token HTTP {response.status_code}")
        try:
            body = response.json()
        except ValueError:
            raise AuthError("tenant token返回非JSON")
        code, msg = _biz(body)
        if code != 0:
            raise AuthError(f"tenant token业务码 {code}: {msg}")
        token = body.get("tenant_access_token")
        if not token:
            raise AuthError("tenant token缺失")
        return str(token)
    raise AuthError("unreachable")


def send_message(transport: Transport, tenant_token: str, receive_id_type: str,
                 receive_id: str, content_json_string: str, *,
                 timeout: int = DEFAULT_TIMEOUT,
                 retries: int = DEFAULT_RETRIES) -> FeishuResponse:
    """发送一条互动卡片。content_json_string 为卡片内层JSON字符串。"""
    payload = {"receive_id": receive_id, "msg_type": "interactive",
               "content": content_json_string}
    last_status = last_code = None
    for attempt in range(retries):
        try:
            response = transport.post(
                SEND_MESSAGE_URL,
                params={"receive_id_type": receive_id_type},
                headers={"Authorization": f"Bearer {tenant_token}",
                         "Content-Type": "application/json"},
                json=payload, timeout=timeout)
        except Exception as error:  # noqa: BLE001
            if attempt < retries - 1:
                time.sleep(_retry_delay(attempt, None))
                continue
            raise TransientError(f"发送消息网络错误: {_redact(error)}") from error
        last_status = response.status_code
        if response.status_code in RETRYABLE_STATUS:
            if attempt < retries - 1:
                time.sleep(_retry_delay(attempt, response))
                continue
            raise TransientError(
                f"发送消息 HTTP {response.status_code} 重试{retries}次后仍失败")
        try:
            body = response.json()
        except ValueError:
            raise PermanentError(
                f"发送消息 HTTP {response.status_code} 返回非JSON")
        code, msg = _biz(body)
        last_code = code
        if code != 0:
            if code in RETRYABLE_BIZ_CODES and attempt < retries - 1:
                time.sleep(_retry_delay(attempt, response))
                continue
            raise PermanentError(f"发送消息业务码 {code} (http {response.status_code})")
        if response.status_code >= 400:
            raise PermanentError(f"发送消息 HTTP {response.status_code}")
        mid = (body.get("data") or {}).get("message_id")
        return FeishuResponse(code=code, msg=msg,
                              message_id=str(mid) if mid else None)
    raise TransientError(
        f"发送消息重试耗尽 (http={last_status}, code={last_code})")
