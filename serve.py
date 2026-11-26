#!/usr/bin/env python3
"""Serve pycards and proxy NVIDIA NIM.

The browser cannot call integrate.api.nvidia.com directly (no CORS headers),
so this server forwards /api/nim/* requests and injects the key from the
environment or from JARVIS's .env.
"""

import argparse
import base64
import binascii
import hashlib
import hmac
import http.client
import json
import mimetypes
import os
import posixpath
import re
import socket
import sys
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, unquote, urlsplit

# pythonw.exe (used by the logon scheduled task) has no console, so
# stdout/stderr are None and per-request logging would crash every handler.
ROOT = os.path.dirname(os.path.abspath(__file__))
LOG_FILE = os.path.join(ROOT, "server.log")
try:
    log_fp = open(LOG_FILE, "a", encoding="utf-8", buffering=1)
    sys.stdout = log_fp
    sys.stderr = log_fp
except Exception:
    devnull = open(os.devnull, "w")
    if sys.stdout is None:
        sys.stdout = devnull
    if sys.stderr is None:
        sys.stderr = devnull
AUTH_BYTES = None
NIM_HOST = "integrate.api.nvidia.com"
NIM_PREFIX = "/api/nim/"
GROQ_PROXY_PREFIX = "/api/groq/"
GEMINI_PROXY_PREFIX = "/api/gemini/"
GROQ_UPSTREAM = "https://api.groq.com"
OLLAMA_PREFIX = "/api/ollama/"
OLLAMA_HOST = "127.0.0.1"
OLLAMA_PORT = 11434
OLLAMA_PATHS = {"api/tags", "api/chat"}
PROFILES_PREFIX = "/api/profiles"
PROFILES_DIR = os.path.join(ROOT, ".profiles")
PROFILE_ID_RE = re.compile(r"^[0-9a-f]{16}$")
PROFILE_LOCK = threading.Lock()
MAX_BODY = 2_500_000
ENV_CANDIDATES = [
    os.path.join(ROOT, ".env"),
    os.path.expanduser("~/AI_Learning_Lab/Jarvis_Core/.env"),
]

REPO_PREFIX = "/api/repo/"
CACHE_DIR = os.path.join(ROOT, ".cache", "repos")
REPO_PART_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
REPO_PATH_RE = re.compile(r"^[A-Za-z0-9._/ +()-]{1,400}$")
META_TTL_MS = 6 * 3600 * 1000
FILE_TTL_MS = 7 * 24 * 3600 * 1000
README_MAX = 1_500_000
FILE_MAX = 1_500_000
TREE_MAX_FILES = 2000
TEXT_EXT = {
    ".md", ".markdown", ".rst", ".txt", ".py", ".ipynb",
    ".toml", ".cfg", ".ini", ".yml", ".yaml", ".json", ".csv",
}

mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("application/json", ".json")


def find_env(names):
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    for path in ENV_CANDIDATES:
        try:
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    for name in names:
                        if line.startswith(name + "="):
                            value = line.split("=", 1)[1].strip().strip("'\"")
                            if value:
                                return value
        except OSError:
            continue
    return ""


def find_key():
    return find_env(["NVIDIA_API_KEY"])


def find_local_ai_keys():
    """Keys from config.local.json on this machine (never published)."""
    keys = {}
    try:
        with open(os.path.join(ROOT, "config.local.json"), encoding="utf-8") as fh:
            data = json.load(fh)
        raw = data.get("keys")
        if isinstance(raw, dict):
            keys = {k: v for k, v in raw.items() if isinstance(v, str) and v}
    except (OSError, ValueError):
        pass
    return keys


def find_github_token():
    return find_env(["GITHUB_TOKEN", "GH_TOKEN"])


def now_ms():
    return int(time.time() * 1000)


def is_hidden_path(raw_path):
    """True for paths that must never be served statically.

    Decode and normalize FIRST: /%2eprofiles/ or //server.log would otherwise
    slip past a raw-prefix check and be served by SimpleHTTPRequestHandler.
    """
    from urllib.parse import unquote

    path = posixpath.normpath(unquote(raw_path))
    parts = [part for part in path.split("/") if part]
    if any(part.startswith(".") for part in parts):
        return True
    return any(part in ("server.log", "__pycache__") for part in parts)


