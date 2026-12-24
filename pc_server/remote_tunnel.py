"""
Phase 1 WAN access for the BT Mouse companion.

Runs a cloudflared *quick tunnel* (no account, no domain) in front of the local
WebSocket server, and publishes the tunnel's current public URL — signed — to the
Cloudflare rendezvous Worker. The phone resolves that record to learn the wss URL,
so a tunnel restart (which hands out a fresh trycloudflare.com address) no longer
means re-scanning a QR.

Design notes
------------
* Identity is an Ed25519 key kept in ``remote.json`` next to ``pairing.json``.
  Its public half goes in the QR; its private half signs each published record.
  The record id is also persisted, so the QR stays valid across restarts — only
  the URL *inside* the signed record changes.
* No third-party HTTP client: the record is a <2 KB JSON PUT over urllib.
* Only PyNaCl is new; everything else is stdlib.
"""

import base64
import ctypes
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from email.utils import parsedate_to_datetime
from pathlib import Path

try:
    from nacl import signing
    HAS_NACL = True
except Exception:  # pragma: no cover - import guard
    HAS_NACL = False

# Record freshness the phone also enforces; we re-publish well inside this.
RECORD_REFRESH_SECONDS = 240
PUBLISH_RETRY_MIN_SECONDS = 5
PUBLISH_RETRY_MAX_SECONDS = 60
# "quic" is what cloudflared picks for quick tunnels; "http2" goes over TCP for networks that block UDP.
PROTOCOLS = ("quic", "http2")
CONNECT_TIMEOUT_SECONDS = 30
SETTLE_SECONDS = 10
# A new name can take a minute to show up in this network's DNS. The phone is usually on another
# network, so after this long the address is published even though this PC can't check it.
UNRESOLVED_GRACE_SECONDS = 20
HEALTH_CHECK_SECONDS = 60
HEALTH_RETRY_SECONDS = 10
HEALTH_FAILURES_BEFORE_RESTART = 4
RESTART_BACKOFF_MAX_SECONDS = 60
# The supervisor ticks every second; a longer gap means the PC was asleep.
WAKE_GAP_SECONDS = 30
CLOCK_TOLERANCE_SECONDS = 60
# Cloudflare rejects urllib's default "Python-urllib/x.y" agent with error 1010
# before the request reaches the Worker, so always identify ourselves.
USER_AGENT = "BTMouse-Companion"
_TUNNEL_URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com", re.IGNORECASE)
_REGISTERED_RE = re.compile(r"Registered tunnel connection|Connection \S+ registered", re.IGNORECASE)


def _config_dir():
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "BTMouse"
    return Path.home() / ".config" / "bt-mouse"


REMOTE_CONFIG_PATH = _config_dir() / "remote.json"


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def plugged_in():
    """True on mains power (or a PC without a battery); None when Windows can't say."""
    if os.name != "nt":
        return None
    status = (ctypes.c_ubyte * 12)()  # SYSTEM_POWER_STATUS; the first byte is ACLineStatus
    if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status)):
        return None
    return {0: False, 1: True}.get(status[0])


def hold_awake(on):
    """Keep Windows from sleeping when idle, for as long as the calling thread lives. The screen
    still turns off, and closing the lid or choosing Sleep still works."""
    if os.name == "nt":
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(
            ctypes.c_uint(ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0)))


def find_cloudflared():
    """Locate cloudflared: PATH, then the known winget/MSI install dir, then bundled."""
    found = shutil.which("cloudflared")
    if found:
        return found
    candidates = [
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "cloudflared" / "cloudflared.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "cloudflared" / "cloudflared.exe",
    ]
    # When frozen by PyInstaller, a bundled copy sits next to the executable payload.
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.insert(0, Path(meipass) / "cloudflared.exe")
    for c in candidates:
        try:
            if c.is_file():
                return str(c)
        except OSError:
            continue
    return None


