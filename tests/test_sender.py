import json
import os
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import srt_sender_adaptive as app  # noqa: E402

try:
    import gi
    gi.require_version("Gst", "1.0")
    from gi.repository import Gst
    Gst.init(None)
except Exception:  # noqa: BLE001
    Gst = None


def cfg(*argv, env=None):
    return app.parse_config(list(argv), environ=env or {})[0]


class FakeGst:
    """Nur ElementFactory.find - für Plattformprüfungen ohne GStreamer."""

    def __init__(self, available):
        self.available = set(available)
        outer = self

        class ElementFactory:
            @staticmethod
            def find(name):
                return object() if name in outer.available else None

        self.ElementFactory = ElementFactory


BASE = {"v4l2src", "jpegdec", "videoconvert", "h264parse", "mpegtsmux", "srtsink", "queue", "videoscale",
        "videorate", "capsfilter", "videotestsrc"}


class ConfigTests(unittest.TestCase):
    def test_defaults_match_env_example(self):
        c = cfg()
        self.assertEqual((c.min_kbps, c.max_kbps, c.latency_ms, c.port), (3000, 10000, 800, 8001))
        self.assertEqual((c.input_format, c.encoder, c.fixed), ("mjpeg", "v4l2h264enc", False))
        self.assertEqual(c.start_bps, None)

    def test_env_overrides_and_cli_wins(self):
        c = cfg("--port", "9000", env={"SRT_PORT": "8002", "MAX_KBPS": "6000", "PI_ID": "cam links!"})
        self.assertEqual((c.port, c.max_kbps, c.pi_id), (9000, 6000, "cam_links_"))

    def test_env_file_with_crlf_and_quotes(self):
        with tempfile.NamedTemporaryFile("wb", suffix=".env", delete=False) as fh:
            fh.write(b"# Kommentar\r\nPI_ID=pi-07\r\nVIDEO_DEVICE=\"/dev/video2\"\r\nMAX_KBPS=7000\r\n\r\n")
        try:
            c = cfg("--env-file", fh.name)
        finally:
            os.unlink(fh.name)
        self.assertEqual((c.pi_id, c.device, c.max_kbps), ("pi-07", "/dev/video2", 7000))

    def test_real_environment_beats_env_file(self):
        with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False) as fh:
            fh.write("MAX_KBPS=7000\n")
        try:
            c = cfg("--env-file", fh.name, env={"MAX_KBPS": "5000"})
        finally:
            os.unlink(fh.name)
        self.assertEqual(c.max_kbps, 5000)

    def test_invalid_values_raise_config_error(self):
        for argv in (["--min-kbps", "5000", "--max-kbps", "4000"], ["--port", "0"], ["--stall-sec", "0"],
                     ["--start-kbps", "99999"], ["--low-below-kbps", "2000", "--low-width", "3840"]):
            with self.assertRaises(app.ConfigError, msg=argv):
                cfg(*argv)

    def test_argparse_error_exits_with_ex_config(self):
        with self.assertRaises(SystemExit) as ctx:
            cfg("--input-format", "bogus")
        self.assertEqual(ctx.exception.code, app.EXIT_CONFIG)

    def test_h264_passthrough_forces_fixed_mode(self):
        self.assertTrue(cfg("--input-format", "h264").fixed)

    def test_no_encryption_options_exist(self):
        with self.assertRaises(SystemExit):
            cfg("--passphrase", "irgendwas1234")


