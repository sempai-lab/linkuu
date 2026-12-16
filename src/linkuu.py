"""
Linkuu (リンクー - "link") - share a folder or a whole drive with another PC/phone
on your Wi-Fi/LAN, straight from the browser.

Single-file app: CustomTkinter control panel + Flask web server + embedded web UI.
No accounts or passwords: ONE device at a time may connect. Others see a "busy" page
until that device leaves, goes idle for 60 s, or the host presses "Disconnect".

Run:      python src/linkuu.py      (or Start.bat)
Build:    scripts\\Build_EXE.bat       (creates release\\Linkuu.exe with PyInstaller)
License:  MIT
"""

import ctypes
import json
import mimetypes
import os
import queue
import re
import secrets
import shutil
import socket
import stat
import string
import sys
import threading
import time
import uuid
import webbrowser
import zipfile
from email.utils import formatdate
from urllib.parse import quote, unquote, urlparse
from xml.sax.saxutils import escape as xesc

from flask import Flask, Response, g, jsonify, render_template_string, request, send_file, session
from werkzeug.serving import make_server

APP_NAME = "Linkuu"
APP_TAGLINE = "LAN File Share"
VERSION = "1.4.0"
IS_WIN = sys.platform == "win32"
IDLE_TIMEOUT = 60      # seconds without contact before the slot is freed
KICK_BLOCK = 120       # seconds a disconnected device must wait before reconnecting
DAV_PREFIX = "/dav"    # WebDAV endpoint for file-manager apps (CX File Explorer, ...)
MODES = {"web": "Web browser", "webdav": "CX / WebDAV", "both": "Both"}


def dav_base_of(path, method):
    """Which WebDAV base a request uses:
    '/dav' -> the documented WebDAV address,
    ''     -> WebDAV at the plain address (for apps like CX File Explorer that have no Path field),
    None   -> the web page / its API."""
    if path == DAV_PREFIX or path.startswith(DAV_PREFIX + "/"):
        return DAV_PREFIX
    if path.startswith("/api/") or path == "/favicon.ico":
        return None
    if path == "/" and method in ("GET", "HEAD", "POST"):
        return None
    return ""

FROZEN = getattr(sys, "frozen", False)
# Settings live next to the .exe, or in the project root when run from source (src/..).
BASE_DIR = os.path.dirname(sys.executable) if FROZEN else os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(BASE_DIR, "Linkuu_data")


def resource(name):
    """Bundled file: inside the .exe (_MEIPASS) or in the project's assets/ folder."""
    if FROZEN:
        return os.path.join(sys._MEIPASS, name)
    return os.path.join(BASE_DIR, "assets", name)


# =============================================================================
#  Settings
# =============================================================================

class Settings:
    DEFAULTS = {"root": "", "port": 8080, "ip": "", "read_only": False, "mode": "both", "discovery": True,
                "show_hidden": False, "recycle_bin": True, "secret_key": ""}

    def __init__(self):
        self.path = os.path.join(DATA_DIR, "settings.json")
        self.data = dict(self.DEFAULTS)
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                self.data.update(json.load(f))
        except (OSError, ValueError):
            pass
        if not self.data["secret_key"]:
            self.data["secret_key"] = secrets.token_hex(32)
            self.save()

    def __getitem__(self, k):
        return self.data.get(k, self.DEFAULTS.get(k))

    def update(self, **kw):
        self.data.update(kw)
        self.save()

    def save(self):
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=2)
        os.replace(tmp, self.path)


# =============================================================================
#  Filesystem + network helpers
# =============================================================================

class PathError(Exception):
    pass


BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)}


def valid_name(name):
    return (bool(name) and len(name) <= 255 and name not in (".", "..") and not BAD_CHARS.search(name)
            and not name.endswith((" ", ".")) and name.split(".")[0].upper() not in RESERVED)


def split_rel(rel):
    parts = [p for p in str(rel or "/").replace("\\", "/").split("/") if p not in ("", ".")]
    if any(p == ".." or ":" in p for p in parts):
        raise PathError("Invalid path")
    return parts


def norm_rel(rel):
    return "/" + "/".join(split_rel(rel))


def join_rel(rel, name):
    return (rel.rstrip("/") + "/" + name) if rel != "/" else "/" + name


def parent_rel(rel):
    return "/" + "/".join(split_rel(rel)[:-1])


def resolve(root, rel):
    """Turn '/a/b' into an absolute path inside root; refuse anything outside."""
    root_real = os.path.realpath(root)
    parts = split_rel(rel)
    if not parts:
        return root_real
    # Resolve the parent fully, but keep the last name exactly as requested
    # (so a case-only rename like "a.txt" -> "A.txt" works on Windows).
    parent = os.path.realpath(os.path.join(root_real, *parts[:-1]))
    target = os.path.join(parent, parts[-1])
    for p in (parent, os.path.realpath(target)):  # realpath also catches a symlink/junction escaping
        try:
            inside = os.path.commonpath([os.path.normcase(root_real), os.path.normcase(p)]) == os.path.normcase(root_real)
        except ValueError:
            inside = False
        if not inside:
            raise PathError("Access denied")
    return target


def is_hidden(st):
    return bool(getattr(st, "st_file_attributes", 0) & 0x6)  # HIDDEN | SYSTEM


def unique_name(folder, name):
    if not os.path.lexists(os.path.join(folder, name)):
        return name
    stem, ext = os.path.splitext(name)
    i = 1
    while os.path.lexists(os.path.join(folder, f"{stem} ({i}){ext}")):
        i += 1
    return f"{stem} ({i}){ext}"


def human(n):
    n = float(n or 0)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024


def local_ips():
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))  # no packet sent; picks the default interface
        ips.append(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    ips = [i for i in ips if not i.startswith(("127.", "169.254.", "0."))]
    return ips or ["127.0.0.1"]


def list_drives():
    if not IS_WIN:
        return [("/", "/")]
    mask = ctypes.windll.kernel32.GetLogicalDrives()
    out = []
    for i, letter in enumerate(string.ascii_uppercase):
        if mask & (1 << i):
            root = f"{letter}:\\"
            try:
                du = shutil.disk_usage(root)
                out.append((root, f"{root}   ({human(du.free)} free of {human(du.total)})"))
            except OSError:
                pass  # empty DVD / card reader
    return out


def to_recycle_bin(path):
    if not IS_WIN:
        return False
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", ctypes.c_void_p),
                    ("pTo", ctypes.c_void_p), ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", wintypes.BOOL),
                    ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR)]
        if ctypes.sizeof(ctypes.c_void_p) == 4:
            _pack_ = 1

    buf = ctypes.create_unicode_buffer(os.path.abspath(path) + "\0")
    op = SHFILEOPSTRUCTW(wFunc=3, pFrom=ctypes.cast(buf, ctypes.c_void_p), fFlags=0x40 | 0x10 | 0x4 | 0x400)
    rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    return rc == 0 and not os.path.lexists(path)


class _ZipSink:
    """Non-seekable write target so zipfile streams the archive chunk by chunk."""

    def __init__(self):
        self.buf, self.pos = bytearray(), 0

    def write(self, b):
        self.buf += b
        self.pos += len(b)
        return len(b)

    def tell(self):
        return self.pos

    def flush(self):
        pass

    def take(self):
        data = bytes(self.buf)
        self.buf.clear()
        return data


