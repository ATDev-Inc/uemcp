"""External asset-library providers.

A provider knows how to search a web catalog and download an asset to a local
file that Unreal can import. Providers are pure Python: no Unreal dependency and
no third-party packages (stdlib ``urllib``/``zipfile`` only), so they are fully
unit-testable. The MCP layer downloads with a provider, then reuses the normal
``ue_import_asset`` path to bring the file into the project.

Implemented here: Sketchfab. The :class:`AssetProvider` interface is the
extension point for further providers (AI generation such as Meshy, and
Fab/Quixel Megascans) -- they subclass it and register in ``_PROVIDERS``.
"""

from __future__ import annotations

import contextlib
import functools
import http.client
import json
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from abc import ABC, abstractmethod
from dataclasses import dataclass

_USER_AGENT = "uemcp-asset-client"
_HTTP_TIMEOUT = 60.0
_MODEL_EXTS = (".gltf", ".glb", ".fbx", ".obj")  # in UE import preference order
_MAX_ARCHIVE_BYTES = 1024 * 1024 * 1024  # 1 GB uncompressed cap (zip-bomb guard)
_MAX_ARCHIVE_MEMBERS = 10000
_MAX_DOWNLOAD_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB per downloaded file
_MAX_JSON_BYTES = 5 * 1024 * 1024  # 5 MB per API response
_MAX_JSON_SECONDS = 120.0  # whole API response, however slowly it arrives
_MAX_DOWNLOAD_SECONDS = 3600.0  # whole file download
# Sketchfab uids and Meshy task ids are short tokens. Anything else (a slash, a
# dot, a '#' or '?') would change the request URL or the local file path.
_ASSET_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


class AssetProviderError(RuntimeError):
    """A provider could not search or download (auth, network, or no results)."""


@dataclass
class AssetHit:
    uid: str
    name: str
    author: str = ""
    license: str = ""
    face_count: int | None = None
    downloadable: bool = True

    def as_dict(self) -> dict:
        return {
            "uid": self.uid,
            "name": self.name,
            "author": self.author,
            "license": self.license,
            "face_count": self.face_count,
            "downloadable": self.downloadable,
        }


def _require_https(url: str) -> None:
    """Only fetch over https. Blocks file://, ftp://, and plain-http SSRF from a
    download URL that arrived in (untrusted) API response JSON."""
    if not isinstance(url, str):
        raise AssetProviderError(f"Refusing to fetch a URL that is not text ({type(url).__name__})")
    try:
        scheme = urllib.parse.urlparse(url).scheme.lower()
    except ValueError as exc:  # for example an IPv6 host with no closing bracket
        raise AssetProviderError(f"Refusing to fetch a malformed URL ({exc})") from exc
    if scheme != "https":
        raise AssetProviderError(f"Refusing to fetch non-https URL (scheme {scheme!r})")


def _check_id(value: str, kind: str) -> str:
    """Reject an asset id that is not a plain token before it reaches a URL or a path."""
    if not isinstance(value, str) or not _ASSET_ID.fullmatch(value):
        raise AssetProviderError(
            f"Invalid {kind} {value!r}: expected letters, digits, '-' or '_' only."
        )
    return value


def _public_url(url: str) -> str:
    """A URL without its query string, for messages. Download links are often
    pre-signed, and the signature has no business in an error shown to the model."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:  # not a URL urllib can take apart: cut it by hand
        return re.split(r"[?#]", url, maxsplit=1)[0]
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


_URL_IN_TEXT = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>]+")


def _safe_text(value) -> str:
    """Error text with the query string cut from any URL inside it. urllib quotes
    the redirect target in some of its messages, signature and all."""
    return _URL_IN_TEXT.sub(lambda match: _public_url(match.group(0)), str(value))


class _UnreadBody:
    """Stands in for a redirect response, so its body is never read.

    urllib reads the whole body of a redirect before following it, with no limit.
    Nothing needs that body, and the connection is closed either way.
    """

    def __init__(self, fp):
        self._fp = fp

    def read(self, *_args):
        return b""

    def __getattr__(self, name):
        return getattr(self._fp, name)


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow redirects only to https, and never carry credentials to another host.

    urllib on its own follows a redirect from https to http or ftp, and copies
    every request header (the API token included) onto the redirected request.
    """

    def http_error_302(self, req, fp, code, msg, headers):
        try:
            return super().http_error_302(req, _UnreadBody(fp), code, msg, headers)
        except ValueError as exc:  # urllib could not parse the Location header
            raise AssetProviderError(f"Refusing a redirect to a malformed URL ({exc})") from exc

    http_error_301 = http_error_303 = http_error_307 = http_error_302
    if hasattr(urllib.request.HTTPRedirectHandler, "http_error_308"):  # Python 3.11+
        http_error_308 = http_error_302

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _require_https(newurl)
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is None:
            return None
        old_host = urllib.parse.urlsplit(req.full_url).netloc.lower()
        new_host = urllib.parse.urlsplit(newurl).netloc.lower()
        if old_host != new_host:
            for name in [n for n in new.headers if n.lower() == "authorization"]:
                del new.headers[name]
        return new


