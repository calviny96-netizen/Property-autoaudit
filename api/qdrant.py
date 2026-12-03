import http.client
import io
import json
import os
import threading
import urllib.error
import urllib.request
import urllib.parse
import time

from embedding import VECTOR_SIZE
from tenant import workspace_id


QDRANT_URL = os.getenv("QDRANT_URL", "http://host.docker.internal:6333").rstrip("/")
COLLECTION = os.getenv("QDRANT_COLLECTION", "xm_rag")


def _request(method: str, path: str, payload=None, timeout: int = 20):
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        f"{QDRANT_URL}{path}",
        data=body,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    last_error = None
    for attempt in range(5):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            last_error = exc
            if attempt < 4:
                time.sleep(2 ** attempt)
    raise last_error


# Keep-alive: a thread opts in (the matching prefetch workers do) and then reuses one connection for its queries,
# instead of a new TCP connection per call. Other threads and callers keep using _request unchanged.
_local = threading.local()


def enable_keepalive() -> None:
    _local.keepalive = True


def _proxied() -> bool:
    """urllib honours *_proxy variables; the plain http.client connection would not, so it steps aside then."""
    parts = urllib.parse.urlsplit(QDRANT_URL)
    return bool(urllib.request.getproxies().get(parts.scheme)) and not urllib.request.proxy_bypass(parts.hostname or '')


_proxy_verdicts = {}


def _keepalive_allowed() -> bool:
    """_proxied() decided once per Qdrant URL: the environment does not change while the process runs."""
    if QDRANT_URL not in _proxy_verdicts:
        _proxy_verdicts[QDRANT_URL] = not _proxied()
    return _proxy_verdicts[QDRANT_URL]


def _drop_connection() -> None:
    conn = getattr(_local, 'conn', None)
    _local.conn = None
    if conn is not None:
        conn.close()


def _request_keepalive(method: str, path: str, payload=None, timeout: int = 20):
    """_request over a per-thread persistent connection: same retries, backoff, HTTPError and result."""
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    parts = urllib.parse.urlsplit(QDRANT_URL)
    last_error = None
    reconnected = False
    attempt = 0
    while attempt < 5:
        conn = getattr(_local, 'conn', None)
        reused = conn is not None and conn.sock is not None
        if conn is None:
            connection = http.client.HTTPSConnection if parts.scheme == 'https' else http.client.HTTPConnection
            conn = _local.conn = connection(parts.hostname, parts.port, timeout=timeout)
        conn.timeout = timeout
        if conn.sock is not None:
            conn.sock.settimeout(timeout)
        try:
            conn.request(method, parts.path + path, body=body, headers={"Content-Type": "application/json"})
            response = conn.getresponse()
            data = response.read()
        except (http.client.HTTPException, OSError) as exc:
            _drop_connection()
            last_error = exc
            if reused and not reconnected and isinstance(exc, (ConnectionError, http.client.BadStatusLine)):
                # The server closed an idle connection: reopening it is not a failed attempt.
                reconnected = True
                continue
            if attempt < 4:
                time.sleep(2 ** attempt)
            attempt += 1
            continue
        if 300 <= response.status < 400:
            # A proxy or load balancer answering with a redirect: urllib knows what to do with it, this client does not.
            _drop_connection()
            return _request(method, path, payload, timeout)
        if response.status >= 400:
            raise urllib.error.HTTPError(f"{QDRANT_URL}{path}", response.status, response.reason, response.headers, io.BytesIO(data))
        return json.loads(data.decode("utf-8"))
    raise last_error


def ensure_collection() -> None:
    created = False
    try:
        _request("GET", f"/collections/{COLLECTION}")
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        _request(
            "PUT",
            f"/collections/{COLLECTION}",
            {"vectors": {"size": VECTOR_SIZE, "distance": "Cosine"}, "on_disk_payload": True},
        )
        created = True
    if created:
        for field, schema in (("company_id", "keyword"), ("document_type", "keyword"), ("categories", "keyword"), ("active", "bool"), ("agent_name", "keyword")):
            _request("PUT", f"/collections/{COLLECTION}/index?wait=true", {"field_name": field, "field_schema": schema})


def ensure_purpose_index() -> bool:
    """Payload index on transaction_type: the purpose filter of ``query`` then no longer reads payloads from disk.

    An existing index is left alone. The build runs in Qdrant in the background (wait=false), so a big
    collection does not hold up startup. Returns True when it asked for the index.

    With the index Qdrant may plan the filtered search differently, and an approximate search can then return another
    top 50 than today: turn it on as its own step, after comparing the matches against the unindexed collection."""
    schema = _request("GET", f"/collections/{COLLECTION}").get("result", {}).get("payload_schema", {})
    if "transaction_type" in schema:
        return False
    _request("PUT", f"/collections/{COLLECTION}/index?wait=false", {"field_name": "transaction_type", "field_schema": "keyword"})
    return True


def upsert(points: list[dict]) -> int:
    if not points:
        return 0
    ensure_collection()
    _request("PUT", f"/collections/{COLLECTION}/points?wait=true", {"points": points}, timeout=90)
    return len(points)


def status(include_counts=True) -> dict:
    try:
        result = _request("GET", f"/collections/{COLLECTION}", timeout=3).get("result", {})
        info = {"ok": True, "status": result.get("status", "unknown")}
        if include_counts:
            scoped = _request("POST", f"/collections/{COLLECTION}/points/count", {
                "filter": {"must": [{"key": "company_id", "match": {"value": workspace_id()}}]}, "exact": True,
            }, timeout=3).get("result", {})
            info['points'] = scoped.get('count', 0)
        return info
    except Exception as exc:
        return {"ok": False, "collection": COLLECTION, "error": str(exc)}


def query(vector: list[float], document_type: str | None = None, category: str | None = None, limit: int = 10,
          transaction_types: list[str] | None = None) -> list[dict]:
    conditions = [{"key": "company_id", "match": {"value": workspace_id()}}, {"key": "active", "match": {"value": True}}]
    if document_type:
        conditions.append({"key": "document_type", "match": {"value": document_type}})
    if category:
        conditions.append({"key": "categories", "match": {"value": category}})
    if transaction_types:
        # Purpose first: semantic slots go only to listings whose purpose can match.
        conditions.append({"key": "transaction_type", "match": {"any": list(transaction_types)}})
    send = _request_keepalive if getattr(_local, 'keepalive', False) and _keepalive_allowed() else _request
    result = send(
        "POST",
        f"/collections/{COLLECTION}/points/query",
        {"query": vector, "filter": {"must": conditions}, "limit": min(limit, 50), "with_payload": True},
    ).get("result", {})
    return result.get("points", result if isinstance(result, list) else [])