def stream_zip(files):
    """files: iterable of (abs_path, name_in_zip). Yields zip bytes."""
    sink = _ZipSink()
    with zipfile.ZipFile(sink, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
        for path, arc in files:
            try:
                info = zipfile.ZipInfo.from_file(path, arc)
                info.compress_type = zipfile.ZIP_DEFLATED
                with open(path, "rb") as src, zf.open(info, "w", force_zip64=info.file_size > 0x7FFFFFFF) as dst:
                    while chunk := src.read(512 * 1024):
                        dst.write(chunk)
                        yield sink.take()
            except OSError:
                continue  # locked / unreadable file: skip
            yield sink.take()
    yield sink.take()


# =============================================================================
#  Web server (Flask)
# =============================================================================

MIME = {".mp4": "video/mp4", ".m4v": "video/mp4", ".webm": "video/webm", ".mkv": "video/webm", ".mov": "video/mp4",
        ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".wav": "audio/wav", ".ogg": "audio/ogg", ".flac": "audio/flac",
        ".aac": "audio/aac", ".pdf": "application/pdf", ".svg": "image/svg+xml", ".webp": "image/webp"}


def mime_of(path):
    ext = os.path.splitext(path)[1].lower()
    return MIME.get(ext) or mimetypes.guess_type(path)[0] or "application/octet-stream"


class ApiError(Exception):
    def __init__(self, msg, code=400):
        super().__init__(msg)
        self.msg, self.code = msg, code


def create_app(ctx):
    """ctx: the ServerController (settings, root, single-client slot, log)."""
    app = Flask(__name__)
    S = ctx.settings
    app.secret_key = S["secret_key"]
    app.config.update(SESSION_COOKIE_NAME=f"linkuu_{S['port']}", SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SAMESITE="Lax")

    def log(action, detail=""):
        ctx.log(f"{request.remote_addr}  {action}  {detail}")

    def csrf():
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(24)
        return session["csrf"]

    @app.before_request
    def gatekeeper():
        if request.path == "/favicon.ico":
            return None
        ip = request.remote_addr
        is_dav = dav_base_of(request.path, request.method) is not None
        mode = S["mode"]
        if is_dav and mode == "web":
            return Response("WebDAV is switched off on this PC.", status=404, mimetype="text/plain")
        if not is_dav and mode == "webdav":
            return render_template_string(DAVONLY_HTML, app=APP_NAME, css=CSS, host=socket.gethostname(),
                                          dav_url=request.host_url.rstrip("/") + DAV_PREFIX,
                                          host_ip=request.host.split(":")[0],
                                          port=request.host.split(":")[1] if ":" in request.host else "80"), 404
        if request.path == "/api/bye":  # page closed: free the slot
            ctx.release(ip)
            return ("", 204)
        status = ctx.claim(ip)
        if status != "ok":
            if is_dav:
                return Response("Another device is connected to this PC. Try again later.", status=423,
                                mimetype="text/plain")
            if request.path.startswith("/api/"):
                return jsonify(error="Another device is connected"), 423
            return render_template_string(BUSY_HTML, app=APP_NAME, css=CSS, host=socket.gethostname(),
                                          kicked=status == "kicked"), 423
        if request.method == "POST":
            sent = request.headers.get("X-CSRF-Token", "")
            if not sent or not secrets.compare_digest(sent, session.get("csrf", "")):
                return jsonify(error="Session expired - reload the page"), 403
        return None

    @app.after_request
    def headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        return resp

    @app.errorhandler(ApiError)
    def on_api_error(e):
        return jsonify(error=e.msg), e.code

    @app.errorhandler(PathError)
    def on_path_error(e):
        return jsonify(error=str(e)), 403

    @app.errorhandler(OSError)
    def on_os_error(e):
        if isinstance(e, PermissionError):
            return jsonify(error="Windows denied access to this item"), 403
        if isinstance(e, FileNotFoundError):
            return jsonify(error="Not found"), 404
        return jsonify(error=e.strerror or str(e)), 500

    # ---- helpers ------------------------------------------------------------
    def perms():
        ro = bool(S["read_only"])
        return {"read": True, "write": not ro, "delete": not ro}

    def need_write():
        if S["read_only"]:
            raise ApiError("The host has made this share read-only", 403)

    def path_of(rel, must_exist=True):
        if not os.path.isdir(ctx.root):
            raise ApiError("Shared folder is not available", 503)
        p = resolve(ctx.root, rel)
        if must_exist and not os.path.lexists(p):
            raise ApiError("Not found", 404)
        return p

    def arg_rel(name="path"):
        return norm_rel(request.args.get(name, "/"))

    def json_body():
        d = request.get_json(silent=True)
        if not isinstance(d, dict):
            raise ApiError("Bad request")
        return d

    def check_name(name):
        name = str(name or "").strip()
        if not valid_name(name):
            raise ApiError('Invalid name (not allowed: \\ / : * ? " < > |)')
        return name

    def readable_file(rel):
        p = path_of(rel)
        if not os.path.isfile(p):
            raise ApiError("Not a file")
        return p

    def remove_path(p, allow_recycle=True):
        """Delete a file/folder, via the Recycle Bin when that option is on."""
        if allow_recycle and S["recycle_bin"] and to_recycle_bin(p):
            return
        if os.path.isdir(p) and not os.path.islink(p):
            shutil.rmtree(p)
        else:
            os.remove(p)

    def stream_to_file(folder, final):
        """Write the request body to `final` via a temporary .part file. Returns bytes written."""
        tmp = os.path.join(folder, f".{os.path.basename(final)}.{secrets.token_hex(3)}.part")
        written = 0
        try:
            with open(tmp, "wb") as f:
                while chunk := request.stream.read(1024 * 1024):
                    f.write(chunk)
                    written += len(chunk)
            if request.content_length is not None and written != request.content_length:
                raise ApiError("Upload interrupted")
            os.replace(tmp, final)
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        return written

    def check_space(folder):
        length = request.content_length or 0
        try:
            if shutil.disk_usage(folder).free < length + 20 * 1024 * 1024:
                raise ApiError("Not enough free disk space", 507)
        except OSError:
            pass

    # ---- pages ----------------------------------------------------------------
    @app.route("/", methods=["GET"], provide_automatic_options=False)
    def index():
        return render_template_string(INDEX_HTML, csrf=csrf(), host=socket.gethostname(),
                                      app=APP_NAME, css=CSS, js=JS)

    @app.get("/favicon.ico")
    def favicon():
        ico = resource("icon.ico")
        if not os.path.isfile(ico):
            return ("", 404)
        return send_file(ico, mimetype="image/x-icon", max_age=86400)

    # ---- API ------------------------------------------------------------------
    @app.get("/api/ping")
    def api_ping():
        return jsonify(ok=True)

    @app.get("/api/list")
    def api_list():
        rel = arg_rel()
        folder = path_of(rel)
        if not os.path.isdir(folder):
            raise ApiError("Not a folder")
        items = []
        with os.scandir(folder) as it:
            for e in it:
                try:
                    st = e.stat()
                except OSError:
                    continue
                if is_hidden(st) and not S["show_hidden"]:
                    continue
                is_dir = e.is_dir()
                items.append({"name": e.name, "dir": is_dir, "size": 0 if is_dir else st.st_size,
                              "mtime": int(st.st_mtime)})
        disk = None
        try:
            du = shutil.disk_usage(folder)
            disk = {"free": du.free, "total": du.total}
        except OSError:
            pass
        return jsonify(path=rel, perms=perms(), items=items, disk=disk, read_only=S["read_only"])

    @app.get("/api/download")
    def api_download():
        rel = arg_rel()
        p = path_of(rel)
        if os.path.isdir(p):
            if rel == "/":
                return zip_response("/", None)
            return zip_response(parent_rel(rel), [os.path.basename(p)])
        p = readable_file(rel)
        log("DOWNLOAD", rel)
        return send_file(p, as_attachment=True, download_name=os.path.basename(p), conditional=True)

    @app.get("/api/zip")
    def api_zip():
        return zip_response(arg_rel("dir"), request.args.getlist("name") or None)

    def zip_response(dir_rel, names):
        hidden = S["show_hidden"]
        base = path_of(dir_rel)
        if names is None:
            tops = [(base, "")]
            zip_name = os.path.basename(base.rstrip("\\/")) or "share"
        else:
            tops = [(path_of(join_rel(dir_rel, n)), n) for n in names]
            zip_name = names[0] if len(names) == 1 else (os.path.basename(base.rstrip("\\/")) or "files")

        def files():
            for t_abs, arc in tops:
                if os.path.isfile(t_abs):
                    yield t_abs, arc
                    continue
                stack = [(t_abs, arc)]
                while stack:
                    d_abs, d_arc = stack.pop()
                    try:
                        entries = list(os.scandir(d_abs))
                    except OSError:
                        continue
                    for e in entries:
                        try:
                            if is_hidden(e.stat()) and not hidden:
                                continue
                            c_arc = f"{d_arc}/{e.name}" if d_arc else e.name
                            if e.is_dir(follow_symlinks=False):
                                stack.append((e.path, c_arc))
                            else:
                                yield e.path, c_arc
                        except OSError:
                            continue

        log("DOWNLOAD ZIP", f"{dir_rel} {names or ''}")
        resp = Response(stream_zip(files()), mimetype="application/zip")
        fname = zip_name + ".zip"
        resp.headers["Content-Disposition"] = (f"attachment; filename=\"{fname.encode('ascii', 'ignore').decode() or 'files.zip'}\"; "
                                               f"filename*=UTF-8''{quote(fname)}")
        return resp

    @app.get("/api/raw")
    def api_raw():
        """Inline file for previews (images, video, audio, pdf). Scripts are sandboxed."""
        p = readable_file(arg_rel())
        mt = mime_of(p)
        if not (mt.startswith(("image/", "video/", "audio/")) or mt == "application/pdf"):
            mt = "application/octet-stream"
        resp = send_file(p, mimetype=mt, conditional=True)
        if mt != "application/pdf":
            resp.headers["Content-Security-Policy"] = "sandbox; default-src 'none'; img-src 'self'; media-src 'self'; style-src 'unsafe-inline'"
        return resp

    @app.get("/api/text")
    def api_text():
        p = readable_file(arg_rel())
        size = os.path.getsize(p)
        with open(p, "rb") as f:
            raw = f.read(1024 * 1024)
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            text = raw.decode("utf-16", "replace")
        else:
            try:
                text = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                text = raw.decode("cp1252", "replace")
        if "\x00" in text[:2000]:
            raise ApiError("Binary file - no text preview", 415)
        return jsonify(text=text, truncated=size > len(raw))

    @app.post("/api/upload")
    def api_upload():
        need_write()
        rel = arg_rel("dir")
        name = check_name(request.args.get("name"))
        conflict = request.args.get("conflict", "rename")
        folder = path_of(rel)
        # folder uploads: create sub-folders on the way
        for part in [x for x in request.args.get("subdir", "").split("/") if x]:
            rel = join_rel(rel, check_name(part))
            folder = path_of(rel, must_exist=False)
            if not os.path.isdir(folder):
                os.mkdir(folder)
        check_space(folder)
        final = os.path.join(folder, name)
        if os.path.lexists(final) and not (conflict == "overwrite" and os.path.isfile(final)):
            name = unique_name(folder, name)
            final = os.path.join(folder, name)
        written = stream_to_file(folder, final)
        mtime = request.args.get("mtime", "")
        if mtime.isdigit():
            try:
                os.utime(final, (int(mtime) / 1000,) * 2)
            except (OSError, ValueError, OverflowError):
                pass
        log("UPLOAD", f"{join_rel(rel, name)}  ({human(written)})")
        return jsonify(ok=True, name=name)

    @app.post("/api/mkdir")
    def api_mkdir():
        need_write()
        d = json_body()
        rel, name = norm_rel(d.get("dir", "/")), check_name(d.get("name"))
        target = path_of(join_rel(rel, name), must_exist=False)
        if os.path.lexists(target):
            raise ApiError("Something with that name already exists", 409)
        os.mkdir(target)
        log("NEW FOLDER", join_rel(rel, name))
        return jsonify(ok=True)

    @app.post("/api/rename")
    def api_rename():
        need_write()
        d = json_body()
        rel, name = norm_rel(d.get("path", "/")), check_name(d.get("name"))
        if rel == "/":
            raise ApiError("Cannot rename the shared folder itself")
        src = path_of(rel)
        dst = path_of(join_rel(parent_rel(rel), name), must_exist=False)
        if os.path.lexists(dst) and os.path.normcase(dst) != os.path.normcase(src):
            raise ApiError("Something with that name already exists", 409)
        os.rename(src, dst)
        log("RENAME", f"{rel} -> {name}")
        return jsonify(ok=True)

    @app.post("/api/delete")
    def api_delete():
        need_write()
        errors = []
        for raw in json_body().get("paths", []):
            try:
                rel = norm_rel(raw)
                if rel == "/":
                    raise ApiError("Cannot delete the shared folder itself")
                remove_path(path_of(rel))
                log("DELETE", rel)
            except ApiError as e:
                errors.append(e.msg)
            except (OSError, PathError) as e:
                errors.append(f"{raw}: {getattr(e, 'strerror', None) or e}")
        if errors:
            return jsonify(error="; ".join(errors[:4])), 400
        return jsonify(ok=True)

    # ---- WebDAV (CX File Explorer, Solid Explorer, other file-manager apps) ----
    DAV_METHODS = ["GET", "HEAD", "PUT", "DELETE", "OPTIONS", "PROPFIND", "PROPPATCH",
                   "MKCOL", "COPY", "MOVE", "LOCK", "UNLOCK"]
    XML_TYPE = "application/xml; charset=utf-8"

    def dav_href(rel, is_dir):
        href = g.get("dav_base", DAV_PREFIX) + quote(rel, safe="/")
        return href + "/" if is_dir and not href.endswith("/") else href

    def dav_response(path, rel, st, quota=False):
        is_dir = stat.S_ISDIR(st.st_mode)
        name = os.path.basename(path.rstrip("\\/")) or path
        props = [f"<D:displayname>{xesc(name)}</D:displayname>",
                 f"<D:getlastmodified>{formatdate(st.st_mtime, usegmt=True)}</D:getlastmodified>",
                 f"<D:creationdate>{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(st.st_ctime))}</D:creationdate>"]
        if is_dir:
            props.append("<D:resourcetype><D:collection/></D:resourcetype>")
            if quota:
                try:
                    du = shutil.disk_usage(path)
                    props.append(f"<D:quota-available-bytes>{du.free}</D:quota-available-bytes>"
                                 f"<D:quota-used-bytes>{du.used}</D:quota-used-bytes>")
                except OSError:
                    pass
        else:
            props += ["<D:resourcetype/>",
                      f"<D:getcontentlength>{st.st_size}</D:getcontentlength>",
                      f"<D:getcontenttype>{xesc(mime_of(path))}</D:getcontenttype>",
                      f'<D:getetag>"{int(st.st_mtime)}-{st.st_size}"</D:getetag>']
        return (f"<D:response><D:href>{xesc(dav_href(rel, is_dir))}</D:href><D:propstat><D:prop>"
                f"{''.join(props)}</D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>")

    def multistatus(parts):
        body = '<?xml version="1.0" encoding="utf-8"?>\n<D:multistatus xmlns:D="DAV:">' + "".join(parts) + "</D:multistatus>"
        return Response(body, status=207, content_type=XML_TYPE)

    def dav_dest():
        """Destination header (absolute URL) -> (rel, abs path)."""
        p = unquote(urlparse(request.headers.get("Destination", "")).path)
        if p == DAV_PREFIX or p.startswith(DAV_PREFIX + "/"):
            p = p[len(DAV_PREFIX):]
        elif g.get("dav_base") == DAV_PREFIX:
            raise ApiError("Bad destination", 400)
        rel = norm_rel(p)
        return rel, path_of(rel, must_exist=False)

    @app.route(DAV_PREFIX + "/", defaults={"sub": ""}, methods=DAV_METHODS,
               provide_automatic_options=False, strict_slashes=False)
    @app.route(DAV_PREFIX + "/<path:sub>", methods=DAV_METHODS, provide_automatic_options=False)
    def dav(sub):
        return dav_handle(sub, DAV_PREFIX)

    # The same WebDAV share at the plain address (http://IP:PORT/), for apps without a Path field.
    # A browser's GET / still gets the web page; everything else at the root is WebDAV.
    @app.route("/", defaults={"sub": ""}, methods=[x for x in DAV_METHODS if x not in ("GET", "HEAD")],
               provide_automatic_options=False)
    @app.route("/<path:sub>", methods=DAV_METHODS, provide_automatic_options=False)
    def dav_root(sub):
        if request.path.startswith("/api/"):
            return Response(status=404)
        return dav_handle(sub, "")

    def dav_handle(sub, base):
        g.dav_base = base
        m = request.method
        if m == "OPTIONS":
            r = Response(status=200)
            r.headers.update({"DAV": "1, 2", "MS-Author-Via": "DAV", "Allow": ", ".join(DAV_METHODS)})
            return r
        rel = norm_rel(sub)
        path = path_of(rel, must_exist=False)
        exists = os.path.lexists(path)

        # -- reading ----------------------------------------------------------------
        if m in ("GET", "HEAD"):
            if not exists:
                return Response(status=404)
            if os.path.isdir(path):
                names = sorted(os.listdir(path), key=str.lower)
                links = "".join(f'<li><a href="{xesc(dav_href(join_rel(rel, n), os.path.isdir(os.path.join(path, n))))}">'
                                f"{xesc(n)}</a></li>" for n in names)
                return Response(f"<!DOCTYPE html><meta charset=utf-8><h3>{xesc(rel)}</h3><ul>{links}</ul>",
                                content_type="text/html; charset=utf-8")
            rng = request.range
            if m == "GET" and (not rng or rng.ranges[0][0] == 0):
                log("DOWNLOAD (WebDAV)", rel)
            return send_file(path, mimetype=mime_of(path), conditional=True)
        if m == "PROPFIND":
            if not exists:
                return Response(status=404)
            parts = [dav_response(path, rel, os.stat(path), quota=True)]
            if os.path.isdir(path) and request.headers.get("Depth", "1") != "0":
                with os.scandir(path) as it:
                    for e in it:
                        try:
                            est = e.stat()
                        except OSError:
                            continue
                        if is_hidden(est) and not S["show_hidden"]:
                            continue
                        parts.append(dav_response(e.path, join_rel(rel, e.name), est))
            return multistatus(parts)
        if m == "PROPPATCH":  # accepted but not stored (e.g. Windows timestamps)
            if not exists:
                return Response(status=404)
            return multistatus([f"<D:response><D:href>{xesc(dav_href(rel, os.path.isdir(path)))}</D:href>"
                                "<D:propstat><D:prop/><D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>"])
        if m == "UNLOCK":
            return Response(status=204)

        # -- writing ----------------------------------------------------------------
        if S["read_only"]:
            return Response("This share is read-only.", status=403, mimetype="text/plain")
        if rel == "/" and m != "LOCK":
            return Response(status=403)
        name = os.path.basename(path)
        parent = os.path.dirname(path)

        if m == "LOCK":  # simple fake lock: some clients insist on locking before writing
            created = False
            if not exists:
                if not os.path.isdir(parent) or not valid_name(name):
                    return Response(status=409)
                open(path, "wb").close()
                created = True
            token = f"opaquelocktoken:{uuid.uuid4()}"
            body = ('<?xml version="1.0" encoding="utf-8"?><D:prop xmlns:D="DAV:"><D:lockdiscovery><D:activelock>'
                    "<D:locktype><D:write/></D:locktype><D:lockscope><D:exclusive/></D:lockscope><D:depth>0</D:depth>"
                    f"<D:timeout>Second-3600</D:timeout><D:locktoken><D:href>{token}</D:href></D:locktoken>"
                    "</D:activelock></D:lockdiscovery></D:prop>")
            r = Response(body, status=201 if created else 200, content_type=XML_TYPE)
            r.headers["Lock-Token"] = f"<{token}>"
            return r
        if m == "PUT":
            if os.path.isdir(path):
                return Response(status=405)
            if not os.path.isdir(parent):
                return Response(status=409)
            if not valid_name(name):
                return Response("Invalid file name", status=400, mimetype="text/plain")
            check_space(parent)
            written = stream_to_file(parent, path)
            log("UPLOAD (WebDAV)", f"{rel}  ({human(written)})")
            return Response(status=204 if exists else 201)
        if m == "MKCOL":
            if exists:
                return Response(status=405)
            if request.content_length:
                return Response(status=415)
            if not os.path.isdir(parent):
                return Response(status=409)
            if not valid_name(name):
                return Response("Invalid folder name", status=400, mimetype="text/plain")
            os.mkdir(path)
            log("NEW FOLDER (WebDAV)", rel)
            return Response(status=201)
        if m == "DELETE":
            if not exists:
                return Response(status=404)
            remove_path(path)
            log("DELETE (WebDAV)", rel)
            return Response(status=204)
        if m in ("COPY", "MOVE"):
            if not exists:
                return Response(status=404)
            dest_rel, dest = dav_dest()
            if dest_rel == "/" or not valid_name(os.path.basename(dest)):
                return Response(status=403)
            if not os.path.isdir(os.path.dirname(dest)):
                return Response(status=409)
            same = os.path.normcase(dest) == os.path.normcase(path)
            if same and m == "COPY":
                return Response(status=403)
            if os.path.isdir(path) and os.path.normcase(dest).startswith(os.path.normcase(path) + os.sep):
                return Response(status=403)  # into itself
            dest_exists = os.path.lexists(dest) and not same
            if dest_exists:
                if request.headers.get("Overwrite", "T").upper() == "F":
                    return Response(status=412)
                remove_path(dest)
            if m == "COPY":
                if os.path.isdir(path):
                    shutil.copytree(path, dest)
                else:
                    shutil.copy2(path, dest)
            elif same:
                os.rename(path, dest)  # case-only rename on Windows
            else:
                shutil.move(path, dest)
            log(f"{m} (WebDAV)", f"{rel} -> {dest_rel}")
            return Response(status=204 if dest_exists else 201)
        return Response(status=405)

    return app


MDNS_HOST = "linkuu.local"


class Discovery:
    """Announces the share on the local network with mDNS / zeroconf:
    - the name  linkuu.local  (so http://linkuu.local:PORT works without knowing the IP)
    - _http._tcp  and  _webdav._tcp  services that browsers/apps can discover.
    All network work happens on a background thread so the window never freezes."""

    def __init__(self, log):
        self.log = log
        self.zc = None
        self.key = None
        self.active = False
        self.lock = threading.Lock()

    @staticmethod
    def available():
        try:
            import zeroconf  # noqa: F401
            return True
        except ImportError:
            return False

    def update(self, ip, port, mode):
        """(Re)announce for this ip/port/mode; does nothing if unchanged."""
        key = (ip, int(port), mode)
        if key == self.key:
            return
        self.key = key
        threading.Thread(target=self._apply, args=(key,), daemon=True).start()

    def stop(self, wait=False):
        if self.key is None and self.zc is None:
            return
        self.key = None
        t = threading.Thread(target=self._apply, args=(None,), daemon=True)
        t.start()
        if wait:
            t.join(timeout=3)

    def _close(self):
        zc, self.zc = self.zc, None
        self.active = False
        if zc:
            try:
                zc.unregister_all_services()
                zc.close()
            except Exception:
                pass

    def _apply(self, key):
        with self.lock:
            if key != self.key:  # a newer request superseded this one
                return
            self._close()
            if key is None:
                return
            ip, port, mode = key
            try:
                from zeroconf import IPVersion, ServiceInfo, Zeroconf
                name = f"{APP_NAME} on {socket.gethostname()}"[:50]
                common = dict(addresses=[socket.inet_aton(ip)], port=port, server=MDNS_HOST + ".")
                infos = []
                if mode in ("web", "both"):
                    infos.append(ServiceInfo("_http._tcp.local.", f"{name}._http._tcp.local.",
                                             properties={"path": "/"}, **common))
                if mode in ("webdav", "both"):
                    infos.append(ServiceInfo("_webdav._tcp.local.", f"{name}._webdav._tcp.local.",
                                             properties={"path": DAV_PREFIX}, **common))
                zc = Zeroconf(ip_version=IPVersion.V4Only)
                for info in infos:
                    zc.register_service(info, allow_name_change=True)
                self.zc, self.active = zc, True
                self.log(f"Auto-discovery on: http://{MDNS_HOST}:{port} -> {ip}")
            except Exception as e:  # missing library, blocked port 5353, ...
                self.log(f"Auto-discovery unavailable: {e}")


class ServerController:
    def __init__(self, settings):
        self.settings = settings
        self.root = ""
        self.server = None
        self.logq = queue.Queue()
        # single-client slot
        self.lock = threading.Lock()
        self.client = None
        self.seen = 0.0
        self.blocked = {}  # ip -> unix time until which it may not connect

    def log(self, msg):
        self.logq.put(f"[{time.strftime('%H:%M:%S')}] {msg}")

    @property
    def running(self):
        return self.server is not None

    # ---- one device at a time ------------------------------------------------
    def claim(self, ip):
        """Returns 'ok' if ip holds (or just took) the slot, else 'busy' / 'kicked'."""
        now = time.time()
        with self.lock:
            if self.blocked.get(ip, 0) > now:
                return "kicked"
            if self.client and self.client != ip:
                if now - self.seen < IDLE_TIMEOUT:
                    return "busy"
                self.log(f"Device {self.client} timed out")
            if self.client != ip:
                self.log(f"Device connected: {ip}")
            self.client, self.seen = ip, now
            return "ok"

    def release(self, ip=None):
        with self.lock:
            if self.client and (ip is None or ip == self.client):
                self.log(f"Device disconnected: {self.client}")
                self.client = None

    def kick(self):
        with self.lock:
            ip = self.client
        if ip:
            self.release()
            self.blocked[ip] = time.time() + KICK_BLOCK

    def connected(self):
        """(ip, seconds since last contact) or None."""
        with self.lock:
            if self.client and time.time() - self.seen < IDLE_TIMEOUT:
                return self.client, int(time.time() - self.seen)
            return None

    # ---- start / stop ----------------------------------------------------------
    def start(self, root, port):
        import logging
        logging.getLogger("werkzeug").disabled = True
        self.root = os.path.realpath(root)
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)  # fail fast if the port is taken
        try:
            probe.bind(("0.0.0.0", port))
        finally:
            probe.close()
        self.client, self.blocked = None, {}
        self.server = make_server("0.0.0.0", port, create_app(self), threaded=True)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.log(f"Sharing started: {self.root} on port {port}")

    def stop(self):
        srv, self.server = self.server, None
        if srv:
            srv.shutdown()
            srv.server_close()
            self.client = None
            self.log("Sharing stopped")