class _TimeLimit:
    """One overall time limit for a request: handshake, headers, redirects and body."""

    def __init__(self, seconds: float):
        self.seconds = seconds
        self.deadline = time.monotonic() + seconds
        # Set when a wait that was given all the time left ran out. The clock can
        # read a moment short of the deadline at that point, so it is not enough.
        self.reached = False

    def remaining(self) -> float:
        return self.deadline - time.monotonic()

    def passed(self) -> bool:
        return self.reached or self.remaining() <= 0

    def error(self) -> AssetProviderError:
        return AssetProviderError(f"the response took longer than {self.seconds:g}s")


# The limit of the request the current thread is making, for the sockets it opens.
_exchange = threading.local()


class _TimedSocket(ssl.SSLSocket):
    """A TLS socket that counts every wait against its request's overall time limit.

    A socket timeout bounds one wait. http.client waits many times where no caller
    can look at a clock: reading headers, chunk sizes and trailers. A server that
    sends a byte now and then could keep any of those going for as long as it
    liked. So the time that is left is applied here, to each wait, before it starts.
    """

    def _timed(self, wait, *args, **kwargs):
        limit = getattr(_exchange, "limit", None)
        if limit is None:
            return wait(*args, **kwargs)
        remaining = limit.remaining()
        if remaining <= 0:
            limit.reached = True
            raise TimeoutError("the time limit for this request has passed")
        self.settimeout(min(_HTTP_TIMEOUT, remaining))
        try:
            return wait(*args, **kwargs)
        except TimeoutError:
            if remaining <= _HTTP_TIMEOUT:  # this wait had all the time that was left
                limit.reached = True
            raise

    def do_handshake(self, *args, **kwargs):
        return self._timed(super().do_handshake, *args, **kwargs)

    def read(self, *args, **kwargs):  # recv() and recv_into() both come through here
        return self._timed(super().read, *args, **kwargs)

    def send(self, *args, **kwargs):  # and sendall() through here
        return self._timed(super().send, *args, **kwargs)


def _tls_context() -> ssl.SSLContext:
    """The default TLS settings, with sockets that keep to the request's time limit."""
    context = ssl.create_default_context()
    # http.client sets these two on the context it would otherwise create itself.
    context.set_alpn_protocols(["http/1.1"])
    if context.post_handshake_auth is not None:
        context.post_handshake_auth = True
    context.sslsocket_class = _TimedSocket
    return context


@functools.lru_cache(maxsize=1)
def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(
        _SafeRedirectHandler, urllib.request.HTTPSHandler(context=_tls_context())
    )


def _open(req: urllib.request.Request):
    """Open a request through the redirect-checking opener. Monkeypatched in tests."""
    timeout = _HTTP_TIMEOUT
    limit = getattr(_exchange, "limit", None)
    if limit is not None:  # also bounds the TCP connect, which happens before TLS
        timeout = max(min(timeout, limit.remaining()), 0.001)
    return _opener().open(req, timeout=timeout)


@contextlib.contextmanager
def _timed(req: urllib.request.Request, seconds: float):
    """Open a request and yield (response, limit), holding all of it to `seconds`.

    Whatever goes wrong once the time is up (a timeout, a reply cut short) is
    reported as the limit being reached, which is what happened.
    """
    limit = _TimeLimit(seconds)
    _exchange.limit = limit
    try:
        with _open(req) as resp:
            yield resp, limit
    except AssetProviderError:
        raise
    except Exception as exc:
        if limit.passed():
            raise limit.error() from exc
        raise
    finally:
        _exchange.limit = None


def _chunks(resp, limit: _TimeLimit):
    """Yield a response body piece by piece until it ends or the time limit passes."""
    read = getattr(resp, "read1", resp.read)  # read1 returns what has arrived so far
    while True:
        chunk = read(65536)
        if limit.passed():
            raise limit.error()
        if not chunk:
            return
        yield chunk


