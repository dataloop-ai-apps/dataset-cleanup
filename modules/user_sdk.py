"""
Per-user Dataloop SDK instances.

Single source: dataloop-ai-apps/dataset-insights backend/app/core/user_sdk.py. Copies in
dataset-cleanup (modules/user_sdk.py) and dataset-clustering-private
(tensorboard/backend/user_sdk.py) are refreshed with tools/fetch_user_sdk.sh: do not edit them.

An app service runs under a bot, and the global `dtlpy` singleton (`import dtlpy as dl`)
is authenticated as that bot for the whole process. Acting on behalf of the calling user
therefore requires a *separate* SDK instance with its own cookie file and token --
mutating the global singleton per request would race across concurrent users.

A trusted DPK is proxied by piper on the gateway's own origin. The browser attaches the
user's JWT cookie and the gateway's auth chain turns it into `Authorization: Bearer <user jwt>`
before the request reaches the pod. This module is the single place that turns that header
into an SDK acting as the calling user. Every call that carries identity must go through the
SDK returned here; the global `dtlpy` singleton is only for identity-free helpers (Filters,
enums, exceptions).

Instances are cached per token because `login_token()` costs a `GET /users/me` round trip;
the cache entry expires with the token itself. They cannot be torn down per request: callers
hand the SDK to background tasks that outlive the response (e.g. insights' `/export/run` hands
it to a background task and to the per-dataset exporter singleton).

The token is held in memory for the life of the session, but it is removed from disk right
after login so a user's JWT is not left at rest in the pod's filesystem.

The module imports no web framework. Errors are raised as `UserSdkError` subclasses carrying
an HTTP `status_code`; each app maps them to its framework's error response.
"""
import asyncio
import hashlib
import logging
import os
import shutil
import tempfile
import threading
import time
from typing import Dict, Optional, Tuple

import jwt as pyjwt

logger = logging.getLogger(__name__)

# Bound the cache so a long-running pod can't accumulate sessions indefinitely.
_MAX_SESSIONS = 128
# Refuse tokens this close to (or past) expiry, in seconds.
_EXPIRY_SKEW = 30

_sessions: Dict[str, Tuple[object, float, str]] = {}  # token_hash -> (sdk, exp, cookie_dir)
_lock = threading.Lock()

# Cache successful access checks by (token_hash, resource, resource_id) -> (expiry timestamp, entity).
# Avoids repeated SDK round-trips on parallel per-graph requests (e.g. 15 checks per page load)
# and on panels that poll a status endpoint every second.
_access_cache: Dict[Tuple[str, str, str], Tuple[float, object]] = {}
_access_lock = threading.Lock()
_ACCESS_TTL = 60          # seconds; short enough to respect revocations promptly
_ACCESS_CACHE_MAX = 2048  # entries; evict oldest on overflow to bound memory


class UserSdkError(Exception):
    """Base error of this module; `status_code` is the HTTP status the app should return."""
    status_code = 500

    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


class Unauthenticated(UserSdkError):
    """The request carries no usable user credentials (missing, expired or rejected token)."""
    status_code = 401


class AccessDenied(UserSdkError):
    """The calling user cannot read the requested resource."""
    status_code = 403


def _token_expiry(token: str) -> float:
    """Expiry of the JWT, as a unix timestamp (0.0 if it cannot be read). Signature is verified
    by the platform on every call; here we only need the claim to decide how long to cache."""
    try:
        # oxsec-disable jwt-signature-disabled - only reading 'exp' for cache TTL; the
        # platform validates the signature on every API call made with this token.
        claims = pyjwt.decode(token, options={"verify_signature": False, "verify_exp": False})
        return float(claims.get("exp", 0))
    except Exception:
        return 0.0


def _evict_locked(token_hash: str):
    """Drop one cached session and delete its cookie directory. Caller holds `_lock`."""
    entry = _sessions.pop(token_hash, None)
    if entry is None:
        return
    _, _, cookie_dir = entry
    shutil.rmtree(cookie_dir, ignore_errors=True)


def _purge_expired_locked():
    """Evict every cached session whose token has expired. Caller holds `_lock`."""
    now = time.time()
    for token_hash in [h for h, (_, exp, _) in _sessions.items() if exp <= now]:
        _evict_locked(token_hash)


def _build_sdk(token: str):
    """Create an isolated SDK instance authenticated as the token's user.

    Returns:
        A tuple of the SDK instance and the temporary directory holding its cookie file.
    """
    import dtlpy as dl
    from dtlpy.new_instance import Dtlpy

    # Each instance needs its own cookie file, otherwise it shares (and overwrites)
    # the bot's token in the default ~/.dataloop cookie.
    cookie_dir = tempfile.mkdtemp(prefix="dl-user-sdk-")
    cookie_path = os.path.join(cookie_dir, "cookie.json")
    try:
        sdk = Dtlpy(cookie_filepath=cookie_path)
        sdk.setenv(dl.environment())
        sdk.login_token(token)
        # login_token persists the JWT to the cookie file. The client keeps it in
        # memory as well, so delete the file straight away rather than leaving a
        # user's token at rest on the pod for the life of the session. dtlpy
        # recreates the file for its own settings, but never re-writes the token
        # unless it is set again -- which does not happen for these instances.
        if os.path.exists(cookie_path):
            os.remove(cookie_path)
        return sdk, cookie_dir
    except Exception:
        shutil.rmtree(cookie_dir, ignore_errors=True)
        raise