# =============================================================================
#  Embedded web UI (HTML / CSS / JS)
# =============================================================================

CSS = r"""
:root{--bg:#0f1218;--panel:#171b23;--panel2:#1e2330;--line:#2a3040;--text:#e7eaf0;--muted:#8c94a6;
--accent:#4f8cff;--accent2:#3a74e6;--danger:#ef5350;--ok:#2ecc71;--radius:12px;--shadow:0 10px 30px rgba(0,0,0,.35)}
[data-theme=light]{--bg:#f4f6fa;--panel:#fff;--panel2:#f0f3f8;--line:#e1e5ee;--text:#1b2030;--muted:#6b7385;--shadow:0 10px 30px rgba(20,30,60,.12)}
*{box-sizing:border-box}html,body{margin:0;height:100%}
body{font:14px/1.45 "Segoe UI",system-ui,-apple-system,Roboto,sans-serif;background:var(--bg);color:var(--text)}
button,input{font:inherit;color:inherit}
.btn{display:inline-flex;align-items:center;gap:6px;border:1px solid var(--line);background:var(--panel2);padding:7px 12px;border-radius:9px;cursor:pointer;white-space:nowrap;transition:.15s}
.btn:hover{border-color:var(--accent)}.btn:disabled{opacity:.4;cursor:not-allowed}
.btn.primary{background:var(--accent);border-color:var(--accent);color:#fff}.btn.primary:hover{background:var(--accent2)}
.btn.danger{color:var(--danger)}.btn.ghost{background:transparent;border-color:transparent}
.btn.icon{padding:6px 8px}
input[type=search]{background:var(--panel2);border:1px solid var(--line);border-radius:9px;padding:9px 12px;outline:none;width:100%}
input:focus{border-color:var(--accent)}
.muted{color:var(--muted)}.small{font-size:12px}
/* busy page */
.center{display:grid;place-items:center;min-height:100%;padding:20px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:18px;padding:32px;width:100%;max-width:420px;box-shadow:var(--shadow);text-align:center}
.card h1{margin:12px 0 6px;font-size:21px}
.card img{width:64px;height:64px}
.spin{width:22px;height:22px;border:3px solid var(--line);border-top-color:var(--accent);border-radius:50%;margin:18px auto 0;animation:sp 1s linear infinite}
@keyframes sp{to{transform:rotate(360deg)}}
/* app */
header{display:flex;align-items:center;gap:12px;padding:12px 20px;background:var(--panel);border-bottom:1px solid var(--line);position:sticky;top:0;z-index:5}
header img{width:32px;height:32px}
header .title{font-weight:600}header .grow{flex:1}
header .search{max-width:280px}
main{max-width:1200px;margin:0 auto;padding:18px 20px 120px}
.bar{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin-bottom:14px}
.crumbs{display:flex;flex-wrap:wrap;align-items:center;gap:2px;flex:1;min-width:200px;font-size:15px}
.crumbs a{color:var(--text);text-decoration:none;padding:4px 8px;border-radius:7px;cursor:pointer}
.crumbs a:hover{background:var(--panel2)}.crumbs span{color:var(--muted)}
.table{background:var(--panel);border:1px solid var(--line);border-radius:var(--radius);overflow:hidden}
.row{display:grid;grid-template-columns:36px 1fr 110px 170px 120px;align-items:center;gap:8px;padding:8px 14px;border-bottom:1px solid var(--line)}
.row:last-child{border-bottom:0}
.row.head{background:var(--panel2);color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.04em}
.row.head div{cursor:pointer;user-select:none}
.row.item:hover{background:var(--panel2)}.row.sel{background:rgba(79,140,255,.12)!important}
.name{display:flex;align-items:center;gap:10px;min-width:0;cursor:pointer}
.name span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.name:hover span{color:var(--accent)}
.ico{width:26px;height:26px;flex:none;border-radius:6px;display:grid;place-items:center;font-size:9px;font-weight:700;color:#fff}
.acts{display:flex;justify-content:flex-end;gap:2px;opacity:0;transition:.15s}.row:hover .acts{opacity:1}
.empty{padding:50px;text-align:center;color:var(--muted)}
input[type=checkbox]{width:16px;height:16px;accent-color:var(--accent);cursor:pointer}
.selbar{position:fixed;left:50%;bottom:20px;transform:translateX(-50%);background:var(--panel);border:1px solid var(--line);box-shadow:var(--shadow);border-radius:14px;padding:8px 10px;display:none;gap:6px;align-items:center;z-index:6}
.selbar.show{display:flex}
.foot{margin-top:12px;color:var(--muted);font-size:12px;display:flex;justify-content:space-between}
/* uploads */
.uploads{position:fixed;right:20px;bottom:20px;width:340px;max-height:50vh;overflow:auto;background:var(--panel);border:1px solid var(--line);border-radius:14px;box-shadow:var(--shadow);display:none;z-index:7}
.uploads.show{display:block}.uploads .h{display:flex;align-items:center;justify-content:space-between;padding:10px 14px;border-bottom:1px solid var(--line);font-weight:600}
.up{padding:8px 14px;font-size:13px}.up .n{display:flex;justify-content:space-between;gap:8px}.up .n span:first-child{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.prog{height:5px;background:var(--panel2);border-radius:4px;margin-top:5px;overflow:hidden}.prog i{display:block;height:100%;width:0;background:var(--accent);transition:width .2s}
.up.done .prog i{background:var(--ok)}.up.err .prog i{background:var(--danger)}
.drop{position:fixed;inset:0;background:rgba(79,140,255,.15);border:3px dashed var(--accent);display:none;place-items:center;font-size:22px;font-weight:600;z-index:20;pointer-events:none}
.drop.show{display:grid}
/* preview */
.modal{position:fixed;inset:0;background:rgba(0,0,0,.8);display:none;flex-direction:column;z-index:30}
.modal.show{display:flex}
.modal .top{display:flex;align-items:center;gap:8px;padding:10px 16px;color:#fff}
.modal .top .t{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.modal .top .btn{background:rgba(255,255,255,.1);border-color:transparent;color:#fff}
.modal .body{flex:1;display:flex;align-items:center;justify-content:center;min-height:0;padding:0 60px 20px;position:relative}
.modal img,.modal video{max-width:100%;max-height:100%;border-radius:8px}
.modal iframe{width:100%;height:100%;border:0;border-radius:8px;background:#fff}
.modal pre{width:100%;height:100%;margin:0;overflow:auto;background:var(--panel);color:var(--text);padding:16px;border-radius:8px;font:13px/1.5 Consolas,monospace;white-space:pre-wrap;word-break:break-word}
.modal .nav{position:absolute;top:50%;transform:translateY(-50%);background:rgba(255,255,255,.12);border:0;color:#fff;width:42px;height:42px;border-radius:50%;cursor:pointer;font-size:20px}
.modal .prev{left:10px}.modal .next{right:10px}
.nopv{color:#fff;text-align:center}
.toast{position:fixed;top:16px;left:50%;transform:translateX(-50%);background:var(--panel);border:1px solid var(--line);padding:10px 16px;border-radius:10px;box-shadow:var(--shadow);z-index:40;display:none}
.toast.show{display:block}.toast.err{border-color:var(--danger);color:var(--danger)}
@media(max-width:760px){.row{grid-template-columns:30px 1fr 80px}.row>.c-date,.row>.acts{display:none}header .search{display:none}.modal .body{padding:0 8px 8px}}
"""

