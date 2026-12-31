"""One rclone child per service. All RPCs stay on a private Unix socket."""

import base64
import http.client
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import tempfile
import threading
import time
from urllib.parse import quote, urlencode


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


class RcloneSession:
    def __init__(self, base, root, timeout):
        self.base, self.root, self.timeout = base, root, timeout
        self.lock = threading.Lock()
        self.proc = self.directory = None
        self.closed = False

    def _stop(self):
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait()
            self.proc = None
        if self.directory is not None:
            self.directory.cleanup()
            self.directory = None

    def close(self):
        with self.lock:
            self.closed = True
            self._stop()

    def start(self):
        with self.lock:
            if self.closed:
                raise OSError("rclone session stopped")
            if self.proc is not None and self.proc.poll() is None:
                return
            self._stop()
            # Keep the socket path short on macOS. TemporaryDirectory uses mode 0700.
            self.directory = tempfile.TemporaryDirectory(prefix="optchat-", dir="/tmp")
            self.path = str(Path(self.directory.name) / "rc")
            password = secrets.token_urlsafe(32)
            self.auth = "Basic " + base64.b64encode(f"optchat:{password}".encode()).decode()
            env = {k: v for k, v in os.environ.items()
                   if not k.startswith(("RCLONE_RC_", "LISTEN_")) and k != "RCLONE_RC"}
            env.update(RCLONE_RC_USER="optchat", RCLONE_RC_PASS=password)
            cmd = self.base + ["rcd", "--rc-addr", "unix://" + self.path, "--rc-serve",
                               "--rc-serve-no-modtime", "--ignore-times", "--log-level", "ERROR"]
            try:
                self.proc = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL,
                                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                deadline = time.monotonic() + min(self.timeout, 5)
                while self.proc.poll() is None and time.monotonic() < deadline:
                    try:
                        self._post("rc/noop", {})
                        return
                    except (FileNotFoundError, ConnectionRefusedError):
                        time.sleep(.025)
                raise OSError("Cannot start rclone on a private socket")
            except BaseException:
                self._stop()
                raise

    def _request(self, method, path, data=None, content_type=None, *, missing_ok=False):
        conn = UnixConnection(self.path, self.timeout)
        headers = {"Authorization": self.auth}
        if content_type:
            headers["Content-Type"] = content_type
        try:
            conn.request(method, path, data, headers)
            response = conn.getresponse()
            raw = response.read()
            if response.status == 404 and missing_ok:
                return None
            if response.status != 200:
                # rclone may echo input data and private paths in error bodies.
                raise OSError(f"rclone {method} failed (HTTP {response.status})")
            return raw
        except http.client.HTTPException as exc:
            raise OSError("Incomplete rclone response") from exc
        finally:
            conn.close()

    def _post(self, endpoint, params, *, missing_ok=False):
        raw = self._request("POST", "/" + endpoint, json.dumps(params).encode(),
                            "application/json", missing_ok=missing_ok)
        return json.loads(raw) if raw is not None else None

    def listing(self, rel, *, dirs):
        opt = {"noModTime": True, "noMimeType": True, "dirsOnly" if dirs else "filesOnly": True}
        result = self._post("operations/list", {"fs": self.root, "remote": rel, "opt": opt}, missing_ok=True)
        if result is None:
            return []
        return sorted(item["Name"] for item in result["list"] if item["IsDir"] == dirs)

    def read(self, rel):
        # The streaming endpoint also handles batches larger than getfile's 2 MiB limit.
        path = "/[" + quote(self.root, safe="/:") + "]/" + quote(rel)
        return self._request("GET", path, missing_ok=True)

    def delete(self, rel):
        self._post("operations/deletefile", {"fs": self.root, "remote": rel}, missing_ok=True)

    def write(self, rel, data):
        # Publish only complete uploads. --ignore-times forces same-size updates.
        parent, _, name = rel.rpartition("/")
        tmp = name + "." + secrets.token_hex(12) + ".tmp"
        boundary = secrets.token_hex(24)
        header = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{tmp}"\r\n'
                  'Content-Type: application/octet-stream\r\n\r\n').encode()
        body = header + data + f"\r\n--{boundary}--\r\n".encode()
        path = "/operations/uploadfile?" + urlencode({"fs": self.root, "remote": parent})
        self._request("POST", path, body, "multipart/form-data; boundary=" + boundary)
        self._post("operations/movefile", {"srcFs": self.root, "dstFs": self.root,
                                          "srcRemote": f"{parent}/{tmp}" if parent else tmp,
                                          "dstRemote": rel})
