"""OpenAI-compatible chat completions provider (`--provider openai`).

The endpoint is worker configuration, never job data:
  INFER_OPENAI_BASE_URL  default http://127.0.0.1:11434/v1 (local Ollama)
  INFER_OPENAI_API_KEY   optional on loopback, required for a remote endpoint
  INFER_OPENAI_TRANSPORT direct (default) or windows: curl.exe from WSL to
                         Windows loopback, without a key (argv is visible)

Remote endpoints must use HTTPS (certificate verified). There are no redirects,
proxies or fallbacks. The job's ceiling is its token limit: the request's
max_tokens leaves room for a conservative prompt estimate, and the charge is
the reported total_tokens. Missing usage is charged the full ceiling. The key
is sent only in the Authorization header and never appears in errors,
metadata, events, metrics or spans.
"""

import http.client
import json
import os
import re
import ssl
import subprocess
import urllib.parse

from inference import pricing

DEFAULT_BASE_URL = "http://127.0.0.1:11434/v1"
MAX_BYTES = 1048576
# Upper bound on prompt tokens: at most one token per UTF-8 byte for common
# BPE tokenizers, plus chat-template overhead.
PROMPT_OVERHEAD_TOKENS = 32
LOOPBACK = {"127.0.0.1", "::1", "localhost"}
CLOUD_MODEL = re.compile(r"(^|[:\-])cloud$")


class Disabled(ValueError):
    """Configuration does not allow the call. Raised before any request."""


class RateLimited(Exception):
    """HTTP 429: the provider refused the request, so nothing was billed."""


def completion_limit(prompt, ceiling):
    """max_tokens for a job, or a non-positive number if the ceiling is too small."""
    return ceiling - len(prompt.encode("utf-8")) - PROMPT_OVERHEAD_TOKENS


def endpoint():
    """Validated (scheme, host, port, path, key) from the environment."""
    raw = os.environ.get("INFER_OPENAI_BASE_URL", "").strip() or DEFAULT_BASE_URL
    url = urllib.parse.urlsplit(raw)
    if url.scheme not in ("http", "https") or not url.hostname:
        raise Disabled("INFER_OPENAI_BASE_URL must be an http(s) URL")
    if url.username or url.password or url.query or url.fragment:
        raise Disabled("INFER_OPENAI_BASE_URL must not contain credentials or a query")
    loopback = url.hostname in LOOPBACK
    if not loopback and url.scheme != "https":
        raise Disabled("a remote endpoint requires https")
    key = os.environ.get("INFER_OPENAI_API_KEY", "").strip() or None
    if not loopback and key is None:
        raise Disabled("a remote endpoint requires INFER_OPENAI_API_KEY")
    port = url.port or (443 if url.scheme == "https" else 80)
    return url.scheme, url.hostname, port, url.path.rstrip("/"), key, loopback


def _post(scheme, host, port, path, body, key, timeout):
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if key is not None:
        headers["Authorization"] = f"Bearer {key}"
    if scheme == "https":
        conn = http.client.HTTPSConnection(
            host, port, timeout=timeout, context=ssl.create_default_context()
        )
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("POST", path, json.dumps(body).encode(), headers)
        response = conn.getresponse()
        if response.status == 429:
            raise RateLimited
        if response.status != 200:
            # Includes redirects, which are never followed.
            raise ValueError("provider rejected request")
        if response.length is not None and response.length > MAX_BYTES:
            raise ValueError("oversized response")
        raw = response.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("oversized response")
        return raw
    finally:
        conn.close()