BUSY_HTML = r"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="refresh" content="10">
<title>Busy - {{app}}</title><link rel="icon" href="/favicon.ico">
<style>{{css|safe}}</style>
<script>document.documentElement.dataset.theme=localStorage.theme||"dark"</script></head>
<body><div class="center"><div class="card">
<img src="/favicon.ico" alt="">
{% if kicked %}<h1>You were disconnected</h1>
<div class="muted">The owner of <b>{{host}}</b> ended your session.<br>You can try again in a couple of minutes.</div>
{% else %}<h1>Someone else is connected</h1>
<div class="muted"><b>{{host}}</b> allows only one device at a time.<br>This page will open automatically when it's free.</div>
{% endif %}<div class="spin"></div></div></div></body></html>"""

DAVONLY_HTML = r"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{{app}} - WebDAV</title>
<link rel="icon" href="/favicon.ico"><style>{{css|safe}}
.kv{text-align:left;margin:18px auto 0;display:grid;grid-template-columns:auto 1fr;gap:6px 14px;max-width:300px}
.kv b{color:var(--muted);font-weight:500}</style>
<script>document.documentElement.dataset.theme=localStorage.theme||"dark"</script></head>
<body><div class="center"><div class="card"><img src="/favicon.ico" alt="">
<h1>Open this in a file manager app</h1>
<div class="muted"><b>{{host}}</b> is shared for apps like <b>CX File Explorer</b> (WebDAV), not for the browser.</div>
<div class="kv"><b>Type</b><span>WebDAV</span><b>Host</b><span>{{host_ip}}</span><b>Port</b><span>{{port}}</span>
<b>Path</b><span>none needed</span><b>Username</b><span>linkuu (anything works)</span><b>Password</b><span>linkuu (anything works)</span></div>
<p class="muted small">Full address: {{dav_url}}</p></div></div></body></html>"""

