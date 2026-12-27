"""Resilient TMS API client with rate limiting, retries/backoff, pagination, and idempotency."""

from __future__ import annotations

import hashlib
import json
import random
import threading
import time
from collections import deque
from typing import Any, Callable, Iterator, Optional

import httpx


class TMSError(Exception):
    """Raised when a TMS API request fails permanently."""

    def __init__(self, message: str, status_code: Optional[int] = None, body: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.body = body


class SlidingWindowRateLimiter:
    """Thread-safe sliding window rate limiter (default: 30 requests / 60s)."""

    def __init__(self, max_requests: int = 30, window_seconds: float = 60.0, sleep_fn: Callable[[float], None] = time.sleep, time_fn: Callable[[], float] = time.monotonic):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._sleep = sleep_fn
        self._time = time_fn
        self._timestamps: deque[float] = deque()
        self._lock = threading.Lock()

    def acquire(self) -> None:
        while True:
            wait_time = 0.0
            with self._lock:
                now = self._time()
                cutoff = now - self.window_seconds
                while self._timestamps and self._timestamps[0] <= cutoff:
                    self._timestamps.popleft()
                if len(self._timestamps) < self.max_requests:
                    self._timestamps.append(now)
                    return
                wait_time = (self._timestamps[0] + self.window_seconds) - now + 0.01
            if wait_time > 0:
                self._sleep(wait_time)


def make_idempotency_key(awb: str, action: str, payload: dict[str, Any]) -> str:
    """Generate a deterministic Idempotency-Key for a write operation."""
    canonical = json.dumps({"awb": awb, "action": action, "payload": payload}, sort_keys=True, ensure_ascii=False)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]
    return f"dlv-{awb}-{action}-{digest}"