def _read_json(resp, limit: _TimeLimit) -> dict:
    body = b""
    for chunk in _chunks(resp, limit):
        body += chunk
        if len(body) > _MAX_JSON_BYTES:
            raise AssetProviderError(f"API response is larger than {_MAX_JSON_BYTES} bytes")
    try:
        data = json.loads(body.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise AssetProviderError(f"API response is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise AssetProviderError("API response is not a JSON object")
    return data


def _text_field(value) -> str:
    """A field of a vendor reply that should be text: the text, or nothing."""
    return value if isinstance(value, str) else ""


def _bad_response(exc: Exception) -> str:
    return _safe_text(exc) or type(exc).__name__


def _get_json(url: str, headers: dict | None = None) -> dict:
    """GET a URL and parse JSON. Module-level so tests can monkeypatch it."""
    _require_https(url)
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT, **(headers or {})})
    shown = _public_url(url)
    try:
        with _timed(req, _MAX_JSON_SECONDS) as (resp, limit):
            return _read_json(resp, limit)
    except urllib.error.HTTPError as exc:
        raise AssetProviderError(f"HTTP {exc.code} from {shown}: {_safe_text(exc.reason)}") from exc
    except urllib.error.URLError as exc:
        raise AssetProviderError(f"Could not reach {shown}: {_safe_text(exc.reason)}") from exc
    except http.client.HTTPException as exc:  # a reply cut short or not HTTP at all
        raise AssetProviderError(f"Bad response from {shown}: {_bad_response(exc)}") from exc
    except OSError as exc:  # the connection dropped or went quiet mid-reply
        raise AssetProviderError(f"Connection to {shown} failed: {_bad_response(exc)}") from exc


def _download(url: str, dest_path: str) -> str:
    """Stream a URL to a local file. Module-level so tests can monkeypatch it."""
    _require_https(url)
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    shown = _public_url(url)
    try:
        with _timed(req, _MAX_DOWNLOAD_SECONDS) as (resp, limit):
            with open(dest_path, "wb") as fh:
                written = 0
                for chunk in _chunks(resp, limit):
                    written += len(chunk)
                    if written > _MAX_DOWNLOAD_BYTES:
                        raise AssetProviderError(
                            f"file is larger than the {_MAX_DOWNLOAD_BYTES} byte limit"
                        )
                    fh.write(chunk)
    except (
        urllib.error.HTTPError,
        urllib.error.URLError,
        http.client.HTTPException,
        OSError,
        AssetProviderError,
    ) as exc:
        # Don't leave a truncated/empty file behind for a later import to choke on.
        try:
            os.remove(dest_path)
        except OSError:
            pass
        raise AssetProviderError(f"Download failed from {shown}: {_safe_text(exc)}") from exc
    return dest_path


def _post_json(url: str, payload: dict, headers: dict | None = None) -> dict:
    """POST a JSON body and parse the JSON response. Monkeypatched in tests."""
    _require_https(url)
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"User-Agent": _USER_AGENT, "Content-Type": "application/json", **(headers or {})},
        method="POST",
    )
    shown = _public_url(url)
    try:
        with _timed(req, _MAX_JSON_SECONDS) as (resp, limit):
            return _read_json(resp, limit)
    except urllib.error.HTTPError as exc:
        raise AssetProviderError(f"HTTP {exc.code} from {shown}: {_safe_text(exc.reason)}") from exc
    except urllib.error.URLError as exc:
        raise AssetProviderError(f"Could not reach {shown}: {_safe_text(exc.reason)}") from exc
    except http.client.HTTPException as exc:  # a reply cut short or not HTTP at all
        raise AssetProviderError(f"Bad response from {shown}: {_bad_response(exc)}") from exc
    except OSError as exc:  # the connection dropped or went quiet mid-reply
        raise AssetProviderError(f"Connection to {shown} failed: {_bad_response(exc)}") from exc