INDEX_HTML = r"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{{app}} - {{host}}</title>
<meta name="csrf" content="{{csrf}}"><link rel="icon" href="/favicon.ico">
<style>{{css|safe}}</style>
<script>document.documentElement.dataset.theme=localStorage.theme||"dark"</script></head>
<body>
<header>
  <img src="/favicon.ico" alt=""><div class="title">{{app}} <span class="muted" style="font-weight:400">· {{host}}</span></div><div class="grow"></div>
  <input type="search" class="search" id="filter" placeholder="Filter this folder...">
  <button class="btn ghost icon" id="theme" title="Light / dark">&#9681;</button>
  <button class="btn" id="leave" title="Free the connection for other devices">Disconnect</button>
</header>
<main>
  <div class="bar">
    <div class="crumbs" id="crumbs"></div>
    <button class="btn" id="bUp" title="Up one folder">&#8593; Up</button>
    <button class="btn" id="bRefresh" title="Refresh">&#8635;</button>
    <button class="btn" id="bMkdir">+ New folder</button>
    <button class="btn" id="bUpFolder">Upload folder</button>
    <button class="btn primary" id="bUpload">&#8682; Upload files</button>
  </div>
  <div class="table" id="table"></div>
  <div class="foot"><span id="count"></span><span id="disk"></span></div>
</main>
<div class="selbar" id="selbar"><b id="selN"></b>
  <button class="btn" id="sDown">Download</button><button class="btn danger" id="sDel">Delete</button>
  <button class="btn ghost" id="sClear">&#10005;</button></div>
<div class="uploads" id="uploads"><div class="h"><span id="upTitle">Uploads</span>
  <span><button class="btn ghost icon" id="upCancel" title="Cancel">Cancel</button><button class="btn ghost icon" id="upClose">&#10005;</button></span></div>
  <div id="upList"></div></div>
<div class="drop" id="drop">Drop files or folders to upload</div>
<div class="modal" id="modal"><div class="top"><span class="t" id="pvName"></span>
  <button class="btn" id="pvDown">Download</button><button class="btn" id="pvClose">&#10005;</button></div>
  <div class="body"><button class="nav prev" id="pvPrev">&#8249;</button><div id="pvBody" style="width:100%;height:100%;display:flex;align-items:center;justify-content:center"></div><button class="nav next" id="pvNext">&#8250;</button></div></div>
<div class="toast" id="toast"></div>
<input type="file" id="fFiles" multiple hidden><input type="file" id="fFolder" webkitdirectory hidden>
<script>{{js|safe}}</script>
</body></html>"""

JS = r"""
const CSRF=document.querySelector('meta[name=csrf]').content, $=s=>document.getElementById(s);
let cwd='/',items=[],perms={},sel=new Set(),sortKey='name',asc=true,pvIndex=-1;
const IMG=['jpg','jpeg','png','gif','bmp','webp','svg','ico','avif'],VID=['mp4','webm','m4v','mov','mkv','ogv'],
AUD=['mp3','wav','ogg','m4a','flac','aac','opus'],TXT=['txt','md','log','csv','json','xml','yml','yaml','ini','cfg','conf','py','js','ts','html','htm','css','java','c','cpp','h','cs','go','rs','php','rb','sh','bat','cmd','ps1','sql','toml','env','gitignore','srt','vtt'];
const ext=n=>(n.includes('.')?n.split('.').pop():'').toLowerCase();
const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const enc=encodeURIComponent, join=(d,n)=>(d==='/'?'':d)+'/'+n;
function size(n){if(n<1024)return n+' B';const u=['KB','MB','GB','TB'];let i=-1;do{n/=1024;i++}while(n>=1024&&i<3);return n.toFixed(n<10?1:0)+' '+u[i]}
function toast(msg,err){const t=$('toast');t.textContent=msg;t.className='toast show'+(err?' err':'');clearTimeout(t._h);t._h=setTimeout(()=>t.className='toast',3500)}
async function api(url,body){
  const o={headers:{'X-CSRF-Token':CSRF}};
  if(body){o.method='POST';o.body=JSON.stringify(body);o.headers['Content-Type']='application/json'}
  const r=await fetch(url,o);if(r.status===423){location.reload();throw new Error('Disconnected')}
  let d={};try{d=await r.json()}catch(e){}
  if(!r.ok)throw new Error(d.error||('Error '+r.status));return d}

/* keep the connection slot while this page is open; free it when it closes */
setInterval(()=>fetch('/api/ping').then(r=>{if(r.status===423)location.reload()}).catch(()=>{}),15000);
addEventListener('pagehide',()=>navigator.sendBeacon('/api/bye'));
$('leave').onclick=()=>{navigator.sendBeacon('/api/bye');document.body.innerHTML='<div class="center"><div class="card"><img src="/favicon.ico" alt=""><h1>Disconnected</h1><div class="muted">Other devices can connect now.</div><br><button class="btn primary" onclick="location.reload()">Reconnect</button></div></div>'};

function icon(it){
  if(it.dir)return '<div class="ico" style="background:#f0b429"><svg width="16" height="16" viewBox="0 0 24 24" fill="#fff"><path d="M10 4l2 2h8a2 2 0 012 2v10a2 2 0 01-2 2H4a2 2 0 01-2-2V6a2 2 0 012-2z"/></svg></div>';
  const e=ext(it.name);let c='#7b8494';
  if(IMG.includes(e))c='#2ecc71';else if(VID.includes(e))c='#e74c3c';else if(AUD.includes(e))c='#9b59b6';else if(e==='pdf')c='#d63031';
  else if(['zip','rar','7z','tar','gz'].includes(e))c='#e67e22';else if(['doc','docx'].includes(e))c='#2b6cd8';else if(['xls','xlsx'].includes(e))c='#1e8e4e';
  else if(['ppt','pptx'].includes(e))c='#d35400';else if(['exe','msi'].includes(e))c='#34495e';else if(TXT.includes(e))c='#4f8cff';
  return `<div class="ico" style="background:${c}">${esc(e.slice(0,4).toUpperCase()||'FILE')}</div>`}