class TMSClient:
    """Client for the Dellivery TMS API."""

    def __init__(
        self,
        base_url: str = "https://d2fx6o52qv8n2b.cloudfront.net",
        api_key: Optional[str] = None,
        max_rpm: int = 30,
        max_retries: int = 5,
        base_backoff: float = 0.5,
        timeout: float = 15.0,
        client: Optional[httpx.Client] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        rate_limiter: Optional[SlidingWindowRateLimiter] = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.max_retries = max_retries
        self.base_backoff = base_backoff
        self._sleep = sleep_fn
        self._rate_limiter = rate_limiter or SlidingWindowRateLimiter(
            max_requests=max_rpm, window_seconds=60.0, sleep_fn=sleep_fn
        )
        self._client = client or httpx.Client(base_url=self.base_url, timeout=timeout)

    def close(self) -> None:
        self._client.close()

    def _headers(self, extra: Optional[dict[str, str]] = None) -> dict[str, str]:
        headers: dict[str, str] = {"Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if extra:
            headers.update(extra)
        return headers

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict[str, Any]] = None,
        json_body: Optional[dict[str, Any]] = None,
        idempotency_key: Optional[str] = None,
        skip_auth: bool = False,
    ) -> dict[str, Any]:
        extra_headers: dict[str, str] = {}
        if idempotency_key:
            extra_headers["Idempotency-Key"] = idempotency_key

        last_exc: Optional[Exception] = None
        for attempt in range(self.max_retries + 1):
            self._rate_limiter.acquire()
            headers = {"Accept": "application/json", **extra_headers} if skip_auth else self._headers(extra_headers)
            try:
                resp = self._client.request(
                    method,
                    path,
                    params=params,
                    json=json_body,
                    headers=headers,
                )
            except (httpx.RequestError, httpx.TimeoutException) as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    delay = self.base_backoff * (2 ** attempt) + random.uniform(0, 0.25)
                    self._sleep(delay)
                    continue
                raise TMSError(f"TMS network/timeout error after {self.max_retries + 1} attempts: {exc}") from exc

            if resp.status_code == 429:
                retry_after_raw = resp.headers.get("Retry-After")
                try:
                    delay = float(retry_after_raw) if retry_after_raw else self.base_backoff * (2 ** attempt)
                except ValueError:
                    delay = self.base_backoff * (2 ** attempt)
                if attempt < self.max_retries:
                    self._sleep(delay)
                    continue
                raise TMSError("TMS rate limit exceeded (429)", status_code=429, body=resp.text)

            if resp.status_code >= 500:
                if attempt < self.max_retries:
                    delay = self.base_backoff * (2 ** attempt) + random.uniform(0, 0.25)
                    self._sleep(delay)
                    continue
                raise TMSError(f"TMS server error ({resp.status_code})", status_code=resp.status_code, body=resp.text)

            if resp.status_code >= 400:
                try:
                    err_body = resp.json()
                except Exception:
                    err_body = resp.text
                raise TMSError(f"TMS client error ({resp.status_code}): {err_body}", status_code=resp.status_code, body=err_body)

            if not resp.content:
                return {}
            return resp.json()

        raise TMSError(f"TMS request failed: {last_exc}")

    # --- Tenant & Sandbox ---
    def create_tenant(self, name: str) -> dict[str, Any]:
        data = self._request("POST", "/v1/sandbox/tenants", json_body={"name": name}, skip_auth=True)
        if data.get("api_key"):
            self.api_key = data["api_key"]
        return data

    # --- Read Endpoints ---
    def list_ndrs(
        self,
        *,
        status: Optional[str] = "open",
        page: int = 1,
        per_page: int = 50,
        awb: Optional[str] = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"page": page, "per_page": per_page}
        if status:
            params["status"] = status
        if awb:
            params["awb"] = awb
        return self._request("GET", "/v1/ndr", params=params)

    def iter_all_ndrs(
        self,
        *,
        status: Optional[str] = "open",
        per_page: int = 50,
        max_pages: Optional[int] = None,
    ) -> Iterator[dict[str, Any]]:
        page = 1
        pages_fetched = 0
        while True:
            res = self.list_ndrs(status=status, page=page, per_page=per_page)
            for item in res.get("data", []):
                yield item
            pages_fetched += 1
            next_page = res.get("next_page")
            if not next_page or (max_pages is not None and pages_fetched >= max_pages):
                break
            page = next_page

    def get_shipment(self, awb: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/shipments/{awb}")

    def check_pincode(self, pincode: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/pincodes/{pincode}")

    # --- Idempotent Write-Back Endpoints ---
    def schedule_reattempt(
        self,
        awb: str,
        *,
        date: str,
        slot: str,
        note: str = "Confirmed via AI NDR agent",
        idempotency_key: Optional[str] = None,
    ) -> dict[str, Any]:
        payload = {"date": date, "slot": slot, "note": note}
        key = idempotency_key or make_idempotency_key(awb, "reattempt", {"date": date, "slot": slot})
        return self._request("POST", f"/v1/shipments/{awb}/reattempt", json_body=payload, idempotency_key=key)

    def update_address(
        self,
        awb: str,
        *,
        line1: str,
        landmark: str,
        city: str,
        pincode: str,
        idempotency_key: Optional[str] = None,
    ) -> dict[str, Any]:
        payload = {"line1": line1, "landmark": landmark, "city": city, "pincode": pincode}
        key = idempotency_key or make_idempotency_key(awb, "address", payload)
        return self._request("POST", f"/v1/shipments/{awb}/address", json_body=payload, idempotency_key=key)

    def switch_to_prepaid(self, awb: str, idempotency_key: Optional[str] = None) -> dict[str, Any]:
        payload = {"mode": "prepaid"}
        key = idempotency_key or make_idempotency_key(awb, "payment-mode", payload)
        return self._request("POST", f"/v1/shipments/{awb}/payment-mode", json_body=payload, idempotency_key=key)

    def confirm_rto(self, awb: str, *, reason: str = "Customer refused / did not order", idempotency_key: Optional[str] = None) -> dict[str, Any]:
        payload = {"reason": reason}
        key = idempotency_key or make_idempotency_key(awb, "rto", payload)
        return self._request("POST", f"/v1/shipments/{awb}/rto", json_body=payload, idempotency_key=key)

    def opt_out(self, awb: str, idempotency_key: Optional[str] = None) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        key = idempotency_key or make_idempotency_key(awb, "opt-out", payload)
        return self._request("POST", f"/v1/shipments/{awb}/opt-out", json_body=payload, idempotency_key=key)