class PipelineTests(unittest.TestCase):
    def test_mjpeg_pipeline_contains_software_decode_and_hw_encoder(self):
        p = app.build_pipeline(cfg(), 3_000_000)
        for part in ("image/jpeg", "jpegdec", "videoconvert", "v4l2h264enc", "video_bitrate=3000000",
                     "mode=listener", "latency=800", "wait-for-connection=false"):
            self.assertIn(part, p)
        self.assertNotIn("passphrase", p)

    def test_raw_pipeline_has_no_jpegdec(self):
        p = app.build_pipeline(cfg("--input-format", "raw", "--raw-format", "nv12"), 3_000_000)
        self.assertNotIn("jpegdec", p)
        self.assertIn("video/x-raw,format=NV12,width=1920", p)

    def test_h264_passthrough_has_no_encoder_or_decoder(self):
        p = app.build_pipeline(cfg("--input-format", "h264"), 3_000_000)
        self.assertIn("video/x-h264", p)
        for part in ("jpegdec", "videoconvert", "v4l2h264enc", "x264enc"):
            self.assertNotIn(part, p)

    def test_h264_zero_buffer_size_error_explains_driver_limitation(self):
        hint = app.v4l2_buffer_size_hint("h264", "Video device did not suggest any buffer size.")
        self.assertIn("sizeimage=0", hint)
        self.assertIn("v4l2-ctl --get-fmt-video", hint)
        self.assertIsNone(app.v4l2_buffer_size_hint("mjpeg", "Video device did not suggest any buffer size."))
        self.assertIsNone(app.v4l2_buffer_size_hint("h264", "Other GStreamer error"))

    def test_low_profile_adds_scaling_elements_only_when_enabled(self):
        self.assertNotIn("videoscale", app.build_pipeline(cfg(), 3_000_000))
        p = app.build_pipeline(cfg("--low-below-kbps", "2000"), 3_000_000)
        for part in ("videorate", "ratecaps", "videoscale", "sizecaps"):
            self.assertIn(part, p)

    def test_x264_bitrate_unit_is_kbit(self):
        p = app.build_pipeline(cfg("--encoder", "x264enc"), 4_500_000)
        self.assertIn("bitrate=4500 ", p)

    @unittest.skipIf(Gst is None or Gst.ElementFactory.find("x264enc") is None, "GStreamer/x264enc fehlt")
    def test_pipelines_parse_with_real_gstreamer(self):
        for argv in (["--input-format", "test", "--encoder", "x264enc"],
                     ["--input-format", "test", "--encoder", "x264enc", "--low-below-kbps", "2000"]):
            pipe = Gst.parse_launch(app.build_pipeline(cfg(*argv), 3_000_000))
            for name in ("enc", "sink", "parse"):
                self.assertIsNotNone(pipe.get_by_name(name), name)


class PlatformTests(unittest.TestCase):
    def test_pi5_without_v4l2_encoder_gets_explicit_message(self):
        gst = FakeGst(BASE)  # kein v4l2h264enc
        with tempfile.NamedTemporaryFile() as dev:
            with self.assertRaises(app.ConfigError) as ctx:
                app.check_platform(cfg("--device", dev.name), gst, model="Raspberry Pi 5 Model B Rev 1.0")
        msg = str(ctx.exception)
        self.assertIn("Raspberry Pi 5", msg)
        self.assertIn("KEINEN H.264-Hardware-Encoder", msg)
        self.assertIn("x264enc", msg)

    def test_pi4_ok_with_hw_encoder_and_warns_about_mjpeg_cpu(self):
        gst = FakeGst(BASE | {"v4l2h264enc"})
        with tempfile.NamedTemporaryFile() as dev:
            warnings = app.check_platform(cfg("--device", dev.name), gst, model="Raspberry Pi 4 Model B Rev 1.5")
        self.assertTrue(any("MJPEG" in w and "CPU" in w for w in warnings))

    def test_raw_input_has_no_mjpeg_warning(self):
        gst = FakeGst(BASE | {"v4l2h264enc"})
        with tempfile.NamedTemporaryFile() as dev:
            warnings = app.check_platform(cfg("--device", dev.name, "--input-format", "raw"), gst,
                                          model="Raspberry Pi 4 Model B")
        self.assertFalse(any("MJPEG" in w for w in warnings))

    def test_h264_passthrough_needs_no_encoder_but_warns_about_fixed_bitrate(self):
        gst = FakeGst(BASE)
        with tempfile.NamedTemporaryFile() as dev:
            warnings = app.check_platform(cfg("--device", dev.name, "--input-format", "h264"), gst,
                                          model="Raspberry Pi 5 Model B")
        self.assertTrue(any("adaptive Regelung" in w for w in warnings))

    def test_missing_device_is_config_error(self):
        gst = FakeGst(BASE | {"v4l2h264enc"})
        with self.assertRaises(app.DeviceUnavailable):
            app.check_platform(cfg("--device", "/dev/video-gibt-es-nicht"), gst, model="Raspberry Pi 4")

    def test_missing_device_is_allowed_for_runtime_monitoring(self):
        gst = FakeGst(BASE | {"v4l2h264enc"})
        app.check_platform(cfg("--device", "/dev/video-gibt-es-nicht"), gst, model="Raspberry Pi 4",
                           require_device=False)

    def test_pi5_software_encoder_is_flagged_experimental(self):
        gst = FakeGst(BASE | {"x264enc"})
        with tempfile.NamedTemporaryFile() as dev:
            warnings = app.check_platform(cfg("--device", dev.name, "--encoder", "x264enc"), gst,
                                          model="Raspberry Pi 5 Model B")
        self.assertTrue(any("experimentell" in w for w in warnings))