async function load(path){
  try{const d=await api('/api/list?path='+enc(path));cwd=d.path;items=d.items;perms=d.perms;sel.clear();
    $('disk').textContent=d.disk?`${size(d.disk.free)} free of ${size(d.disk.total)}`+(d.read_only?' · read-only':''):'';render()}
  catch(e){toast(e.message,true);if(path!=='/')go('/')}}
function go(p){location.hash=enc(p)}
window.onhashchange=()=>load(decodeURIComponent(location.hash.slice(1))||'/');

function sorted(){
  const f=$('filter').value.toLowerCase();
  return items.filter(i=>!f||i.name.toLowerCase().includes(f)).sort((a,b)=>{
    if(a.dir!==b.dir)return a.dir?-1:1;let r=sortKey==='name'?a.name.localeCompare(b.name,undefined,{numeric:true,sensitivity:'base'}):a[sortKey]-b[sortKey];return asc?r:-r})}
let view=[];
function render(){
  const parts=cwd.split('/').filter(Boolean);let acc='';
  $('crumbs').innerHTML='<a data-p="/">&#8962; Home</a>'+parts.map(p=>{acc+='/'+p;return `<span>/</span><a data-p="${esc(acc)}">${esc(p)}</a>`}).join('');
  $('bUp').disabled=cwd==='/';
  ['bMkdir','bUpload','bUpFolder'].forEach(id=>$(id).disabled=!perms.write);
  view=sorted();
  const arrow=k=>sortKey===k?(asc?' &#9650;':' &#9660;'):'';
  let h=`<div class="row head"><input type="checkbox" id="all"><div data-s="name">Name${arrow('name')}</div><div data-s="size">Size${arrow('size')}</div><div class="c-date" data-s="mtime">Modified${arrow('mtime')}</div><div></div></div>`;
  if(!view.length)h+='<div class="empty">This folder is empty'+(perms.write?' — drag files here to upload':'')+'</div>';
  view.forEach((it,i)=>{
    h+=`<div class="row item${sel.has(it.name)?' sel':''}" data-i="${i}">
    <input type="checkbox" class="ck" ${sel.has(it.name)?'checked':''}>
    <div class="name">${icon(it)}<span title="${esc(it.name)}">${esc(it.name)}</span></div>
    <div class="muted">${it.dir?'—':size(it.size)}</div><div class="muted c-date">${new Date(it.mtime*1000).toLocaleString()}</div>
    <div class="acts"><button class="btn ghost icon" data-a="down" title="Download">&#8681;</button>
    ${perms.write?'<button class="btn ghost icon" data-a="ren" title="Rename">&#9998;</button>':''}
    ${perms.delete?'<button class="btn ghost icon danger" data-a="del" title="Delete">&#128465;</button>':''}</div></div>`});
  $('table').innerHTML=h;
  const nd=items.filter(i=>i.dir).length;$('count').textContent=`${nd} folder(s), ${items.length-nd} file(s)`;
  $('all').checked=view.length>0&&view.every(i=>sel.has(i.name));updateSel()}
function updateSel(){$('selbar').classList.toggle('show',sel.size>0);$('selN').textContent=sel.size+' selected';$('sDel').disabled=!perms.delete}

$('crumbs').onclick=e=>{const a=e.target.closest('a');if(a)go(a.dataset.p)};
$('table').onclick=e=>{
  const s=e.target.closest('[data-s]');if(s){const k=s.dataset.s;asc=sortKey===k?!asc:true;sortKey=k;return render()}
  if(e.target.id==='all'){view.forEach(i=>e.target.checked?sel.add(i.name):sel.delete(i.name));return render()}
  const row=e.target.closest('.item');if(!row)return;const it=view[+row.dataset.i];
  if(e.target.classList.contains('ck')){e.target.checked?sel.add(it.name):sel.delete(it.name);row.classList.toggle('sel',e.target.checked);return updateSel()}
  const a=e.target.closest('[data-a]');
  if(a){const act=a.dataset.a;if(act==='down')download(it);else if(act==='ren')rename(it);else if(act==='del')del([it.name]);return}
  if(e.target.closest('.name')){if(it.dir)go(join(cwd,it.name));else preview(+row.dataset.i)}};
$('filter').oninput=render;
$('bUp').onclick=()=>go(cwd.split('/').slice(0,-1).join('/')||'/');
$('bRefresh').onclick=()=>load(cwd);
$('theme').onclick=()=>{const t=document.documentElement.dataset.theme==='dark'?'light':'dark';document.documentElement.dataset.theme=t;localStorage.theme=t};
$('sClear').onclick=()=>{sel.clear();render()};
$('sDel').onclick=()=>del([...sel]);
$('sDown').onclick=()=>{const n=[...sel];if(n.length===1&&!items.find(i=>i.name===n[0]).dir)return download(items.find(i=>i.name===n[0]));
  fetchDownload('/api/zip?dir='+enc(cwd)+n.map(x=>'&name='+enc(x)).join(''))};

function fetchDownload(url){const a=document.createElement('a');a.href=url;a.download='';document.body.appendChild(a);a.click();a.remove()}
function download(it){fetchDownload('/api/download?path='+enc(join(cwd,it.name)))}
async function rename(it){const n=prompt('New name:',it.name);if(!n||n===it.name)return;
  try{await api('/api/rename',{path:join(cwd,it.name),name:n});toast('Renamed');load(cwd)}catch(e){toast(e.message,true)}}
async function del(names){if(!confirm(`Delete ${names.length===1?'"'+names[0]+'"':names.length+' items'}?`))return;
  try{await api('/api/delete',{paths:names.map(n=>join(cwd,n))});toast('Deleted')}catch(e){toast(e.message,true)}load(cwd)}
$('bMkdir').onclick=async()=>{const n=prompt('Folder name:');if(!n)return;
  try{await api('/api/mkdir',{dir:cwd,name:n});load(cwd)}catch(e){toast(e.message,true)}};

/* ---- preview ---- */
function preview(i){pvIndex=i;const it=view[i];if(!it||it.dir)return;
  const path=join(cwd,it.name),url='/api/raw?path='+enc(path),e=ext(it.name),b=$('pvBody');
  $('pvName').textContent=it.name;$('modal').classList.add('show');b.innerHTML='';
  if(IMG.includes(e))b.innerHTML=`<img src="${url}" alt="">`;
  else if(VID.includes(e))b.innerHTML=`<video src="${url}" controls autoplay></video>`;
  else if(AUD.includes(e))b.innerHTML=`<audio src="${url}" controls autoplay></audio>`;
  else if(e==='pdf')b.innerHTML=`<iframe src="${url}"></iframe>`;
  else if(TXT.includes(e)||it.size<200000){b.innerHTML='<div class="nopv">Loading…</div>';
    api('/api/text?path='+enc(path)).then(d=>{if(pvIndex!==i)return;const pre=document.createElement('pre');pre.textContent=d.text+(d.truncated?'\n\n… (file truncated, download to see everything)':'');b.innerHTML='';b.appendChild(pre)})
    .catch(()=>{b.innerHTML=`<div class="nopv">No preview for this file type.<br><br>${size(it.size)}</div>`})}
  else b.innerHTML=`<div class="nopv">No preview for this file type.<br><br>${size(it.size)}</div>`}
function closePv(){$('modal').classList.remove('show');$('pvBody').innerHTML='';pvIndex=-1}
function step(d){let i=pvIndex;do{i+=d}while(view[i]&&view[i].dir);if(view[i])preview(i)}
$('pvClose').onclick=closePv;$('pvPrev').onclick=()=>step(-1);$('pvNext').onclick=()=>step(1);
$('pvDown').onclick=()=>download(view[pvIndex]);
$('modal').onclick=e=>{if(e.target.classList.contains('body'))closePv()};
document.onkeydown=e=>{if(pvIndex<0)return;if(e.key==='Escape')closePv();else if(e.key==='ArrowLeft')step(-1);else if(e.key==='ArrowRight')step(1)};

/* ---- uploads ---- */
let queue=[],busy=false,curXhr=null;
$('bUpload').onclick=()=>$('fFiles').click();$('bUpFolder').onclick=()=>$('fFolder').click();
$('fFiles').onchange=e=>{addUploads([...e.target.files].map(f=>({file:f,sub:''})));e.target.value=''};
$('fFolder').onchange=e=>{addUploads([...e.target.files].map(f=>({file:f,sub:f.webkitRelativePath.split('/').slice(0,-1).join('/')})));e.target.value=''};
$('upClose').onclick=()=>{if(!busy)$('uploads').classList.remove('show')};
$('upCancel').onclick=()=>{queue.forEach(q=>{if(!q.state){q.state='err';setUp(q,0,'cancelled')}});if(curXhr)curXhr.abort()};
function addUploads(list){
  if(!list.length)return;if(!perms.write)return toast('This share is read-only',true);
  const names=new Set(items.map(i=>i.name.toLowerCase()));
  const clash=list.filter(x=>!x.sub&&names.has(x.file.name.toLowerCase())).length;
  let conflict='rename';
  if(clash)conflict=confirm(`${clash} file(s) already exist.\n\nOK = replace them\nCancel = keep both (rename new files)`)?'overwrite':'rename';
  const dir=cwd;
  list.forEach(x=>{const el=document.createElement('div');el.className='up';
    el.innerHTML=`<div class="n"><span>${esc((x.sub?x.sub+'/':'')+x.file.name)}</span><span class="muted st">${size(x.file.size)}</span></div><div class="prog"><i></i></div>`;
    $('upList').prepend(el);queue.push({...x,dir,conflict,el})});
  $('uploads').classList.add('show');pump()}