def _extract_model(archive_path: str, dest_dir: str) -> str:
    """Unzip a downloaded model archive and return the best importable file."""
    extract_dir = os.path.join(dest_dir, "model")
    try:
        with zipfile.ZipFile(archive_path) as zf:
            infos = zf.infolist()
            if len(infos) > _MAX_ARCHIVE_MEMBERS:
                raise AssetProviderError(f"Archive has too many entries ({len(infos)})")
            total = sum(i.file_size for i in infos)
            if total > _MAX_ARCHIVE_BYTES:
                raise AssetProviderError(f"Refusing to extract {total} bytes (zip-bomb guard)")
            zf.extractall(extract_dir)
    except AssetProviderError:
        raise
    # zipfile reports a bad archive in many ways: BadZipFile, OSError for names
    # that cannot be written, NotImplementedError for a compression method or
    # version it lacks, RuntimeError for an encrypted member, zlib.error and
    # EOFError for corrupt or cut-off data. All of them mean the same thing here.
    except Exception as exc:
        detail = str(exc) or type(exc).__name__
        raise AssetProviderError(f"Could not unpack the downloaded archive: {detail}") from exc
    found: dict[str, str] = {}
    for root, _dirs, files in os.walk(extract_dir):
        for name in files:
            ext = os.path.splitext(name)[1].lower()
            if ext in _MODEL_EXTS and ext not in found:
                found[ext] = os.path.join(root, name)
    for ext in _MODEL_EXTS:
        if ext in found:
            return found[ext]
    raise AssetProviderError(f"No importable model ({', '.join(_MODEL_EXTS)}) in {archive_path}")


class AssetProvider(ABC):
    """Search a web catalog and download an asset to a local file UE can import."""

    name: str = "asset"

    @abstractmethod
    def search(self, query: str, limit: int = 20) -> list[AssetHit]:
        """Return matching assets. ``uid`` of a hit feeds :meth:`download`."""

    @abstractmethod
    def download(self, uid: str, dest_dir: str) -> str:
        """Download asset ``uid`` into ``dest_dir``; return a local path to import."""


class SketchfabProvider(AssetProvider):
    """Sketchfab: search is public; download needs ``SKETCHFAB_API_TOKEN``."""

    name = "sketchfab"
    SEARCH_URL = "https://api.sketchfab.com/v3/search"
    MODEL_URL = "https://api.sketchfab.com/v3/models"

    def __init__(self, token: str | None = None):
        self.token = token if token is not None else os.environ.get("SKETCHFAB_API_TOKEN")

    def _auth_headers(self) -> dict:
        if not self.token:
            raise AssetProviderError(
                "Sketchfab download needs an API token. Set SKETCHFAB_API_TOKEN "
                "(create one under sketchfab.com > Settings > API)."
            )
        return {"Authorization": f"Token {self.token}"}

    def search(self, query: str, limit: int = 20) -> list[AssetHit]:
        params = urllib.parse.urlencode(
            {
                "type": "models",
                "q": query,
                "downloadable": "true",
                "count": max(1, min(int(limit), 24)),
            }
        )
        data = _get_json(f"{self.SEARCH_URL}?{params}")
        results = data.get("results")
        hits: list[AssetHit] = []
        # The reply is the vendor's: keep only entries of the documented shape, and
        # only fields of the documented type.
        for model in results if isinstance(results, list) else []:
            if not isinstance(model, dict):
                continue
            user = model.get("user")
            user = user if isinstance(user, dict) else {}
            lic = model.get("license")
            lic = lic if isinstance(lic, dict) else {}
            faces = model.get("faceCount")
            hits.append(
                AssetHit(
                    uid=_text_field(model.get("uid")),
                    name=_text_field(model.get("name")) or "(unnamed)",
                    author=_text_field(user.get("displayName"))
                    or _text_field(user.get("username")),
                    license=_text_field(lic.get("label")),
                    face_count=faces if type(faces) is int else None,
                    downloadable=bool(model.get("isDownloadable", True)),
                )
            )
        return hits

    def download(self, uid: str, dest_dir: str) -> str:
        _check_id(uid, "Sketchfab uid")
        info = _get_json(f"{self.MODEL_URL}/{uid}/download", headers=self._auth_headers())
        gltf = info.get("gltf")
        url = gltf.get("url") if isinstance(gltf, dict) else None
        if not url:
            raise AssetProviderError(f"No glTF download available for Sketchfab model {uid}")
        os.makedirs(dest_dir, exist_ok=True)
        archive = os.path.join(dest_dir, f"{uid}.zip")
        _download(url, archive)
        return _extract_model(archive, dest_dir)