def _windows_post(url, body, timeout):
    # Same hardening as the Ollama windows transport: no curlrc, proxies,
    # redirects or shell. Body via stdin; status code appended to stdout.
    cmd = [
        "curl.exe",
        "--disable",
        "--noproxy",
        "*",
        "--silent",
        "--max-time",
        str(timeout),
        "--max-filesize",
        str(MAX_BYTES),
        "--header",
        "Content-Type: application/json",
        "--data-binary",
        "@-",
        "--write-out",
        "%{http_code}",
        url,
    ]
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            input=json.dumps(body).encode(),
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise TimeoutError from None
    if proc.returncode == 28:
        raise TimeoutError
    if proc.returncode == 7:
        raise ConnectionRefusedError
    status = proc.stdout[-3:]
    if proc.returncode == 0 and status == b"429":
        raise RateLimited
    if proc.returncode or status != b"200":
        raise ValueError("provider rejected request")
    raw = proc.stdout[:-3]
    if len(raw) > MAX_BYTES:
        raise ValueError("oversized response")
    return raw


def _count(usage, name):
    value = usage.get(name)
    if type(value) is not int or not 0 <= value < 2**63:
        raise ValueError("invalid usage")
    return value


def generate(job):
    scheme, host, port, base, key, loopback = endpoint()
    if loopback and CLOUD_MODEL.search(job["model"].lower()):
        # Local Ollama can proxy "*-cloud" models to a remote service. Loopback
        # must mean local execution, like the ollama provider's remote check.
        raise Disabled("cloud-proxied model refused on a loopback endpoint")
    limit = completion_limit(job["prompt"], job["ceiling"])
    if limit < 1:
        raise Disabled("ceiling too small for prompt")
    body = {
        "model": job["model"],
        "messages": [{"role": "user", "content": job["prompt"]}],
        "max_tokens": limit,
        "stream": False,
    }
    transport = os.environ.get("INFER_OPENAI_TRANSPORT", "direct")
    if transport == "windows":
        if not loopback or key is not None:
            raise Disabled("the windows transport is loopback-only and keyless")
        netloc = f"[{host}]" if ":" in host else host
        raw = _windows_post(
            f"{scheme}://{netloc}:{port}{base}/chat/completions",
            body,
            job["timeout_seconds"],
        )
    elif transport == "direct":
        raw = _post(
            scheme,
            host,
            port,
            base + "/chat/completions",
            body,
            key,
            job["timeout_seconds"],
        )
    else:
        raise Disabled("INFER_OPENAI_TRANSPORT must be direct or windows")
    try:
        data = json.loads(raw)
        choice = data["choices"][0]
        result = choice["message"]["content"]
        reason = choice.get("finish_reason")
    except (ValueError, KeyError, IndexError, TypeError):
        raise ValueError("invalid response") from None
    if not isinstance(result, str) or "\x00" in result:
        raise ValueError("invalid response")
    if reason == "length":
        # Cut off at max_tokens. Never store a truncated answer as a result.
        raise ValueError("truncated generation")
    result.encode("utf-8")  # Reject unpaired surrogates before settlement.
    metadata: dict[str, object] = {"endpoint": "loopback" if loopback else "remote"}
    if isinstance(reason, str) and len(reason) <= 40:
        metadata["finish_reason"] = reason
    served = data.get("model")
    if isinstance(served, str) and 0 < len(served) <= 200:
        metadata["served_model"] = served
    usage = data.get("usage")
    if isinstance(usage, dict) and "total_tokens" in usage:
        for name in ("prompt_tokens", "completion_tokens", "total_tokens"):
            if name in usage:
                metadata[name] = _count(usage, name)
        cost = _count(usage, "total_tokens")
        if "prompt_tokens" in metadata and "completion_tokens" in metadata:
            usd = pricing.estimate(
                job["model"], metadata["prompt_tokens"], metadata["completion_tokens"]
            )
            if usd is not None:
                metadata["estimated_cost_usd"] = usd
        if cost > job["ceiling"]:
            # The reservation is the most an attempt can record; flag the gap.
            metadata["usage_exceeded_ceiling"] = True
            cost = job["ceiling"]
    else:
        metadata["usage_missing"] = True
        cost = job["ceiling"]
    return result, cost, metadata