class RemoteIdentity:
    """Stable Ed25519 signing identity + record id + saved Worker URL."""

    def __init__(self):
        self._signing_key = None
        self.record_id = ""
        self.worker_url = ""
        self.tunnel_enabled = False
        self._load_or_create()

    def _load_or_create(self):
        data = {}
        try:
            data = json.loads(REMOTE_CONFIG_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            data = {}

        seed_b64 = str(data.get("seed", "")).strip()
        self.record_id = str(data.get("record_id", "")).strip()
        self.worker_url = str(data.get("worker_url", "")).strip()
        self.tunnel_enabled = bool(data.get("tunnel_enabled", False))

        changed = False
        if HAS_NACL:
            seed = None
            if seed_b64:
                try:
                    seed = base64.b64decode(seed_b64)
                    if len(seed) != 32:
                        seed = None
                except Exception:
                    seed = None
            if seed is None:
                self._signing_key = signing.SigningKey.generate()
                seed_b64 = _b64(bytes(self._signing_key))
                changed = True
            else:
                self._signing_key = signing.SigningKey(seed)

        if not re.fullmatch(r"[a-f0-9]{32}", self.record_id or ""):
            self.record_id = os.urandom(16).hex()
            changed = True

        if changed:
            self._save(seed_b64)

    def _save(self, seed_b64):
        try:
            REMOTE_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = REMOTE_CONFIG_PATH.with_suffix(".tmp")
            tmp.write_text(
                json.dumps({
                    "seed": seed_b64,
                    "record_id": self.record_id,
                    "worker_url": self.worker_url,
                    "tunnel_enabled": self.tunnel_enabled,
                }),
                encoding="utf-8",
            )
            if os.name != "nt":
                os.chmod(tmp, 0o600)
            os.replace(tmp, REMOTE_CONFIG_PATH)
        except OSError as e:
            print(f"[!] Could not persist remote identity: {e}")

    def _seed_b64(self) -> str:
        return _b64(bytes(self._signing_key)) if self._signing_key else ""

    def set_worker_url(self, url: str):
        self.worker_url = (url or "").strip().rstrip("/")
        self._save(self._seed_b64())

    def set_tunnel_enabled(self, enabled: bool):
        """Remembered so internet access comes back after a reboot or an update."""
        self.tunnel_enabled = bool(enabled)
        self._save(self._seed_b64())

    @property
    def public_b64(self) -> str:
        if not self._signing_key:
            return ""
        return _b64(bytes(self._signing_key.verify_key))

    def sign_b64(self, message: bytes) -> str:
        if not self._signing_key:
            return ""
        return _b64(self._signing_key.sign(message).signature)

    @property
    def available(self) -> bool:
        return HAS_NACL and self._signing_key is not None and bool(self.worker_url)

    def phone_info(self, tunnel_url=None) -> dict:
        """What a connected phone needs to come back over the internet later. The server only
        sends it inside an encrypted session, so a phone paired before internet access was set
        up learns it too, and has the address even when the Worker can't be asked."""
        info = {"type": "internet_info", "on": self.tunnel_enabled, "url": tunnel_url or ""}
        if self.worker_url and self.public_b64:
            info["rv"] = {"worker": self.worker_url, "id": self.record_id, "pub": self.public_b64}
        return info


class TunnelPublisher:
    """
    Runs cloudflared, checks that the public address really reaches this PC, and keeps the
    signed record on the Worker fresh. One supervisor thread does all of it, so a tunnel that
    is dead but still running (typical after sleep or a network change) is noticed and
    replaced, and a dead address is never published as a fresh one. All callbacks fire from
    that thread; the GUI wraps them onto the Qt thread.
    """

    def __init__(self, identity: RemoteIdentity, ws_port: int, hostname: str,
                 on_status=None, on_url=None):
        self.identity = identity
        self.ws_port = ws_port
        self.hostname = hostname
        self.on_status = on_status or (lambda msg: None)
        self.on_url = on_url or (lambda url: None)

        self._proc = None
        self._thread = None
        self._running = False
        self._current_url = None
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._awake = False
        # Seconds to add to this PC's clock to match the Worker's (see _note_server_date).
        self._clock_offset = 0.0

    @property
    def current_url(self):
        """The public address, only while it is known to reach this PC."""
        with self._lock:
            return self._current_url

    @property
    def running(self):
        return self._running

    def _set_url(self, url):
        with self._lock:
            if url == self._current_url:
                return
            self._current_url = url
        self.on_url(url)

    def start(self):
        """Returns False (after saying why) when the tunnel can't be started at all."""
        if self._running:
            return True
        if not HAS_NACL:
            self.on_status("Internet access can't start: this copy of Lanyard is missing its signing library. Reinstall it.")
            return False
        exe = find_cloudflared()
        if not exe:
            self.on_status("Internet access needs Cloudflare's free tunnel program. In a terminal run "
                           "\"winget install Cloudflare.cloudflared\", then turn this on again.")
            return False
        self._running = True
        self._awake = False  # the hold belongs to the supervisor thread and ends with it
        self._wake.clear()
        self._thread = threading.Thread(target=self._run, args=(exe,), name="TunnelSupervisor", daemon=True)
        self._thread.start()
        return True

    def stop(self):
        self._running = False
        self._wake.set()
        self._kill()
        self._set_url(None)
        self.on_status("Internet access off")

    def _kill(self):
        proc, self._proc = self._proc, None
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass

    # --- supervisor ----------------------------------------------------------------
    def _run(self, exe):
        backoff = 2
        protocol = PROTOCOLS[0]
        while self._running:
            self._report("Step 1 of 3: starting the tunnel…")
            try:
                tunnel = _Tunnel(self._spawn(exe, protocol))
            except Exception as e:
                self._report(f"The tunnel program could not start: {e}")
                if not self._pause(backoff):
                    return
                backoff = min(backoff * 2, RESTART_BACKOFF_MAX_SECONDS)
                continue
            self._proc = tunnel.proc
            if not self._running:  # stop() ran while we were starting it
                self._kill()
                return
            try:
                outcome, was_live = self._supervise(tunnel)
            except Exception as e:  # never leave a tunnel running with nobody watching it
                outcome, was_live = f"error: {e}", False
            self._kill()
            self._set_url(None)
            if not self._running:
                return
            if was_live:
                backoff = 2
            if outcome == "blocked":
                # Quick tunnels use QUIC (UDP 7844) only and never fall back by themselves.
                protocol = PROTOCOLS[(PROTOCOLS.index(protocol) + 1) % len(PROTOCOLS)]
                self._report("This network blocks the tunnel (port 7844). Trying another way…")
            elif outcome == "dead":
                self._report("The tunnel stopped working. Getting a new address…")
            else:
                self._report(f"The tunnel closed{': ' + tunnel.error if tunnel.error else ''}. Trying again in {backoff} s…")
            if not self._pause(backoff):
                return
            # Each start asks Cloudflare for a new tunnel; hammering that gets this PC refused.
            backoff = min(backoff * 2, RESTART_BACKOFF_MAX_SECONDS)

    def _spawn(self, exe, protocol):
        return subprocess.Popen(
            [exe, "tunnel", "--no-autoupdate", "--protocol", protocol,
             "--url", f"http://127.0.0.1:{self.ws_port}",
             "--loglevel", "info"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    def _supervise(self, tunnel):
        """Watch one cloudflared until it must be replaced. Returns (why, it had worked)."""
        started = last_tick = time.time()
        live = False
        blind = False  # published although this PC can't look the name up
        bad_checks = 0
        checked = False  # the last check passed, and the PC hasn't slept since
        next_check = None
        connected_at = 0.0
        next_publish = 0.0
        retry_delay = PUBLISH_RETRY_MIN_SECONDS
        while self._running:
            if tunnel.exited():
                return "exited", live
            if tunnel.forgotten:
                return "dead", live
            now = time.time()
            if abs(now - last_tick) > WAKE_GAP_SECONDS:
                # The PC slept (or its clock was changed). The tunnel may be gone and the
                # record is old: check now instead of at the next regular time.
                if blind:
                    return "dead", live  # no way to check it, so get a new one
                started = now
                next_check = now + 5 if next_check is not None else None
                next_publish = 0.0
                bad_checks = 0
                checked = False
            last_tick = now
            self._stay_reachable()

            if next_check is None:
                if tunnel.url and tunnel.registered:
                    # Asking for the name before it exists makes the network remember
                    # "no such name" for a minute or more, so give it a moment.
                    connected_at = now
                    next_check = now + SETTLE_SECONDS
                    self._report("Step 2 of 3: checking that the tunnel reaches this PC…")
                elif now - started > CONNECT_TIMEOUT_SECONDS:
                    # No URL: the request for a tunnel failed. URL but no connection: blocked.
                    return ("blocked" if tunnel.url else "exited"), live
            elif now >= next_check:
                state = self._probe(tunnel.url)
                next_check = time.time() + (HEALTH_CHECK_SECONDS if state == "ok" else HEALTH_RETRY_SECONDS)
                checked = state == "ok"
                if checked:
                    bad_checks = 0
                    blind = False
                    if not live or self.current_url is None:
                        live = True
                        self._set_url(tunnel.url)
                        next_publish = 0.0
                elif state == "unresolved" and (blind or not live):
                    if time.time() - connected_at >= UNRESOLVED_GRACE_SECONDS:
                        live = blind = checked = True
                        self._set_url(tunnel.url)
                elif state == "offline":
                    # Nothing to repair on our side; cloudflared reconnects when the network is back.
                    self._set_url(None)
                    self._report("This PC has no internet connection right now. Waiting for it to come back…")
                else:
                    bad_checks += 1
                    if bad_checks >= HEALTH_FAILURES_BEFORE_RESTART:
                        return "dead", live
                    self._report("The tunnel isn't answering yet. Checking again…")

            url = self.current_url
            if url and checked and time.time() >= next_publish:
                if not self.identity.worker_url:
                    self._report("On, without a lookup address. Your phone learns this PC's address when it "
                                 "connects on the same Wi-Fi, and has to do so again after this PC restarts.")
                    next_publish = time.time() + RECORD_REFRESH_SECONDS
                elif self._publish(url):
                    retry_delay = PUBLISH_RETRY_MIN_SECONDS
                    next_publish = time.time() + RECORD_REFRESH_SECONDS
                else:
                    # A flaky network (one timed-out handshake) must not leave the phone
                    # without an address for a whole refresh period: retry soon, backing off.
                    next_publish = time.time() + retry_delay
                    retry_delay = min(retry_delay * 2, PUBLISH_RETRY_MAX_SECONDS)
            self._wake.wait(1.0)
        return "stopped", live

    def _stay_reachable(self):
        """An idle laptop sleeps within minutes, and a sleeping PC is off the network. While
        internet access is on and the PC is plugged in, don't let it idle to sleep."""
        want = plugged_in() is True
        if want != self._awake:
            self._awake = want
            hold_awake(want)

    def _pause(self, seconds):
        self._wake.wait(seconds)
        return self._running

    def _report(self, message):
        if self._running:
            self.on_status(message)

    # --- checks --------------------------------------------------------------------
    def _probe(self, url):
        """Ask for the public address from outside: "ok", "dead", "unresolved" (this network's DNS
        doesn't know the name) or "offline" (this PC has no internet)."""
        req = urllib.request.Request(url.replace("wss://", "https://", 1),
                                     headers={"user-agent": USER_AGENT, "cache-control": "no-store"})
        try:
            with urllib.request.urlopen(req, timeout=10):
                return "ok"
        except urllib.error.HTTPError as e:
            # Our WebSocket server answers a plain request with 426. Cloudflare's own errors
            # (530: no such tunnel, 502: this PC's server is down) are all 5xx.
            return "dead" if e.code >= 500 else "ok"
        except Exception as e:
            if not self._online():
                return "offline"
            return "unresolved" if isinstance(getattr(e, "reason", e), socket.gaierror) else "dead"

    def _online(self):
        worker = urllib.parse.urlsplit(self.identity.worker_url)
        try:
            with socket.create_connection((worker.hostname or "api.trycloudflare.com", worker.port or 443), timeout=5):
                return True
        except OSError:
            return False

    def _note_server_date(self, headers):
        """Learn how far off this PC's clock is. True when the last record's time was wrong.

        The phone refuses records older than ten minutes, so a PC whose clock runs behind
        would look permanently offline."""
        try:
            server = parsedate_to_datetime(headers["Date"]).timestamp()
        except Exception:
            return False
        offset = server - time.time()
        if abs(offset) < CLOCK_TOLERANCE_SECONDS:
            offset = 0.0
        wrong = abs(offset - self._clock_offset) >= CLOCK_TOLERANCE_SECONDS
        self._clock_offset = offset
        return wrong

    def _publish(self, url):
        ok, clock_was_wrong = self._put_record(url)
        if ok and clock_was_wrong:
            ok, _ = self._put_record(url)
        if ok:
            self._report("Internet access on. Your phone can reach this PC from anywhere. " + (
                "This PC stays awake while it's plugged in; with the lid closed it can't be reached." if self._awake else
                "On battery this PC goes to sleep when idle and can't be reached then. Plug it in to keep it reachable."))
        return ok

    def _put_record(self, url):
        """Returns (stored, the record carried a wrong time)."""
        record = json.dumps(
            {"v": 1, "url": url, "ts": int(time.time() + self._clock_offset), "host": self.hostname},
            separators=(",", ":"),
        )
        body = json.dumps(
            {"data": record, "sig": self.identity.sign_b64(record.encode("utf-8")),
             "pub": self.identity.public_b64}
        ).encode("utf-8")
        endpoint = f"{self.identity.worker_url}/r/{self.identity.record_id}"
        req = urllib.request.Request(endpoint, data=body, method="PUT",
                                     headers={"content-type": "application/json",
                                              "user-agent": USER_AGENT})
        failed = "Step 3 of 3 failed: the tunnel works, but its address could not be saved to your Worker"
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                if resp.status == 200:
                    return True, self._note_server_date(resp.headers)
                self._report(f"{failed} (HTTP {resp.status}). Retrying…")
        except urllib.error.HTTPError as e:
            try:
                detail = e.read(200).decode("utf-8", "replace").strip()
            except Exception:
                detail = ""
            if e.code == 404:
                detail = "no Lanyard Worker at that address; check the Worker URL"
            self._report(f"{failed} (HTTP {e.code}{': ' + detail if detail else ''}). Retrying…")
        except Exception as e:
            self._report(f"{failed} ({e}). Retrying…")
        return False, False


class _Tunnel:
    """One cloudflared process and what its log has said so far."""

    def __init__(self, proc):
        self.proc = proc
        self.url = None
        self.registered = False
        self.forgotten = False  # Cloudflare deleted this tunnel; cloudflared would retry forever
        self.error = ""
        self._reader = threading.Thread(target=self._read, name="TunnelLog", daemon=True)
        self._reader.start()

    def _read(self):
        try:
            for line in self.proc.stdout:
                self.feed(line)
        except Exception:
            pass

    def feed(self, line):
        # An error line can name api.trycloudflare.com, which is not our address.
        m = _TUNNEL_URL_RE.search(line)
        if m and self.url is None and "//api." not in m.group(0).lower():
            self.url = m.group(0).replace("https://", "wss://", 1)
        if _REGISTERED_RE.search(line):
            self.registered = True
        elif "tunnel not found" in line.lower():
            self.forgotten = True
        elif " ERR " in line or "failed to" in line.lower():
            self.error = re.sub(r"^\S+Z (ERR|INF|WRN) ", "", line.strip())[:160]

    def exited(self):
        return self.proc.poll() is not None