function setUp(q,pct,txt){q.el.querySelector('i').style.width=pct+'%';q.el.querySelector('.st').textContent=txt;q.el.className='up'+(q.state==='ok'?' done':q.state==='err'?' err':'')}
function pump(){
  if(curXhr)return;
  const left=queue.filter(x=>!x.state).length;$('upTitle').textContent=left?`Uploading (${left} left)`:'Uploads finished';
  const q=queue.find(x=>!x.state);
  if(!q){busy=false;queue=[];load(cwd);return}
  busy=true;q.state='up';const x=new XMLHttpRequest();curXhr=x;
  x.open('POST',`/api/upload?dir=${enc(q.dir)}&subdir=${enc(q.sub)}&name=${enc(q.file.name)}&conflict=${q.conflict}&mtime=${q.file.lastModified||''}`);
  x.setRequestHeader('X-CSRF-Token',CSRF);
  x.upload.onprogress=e=>{if(e.lengthComputable)setUp(q,e.loaded/e.total*100,Math.round(e.loaded/e.total*100)+'%')};
  x.onload=()=>{curXhr=null;let d={};try{d=JSON.parse(x.responseText)}catch(e){}
    if(x.status===200){q.state='ok';setUp(q,100,'done')}else{q.state='err';setUp(q,100,d.error||'failed');toast(d.error||'Upload failed',true)}pump()};
  x.onerror=x.onabort=()=>{curXhr=null;q.state='err';setUp(q,100,'failed');pump()};
  x.send(q.file)}

/* drag & drop (files and folders) */
let dragN=0;
document.addEventListener('dragenter',e=>{if(e.dataTransfer.types.includes('Files')&&perms.write){dragN++;$('drop').classList.add('show')}});
document.addEventListener('dragleave',()=>{if(--dragN<=0){dragN=0;$('drop').classList.remove('show')}});
document.addEventListener('dragover',e=>e.preventDefault());
document.addEventListener('drop',async e=>{e.preventDefault();dragN=0;$('drop').classList.remove('show');
  const entries=[...e.dataTransfer.items].map(i=>i.webkitGetAsEntry&&i.webkitGetAsEntry()).filter(Boolean);
  if(!entries.length)return addUploads([...e.dataTransfer.files].map(f=>({file:f,sub:''})));
  const out=[];
  async function walk(en,sub){
    if(en.isFile){const f=await new Promise((ok,no)=>en.file(ok,no));out.push({file:f,sub})}
    else if(en.isDirectory){const r=en.createReader(),s=sub?sub+'/'+en.name:en.name;let batch;
      do{batch=await new Promise((ok,no)=>r.readEntries(ok,no));for(const c of batch)await walk(c,s)}while(batch.length)}}
  for(const en of entries)await walk(en,'');addUploads(out)});