class GenerativeProvider(ABC):
    """Generate a 3D asset from a prompt, then download the finished file to import.

    Generation is asynchronous: :meth:`generate` starts a task and returns its id,
    :meth:`status` polls it, and :meth:`download` fetches the model once it has
    succeeded -- the same local-file-then-``ue_import_asset`` contract that the
    catalog providers use.
    """

    name: str = "generative"

    @abstractmethod
    def generate(self, prompt: str, **opts) -> str:
        """Start a generation task; return its task id."""

    @abstractmethod
    def status(self, task_id: str) -> dict:
        """Return ``{task_id, status, progress, ...}`` for a task."""

    @abstractmethod
    def download(self, task_id: str, dest_dir: str, file_format: str = "glb") -> str:
        """Download the finished model into ``dest_dir``; return a local path to import."""


class MeshyProvider(GenerativeProvider):
    """Meshy text-to-3D generation. Needs ``MESHY_API_KEY``."""

    name = "meshy"
    TEXT_URL = "https://api.meshy.ai/openapi/v2/text-to-3d"
    _FORMATS = ("glb", "fbx", "obj", "usdz")
    _ART_STYLES = ("realistic", "sculpture")

    def __init__(self, api_key: str | None = None):
        self.api_key = api_key if api_key is not None else os.environ.get("MESHY_API_KEY")

    def _auth_headers(self) -> dict:
        if not self.api_key:
            raise AssetProviderError(
                "Meshy generation needs an API key. Set MESHY_API_KEY "
                "(create one at meshy.ai > Settings > API)."
            )
        return {"Authorization": f"Bearer {self.api_key}"}

    def generate(self, prompt: str, art_style: str = "realistic", mode: str = "preview") -> str:
        if art_style not in self._ART_STYLES:
            raise AssetProviderError(f"art_style must be one of {', '.join(self._ART_STYLES)}")
        payload = {"mode": mode, "prompt": prompt, "art_style": art_style}
        data = _post_json(self.TEXT_URL, payload, headers=self._auth_headers())
        task_id = data.get("result") or data.get("id")
        if not task_id:
            # Name the fields only: the response body is the vendor's text, not ours.
            fields = ", ".join(sorted(str(key)[:40] for key in data)[:20]) or "none"
            raise AssetProviderError(f"Meshy did not return a task id (fields: {fields})")
        return _check_id(str(task_id), "Meshy task id")

    def status(self, task_id: str) -> dict:
        _check_id(task_id, "Meshy task id")
        data = _get_json(f"{self.TEXT_URL}/{task_id}", headers=self._auth_headers())
        urls = data.get("model_urls")
        return {
            "task_id": task_id,
            "status": data.get("status", "UNKNOWN"),
            "progress": data.get("progress", 0),
            "model_urls": urls if isinstance(urls, dict) else {},
        }

    def download(self, task_id: str, dest_dir: str, file_format: str = "glb") -> str:
        fmt = file_format.lower()
        if fmt not in self._FORMATS:
            raise AssetProviderError(
                f"Unsupported Meshy format {file_format!r}; pick one of {', '.join(self._FORMATS)}"
            )
        _check_id(task_id, "Meshy task id")
        info = self.status(task_id)
        if info["status"] != "SUCCEEDED":
            raise AssetProviderError(
                f"Meshy task {task_id} is {info['status']} ({info['progress']}%); "
                "not ready to import yet -- poll ue_generation_status until SUCCEEDED."
            )
        url = info["model_urls"].get(fmt)
        if not url:
            have = ", ".join(info["model_urls"]) or "none"
            raise AssetProviderError(f"Meshy task {task_id} has no {fmt} output. Available: {have}")
        os.makedirs(dest_dir, exist_ok=True)
        return _download(url, os.path.join(dest_dir, f"{task_id}.{fmt}"))


_PROVIDERS: dict[str, type[AssetProvider]] = {
    "sketchfab": SketchfabProvider,
}


def get_provider(name: str) -> AssetProvider:
    cls = _PROVIDERS.get(name.lower())
    if cls is None:
        known = ", ".join(sorted(_PROVIDERS)) or "(none)"
        raise AssetProviderError(f"Unknown asset provider {name!r}. Known: {known}")
    return cls()


def provider_status() -> list[dict]:
    """Report each provider and whether its download credentials are configured."""
    return [
        {
            "name": "sketchfab",
            "kind": "catalog (search + download)",
            "search": "public (no token needed)",
            "download_ready": bool(os.environ.get("SKETCHFAB_API_TOKEN")),
            "token_env": "SKETCHFAB_API_TOKEN",
        },
        {
            "name": "meshy",
            "kind": "generative (text-to-3D)",
            "search": "n/a",
            "download_ready": bool(os.environ.get("MESHY_API_KEY")),
            "token_env": "MESHY_API_KEY",
        },
    ]