class EntrypointTests(unittest.TestCase):
    def test_device_unavailable_returns_restartable_status(self):
        config = SimpleNamespace(debug=False)
        args = SimpleNamespace(check=False)
        with patch.object(app, "parse_config", return_value=(config, args)), \
                patch.object(app, "setup_logging"), \
                patch.object(app, "run", side_effect=app.DeviceUnavailable("Kamera fehlt")):
            self.assertEqual(app.main([]), 1)


class StateAndMetricsTests(unittest.TestCase):
    def test_send_rate_meter_measures_fixed_mode_and_resets_on_disconnect(self):
        meter = app.SendRateMeter()
        self.assertEqual(meter.update(app.Sample(True, bytes_sent=1000), 1.0), 0.0)
        self.assertEqual(meter.update(app.Sample(True, bytes_sent=2000), 2.0), 8.0)
        self.assertEqual(meter.update(app.Sample(False), 3.0), 0.0)
        self.assertEqual(meter.update(app.Sample(True, bytes_sent=5000), 4.0), 0.0)
        self.assertEqual(meter.update(app.Sample(True, bytes_sent=6000), 5.0), 8.0)

    def test_send_rate_meter_resets_on_counter_reset(self):
        meter = app.SendRateMeter()
        meter.update(app.Sample(True, bytes_sent=5000), 1.0)
        self.assertEqual(meter.update(app.Sample(True, bytes_sent=100), 2.0), 0.0)
        self.assertEqual(meter.update(app.Sample(True, bytes_sent=1100), 3.0), 8.0)

    def test_h264_passthrough_has_no_encoder_target_bitrate_metric(self):
        self.assertEqual(app.video_bitrate_metric_kbps(cfg("--input-format", "h264"), 10_000_000), 0.0)
        self.assertEqual(app.video_bitrate_metric_kbps(cfg(), 4_000_000), 4000.0)

    def test_state_roundtrip_and_expiry(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "rate.json")
            app.save_proven(path, 6_400_000)
            self.assertEqual(app.load_proven(path, 900), 6_400_000)
            with open(path, "w") as fh:
                json.dump({"proven_bps": 1, "ts": time.time() - 5000}, fh)
            self.assertIsNone(app.load_proven(path, 900))

    def test_state_is_tolerant_to_garbage_and_missing_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "rate.json")
            self.assertIsNone(app.load_proven(path, 900))
            with open(path, "w") as fh:
                fh.write("{kaputt")
            self.assertIsNone(app.load_proven(path, 900))
            self.assertIsNone(app.load_proven("", 900))

    def test_metrics_render_prometheus_format(self):
        m = app.RuntimeMetrics("pi-01", 10)
        text = m.render()
        self.assertIn('camerapi_sender_healthy{pi="pi-01"} 0', text)
        m.record_frame()
        m.update(video_bitrate_kbps=4000, srt_callers=1)
        text = m.render()
        self.assertIn('camerapi_sender_healthy{pi="pi-01"} 1', text)
        self.assertIn('camerapi_video_bitrate_kbps{pi="pi-01"} 4000', text)
        self.assertIn("# TYPE camerapi_srt_packets_sent_total counter", text)
        self.assertNotIn("encrypted", text)

    def test_metrics_mark_capture_unhealthy_after_disconnect(self):
        metrics = app.RuntimeMetrics("pi-01", 10)
        metrics.record_frame()
        self.assertTrue(metrics.is_healthy())
        metrics.mark_unhealthy()
        self.assertFalse(metrics.is_healthy())
        self.assertIn('camerapi_sender_healthy{pi="pi-01"} 0', metrics.render())


if __name__ == "__main__":
    unittest.main()