load(decodeURIComponent(location.hash.slice(1))||'/');
"""


# =============================================================================
#  Desktop control panel (CustomTkinter)
# =============================================================================

def run_gui():
    import tkinter as tk
    from tkinter import filedialog, messagebox

    import customtkinter as ctk

    ctk.set_appearance_mode("dark")
    ctk.set_default_color_theme("blue")
    FONT = "Segoe UI"

    if IS_WIN:  # own taskbar icon instead of the Python one
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Linkuu.App")
        except (AttributeError, OSError):
            pass

    settings = Settings()
    ctrl = ServerController(settings)
    disc = Discovery(ctrl.log)

    BLUE, GREEN, RED, MUTED = "#4f8cff", "#2ecc71", "#ef5350", "gray55"

    class SettingsWindow(ctk.CTkToplevel):
        """Everything that isn't needed day-to-day: network, mode, options and the activity log."""

        def __init__(self, app):
            super().__init__(app)
            self.app = app
            self.title(f"{APP_NAME} - Settings")
            self.geometry("560x470")
            self.resizable(False, True)
            self.transient(app)
            ico = resource("icon.ico")
            if os.path.isfile(ico):
                self.after(250, lambda: self.iconbitmap(ico))
            self.protocol("WM_DELETE_WINDOW", self.close)

            tabs = ctk.CTkTabview(self)
            tabs.pack(fill="both", expand=True, padx=12, pady=(4, 12))
            t_set, t_log = tabs.add("Settings"), tabs.add("Activity")

            # -- Settings tab --
            f = ctk.CTkFrame(t_set, fg_color="transparent")
            f.pack(fill="x", padx=6, pady=4)
            f.grid_columnconfigure(1, weight=1)

            def label(row, text, hint=None):
                ctk.CTkLabel(f, text=text, font=(FONT, 13, "bold")).grid(row=row, column=0, sticky="nw", pady=(10, 0))
                if hint:
                    ctk.CTkLabel(f, text=hint, text_color=MUTED, font=(FONT, 11), justify="left",
                                 wraplength=330).grid(row=row + 1, column=1, sticky="w")

            label(0, "Network address", "Detected automatically and updated if your Wi-Fi changes.")
            net = ctk.CTkFrame(f, fg_color="transparent")
            net.grid(row=0, column=1, sticky="w", pady=(10, 0))
            self.ip_menu = ctk.CTkOptionMenu(net, values=app.ips, variable=app.v_ip, width=170,
                                             command=lambda _v: app.update_url())
            self.ip_menu.pack(side="left")
            ctk.CTkButton(net, text="⟳", width=32, command=app.refresh_ips).pack(side="left", padx=6)

            label(2, "Port", "Change only if 8080 is already used by another program.")
            self.e_port = ctk.CTkEntry(f, textvariable=app.v_port, width=90)
            self.e_port.grid(row=2, column=1, sticky="w", pady=(10, 0))

            label(4, "Connect with", "Browser = web page.  CX / WebDAV = file-manager apps on the phone.")
            seg = ctk.CTkSegmentedButton(f, values=list(MODES.values()), command=app.set_mode)
            seg.set(MODES.get(settings["mode"], MODES["both"]))
            seg.grid(row=4, column=1, sticky="w", pady=(10, 0))

            ctk.CTkLabel(f, text="Options", font=(FONT, 13, "bold")).grid(row=6, column=0, sticky="nw", pady=(16, 0))
            opts = ctk.CTkFrame(f, fg_color="transparent")
            opts.grid(row=6, column=1, sticky="w", pady=(16, 0))
            for text, var in (("Read-only (others can't upload or delete)", app.v_ro),
                              ("Show hidden files", app.v_hidden),
                              ("Send deleted files to the Recycle Bin", app.v_bin),
                              (f"Auto-discovery ({MDNS_HOST})", app.v_disc)):
                ctk.CTkSwitch(opts, text=text, variable=var, command=app.save_options).pack(anchor="w", pady=3)

            # -- Activity tab --
            self.log_box = ctk.CTkTextbox(t_log, font=("Consolas", 12))
            self.log_box.pack(fill="both", expand=True)
            self.log_box.insert("end", "".join(ln + "\n" for ln in app.log_lines))
            self.log_box.see("end")
            self.log_box.configure(state="disabled")
            bar = ctk.CTkFrame(t_log, fg_color="transparent")
            bar.pack(fill="x", pady=(6, 0))
            ctk.CTkButton(bar, text="Clear", width=80, fg_color="gray30", hover_color="gray25",
                          command=app.clear_log).pack(side="right")
            ctk.CTkButton(bar, text="Open log folder", width=120, fg_color="gray30", hover_color="gray25",
                          command=lambda: os.startfile(DATA_DIR) if IS_WIN else None).pack(side="right", padx=6)
            self.lock_running(ctrl.running)

        def lock_running(self, running):
            """Port can't change while sharing."""
            self.e_port.configure(state="disabled" if running else "normal")

        def add_log(self, lines):
            self.log_box.configure(state="normal")
            self.log_box.insert("end", "".join(ln + "\n" for ln in lines))
            self.log_box.see("end")
            self.log_box.configure(state="disabled")

        def clear(self):
            self.log_box.configure(state="normal")
            self.log_box.delete("1.0", "end")
            self.log_box.configure(state="disabled")

        def close(self):
            self.app.settings_win = None
            self.destroy()

    class App(ctk.CTk):
        def __init__(self):
            super().__init__()
            self.title(f"{APP_NAME} - {APP_TAGLINE}")
            self.geometry("620x470")
            self.minsize(560, 440)
            self.protocol("WM_DELETE_WINDOW", self.on_close)
            ico = resource("icon.ico")
            if os.path.isfile(ico):
                self.iconbitmap(ico)

            # state shared with the Settings window
            self.ips = local_ips()
            self.v_ip = tk.StringVar(value=settings["ip"] if settings["ip"] in self.ips else self.ips[0])
            self.v_port = tk.StringVar(value=str(settings["port"]))
            self.v_ro = tk.BooleanVar(value=settings["read_only"])
            self.v_hidden = tk.BooleanVar(value=settings["show_hidden"])
            self.v_bin = tk.BooleanVar(value=settings["recycle_bin"])
            self.v_disc = tk.BooleanVar(value=settings["discovery"] and Discovery.available())
            self.log_lines = []
            self.settings_win = None

            # ---- header ----
            top = ctk.CTkFrame(self, fg_color="transparent")
            top.pack(fill="x", padx=20, pady=(16, 6))
            ctk.CTkLabel(top, text=APP_NAME, font=(FONT, 22, "bold")).pack(side="left")
            ctk.CTkLabel(top, text="  リンクー", text_color=MUTED, font=(FONT, 13)).pack(side="left", pady=(6, 0))
            ctk.CTkButton(top, text="⚙  Settings", width=100, fg_color="gray25", hover_color="gray30",
                          command=self.open_settings).pack(side="right")
            self.status = ctk.CTkLabel(top, text="●  Stopped", text_color=RED, font=(FONT, 13, "bold"))
            self.status.pack(side="right", padx=14)

            # ---- folder ----
            fold = ctk.CTkFrame(self)
            fold.pack(fill="x", padx=20, pady=6)
            ctk.CTkLabel(fold, text="Folder to share", text_color=MUTED, font=(FONT, 12)).pack(anchor="w", padx=14, pady=(10, 2))
            row = ctk.CTkFrame(fold, fg_color="transparent")
            row.pack(fill="x", padx=14, pady=(0, 12))
            self.e_root = ctk.CTkEntry(row, placeholder_text="Choose a folder or a drive…", height=34)
            self.e_root.pack(side="left", fill="x", expand=True)
            if settings["root"]:
                self.e_root.insert(0, settings["root"])
            self.b_browse = ctk.CTkButton(row, text="Browse…", width=90, height=34, command=self.browse)
            self.b_browse.pack(side="left", padx=(8, 0))
            self.drives = list_drives()
            self.drive_menu = ctk.CTkOptionMenu(row, values=[d[1] for d in self.drives] or ["(none)"],
                                                width=90, height=34, command=self.pick_drive)
            self.drive_menu.set("Drive")
            self.drive_menu.pack(side="left", padx=(8, 0))

            # ---- start ----
            self.b_start = ctk.CTkButton(self, text="▶   Start sharing", height=52, font=(FONT, 17, "bold"),
                                         fg_color="#2e9d5b", hover_color="#25804a", command=self.toggle)
            self.b_start.pack(fill="x", padx=20, pady=8)

            # ---- how to connect (only meaningful while sharing) ----
            info = ctk.CTkFrame(self)
            info.pack(fill="x", padx=20, pady=6)
            line = ctk.CTkFrame(info, fg_color="transparent")
            line.pack(fill="x", padx=14, pady=(12, 0))
            self.l_url = ctk.CTkLabel(line, text="", font=(FONT, 20, "bold"), cursor="hand2")
            self.l_url.pack(side="left")
            self.l_url.bind("<Button-1>", lambda _e: self.open_url())
            self.b_copy = ctk.CTkButton(line, text="Copy", width=64, command=self.copy_url)
            self.b_copy.pack(side="right")
            self.b_open = ctk.CTkButton(line, text="Open", width=64, command=self.open_url)
            self.b_open.pack(side="right", padx=6)
            self.l_local = ctk.CTkLabel(info, text="", text_color="#5fb98a", font=(FONT, 12))
            self.l_local.pack(anchor="w", padx=14)
            self.l_dav = ctk.CTkLabel(info, text="", text_color="#e0b050", font=(FONT, 12), justify="left")
            self.l_dav.pack(anchor="w", padx=14, pady=(0, 12))

            # ---- connected device ----
            dev = ctk.CTkFrame(self, fg_color="transparent")
            dev.pack(fill="x", padx=20, pady=(4, 14))
            self.l_dev = ctk.CTkLabel(dev, text="", text_color=MUTED, font=(FONT, 13))
            self.l_dev.pack(side="left")
            self.b_kick = ctk.CTkButton(dev, text="Disconnect", width=100, fg_color="#c0392b", hover_color="#a93226",
                                        command=self.kick)

            self.update_url()
            self.after(300, self.poll)
            self.after(4000, self.watch_network)

        # ---- settings window ----
        def open_settings(self):
            if self.settings_win and self.settings_win.winfo_exists():
                self.settings_win.focus()
                self.settings_win.lift()
                return
            self.settings_win = SettingsWindow(self)
            self.after(100, self.settings_win.lift)

        # ---- folder ----
        def browse(self):
            d = filedialog.askdirectory(title="Choose a folder to share", initialdir=self.e_root.get() or None)
            if d:
                self.set_root(os.path.normpath(d))

        def pick_drive(self, label):
            self.drive_menu.set("Drive")
            for path, lab in self.drives:
                if lab == label:
                    self.set_root(path)

        def set_root(self, path):
            self.e_root.delete(0, "end")
            self.e_root.insert(0, path)
            settings.update(root=path)

        # ---- network ----
        def refresh_ips(self):
            self.apply_ips(local_ips(), manual=True)

        def apply_ips(self, ips, manual=False):
            """Called with freshly detected LAN addresses; follows network changes automatically."""
            if ips == self.ips and not manual:
                return
            self.ips = ips
            if self.settings_win and self.settings_win.winfo_exists():
                self.settings_win.ip_menu.configure(values=ips)
            if self.v_ip.get() not in ips:
                self.v_ip.set(ips[0])
                settings.update(ip=ips[0])
                if ctrl.running:
                    ctrl.log(f"Network changed - new address {self.url()}")
            self.update_url()

        def watch_network(self):
            """Every few seconds, re-detect the LAN address in the background."""
            def work():
                try:
                    ips = local_ips()
                    self.after(0, lambda: self.apply_ips(ips))
                except Exception:
                    pass
            threading.Thread(target=work, daemon=True).start()
            self.after(5000, self.watch_network)

        # ---- options ----
        def save_options(self):
            if self.v_disc.get() and not Discovery.available():
                self.v_disc.set(False)
                messagebox.showinfo(APP_NAME, "Auto-discovery needs the 'zeroconf' package:\npip install zeroconf")
            settings.update(read_only=self.v_ro.get(), show_hidden=self.v_hidden.get(),
                            recycle_bin=self.v_bin.get(), discovery=self.v_disc.get())
            self.update_url()

        def set_mode(self, label):
            settings.update(mode=next(k for k, v in MODES.items() if v == label))  # applies immediately
            self.update_url()

        # ---- address ----
        def port(self):
            return self.v_port.get().strip()

        def url(self):
            return f"http://{self.v_ip.get()}:{self.port()}"

        def main_url(self):
            return self.url()

        def update_url(self):
            mode, ip, port, running = settings["mode"], self.v_ip.get(), self.port(), ctrl.running
            if running:
                self.l_url.configure(text=self.url(), text_color=BLUE)
            else:
                self.l_url.configure(text="Not sharing yet", text_color="gray45")
            for b in (self.b_copy, self.b_open):
                b.configure(state="normal" if running else "disabled")
            if mode == "webdav":
                self.b_open.configure(state="disabled")
            use_disc = running and settings["discovery"] and Discovery.available()
            if use_disc:
                disc.update(ip, port, mode)
            else:
                disc.stop()
            self.l_local.configure(text=f"or  http://{MDNS_HOST}:{port}" if use_disc and mode != "webdav" else "")
            if not running:
                dav = "Choose a folder, then press Start. Phones and PCs on the same Wi-Fi can connect."
            elif mode == "web":
                dav = "Open this address in a browser on the other device."
            else:
                dav = (("Browser: open the address above.\n" if mode == "both" else "") +
                       f"CX File Explorer → Network → New location → Remote → WebDAV\n"
                       f"Host {ip}  ·  Port {port}  ·  http  ·  User linkuu  ·  Password linkuu (anything works)")
            self.l_dav.configure(text=dav, text_color="#e0b050" if running else MUTED)

        def copy_url(self):
            if ctrl.running:
                self.clipboard_clear()
                self.clipboard_append(self.url())
                self.status.configure(text="●  Copied!")
                self.after(1500, self.set_status)

        def open_url(self):
            if ctrl.running and settings["mode"] != "webdav":
                webbrowser.open(self.url())

        def set_status(self):
            self.status.configure(text="●  Sharing" if ctrl.running else "●  Stopped",
                                  text_color=GREEN if ctrl.running else RED)

        # ---- start / stop ----
        def toggle(self):
            if ctrl.running:
                ctrl.stop()
            else:
                root = self.e_root.get().strip().strip('"')
                if not root or not os.path.isdir(root):
                    messagebox.showerror(APP_NAME, "Please choose an existing folder or drive to share.")
                    return
                try:
                    port = int(self.port())
                    assert 1 <= port <= 65535
                except (ValueError, AssertionError):
                    messagebox.showerror(APP_NAME, "Port must be a number between 1 and 65535 (see ⚙ Settings).")
                    return
                settings.update(root=root, port=port, ip=self.v_ip.get())
                try:
                    ctrl.start(root, port)
                except OSError as e:
                    messagebox.showerror(APP_NAME, f"Could not start on port {port}:\n{e}\n\n"
                                                   "Choose another port in ⚙ Settings (e.g. 8081).")
                    return
            running = ctrl.running
            self.b_start.configure(text="■   Stop sharing" if running else "▶   Start sharing",
                                   fg_color="#c0392b" if running else "#2e9d5b",
                                   hover_color="#a93226" if running else "#25804a")
            for w in (self.e_root, self.b_browse, self.drive_menu):
                w.configure(state="disabled" if running else "normal")
            if self.settings_win and self.settings_win.winfo_exists():
                self.settings_win.lock_running(running)
            self.set_status()
            self.update_url()

        def kick(self):
            ctrl.kick()

        # ---- periodic refresh ----
        def poll(self):
            dev = ctrl.connected() if ctrl.running else None
            if dev:
                self.l_dev.configure(text=f"🟢  Connected:  {dev[0]}", text_color=GREEN)
                if not self.b_kick.winfo_ismapped():
                    self.b_kick.pack(side="right")
            else:
                self.l_dev.configure(text="Waiting for a device to connect…" if ctrl.running else "", text_color=MUTED)
                if self.b_kick.winfo_ismapped():
                    self.b_kick.pack_forget()
            lines = []
            while not ctrl.logq.empty():
                lines.append(ctrl.logq.get_nowait())
            if lines:
                self.log_lines = (self.log_lines + lines)[-1000:]
                if self.settings_win and self.settings_win.winfo_exists():
                    self.settings_win.add_log(lines)
                try:
                    with open(os.path.join(DATA_DIR, "activity.log"), "a", encoding="utf-8") as f:
                        day = time.strftime("%Y-%m-%d ")
                        f.write("".join(day + ln + "\n" for ln in lines))
                except OSError:
                    pass
            self.after(500, self.poll)

        def clear_log(self):
            self.log_lines = []
            if self.settings_win and self.settings_win.winfo_exists():
                self.settings_win.clear()

        def on_close(self):
            disc.stop(wait=True)  # say goodbye on the network so devices forget us
            if ctrl.running:
                ctrl.stop()
            self.destroy()

    App().mainloop()


if __name__ == "__main__":
    os.makedirs(DATA_DIR, exist_ok=True)
    run_gui()
