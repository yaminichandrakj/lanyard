"""Internet access: the tunnel supervisor, the published record, and what the server tells phones."""
import base64
import json
import socket
import tempfile
import unittest
import urllib.error
from email.utils import formatdate
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import remote_tunnel as rt
import server
from test_group import ServerGroupModeTests

URL = "wss://a-b-c.trycloudflare.com"


class FakeProc:
    def __init__(self, lines=()):
        self.stdout = iter(lines)
        self.code = None

    def poll(self):
        return self.code

    def terminate(self):
        self.code = 1


@unittest.skipUnless(rt.HAS_NACL, "PyNaCl not installed")
class SupervisorTests(unittest.TestCase):
    """Runs the real supervisor against a fake clock: each one-second wait is instant."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._patch(rt, "REMOTE_CONFIG_PATH", Path(self._tmp.name) / "remote.json")
        # Nothing here may ever start a real tunnel.
        self._patch(rt.subprocess, "Popen", Mock(side_effect=AssertionError("started a real tunnel")))
        self.now = 1_000_000.0
        self._patch(rt.time, "time", lambda: self.now)
        ident = rt.RemoteIdentity()
        ident.set_worker_url("https://x.workers.dev")
        self.status = []
        self.pub = rt.TunnelPublisher(ident, 53531, "PC", on_status=self.status.append)
        self.pub._running = True
        self.at = {}  # second -> something that happens then
        self.start = self.now
        self.pub._wake = Mock()
        self.pub._wake.wait = self._tick
        self.power = True
        self.awake = []
        self._patch(rt, "plugged_in", lambda: self.power)
        self._patch(rt, "hold_awake", self.awake.append)
        self.published = []
        self.pub._publish = lambda url: self.published.append((self.now - self.start, url)) or True

    def _patch(self, target, name, value):
        p = patch.object(target, name, value)
        p.start()
        self.addCleanup(p.stop)

    def _tick(self, seconds):
        self.now += seconds
        due = [t for t in self.at if self.now - self.start >= t]
        for t in due:
            self.at.pop(t)()
        if self.now - self.start > 5000:
            self.pub._running = False

    def tunnel(self, url=URL, registered=True):
        t = rt._Tunnel(FakeProc())
        t.url, t.registered = url, registered
        return t

    def test_a_tunnel_that_died_but_still_runs_is_replaced(self):
        # After sleep Cloudflare forgets a quick tunnel; cloudflared keeps running and retrying.
        state = ["ok"]
        self.pub._probe = lambda url: state[0]
        self.at[100] = lambda: state.__setitem__(0, "dead")
        tunnel = self.tunnel()
        self.assertEqual(self.pub._supervise(tunnel), ("dead", True))
        self.assertFalse(tunnel.exited())
        self.assertLess(self.now - self.start, 240)

    def test_cloudflare_forgetting_the_tunnel_is_acted_on_at_once(self):
        # Real cloudflared output after 20 minutes of sleep; the process never exits.
        self.pub._probe = lambda url: "ok"
        tunnel = self.tunnel()
        self.at[100] = lambda: tunnel.feed('2026-01-01T00:00:00Z ERR Register tunnel error from server side '
                                           'error="Unauthorized: Tunnel not found" connIndex=0')
        self.assertEqual(self.pub._supervise(tunnel), ("dead", True))
        self.assertLess(self.now - self.start, 105)

    def test_a_dead_address_is_not_published_as_fresh(self):
        self.pub._probe = lambda url: "dead"
        self.assertEqual(self.pub._supervise(self.tunnel())[0], "dead")
        self.assertEqual(self.published, [])

    def test_nothing_is_published_before_the_tunnel_is_connected(self):
        self.pub._probe = lambda url: "ok"
        tunnel = self.tunnel(registered=False)
        self.at[20] = lambda: setattr(tunnel, "registered", True)
        self.at[600] = lambda: setattr(self.pub, "_running", False)
        self.pub._supervise(tunnel)
        self.assertGreaterEqual(self.published[0][0], 20)
        # And then again well inside the ten minutes the phone accepts.
        gaps = [b[0] - a[0] for a, b in zip(self.published, self.published[1:])]
        self.assertTrue(gaps and max(gaps) < 300, gaps)

    def test_waking_from_sleep_checks_before_publishing(self):
        calls = []
        self.pub._probe = lambda url: calls.append(self.now) or "ok"

        def sleep_an_hour():
            self.now += 3600
            self.woke = self.now
        self.at[100] = sleep_an_hour
        self.at[3600 + 130] = lambda: setattr(self.pub, "_running", False)
        self.pub._supervise(self.tunnel())
        check = min(c for c in calls if c >= self.woke)
        publish = min(t + self.start for t, _ in self.published if t + self.start >= self.woke)
        self.assertLess(check - self.woke, 10)
        self.assertGreaterEqual(publish, check)
        self.assertLess(publish - self.woke, 15)

    def test_being_offline_keeps_the_tunnel(self):
        state = ["ok"]
        self.pub._probe = lambda url: state[0]
        self.at[100] = lambda: state.__setitem__(0, "offline")
        self.at[1000] = lambda: state.__setitem__(0, "ok")
        self.at[1200] = lambda: setattr(self.pub, "_running", False)
        self.assertEqual(self.pub._supervise(self.tunnel()), ("stopped", True))
        self.assertTrue(any("no internet" in s for s in self.status))
        self.assertFalse([t for t, _ in self.published if 200 < t < 1000])
        self.assertTrue([t for t, _ in self.published if t >= 1000])

    def test_a_name_this_network_cannot_look_up_is_still_published(self):
        self.pub._probe = lambda url: "unresolved"
        self.at[400] = lambda: setattr(self.pub, "_running", False)
        self.assertEqual(self.pub._supervise(self.tunnel()), ("stopped", True))
        self.assertGreaterEqual(self.published[0][0], rt.UNRESOLVED_GRACE_SECONDS)
        self.assertLess(self.published[0][0], 60)

    def test_a_plugged_in_pc_does_not_idle_to_sleep(self):
        self.pub._probe = lambda url: "ok"
        self.at[100] = lambda: setattr(self, "power", False)
        self.at[200] = lambda: setattr(self.pub, "_running", False)
        self.pub._supervise(self.tunnel())
        self.assertEqual(self.awake, [True, False])

    def test_a_network_that_blocks_quic_gets_http2(self):
        protocols = []

        def spawn(exe, protocol):
            protocols.append(protocol)
            if len(protocols) == 2:
                self.pub._running = False
            # The address is printed although the connection never comes up.
            return FakeProc([f"INF |  {URL.replace('wss', 'https')}  |\n"])
        self.pub._spawn = spawn
        self.pub._run("cloudflared")
        self.assertEqual(protocols, ["quic", "http2"])
        self.assertTrue(any("blocks the tunnel" in s for s in self.status))

    def test_cloudflare_refusing_a_tunnel_is_not_hammered(self):
        starts = []

        def spawn(exe, protocol):
            starts.append(self.now)
            proc = FakeProc()
            proc.code = 1
            return proc
        self.pub._spawn = spawn
        self.pub._run("cloudflared")
        self.assertGreaterEqual(starts[8] - starts[7], rt.RESTART_BACKOFF_MAX_SECONDS)


@unittest.skipUnless(rt.HAS_NACL, "PyNaCl not installed")
class PublisherTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        p = patch.object(rt, "REMOTE_CONFIG_PATH", Path(self._tmp.name) / "remote.json")
        p.start()
        self.addCleanup(p.stop)
        self.ident = rt.RemoteIdentity()
        self.ident.set_worker_url("https://x.workers.dev")
        self.status = []
        self.pub = rt.TunnelPublisher(self.ident, 53531, "PC", on_status=self.status.append)

    def test_a_slow_pc_clock_does_not_make_the_record_stale(self):
        real_now = rt.time.time() + 3600  # this PC runs an hour behind
        response = MagicMock(status=200, headers={"Date": formatdate(real_now, usegmt=True)})
        response.__enter__.return_value = response
        with patch.object(rt.urllib.request, "urlopen", return_value=response) as urlopen:
            self.assertTrue(self.pub._publish(URL))
        last = json.loads(json.loads(urlopen.call_args.args[0].data)["data"])
        self.assertLess(abs(last["ts"] - real_now), 60)

    def test_cloudflare_errors_and_our_own_answer_are_told_apart(self):
        def answer(code):
            return patch.object(rt.urllib.request, "urlopen",
                                side_effect=urllib.error.HTTPError(URL, code, "", {}, None))
        with answer(426):
            self.assertEqual(self.pub._probe(URL), "ok")
        for code in (502, 530):
            with answer(code):
                self.assertEqual(self.pub._probe(URL), "dead")
        no_name = patch.object(rt.urllib.request, "urlopen",
                               side_effect=urllib.error.URLError(socket.gaierror(11001, "x")))
        with no_name, patch.object(self.pub, "_online", return_value=False):
            self.assertEqual(self.pub._probe(URL), "offline")
        with no_name, patch.object(self.pub, "_online", return_value=True):
            self.assertEqual(self.pub._probe(URL), "unresolved")

    def test_missing_cloudflared_is_reported(self):
        with patch.object(rt, "find_cloudflared", return_value=None):
            self.assertFalse(self.pub.start())
        self.assertIn("winget install", self.status[-1])

    def test_works_without_a_worker(self):
        self.ident.set_worker_url("")
        with patch.object(rt, "find_cloudflared", return_value="x"), patch.object(self.pub, "_run"):
            self.assertTrue(self.pub.start())
        info = self.ident.phone_info(URL)
        self.assertEqual(info["url"], URL)
        self.assertNotIn("rv", info)

    def test_log_lines(self):
        tunnel = rt._Tunnel(FakeProc())
        tunnel.feed('2026-01-01T00:00:00Z ERR failed to request quick Tunnel: Post "https://api.trycloudflare.com/tunnel"')
        self.assertIsNone(tunnel.url)
        self.assertIn("failed to request", tunnel.error)
        tunnel.feed("2026-01-01T00:00:00Z INF |  https://a-b-c.trycloudflare.com  |")
        self.assertEqual(tunnel.url, URL)
        self.assertFalse(tunnel.registered)
        tunnel.feed("2026-01-01T00:00:00Z INF Registered tunnel connection connIndex=0 protocol=quic")
        self.assertTrue(tunnel.registered)


@unittest.skipUnless(rt.HAS_NACL, "PyNaCl not installed")
class ServerInternetTests(ServerGroupModeTests):
    INFO = {"type": "internet_info", "on": True, "url": URL}

    def test_phone_learns_the_address_only_inside_its_sealed_session(self):
        self.server.internet_info = lambda: dict(self.INFO)
        sid, key = self.join_and_handshake()
        self.server.ecosystem = Mock()
        hello = {"type": "device_hello", "device_id": "phone1"}
        self.assertNotIn(URL, json.dumps(self.send(dict(hello))))
        out = self.send(self.sealed(sid, key, hello))
        self.assertTrue(all("enc" in packet for packet in out))
        self.assertIn(self.INFO, [self.opened(key, packet) for packet in out])

    def test_replies_to_a_closed_websocket_never_become_a_name_lookup(self):
        self.server.sock = Mock()
        self.server.handle_packet({"type": "disconnect"}, addr=("WebSocket", 0))
        self.server.sock.sendto.assert_not_called()

    def _wan_server(self, open_sockets):
        s = self.server
        s.ws_server = Mock(clients=open_sockets)
        s.live_audio_manager = Mock()
        s._stop_camera_stream_for_client = Mock()
        s._cancel_recording_transfers_for_client = Mock()
        s._release_mouse_buttons = Mock()
        return s

    def test_dropped_internet_link_lets_go_of_the_mouse(self):
        s = self._wan_server(set())
        s._on_ws_client("Remote-WAN Client", False)
        s._release_mouse_buttons.assert_called_once()
        s.live_audio_manager.stop_phone_to_pc.assert_called_once()

    def test_an_old_socket_closing_late_leaves_the_new_one_alone(self):
        s = self._wan_server({object()})
        s._on_ws_client("Remote-WAN Client", False)
        s._stop_camera_stream_for_client.assert_not_called()
        s._release_mouse_buttons.assert_not_called()


del ServerGroupModeTests  # only its set-up is wanted here

if __name__ == "__main__":
    unittest.main()