def profile_id(name):
    return hashlib.sha1(name.casefold().encode("utf-8")).hexdigest()[:16]


def clean_name(raw):
    if not isinstance(raw, str):
        return ""
    name = " ".join(raw.split())
    if not name or len(name) > 40 or any(ord(ch) < 32 for ch in name):
        return ""
    return name


def read_profile(pid):
    path = os.path.join(PROFILES_DIR, pid + ".json")
    try:
        with open(path, encoding="utf-8") as fh:
            record = json.load(fh)
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def write_profile(record):
    os.makedirs(PROFILES_DIR, exist_ok=True)
    path = os.path.join(PROFILES_DIR, record["id"] + ".json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(record, fh, ensure_ascii=False)
    os.replace(tmp, path)


def cache_read(key, ttl_ms):
    path = os.path.join(CACHE_DIR, key + ".json")
    try:
        with open(path, encoding="utf-8") as fh:
            record = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or now_ms() - int(record.get("at") or 0) > ttl_ms:
        return None
    return record.get("payload")


def cache_write(key, payload):
    os.makedirs(CACHE_DIR, exist_ok=True)
    path = os.path.join(CACHE_DIR, key + ".json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"at": now_ms(), "payload": payload}, fh, ensure_ascii=False)
    os.replace(tmp, path)


def github_get(host, path):
    """GET from GitHub. The token stays server-side; anonymous calls also work."""
    headers = {
        "User-Agent": "pycards-study-app",
        "Accept": "application/vnd.github+json",
    }
    token = find_github_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    conn = http.client.HTTPSConnection(host, timeout=30)
    try:
        conn.request("GET", path, headers=headers)
        res = conn.getresponse()
        body = res.read()
        return res.status, body
    finally:
        conn.close()


def github_failure(status, body):
    if status in (403, 429):
        return 429, "GitHub rate limit reached. Add GITHUB_TOKEN to JARVIS's .env and retry."
    if status == 404:
        return 404, "Repository not found on GitHub (it may be private, renamed, or removed)."
    try:
        detail = json.loads(body).get("message", "")
    except ValueError:
        detail = ""
    return 502, f"GitHub returned HTTP {status}{': ' + detail if detail else '.'}"


def load_repo_payload(owner, name):
    """Return (status, message, payload) for a repo: meta, README text, and text-file tree."""
    key = f"{owner}__{name}__meta"
    cached = cache_read(key, META_TTL_MS)
    if cached is not None:
        return 200, "", cached

    try:
        status, body = github_get("api.github.com", f"/repos/{owner}/{name}")
    except OSError as exc:
        return 502, f"Could not reach GitHub: {exc}", None
    if status != 200:
        return (*github_failure(status, body), None)
    try:
        repo = json.loads(body)
    except ValueError:
        return 502, "GitHub returned unreadable JSON.", None

    branch = repo.get("default_branch") or "main"
    readme = None
    try:
        rstatus, rbody = github_get("api.github.com", f"/repos/{owner}/{name}/readme")
        if rstatus == 200:
            data = json.loads(rbody)
            text = base64.b64decode(data.get("content") or "").decode("utf-8", "replace")
            if len(text) <= README_MAX:
                readme = {"path": data.get("path") or "README.md", "text": text}
    except (OSError, ValueError):
        readme = None

    files = []
    truncated = False
    try:
        tstatus, tbody = github_get(
            "api.github.com",
            f"/repos/{owner}/{name}/git/trees/{quote(branch, safe='')}?recursive=1",
        )
        if tstatus == 200:
            tree = json.loads(tbody)
            truncated = bool(tree.get("truncated"))
            for entry in tree.get("tree") or []:
                if entry.get("type") != "blob":
                    continue
                path = entry.get("path") or ""
                if os.path.splitext(path)[1].lower() not in TEXT_EXT:
                    continue
                if int(entry.get("size") or 0) > FILE_MAX:
                    continue
                files.append(path)
                if len(files) >= TREE_MAX_FILES:
                    truncated = True
                    break
    except (OSError, ValueError):
        pass
    files.sort()

    payload = {
        "repo": f"{owner}/{name}",
        "owner": owner,
        "name": name,
        "branch": branch,
        "license": (repo.get("license") or {}).get("spdx_id") or "Not specified",
        "description": repo.get("description") or "",
        "readme": readme,
        "files": files,
        "truncated": truncated,
    }
    try:
        cache_write(key, payload)
    except OSError:
        pass
    return 200, "", payload


class Handler(SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=ROOT, **kwargs)

    def require_auth(self):
        if AUTH_BYTES is None:
            return True
        # Trust the actual peer address, not the client-supplied Host header:
        # loopback covers both local use and `tailscale serve`, which forwards
        # from 127.0.0.1. A forged "Host: *.ts.net" must not skip auth.
        peer = (self.client_address[0] or "").lower()
        if peer in ("127.0.0.1", "::1", "localhost"):
            return True
        path = urlsplit(self.path).path.lower()
        if not path.startswith("/api/"):
            return True
        header = self.headers.get("Authorization", "")
        if header.startswith("Basic "):
            try:
                supplied = base64.b64decode(header[6:].strip(), validate=True)
            except (ValueError, binascii.Error):
                supplied = b""
            if hmac.compare_digest(supplied, AUTH_BYTES):
                return True
        body = b"Authentication required."
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="pycards", charset="UTF-8"')
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)
        return False

    def same_origin(self):
        origin = self.headers.get("Origin")
        if not origin:
            return True
        origin_host = (urlsplit(origin).hostname or "").lower()
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].lower()
        if origin_host in ("127.0.0.1", "localhost", "::1") or origin_host == host:
            return True
        # `tailscale serve` terminates TLS on <machine>.<tailnet>.ts.net and
        # forwards with a rewritten Host header; the tailnet is the trust boundary.
        return origin_host.endswith(".ts.net")

    def end_headers(self):
        # Never let the browser serve a stale SPA shell or script from cache:
        # index.html must be revalidated every load; js/css revalidate via
        # Last-Modified (cheap 304s) instead of heuristic caching.
        path = urlsplit(self.path).path.lower()
        if path.endswith(".html") or path in ("/", ""):
            self.send_header("Cache-Control", "no-store")
        elif path.endswith((".js", ".css", ".mjs", ".json")):
            self.send_header("Cache-Control", "no-cache")
        origin = self.headers.get("Origin", "")
        if origin and (urlsplit(origin).hostname in ("127.0.0.1", "localhost", "::1") or (urlsplit(origin).hostname or "").endswith(".ts.net")):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        # Security headers for all responses.
        self.send_header("X-Content-Type-Options", "nosniff")
        # The runner and preview pages are designed to load in sandboxed
        # iframes; frame-ancestors 'self' in their CSP limits who may embed
        # them. Every other page stays unframeable (clickjacking protection).
        if path not in ("/js-runner.html", "/preview.html"):
            self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        # Content-Security-Policy: allow self + Pyodide CDN, block inline scripts.
        # 'wasm-unsafe-eval' is required for Pyodide (WebAssembly) to compile.
        # The JS playground runs user code in js-runner.html (external 'self'
        # script inside a sandboxed iframe), so no 'unsafe-inline' is needed.
        path = urlsplit(self.path).path.lower()
        if path in ("/preview.html", "/js-runner.html"):
            # Sandboxed playground pages: user code may use inline scripts and
            # eval/new Function. Both iframes have no allow-same-origin, so they
            # cannot touch the app; the permissive CSP is confined to them.
            csp = (
                "default-src * data: blob: 'unsafe-inline' 'unsafe-eval'; "
                "frame-src * data: blob:; "
                "frame-ancestors 'self'; "
                "form-action *;"
            )
        else:
            csp = (
                "default-src 'self'; "
                "script-src 'self' 'wasm-unsafe-eval' https://cdn.jsdelivr.net; "
                "style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data: https://raw.githubusercontent.com; "
                "frame-src 'self' blob:; "
                "connect-src 'self' https://cdn.jsdelivr.net https://generativelanguage.googleapis.com "
                "https://api.groq.com https://openrouter.ai https://api.github.com https://raw.githubusercontent.com "
                "http://127.0.0.1:11434 http://localhost:11434; "
                "base-uri 'self'; "
                "frame-ancestors 'self'; "
                "form-action 'none';"
            )
        self.send_header("Content-Security-Policy", csp)
        super().end_headers()

    def do_OPTIONS(self):
        path = urlsplit(self.path).path
        if path.startswith((NIM_PREFIX, GROQ_PROXY_PREFIX, GEMINI_PROXY_PREFIX)):
            self.send_response(204)
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Max-Age", "600")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path.startswith(NIM_PREFIX):
            self.send_response(204)
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Max-Age", "600")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path.startswith(PROFILES_PREFIX):
            self.send_response(204)
            self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Max-Age", "600")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_error(404)

    def do_GET(self):
        if not self.require_auth():
            return
        parsed = urlsplit(self.path)
        path = parsed.path
        if path.startswith(NIM_PREFIX):
            self.proxy_nim("/v1/models", None)
        elif path.startswith(OLLAMA_PREFIX):
            self.proxy_ollama(path[len(OLLAMA_PREFIX):], None)
        elif path == PROFILES_PREFIX:
            self.list_profiles()
        elif path.startswith(PROFILES_PREFIX + "/"):
            self.get_profile(path[len(PROFILES_PREFIX) + 1:])
        elif path.startswith(REPO_PREFIX):
            self.repo_api(parsed)
        elif is_hidden_path(path):
            self.send_error(404)
        elif path in ("/", "/index.html"):
            # Rewrite local asset URLs to ?v=<mtime> so any edited file becomes
            # a brand-new URL: browsers can never glue stale cached JS to a
            # fresh index.html, no matter what headers older responses had.
            self.serve_index()
        else:
            super().do_GET()

    def serve_index(self):
        index_path = os.path.join(ROOT, "index.html")
        try:
            with open(index_path, "r", encoding="utf-8") as f:
                text = f.read()
        except OSError:
            self.send_error(404)
            return

        def stamp(match):
            attr, name = match.group(1), match.group(2)
            try:
                ver = int(os.path.getmtime(os.path.join(ROOT, name)))
            except OSError:
                return match.group(0)
            return f'{attr}="{name}?v={ver}"'

        text = re.sub(
            r'(src|href)="((?:data/|css/|js/)?[\w./-]+\.(?:js|css))"',
            stamp,
            text,
        )
        body = text.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self):
        if not self.require_auth():
            return
        path = urlsplit(self.path).path
        if is_hidden_path(path):
            self.send_error(404)
            return
        super().do_HEAD()

    def do_POST(self):
        if not self.require_auth():
            return
        if AUTH_BYTES is not None and not self.same_origin():
            self.close_connection = True
            self.send_error_json(403, "Cross-origin write rejected.")
            return
        path = urlsplit(self.path).path
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        if path.startswith(NIM_PREFIX):
            self.proxy_nim("/v1/chat/completions", body)
        elif path.startswith(GROQ_PROXY_PREFIX):
            self.proxy_groq(path[len(GROQ_PROXY_PREFIX):], body)
        elif path.startswith(GEMINI_PROXY_PREFIX):
            parsed = urlsplit(self.path)
            suffix = parsed.path[len(GEMINI_PROXY_PREFIX):]
            if parsed.query:
                suffix += "?" + parsed.query
            self.proxy_gemini(suffix, body)
        elif path.startswith(OLLAMA_PREFIX):
            self.proxy_ollama(path[len(OLLAMA_PREFIX):], body)
        elif path == PROFILES_PREFIX:
            self.create_profile()
        else:
            self.send_error(404)

    def do_PUT(self):
        if not self.require_auth():
            return
        if AUTH_BYTES is not None and not self.same_origin():
            self.close_connection = True
            self.send_error_json(403, "Cross-origin write rejected.")
            return
        path = urlsplit(self.path).path
        if path.startswith(PROFILES_PREFIX + "/"):
            self.save_profile(path[len(PROFILES_PREFIX) + 1:])
        else:
            self.send_error(404)

    def do_DELETE(self):
        if not self.require_auth():
            return
        if AUTH_BYTES is not None and not self.same_origin():
            self.close_connection = True
            self.send_error_json(403, "Cross-origin write rejected.")
            return
        path = urlsplit(self.path).path
        if path.startswith(PROFILES_PREFIX + "/"):
            self.delete_profile(path[len(PROFILES_PREFIX) + 1:])
        else:
            self.send_error(404)

    def read_body_json(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY:
            self.send_json(413 if length > MAX_BODY else 400, {"error": {"message": "Body must be JSON under 2.5 MB."}})
            return None
        try:
            data = json.loads(self.rfile.read(length))
        except (ValueError, UnicodeDecodeError):
            self.send_json(400, {"error": {"message": "Body must be valid JSON."}})
            return None
        if not isinstance(data, dict):
            self.send_json(400, {"error": {"message": "Body must be a JSON object."}})
            return None
        return data

    def list_profiles(self):
        try:
            filenames = os.listdir(PROFILES_DIR)
        except OSError:
            filenames = []
        entries = []
        for filename in filenames:
            if not filename.endswith(".json"):
                continue
            record = read_profile(filename[:-5])
            if not record or not isinstance(record.get("name"), str):
                continue
            entries.append(
                {
                    "id": record.get("id") or filename[:-5],
                    "name": record["name"],
                    "updatedAt": int(record.get("updatedAt") or 0),
                }
            )
        entries.sort(key=lambda item: item["updatedAt"], reverse=True)
        self.send_json(200, {"profiles": entries})

    def get_profile(self, pid):
        if not PROFILE_ID_RE.fullmatch(pid):
            self.send_json(404, {"error": {"message": "Profile not found."}})
            return
        record = read_profile(pid)
        if not record:
            self.send_json(404, {"error": {"message": "Profile not found."}})
            return
        self.send_json(200, record)

    def create_profile(self):
        data = self.read_body_json()
        if data is None:
            return
        name = clean_name(data.get("name"))
        if not name:
            self.send_json(400, {"error": {"message": "Name must be 1-40 characters."}})
            return
        pid = profile_id(name)
        with PROFILE_LOCK:
            record = read_profile(pid)
            created = record is None
            if created:
                record = {"id": pid, "name": name, "updatedAt": now_ms(), "state": {}}
                write_profile(record)
        self.send_json(
            200,
            {
                "id": pid,
                "name": record["name"],
                "updatedAt": record["updatedAt"],
                "created": created,
            },
        )

    def save_profile(self, pid):
        if not PROFILE_ID_RE.fullmatch(pid):
            self.send_json(404, {"error": {"message": "Profile not found."}})
            return
        data = self.read_body_json()
        if data is None:
            return
        state = data.get("state")
        if not isinstance(state, dict):
            self.send_json(400, {"error": {"message": "state must be a JSON object."}})
            return
        with PROFILE_LOCK:
            record = read_profile(pid)
            if not record:
                self.send_json(404, {"error": {"message": "Profile not found. Create it first."}})
                return
            record["state"] = state
            record["updatedAt"] = now_ms()
            try:
                write_profile(record)
            except OSError as exc:
                self.send_json(500, {"error": {"message": f"Could not save profile: {exc}"}})
                return
        self.send_json(200, {"ok": True, "updatedAt": record["updatedAt"]})

    def delete_profile(self, pid):
        if not PROFILE_ID_RE.fullmatch(pid):
            self.send_json(404, {"error": {"message": "Profile not found."}})
            return
        with PROFILE_LOCK:
            if not read_profile(pid):
                self.send_json(404, {"error": {"message": "Profile not found."}})
                return
            try:
                os.remove(os.path.join(PROFILES_DIR, pid + ".json"))
            except OSError as exc:
                self.send_json(500, {"error": {"message": f"Could not delete profile: {exc}"}})
                return
        self.send_json(200, {"ok": True})

    def send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    # ---------- GitHub repo reader (cached, read-only) ----------

    def repo_api(self, parsed):
        rest = unquote(parsed.path[len(REPO_PREFIX):])
        parts = [part for part in rest.split("/") if part]
        if len(parts) not in (2, 3):
            self.send_json(404, {"error": {"message": "Use /api/repo/<owner>/<repo>."}})
            return
        owner, name = parts[0], parts[1]
        if not REPO_PART_RE.fullmatch(owner) or not REPO_PART_RE.fullmatch(name):
            self.send_json(400, {"error": {"message": "Invalid repo name."}})
            return
        if len(parts) == 3:
            if parts[2] != "file":
                self.send_json(404, {"error": {"message": "Unknown repo endpoint."}})
                return
            self.repo_file(owner, name, parsed.query)
        else:
            self.repo_meta(owner, name)

    def repo_meta(self, owner, name):
        status, message, payload = load_repo_payload(owner, name)
        if payload is None:
            self.send_json(status, {"error": {"message": message}})
            return
        self.send_json(200, payload)

    def repo_file(self, owner, name, query):
        from urllib.parse import parse_qs

        rel = (parse_qs(query).get("path") or [""])[0]
        if (
            not rel
            or ".." in rel
            or rel.startswith("/")
            or "\\" in rel
            or not REPO_PATH_RE.match(rel)
            or os.path.splitext(rel)[1].lower() not in TEXT_EXT
        ):
            self.send_json(400, {"error": {"message": "Invalid file path."}})
            return

        status, message, meta = load_repo_payload(owner, name)
        if meta is None:
            self.send_json(status, {"error": {"message": message}})
            return

        key = f"{owner}__{name}__f_{hashlib.sha1(rel.encode('utf-8')).hexdigest()[:16]}"
        cached = cache_read(key, FILE_TTL_MS)
        if cached is not None:
            self.send_json(200, cached)
            return

        raw_path = f"/{owner}/{name}/{quote(meta['branch'], safe='')}/{quote(rel)}"
        try:
            code, body = github_get("raw.githubusercontent.com", raw_path)
        except OSError as exc:
            self.send_json(502, {"error": {"message": f"Could not reach GitHub: {exc}"}})
            return
        if code != 200:
            self.send_json(404, {"error": {"message": f"Could not load {rel} (GitHub HTTP {code})."}})
            return
        if len(body) > FILE_MAX:
            self.send_json(413, {"error": {"message": "File is too large to read in the app."}})
            return

        payload = {"path": rel, "text": body.decode("utf-8", "replace")}
        try:
            cache_write(key, payload)
        except OSError:
            pass
        self.send_json(200, payload)

    def proxy_nim(self, path, body):
        key = find_key()
        if not key:
            self.send_error_json(
                500,
                "No NVIDIA_API_KEY found. Set it in the environment or in JARVIS's .env.",
            )
            return

        conn = http.client.HTTPSConnection(NIM_HOST, timeout=180)
        try:
            conn.request(
                "POST" if body is not None else "GET",
                path,
                body=body,
                headers={
                    "Authorization": f"Bearer {key}",
                    "Content-Type": "application/json",
                    "Accept": "text/event-stream" if body is not None else "application/json",
                },
            )
            upstream = conn.getresponse()
        except OSError as exc:
            conn.close()
            self.send_error_json(502, f"Could not reach NVIDIA NIM: {exc}")
            return

        self.send_response(upstream.status)
        self.send_header(
            "Content-Type",
            upstream.getheader("Content-Type")
            or ("text/event-stream" if body is not None else "application/json"),
        )
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        try:
            for line in upstream:
                self.wfile.write(line)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            conn.close()
            self.close_connection = True

    def proxy_groq(self, path, body):
        key = find_local_ai_keys().get("groq") or find_env(["GROQ_API_KEY"])
        if not key:
            self.send_error_json(
                500, "No Groq key found. Add one to config.local.json or set GROQ_API_KEY in the environment."
            )
            return
        self.generic_proxy(GROQ_UPSTREAM, "/openai/v1/" + path.lstrip("/"), body, {"Authorization": f"Bearer {key}"})

    def proxy_gemini(self, suffix, body):
        key = find_local_ai_keys().get("gemini") or find_env(["GEMINI_API_KEY", "GOOGLE_API_KEY"])
        if not key:
            self.send_error_json(
                500, "No Google key found. Add one to config.local.json or set GEMINI_API_KEY in the environment."
            )
            return
        self.generic_proxy(
            "https://generativelanguage.googleapis.com",
            "/v1beta/models/" + suffix.lstrip("/"),
            body,
            {"x-goog-api-key": key},
        )

    def generic_proxy(self, base_url, url_path, body, headers):
        try:
            host = urlsplit(base_url).hostname
        except ValueError:
            host = None
        if not host:
            self.send_error_json(502, "Bad upstream URL.")
            return
        conn = http.client.HTTPSConnection(host, timeout=180)
        try:
            conn.request(
                "POST" if body is not None else "GET",
                url_path,
                body=body,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "text/event-stream" if body is not None else "application/json",
                    **headers,
                },
            )
            upstream = conn.getresponse()
        except OSError as exc:
            conn.close()
            self.send_error_json(502, f"Could not reach upstream ({host}): {exc}")
            return

        self.send_response(upstream.status)
        self.send_header(
            "Content-Type",
            upstream.getheader("Content-Type")
            or ("text/event-stream" if body is not None else "application/json"),
        )
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()

        try:
            for chunk in upstream:
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            conn.close()
            self.close_connection = True

    def proxy_ollama(self, rest, body):
        rest = rest.strip("/")
        if rest not in OLLAMA_PATHS:
            self.send_error_json(404, "Unknown Ollama endpoint.")
            return
        if (rest == "api/chat") != (body is not None):
            self.send_error_json(405, "Use POST for api/chat and GET for api/tags.")
            return

        conn = http.client.HTTPConnection(OLLAMA_HOST, OLLAMA_PORT, timeout=300)
        try:
            conn.request(
                "POST" if body is not None else "GET",
                "/" + rest,
                body=body,
                headers={"Content-Type": "application/json"} if body is not None else {},
            )
            upstream = conn.getresponse()
        except OSError as exc:
            conn.close()
            self.send_error_json(
                502,
                f"Could not reach Ollama on this computer ({OLLAMA_HOST}:{OLLAMA_PORT}): {exc}",
            )
            return

        self.send_response(upstream.status)
        self.send_header("Content-Type", upstream.getheader("Content-Type") or "application/json")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            for chunk in upstream:
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            conn.close()
            self.close_connection = True

    def send_error_json(self, status, message):
        payload = json.dumps({"error": {"message": message}}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def lan_addresses():
    try:
        _, _, ips = socket.gethostbyname_ex(socket.gethostname())
    except OSError:
        return []
    return [ip for ip in ips if not ip.startswith("127.")]


def main():
    global AUTH_BYTES
    parser = argparse.ArgumentParser(description="Serve pycards with a local NVIDIA NIM proxy.")
    parser.add_argument("--port", type=int, default=8137)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument(
        "--auth",
        metavar="USER:PASS",
        help="Require HTTP Basic auth for every request. Required when --bind leaves loopback.",
    )
    args = parser.parse_args()

    loopback = args.bind in ("127.0.0.1", "::1", "localhost")
    if not loopback:
        if not args.auth:
            parser.error(
                "--auth USER:PASS is required when binding beyond loopback: "
                "the profiles API and the NIM proxy have no other protection."
            )
        if ":" not in args.auth or not all(args.auth.split(":", 1)):
            parser.error("--auth must use the form USER:PASS")
    if args.auth:
        AUTH_BYTES = args.auth.encode("utf-8")

    key_state = "found" if find_key() else "MISSING (NIM will return an error)"
    os.makedirs(PROFILES_DIR, exist_ok=True)
    ThreadingHTTPServer.request_queue_size = 128
    ThreadingHTTPServer.daemon_threads = True
    server = ThreadingHTTPServer((args.bind, args.port), Handler)
    print(f"pycards: http://{args.bind}:{args.port}/")
    if not loopback:
        for ip in lan_addresses():
            print(f"  on this network: http://{ip}:{args.port}/")
        print("auth: on (HTTP Basic) — plain HTTP is only private on a trusted network; for use outside home, put Tailscale in front.")
    else:
        print("auth: off (loopback only)")
    print(f"profiles: {PROFILES_DIR}")
    print(f"NVIDIA_API_KEY: {key_state}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
