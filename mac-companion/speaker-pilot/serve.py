"""Local ThinkSmart M4 profile service. Loopback only; uses the existing pilot."""
import hmac
import importlib.util
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import re
import sys
import numpy as np

ROOT = Path.home() / "Library/Application Support/ThinkSmart/SpeakerPilot"
PORT = 18693
MIN = 38400
MAX = 96000
STYLES = {"brief", "gentle", "steps"}


def load_pilot():
    spec = importlib.util.spec_from_file_location("speaker_pilot", ROOT / "speaker_pilot.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read_style(member, root=ROOT):
    p = root / "styles.json"
    try:
        if p.is_symlink() or not p.is_file() or p.stat().st_size > 8192:
            return None
        d = json.loads(p.read_text(encoding="utf-8"))
        s = d.get(member) if isinstance(d, dict) else None
        return s if isinstance(s, str) and s in STYLES else None
    except (OSError, ValueError):
        return None


def make_handler(pilot, extractor, token, style=read_style):
    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(0.45)

        def log_message(self, *args):
            pass

        def _json(self, status, result):
            data = json.dumps(result, separators=(",", ":")).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _authorized(self):
            expected = "Bearer " + token
            auth = self.headers.get("Authorization", "")
            try:
                ok = hmac.compare_digest(auth.encode("ascii"), expected.encode("ascii"))
            except UnicodeError:
                ok = False
            if not ok:
                self._json(401, {"ok": False})
            return ok

        def _profiles(self):
            try:
                return pilot.read_profiles()
            except (ValueError, OSError, KeyError, TypeError, AttributeError):
                return {}

        def do_GET(self):
            if not self._authorized():
                return
            if self.path != "/health":
                self._json(404, {"ok": False})
                return
            self._json(200, {"ok": True, "enrolled": bool(self._profiles())})

        def do_POST(self):
            if not self._authorized():
                return
            if self.path != "/identify":
                self._json(404, {"ok": False})
                return
            profiles = self._profiles()
            if not profiles:
                self._json(200, {"match": False})
                return
            lengths = self.headers.get_all("Content-Length") or []
            raw = lengths[0] if len(lengths) == 1 else ""
            if (self.headers.get("Transfer-Encoding") or self.headers.get("Content-Type") != "application/octet-stream"
                    or not re.fullmatch(r"[0-9]{1,6}", raw)):
                self._json(400, {"ok": False})
                return
            size = int(raw)
            if not MIN <= size <= MAX or size % 2:
                self._json(413, {"ok": False})
                return
            try:
                pcm = self.rfile.read(size)
                if len(pcm) != size:
                    self._json(400, {"ok": False})
                    return
                floats = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
                blocks = floats[:(len(floats)//320)*320].reshape(-1, 320)
                rms = np.sqrt(np.mean(blocks * blocks, axis=1))
                if np.count_nonzero(rms >= max(.003, float(np.max(rms)) * .06)) < 50:
                    self._json(200, {"match": False})
                    return
                result = pilot.identify(pilot.embed(extractor, floats), profiles, pilot.THRESHOLD, pilot.MARGIN)
                member = result["member"]
                self._json(200, {"match": bool(member), "style": style(member) if member else None})
            except (ValueError, RuntimeError, OSError):
                self.close_connection = True

    return Handler


def main():
    if len(sys.argv) != 1:
        raise SystemExit("No arguments expected")
    token = (ROOT / "bridge-token").read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[0-9a-f]{64}", token):
        raise SystemExit("Invalid bridge token")
    pilot = load_pilot()
    extractor, _ = pilot.model()
    with HTTPServer(("127.0.0.1", PORT), make_handler(pilot, extractor, token)) as server:
        server.serve_forever(poll_interval=0.5)


if __name__ == "__main__":
    main()
