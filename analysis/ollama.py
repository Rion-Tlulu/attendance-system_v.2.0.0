"""同じPCの Ollama との通信（要件定義書 29・30章）。

- 送信先は 127.0.0.1:11434 に固定する。設定で変えられるようにしない。
- http.client は環境変数のプロキシを使わず、リダイレクトにも従わない。
- 登録したモデルの名称とダイジェストが一致し、クラウド機能が無効な場合だけ生成する。
- 入力と回答は、ログにも例外の文にも含めない。
"""

import http.client
import json
import re
import select
import threading
import time

from django.conf import settings
from django.views.decorators.debug import sensitive_variables

HOST = "127.0.0.1"
PORT = 11434

MAX_RESPONSE_BYTES = 256 * 1024
CONNECT_TIMEOUT = 3
POLL_SECONDS = 0.2
MODEL_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,60}:[a-z0-9][a-z0-9._-]{0,60}")
MODEL_DIGEST = re.compile(r"[0-9a-f]{64}")

SETUP = "setup"
STOPPED = "stopped"
TIMEOUT = "timeout"
CANCELLED = "cancelled"
INVALID = "invalid"

MESSAGES = {
    SETUP: "このPCでOllamaの設定が完了していません。",
    STOPPED: "このPCのOllamaに接続できません。Ollamaが起動しているか確認してください。",
    TIMEOUT: "時間内に分析が終わりませんでした。",
    CANCELLED: "分析を中止しました。",
    INVALID: "AIの回答を確認できなかったため、表示しませんでした。",
}


class OllamaError(Exception):
    """分析できない理由。code で画面の案内（再試行・設定方法）を分ける。"""

    def __init__(self, code):
        super().__init__(MESSAGES[code])
        self.code = code


class Cancellation:
    """中止の合図と、全体の制限時間。cancel() は別のスレッドから呼べる。"""

    def __init__(self, seconds):
        self._deadline = time.monotonic() + seconds
        self._event = threading.Event()

    @property
    def cancelled(self):
        return self._event.is_set()

    def cancel(self):
        self._event.set()

    def remaining(self):
        """残り時間（秒）。中止・時間切れなら例外にする。"""

        if self.cancelled:
            raise OllamaError(CANCELLED)
        seconds = self._deadline - time.monotonic()
        if seconds <= 0:
            raise OllamaError(TIMEOUT)
        return seconds


def registered_model():
    """設定に登録したモデルの（名称, ダイジェスト）。使えない登録は None。"""

    name = settings.AI_ANALYSIS_MODEL
    digest = settings.AI_ANALYSIS_MODEL_DIGEST
    if not MODEL_NAME.fullmatch(name) or not MODEL_DIGEST.fullmatch(digest):
        return None
    if name.endswith("cloud"):
        return None
    return name, digest


def is_configured():
    """Django 側の有効化とモデルの登録が済んでいるか（通信はしない）。"""

    return settings.AI_ANALYSIS_ENABLED and registered_model() is not None


@sensitive_variables()
def _request(method, path, control, body=None):
    """JSON を1回だけ送受信する。リダイレクトを含め、200 以外は失敗にする。"""

    connection = http.client.HTTPConnection(
        HOST, PORT, timeout=min(CONNECT_TIMEOUT, control.remaining())
    )
    connected = False
    try:
        connection.connect()
        connected = True
        sock = connection.sock
        sock.settimeout(control.remaining())
        headers = {"Accept": "application/json", "Connection": "close"}
        if body is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(body, ensure_ascii=False).encode()
        connection.request(method, path, body=body, headers=headers)
        # 生成が終わるまで応答は届かない。待つ間も、中止と制限時間を確かめる。
        # 途中でやめると finally で接続を閉じ、Ollama 側の生成も止まる。
        while not select.select([sock], [], [], min(POLL_SECONDS, control.remaining()))[0]:
            pass
        response = connection.getresponse()
        if response.status != 200:
            raise OllamaError(SETUP if response.status == 404 else STOPPED)

        chunks = []
        size = 0
        # 最後まで受信すると応答が閉じ、sock も使えなくなる。
        while not response.isclosed():
            sock.settimeout(control.remaining())
            chunk = response.read1(65536)
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_RESPONSE_BYTES:
                raise OllamaError(INVALID)
            chunks.append(chunk)
        control.remaining()
    except (OSError, http.client.HTTPException) as exc:
        control.remaining()
        if connected and isinstance(exc, TimeoutError):
            raise OllamaError(TIMEOUT) from None
        raise OllamaError(STOPPED) from None
    finally:
        connection.close()

    try:
        result = json.loads(b"".join(chunks))
    except (ValueError, RecursionError):
        raise OllamaError(INVALID) from None
    if not isinstance(result, dict):
        raise OllamaError(INVALID)
    return result


def cloud_is_disabled(control):
    """OLLAMA_NO_CLOUD=1 で起動しているか。確認できない版は無効とみなさない。"""

    cloud = _request("GET", "/api/status", control).get("cloud")
    return isinstance(cloud, dict) and cloud.get("disabled") is True


def installed_models(control):
    """手元にあるモデルの {名称: ダイジェスト}。クラウドのモデルは除く。"""

    models = _request("GET", "/api/tags", control).get("models")
    if not isinstance(models, list):
        raise OllamaError(INVALID)
    return {
        item["name"]: item.get("digest", "")
        for item in models
        if isinstance(item, dict) and isinstance(item.get("name"), str)
        and not item.get("remote_host") and not item.get("remote_model")
    }


@sensitive_variables()
def generate(messages, schema, control):
    """ローカル専用の設定とモデルを確認してから1回だけ生成し、回答の文字列を返す。"""

    registered = registered_model()
    if registered is None or not cloud_is_disabled(control):
        raise OllamaError(SETUP)
    name, digest = registered
    if installed_models(control).get(name) != digest:
        raise OllamaError(SETUP)

    result = _request("POST", "/api/chat", control, {
        "model": name,
        "messages": messages,
        "format": schema,
        "stream": False,
        "think": False,
        "options": {"temperature": 0, "seed": 1, "num_ctx": 4096, "num_predict": 300},
    })
    message = result.get("message")
    if (
        result.get("model") != name
        or result.get("done") is not True
        or result.get("done_reason") != "stop"
        or not isinstance(message, dict)
        or message.get("tool_calls")
        or not isinstance(message.get("content"), str)
    ):
        raise OllamaError(INVALID)
    return message["content"]