def get_sdk_for_token(token: str):
    """Return a cached per-user SDK for the given JWT, creating one if needed.

    Raises:
        Unauthenticated: If the token is expired or the platform rejects it.
    """
    exp = _token_expiry(token)
    if exp and exp - _EXPIRY_SKEW <= time.time():
        raise Unauthenticated("Token expired")

    token_hash = hashlib.sha256(token.encode()).hexdigest()

    with _lock:
        _purge_expired_locked()
        entry = _sessions.get(token_hash)
        if entry is not None:
            return entry[0]

    # Build outside the lock: login_token() does a network round trip.
    try:
        sdk, cookie_dir = _build_sdk(token)
    except Exception as e:
        logger.warning(f"Failed to authenticate user token: {e}")
        raise Unauthenticated("Invalid or unauthorized token")
    # Stamp a stable, unique identifier onto the SDK so downstream caches
    # (e.g. insights' BinariesConfigStore._binaries_cache) can key by session rather than
    # id(), which Python recycles after GC and could produce false cache hits.
    sdk._cache_key = token_hash

    with _lock:
        existing = _sessions.get(token_hash)
        if existing is not None:
            # Another request built one first -- keep it and drop ours.
            shutil.rmtree(cookie_dir, ignore_errors=True)
            return existing[0]
        if len(_sessions) >= _MAX_SESSIONS:
            oldest = min(_sessions, key=lambda h: _sessions[h][1])
            _evict_locked(oldest)
        _sessions[token_hash] = (sdk, exp or (time.time() + 3600), cookie_dir)

    return sdk


def extract_token(request) -> Optional[str]:
    """The user's JWT from `Authorization: Bearer <jwt>`, falling back to the raw `JWT` cookie.

    Works with any request object exposing `headers.get` and `cookies.get`
    (Starlette/FastAPI and Werkzeug/Flask both do).
    """
    auth_header = request.headers.get("authorization") or ""
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    return request.cookies.get("JWT")


def get_user_sdk(request):
    """An SDK instance acting as the calling user.

    Raises:
        Unauthenticated: If the request carries no usable credentials.
    """
    token = extract_token(request)
    if not token:
        raise Unauthenticated("Missing user credentials")
    return get_sdk_for_token(token)


# -- Access checks -------------------------------------------------------------
# Data an app caches per resource is often shared between users, so the caller's permission
# has to be established before they reach that cache. Each check is a read performed as the
# user: if the platform refuses, so do we. The fetched entity is returned (and cached with the
# grant) so callers never need a second `get`.

def _check_access(fetch, resource: str, resource_id: str, sdk=None):
    """Run `fetch` as the user and return its entity, cached per (user, resource) for `_ACCESS_TTL`.

    Raises:
        AccessDenied: If the platform refuses the read.
    """
    token_hash = getattr(sdk, '_cache_key', None)
    cache_key = (token_hash, resource, resource_id)
    if token_hash:
        with _access_lock:
            cached = _access_cache.get(cache_key)
            if cached and cached[0] > time.time():
                return cached[1]  # still valid — skip the SDK round-trip
    try:
        entity = fetch()
    except Exception as e:
        logger.info(f"Denying access to {resource} {resource_id}: {e}")
        raise AccessDenied(f"No access to {resource} {resource_id}")
    if token_hash:
        with _access_lock:
            if len(_access_cache) >= _ACCESS_CACHE_MAX:
                oldest = min(_access_cache, key=lambda k: _access_cache[k][0])
                del _access_cache[oldest]
            _access_cache[cache_key] = (time.time() + _ACCESS_TTL, entity)
    return entity


def verify_dataset_access(sdk, dataset_id: str):
    """Return the dataset entity, or raise `AccessDenied` if the user cannot read it."""
    return _check_access(lambda: sdk.datasets.get(dataset_id=dataset_id), "dataset", dataset_id, sdk)


def verify_task_access(sdk, task_id: str):
    """Return the task entity, or raise `AccessDenied` if the user cannot read it."""
    return _check_access(lambda: sdk.tasks.get(task_id=task_id), "task", task_id, sdk)


def verify_service_access(sdk, service_id: str):
    """Return the service entity, or raise `AccessDenied` if the user cannot read it."""
    return _check_access(lambda: sdk.services.get(service_id=service_id), "service", service_id, sdk)


# -- Async wrappers for route handlers -----------------------------------------
# The underlying SDK calls are blocking HTTP; run them off the event loop.

async def async_verify_dataset_access(sdk, dataset_id: str):
    """`verify_dataset_access` off the event loop."""
    return await asyncio.to_thread(verify_dataset_access, sdk, dataset_id)


async def async_verify_task_access(sdk, task_id: str):
    """`verify_task_access` off the event loop."""
    return await asyncio.to_thread(verify_task_access, sdk, task_id)


async def async_verify_service_access(sdk, service_id: str):
    """`verify_service_access` off the event loop."""
    return await asyncio.to_thread(verify_service_access, sdk, service_id)
