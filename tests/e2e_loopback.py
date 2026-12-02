#!/usr/bin/env python3
"""End-to-End-Test auf einem Rechner: Sender (Testbild + x264enc) <-> SRT-Caller per Loopback.

Prüft echte GStreamer-/SRT-Funktion: Statistik-Auslesen mit verbundenem Caller,
Regler-Start auf Minimum, Slow Start, Metriken, Health-Endpunkt und sauberes Beenden.
Benötigt: GStreamer mit Plugins base/good/bad/ugly (x264enc) und python3-gi.

Aufruf:  python3 tests/e2e_loopback.py
"""
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
SENDER = os.path.join(ROOT, "src", "srt_sender_adaptive.py")


def metrics(port):
    text = urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=2).read().decode()
    return {m.group(1): float(m.group(2)) for m in re.finditer(r"^(camerapi_\w+)\{[^}]*\} (\S+)$", text, re.M)}


def wait_for(cond, timeout, step=0.5):
    end = time.time() + timeout
    while time.time() < end:
        try:
            value = cond()
            if value:
                return value
        except (urllib.error.URLError, ConnectionError, OSError):
            pass
        time.sleep(step)
    return None


@unittest.skipUnless(shutil.which("gst-launch-1.0") and shutil.which("gst-inspect-1.0")
                     and subprocess.run(["gst-inspect-1.0", "x264enc"], capture_output=True).returncode == 0
                     and subprocess.run(["gst-inspect-1.0", "srtsink"], capture_output=True).returncode == 0,
                     "GStreamer mit x264enc/srtsink nicht installiert")
class LoopbackTest(unittest.TestCase):
    extra_env = {}
    srt_port, http_port = 18101, 19101

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        env = dict(os.environ, INPUT_FORMAT="test", ENCODER="x264enc", VIDEO_WIDTH="640", VIDEO_HEIGHT="360",
                   VIDEO_FPS="30", SRT_PORT=str(self.srt_port), SRT_BIND="127.0.0.1",
                   MIN_KBPS="300", MAX_KBPS="2000", SRT_LATENCY_MS="300", METRICS_PORT=str(self.http_port),
                   STATE_FILE=os.path.join(self.tmp, "rate.json"), PI_ID="e2e", **self.extra_env)
        self.sender = subprocess.Popen([sys.executable, SENDER], env=env, stderr=subprocess.DEVNULL)
        self.procs = [self.sender]

    def tearDown(self):
        for p in self.procs[1:]:
            p.terminate()
            p.wait(5)
        if self.sender.poll() is None:
            self.sender.send_signal(signal.SIGTERM)
            try:
                self.sender.wait(10)
            except subprocess.TimeoutExpired:
                self.sender.kill()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def caller(self):
        uri = f"srt://127.0.0.1:{self.srt_port}?mode=caller&latency=300"
        p = subprocess.Popen(["gst-launch-1.0", "-q", "srtsrc", f"uri={uri}", "!", "fakesink", "sync=false"],
                             stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        self.procs.append(p)
        return p

    def test_adaptive_start_and_stats(self):
        ok = wait_for(lambda: urllib.request.urlopen(f"http://127.0.0.1:{self.http_port}/healthz", timeout=2).status == 200, 20)
        self.assertTrue(ok, "Sender wurde nicht gesund (keine Frames)")
        m = metrics(self.http_port)
        self.assertEqual(m["camerapi_srt_callers"], 0.0)
        self.assertEqual(m["camerapi_video_bitrate_kbps"], 300.0, "Start muss beim Minimum liegen, nicht beim Maximum")

        # Caller verbindet: Statistik wird gelesen, Rate steigt (Slow Start)
        self.caller()
        conn = wait_for(lambda: metrics(self.http_port)["camerapi_srt_callers"] >= 1, 15)
        self.assertTrue(conn, "Caller verbindet nicht / Statistik nicht lesbar")
        grown = wait_for(lambda: metrics(self.http_port)["camerapi_video_bitrate_kbps"] > 300, 25)
        self.assertTrue(grown, "Regler hat die Bitrate nach dem Verbinden nie angehoben")
        m = metrics(self.http_port)
        self.assertGreater(m["camerapi_srt_packets_sent_total"], 0)
        self.assertGreater(m["camerapi_srt_send_rate_kbps"], 0)
        self.assertEqual(m["camerapi_srt_stats_available"], 1.0)

    def test_clean_shutdown(self):
        wait_for(lambda: urllib.request.urlopen(f"http://127.0.0.1:{self.http_port}/healthz", timeout=2).status == 200, 20)
        self.sender.send_signal(signal.SIGTERM)
        self.assertEqual(self.sender.wait(15), 0)


class LowProfileTest(LoopbackTest):
    """Experimentelles Qualitätsprofil: Umschalten im laufenden Stream (mit x264enc geprüft)."""

    extra_env = {"LOW_PROFILE_BELOW_KBPS": "99999", "LOW_WIDTH": "320", "LOW_HEIGHT": "180", "LOW_FPS": "15",
                 "LOW_PROFILE_DOWN_AFTER_S": "2", "LOW_PROFILE_UP_AFTER_S": "9999"}
    srt_port, http_port = 18102, 19102

    def test_adaptive_start_and_stats(self):
        self.skipTest("deckt LoopbackTest ab")

    def test_clean_shutdown(self):
        self.skipTest("deckt LoopbackTest ab")

    def test_profile_switch_keeps_stream_alive_and_changes_resolution(self):
        if subprocess.run(["gst-inspect-1.0", "avdec_h264"], capture_output=True).returncode != 0:
            self.skipTest("avdec_h264 fehlt")
        uri = f"srt://127.0.0.1:{self.srt_port}?mode=caller&latency=300"
        rx = subprocess.Popen(["gst-launch-1.0", "-v", "srtsrc", f"uri={uri}", "!", "tsdemux", "!", "h264parse", "!",
                               "avdec_h264", "!", "fakesink", "sync=false"], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True)
        self.procs.append(rx)
        reduced = wait_for(lambda: metrics(self.http_port)["camerapi_profile_reduced"] == 1.0, 25)
        self.assertTrue(reduced, "Profilwechsel wurde nicht ausgelöst")
        f1 = metrics(self.http_port)["camerapi_frames_total"]
        time.sleep(3)
        m = metrics(self.http_port)
        self.assertGreater(m["camerapi_frames_total"], f1 + 10, "Nach dem Profilwechsel kommen keine Frames mehr")
        self.assertEqual(m["camerapi_sender_healthy"], 1.0)
        rx.terminate()
        out = rx.communicate(timeout=5)[0]
        sizes = set(re.findall(r"width=\(int\)(\d+), height=\(int\)(\d+)", out))
        self.assertIn(("640", "360"), sizes, f"Hauptprofil nie empfangen: {sizes}")
        self.assertIn(("320", "180"), sizes, f"reduziertes Profil nie empfangen: {sizes}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
