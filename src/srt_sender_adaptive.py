#!/usr/bin/env python3
"""Adaptiver SRT-Sender für Raspberry Pi 4 (GStreamer).

Details zu Installation, Konfiguration und Hardware-Support: siehe README.md.

Kurzfassung
-----------
- Bildquelle: USB-/HDMI-Capture (MJPEG, rohes YUY2/NV12 oder H.264) oder Testbild
- Encoder:    Raspberry Pi 4: Hardware (v4l2h264enc). Raspberry Pi 5 hat KEINEN
              H.264-Hardware-Encoder -> dort nur ENCODER=x264enc (Software, experimentell)
- Ausgabe:    MPEG-TS über SRT, der Pi ist Listener (unverschlüsselt)
- Latenz:     FEST (SRT-Parameter "latency"); zu späte Pakete verwirft SRT selbst
- Bitrate:    adaptiv zwischen MIN_KBPS und MAX_KBPS (siehe rate_controller.py)
- systemd:    Type=notify; Monitoring startet auch ohne Kamera, Capture verbindet automatisch neu

Aufruf:   ./srt_sender_adaptive.py --env-file /opt/camerapi/.env
Prüfung:  ./srt_sender_adaptive.py --env-file /opt/camerapi/.env --check
Pipeline: ./srt_sender_adaptive.py --env-file /opt/camerapi/.env --print-pipeline
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import signal
import socket
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from rate_controller import PROBE, RECOVER, STARTUP, Params, ProfileSelector, RateController, Sample
from srt_stats import read_callers, select_primary

EXIT_CONFIG = 78  # EX_CONFIG: Konfigurationsfehler; systemd startet dann NICHT neu
INPUT_FORMATS = ("mjpeg", "raw", "h264", "test")
RAW_FORMATS = ("YUY2", "UYVY", "NV12", "I420")
ENCODERS = ("v4l2h264enc", "x264enc")
TRUE = {"1", "true", "yes", "on"}

log = logging.getLogger("camerapi")


class ConfigError(Exception):
    """Ungültige Konfiguration oder nicht unterstützte Plattform."""


class DeviceUnavailable(ConfigError):
    """Videogerät fehlt bei einer strikten Konfigurationsprüfung."""


# --------------------------------------------------------------------------- Logging
class _Formatter(logging.Formatter):
    """Unter systemd: Syslog-Prioritätspräfix, damit journald INFO nicht als Fehler zeigt."""

    PRIO = {logging.DEBUG: 7, logging.INFO: 6, logging.WARNING: 4, logging.ERROR: 3, logging.CRITICAL: 2}

    def __init__(self, journald: bool):
        super().__init__("%(message)s" if journald else "%(asctime)s %(levelname)s %(message)s")
        self.journald = journald

    def format(self, record):
        text = super().format(record)
        return f"<{self.PRIO.get(record.levelno, 6)}>{text}" if self.journald else text


def setup_logging(debug: bool) -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(_Formatter(journald=bool(os.getenv("JOURNAL_STREAM"))))
    log.handlers[:] = [handler]
    log.setLevel(logging.DEBUG if debug else logging.INFO)
    log.propagate = False


# --------------------------------------------------------------------------- Konfiguration
class _Parser(argparse.ArgumentParser):
    def error(self, message):  # Konfigurationsfehler -> Exit 78 (kein Endlos-Neustart)
        self.print_usage(sys.stderr)
        sys.stderr.write(f"{self.prog}: Fehler: {message}\n")
        sys.exit(EXIT_CONFIG)


def load_env_file(path: str) -> dict[str, str]:
    """Einfache KEY=value-Zeilen (Kommentare mit #). CRLF und Anführungszeichen werden entfernt."""
    values: dict[str, str] = {}
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            values[key.strip()] = value
    return values


@dataclass
class Config:
    pi_id: str
    input_format: str
    raw_format: str
    device: str
    width: int
    height: int
    fps: int
    encoder: str
    bind: str
    port: int
    latency_ms: int
    min_kbps: int
    max_kbps: int
    start_kbps: int
    fixed: bool
    stall_sec: int
    metrics_bind: str
    metrics_port: int
    state_file: str
    state_max_age_sec: int
    low_below_kbps: int
    low_width: int
    low_height: int
    low_fps: int
    low_down_after: float
    low_up_after: float
    bw_cap: bool
    debug: bool

    @property
    def start_bps(self) -> int | None:
        return self.start_kbps * 1000 if self.start_kbps else None

    @property
    def low_profile_enabled(self) -> bool:
        return self.low_below_kbps > 0 and self.input_format != "h264"


def build_parser(env: dict[str, str]) -> argparse.ArgumentParser:
    def e(name: str, default: str) -> str:
        return env.get(name, default).strip()

    def flag(name: str) -> bool:
        return e(name, "0").lower() in TRUE

    state_dir = env.get("STATE_DIRECTORY", "").split(":")[0]
    default_state = os.path.join(state_dir, "rate-state.json") if state_dir else ""

    ap = _Parser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--env-file", help="Datei mit KEY=value-Zeilen (wie /opt/camerapi/.env)")
    ap.add_argument("--check", action="store_true", help="Konfiguration/Plattform prüfen und beenden")
    ap.add_argument("--print-pipeline", action="store_true", help="Pipeline ausgeben und beenden")
    ap.add_argument("--pi-id", default=e("PI_ID", "pi-unknown"))
    ap.add_argument("--input-format", default=e("INPUT_FORMAT", "mjpeg"), choices=INPUT_FORMATS,
                    help="mjpeg (Standard, CPU-intensiv) | raw (YUY2/NV12) | h264 (Capture liefert H.264,\n"
                         "KEINE adaptive Bitrate) | test (Testbild)")
    ap.add_argument("--raw-format", type=str.upper, default=e("RAW_FORMAT", "YUY2"), choices=RAW_FORMATS)
    ap.add_argument("--device", default=e("VIDEO_DEVICE", "/dev/video0"))
    ap.add_argument("--width", type=int, default=e("VIDEO_WIDTH", "1920"))
    ap.add_argument("--height", type=int, default=e("VIDEO_HEIGHT", "1080"))
    ap.add_argument("--fps", type=int, default=e("VIDEO_FPS", "30"))
    ap.add_argument("--encoder", default=e("ENCODER", "v4l2h264enc"), choices=ENCODERS,
                    help="v4l2h264enc = Pi-4-Hardware-Encoder | x264enc = Software (Pi 5, experimentell)")
    ap.add_argument("--bind", default=e("SRT_BIND", "0.0.0.0"), help="SRT-Listener-Adresse")
    ap.add_argument("--port", type=int, default=e("SRT_PORT", "8001"))
    ap.add_argument("--latency", type=int, default=e("SRT_LATENCY_MS", "800"), help="SRT-Latenz in ms")
    ap.add_argument("--min-kbps", type=int, default=e("MIN_KBPS", "3000"))
    ap.add_argument("--max-kbps", type=int, default=e("MAX_KBPS", "10000"))
    ap.add_argument("--start-kbps", type=int, default=e("START_KBPS", "0"),
                    help="Start-Bitrate; 0 = automatisch (70 %% der zuletzt bewährten Rate, sonst Minimum)")
    ap.add_argument("--fixed", action="store_true", default=flag("FIXED_MODE"),
                    help="Regler aus, konstant --max-kbps")
    ap.add_argument("--stall-sec", type=int, default=e("STALL_SEC", "10"),
                    help="keine Frames so lange -> Capture-Pipeline neu starten")
    ap.add_argument("--metrics-bind", default=e("METRICS_BIND", "127.0.0.1"))
    ap.add_argument("--metrics-port", type=int, default=e("METRICS_PORT", "9108"), help="0 deaktiviert Monitoring")
    ap.add_argument("--state-file", default=e("STATE_FILE", default_state),
                    help="speichert die zuletzt bewährte Bitrate; leer = aus")
    ap.add_argument("--state-max-age", type=int, default=e("STATE_MAX_AGE_SEC", "900"))
    ap.add_argument("--low-below-kbps", type=int, default=e("LOW_PROFILE_BELOW_KBPS", "0"),
                    help="EXPERIMENTELL: unterhalb dieser Bitrate auf kleineres Profil wechseln; 0 = aus")
    ap.add_argument("--low-width", type=int, default=e("LOW_WIDTH", "1280"))
    ap.add_argument("--low-height", type=int, default=e("LOW_HEIGHT", "720"))
    ap.add_argument("--low-fps", type=int, default=e("LOW_FPS", "15"))
    ap.add_argument("--low-down-after", type=float, default=e("LOW_PROFILE_DOWN_AFTER_S", "10"))
    ap.add_argument("--low-up-after", type=float, default=e("LOW_PROFILE_UP_AFTER_S", "30"))
    ap.add_argument("--bw-cap", action="store_true", default=flag("BW_CAP"),
                    help="EXPERIMENTELL: libsrt-Bandbreitenschätzung als Deckel (auf LTE sehr unruhig)")
    ap.add_argument("--debug", action="store_true", default=flag("DEBUG"))
    return ap


def parse_config(argv: list[str] | None = None, environ: dict[str, str] | None = None):
    """Liefert (Config, args). Rangfolge: Kommandozeile > Umgebung > --env-file > Standard."""
    argv = list(sys.argv[1:] if argv is None else argv)
    env = dict(os.environ if environ is None else environ)
    env_file = None
    for i, a in enumerate(argv):
        if a == "--env-file" and i + 1 < len(argv):
            env_file = argv[i + 1]
        elif a.startswith("--env-file="):
            env_file = a.split("=", 1)[1]
    if env_file:
        try:
            env = {**load_env_file(env_file), **env}
        except OSError as exc:
            raise ConfigError(f"--env-file nicht lesbar: {exc}") from exc
    args = build_parser(env).parse_args(argv)

    cfg = Config(
        pi_id=re.sub(r"[^a-zA-Z0-9_.-]", "_", args.pi_id),
        input_format=args.input_format, raw_format=args.raw_format, device=args.device,
        width=args.width, height=args.height, fps=args.fps, encoder=args.encoder,
        bind=args.bind, port=args.port, latency_ms=args.latency,
        min_kbps=args.min_kbps, max_kbps=args.max_kbps, start_kbps=args.start_kbps,
        fixed=args.fixed or args.input_format == "h264", stall_sec=args.stall_sec,
        metrics_bind=args.metrics_bind, metrics_port=args.metrics_port,
        state_file=args.state_file, state_max_age_sec=args.state_max_age,
        low_below_kbps=args.low_below_kbps, low_width=args.low_width, low_height=args.low_height,
        low_fps=args.low_fps, low_down_after=args.low_down_after, low_up_after=args.low_up_after,
        bw_cap=args.bw_cap, debug=args.debug,
    )
    validate(cfg)
    return cfg, args


def validate(cfg: Config) -> None:
    problems = []
    if min(cfg.width, cfg.height, cfg.fps) < 1:
        problems.append("width, height und fps müssen größer als 0 sein")
    if not 1 <= cfg.port <= 65535:
        problems.append("port muss zwischen 1 und 65535 liegen")
    if cfg.latency_ms < 1 or cfg.min_kbps < 1 or cfg.max_kbps < cfg.min_kbps:
        problems.append("latency/min-kbps müssen positiv sein und max-kbps muss >= min-kbps sein")
    if cfg.start_kbps and not cfg.min_kbps <= cfg.start_kbps <= cfg.max_kbps:
        problems.append("start-kbps muss zwischen min-kbps und max-kbps liegen (oder 0 sein)")
    if cfg.stall_sec < 1:
        problems.append("stall-sec muss größer als 0 sein")
    if not 0 <= cfg.metrics_port <= 65535:
        problems.append("metrics-port muss zwischen 0 und 65535 liegen")
    if cfg.low_below_kbps < 0 or min(cfg.low_width, cfg.low_height, cfg.low_fps) < 1:
        problems.append("LOW_PROFILE_*: Werte müssen positiv sein")
    elif cfg.low_profile_enabled and (cfg.low_width > cfg.width or cfg.low_height > cfg.height
                                      or cfg.low_fps > cfg.fps):
        problems.append("LOW_WIDTH/LOW_HEIGHT/LOW_FPS dürfen nicht größer als das Hauptprofil sein")
    if problems:
        raise ConfigError("; ".join(problems))


# --------------------------------------------------------------------------- Plattform
def read_pi_model() -> str:
    try:
        with open("/proc/device-tree/model", "rb") as fh:
            return fh.read().rstrip(b"\0").decode(errors="replace")
    except OSError:
        return ""


def check_platform(cfg: Config, Gst, model: str | None = None, require_device: bool = True) -> list[str]:
    """Prüft Hardware/Plugins. Wirft ConfigError bei hartem Fehler, liefert Warnungen."""
    model = read_pi_model() if model is None else model
    warnings: list[str] = []
    need = ["v4l2src"] if cfg.input_format in {"mjpeg", "raw", "h264"} else ["videotestsrc"]
    need += ["h264parse", "mpegtsmux", "srtsink", "queue"]
    if cfg.input_format == "mjpeg":
        need += ["jpegdec"]
    if cfg.input_format in {"mjpeg", "raw", "test"}:
        need += ["videoconvert", cfg.encoder]
        if cfg.low_profile_enabled:
            need += ["videoscale", "videorate", "capsfilter"]
    missing = [name for name in need if Gst.ElementFactory.find(name) is None]
    if missing:
        hint = ""
        if cfg.encoder == "v4l2h264enc" and "v4l2h264enc" in missing:
            if "Raspberry Pi 5" in model:
                hint = (" Der Raspberry Pi 5 hat KEINEN H.264-Hardware-Encoder; v4l2h264enc existiert dort nicht. "
                        "Nur der Raspberry Pi 4 wird mit Hardware-Encoder unterstützt. Alternative: "
                        "ENCODER=x264enc (Software, experimentell, hohe CPU-Last).")
            else:
                hint = (" v4l2h264enc ist der Hardware-Encoder des Raspberry Pi 4 (Paket "
                        "gstreamer1.0-plugins-good, Treiber/Kernel prüfen). Auf anderer Hardware: ENCODER=x264enc.")
        elif "x264enc" in missing:
            hint = " x264enc: Paket gstreamer1.0-plugins-ugly installieren."
        elif "srtsink" in missing:
            hint = " srtsink: Paket gstreamer1.0-plugins-bad installieren."
        raise ConfigError(f"GStreamer-Elemente fehlen: {', '.join(missing)}.{hint}")
    if "Raspberry Pi 5" in model and cfg.encoder == "x264enc" and cfg.input_format != "h264":
        warnings.append("Raspberry Pi 5: Software-Encoder x264enc ist experimentell und nicht auf Hardware "
                        "getestet; bei 1080p30 ist mit hoher CPU-Last zu rechnen.")
    if cfg.input_format == "mjpeg":
        warnings.append("MJPEG wird in Software dekodiert (jpegdec) - bei 1080p30 hohe CPU-Last auf dem Pi 4. "
                        "Liefert die Capture-Karte rohes YUY2/NV12 oder H.264, INPUT_FORMAT entsprechend setzen.")
    if cfg.input_format == "h264":
        warnings.append("INPUT_FORMAT=h264: Die Capture-Karte bestimmt die Bitrate; adaptive Regelung und "
                        "Qualitäts-Fallback sind deaktiviert (nur SRT-Latenz und Wiederverbindung wirken).")
    if require_device and cfg.input_format in {"mjpeg", "raw", "h264"} and not os.path.exists(cfg.device):
        raise DeviceUnavailable(f"Videogerät {cfg.device} nicht gefunden")
    return warnings


# --------------------------------------------------------------------------- Pipeline
def _caps(fps: int, width: int, height: int, fmt: str = "") -> str:
    fmt_part = f"format={fmt}," if fmt else ""
    return f"{fmt_part}width={width},height={height},framerate={fps}/1"


def build_pipeline(cfg: Config, start_bps: int) -> str:
    """GStreamer-Pipeline als Text."""
    gop = cfg.fps
    if cfg.input_format == "h264":
        src = f"v4l2src device={cfg.device} ! video/x-h264,{_caps(cfg.fps, cfg.width, cfg.height)} ! "
        enc = ""
    else:
        if cfg.input_format == "mjpeg":
            src = (f"v4l2src device={cfg.device} ! image/jpeg,{_caps(cfg.fps, cfg.width, cfg.height)} ! "
                   "jpegdec ! videoconvert ! video/x-raw,format=I420 ! ")
        elif cfg.input_format == "raw":
            src = (f"v4l2src device={cfg.device} ! "
                   f"video/x-raw,{_caps(cfg.fps, cfg.width, cfg.height, cfg.raw_format)} ! "
                   "videoconvert ! video/x-raw,format=I420 ! ")
        else:
            src = ("videotestsrc is-live=true pattern=ball ! "
                   f"video/x-raw,{_caps(cfg.fps, cfg.width, cfg.height, 'I420')} ! ")
        if cfg.low_profile_enabled:
            src += ("videorate name=vrate drop-only=true ! "
                    f"capsfilter name=ratecaps caps=\"video/x-raw,framerate={cfg.fps}/1\" ! "
                    "videoscale name=vscale ! "
                    f"capsfilter name=sizecaps caps=\"video/x-raw,width={cfg.width},height={cfg.height}\" ! ")
        src += "queue max-size-buffers=3 max-size-time=0 max-size-bytes=0 leaky=downstream ! "
        if cfg.encoder == "v4l2h264enc":
            enc = (f"v4l2h264enc name=enc extra-controls=\"controls,video_bitrate_mode=1,video_bitrate={start_bps},"
                   f"repeat_sequence_header=1,h264_i_frame_period={gop}\" ! video/x-h264,level=(string)4 ! ")
        else:
            enc = (f"x264enc name=enc tune=zerolatency speed-preset=ultrafast bframes=0 key-int-max={gop} "
                   f"bitrate={start_bps // 1000} ! video/x-h264,profile=main ! ")
    return (f"{src}{enc}h264parse name=parse config-interval=-1 ! mpegtsmux alignment=7 ! "
            f"srtsink name=sink uri=\"srt://{cfg.bind}:{cfg.port}?mode=listener&latency={cfg.latency_ms}\" "
            "wait-for-connection=false sync=false")


def v4l2_buffer_size_hint(input_format: str, message: str) -> str | None:
    if input_format == "h264" and "did not suggest any buffer size" in message.lower():
        return ("H.264-Capture meldet keine Puffergröße (V4L2 sizeimage=0). "
                "Das muss der Capture-Treiber korrigieren; prüfe das aktive Format mit "
                "'v4l2-ctl --get-fmt-video' oder verwende MJPEG.")
    return None


def apply_bitrate(Gst, cfg: Config, enc, bps: int) -> None:
    if enc is None:  # H.264-Durchreichung: kein Encoder im Pi
        return
    if cfg.encoder == "x264enc":
        enc.set_property("bitrate", max(1, int(bps) // 1000))  # x264enc: kbit/s
        return
    res = Gst.Structure.from_string("controls,video_bitrate=%d" % int(bps))
    enc.set_property("extra-controls", res[0] if isinstance(res, tuple) else res)


def set_profile(Gst, pipeline, cfg: Config, reduced: bool) -> None:
    width, height, fps = (cfg.low_width, cfg.low_height, cfg.low_fps) if reduced else (cfg.width, cfg.height, cfg.fps)
    pipeline.get_by_name("ratecaps").set_property("caps", Gst.Caps.from_string(f"video/x-raw,framerate={fps}/1"))
    pipeline.get_by_name("sizecaps").set_property(
        "caps", Gst.Caps.from_string(f"video/x-raw,width={width},height={height}"))
    log.warning("Qualitätsprofil: %s (%dx%d @ %d fps)", "REDUZIERT" if reduced else "normal", width, height, fps)


# --------------------------------------------------------------------------- Zustandsspeicher
def load_proven(path: str, max_age: int) -> int | None:
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if time.time() - float(data["ts"]) > max_age:
            return None
        return int(data["proven_bps"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def save_proven(path: str, bps: int) -> None:
    if not path:
        return
    try:
        directory = os.path.dirname(path) or "."
        with tempfile.NamedTemporaryFile("w", dir=directory, delete=False, encoding="utf-8") as tmp:
            json.dump({"proven_bps": int(bps), "ts": time.time()}, tmp)
        os.replace(tmp.name, path)
    except OSError as exc:
        log.warning("Zustandsdatei %s nicht schreibbar: %s", path, exc)


# --------------------------------------------------------------------------- Metriken
class RuntimeMetrics:
    FIELDS = (
        ("camerapi_sender_healthy", "Sender liefert innerhalb des Stall-Intervalls Frames", "gauge"),
        ("camerapi_frames_total", "Vom Encoder ausgegebene Frames", "counter"),
        ("camerapi_video_bitrate_kbps", "Ziel-Bitrate des Encoders in kbit/s (Sollwert, nicht gemessen)", "gauge"),
        ("camerapi_srt_send_rate_kbps", "Tatsächlich gesendete SRT-Rate in kbit/s (Differenz bytes-sent)", "gauge"),
        ("camerapi_srt_stats_available", "SRT packets-sent statistics field is available", "gauge"),
        ("camerapi_srt_callers", "Anzahl verbundener SRT-Caller", "gauge"),
        ("camerapi_srt_rtt_ms", "SRT Round-Trip-Time in Millisekunden", "gauge"),
        ("camerapi_srt_packets_sent_total", "SRT gesendete Pakete laut aktuellem Statistikzähler", "counter"),
        ("camerapi_srt_packets_retransmitted_total", "SRT erneut gesendete Pakete", "counter"),
        ("camerapi_srt_packets_lost_total", "SRT als verloren gemeldete Pakete", "counter"),
        ("camerapi_srt_packets_dropped_total", "SRT verworfene Pakete", "counter"),
        ("camerapi_controller_phase", "Regler-Phase: 0 Start, 1 Erholung, 2 Probe", "gauge"),
        ("camerapi_profile_reduced", "1 = reduziertes Qualitätsprofil aktiv", "gauge"),
        ("camerapi_last_frame_age_seconds", "Sekunden seit dem letzten Encoder-Frame", "gauge"),
    )

    def __init__(self, pi_id: str, stall_sec: int):
        self.pi_id, self.stall_sec = pi_id, stall_sec
        self.lock = threading.Lock()
        self.frames_total = 0
        self.last_frame: float | None = None
        self.v = {n: 0.0 for n, _, _ in self.FIELDS}

    def record_frame(self) -> None:
        with self.lock:
            self.frames_total += 1
            self.last_frame = time.monotonic()

    def mark_unhealthy(self) -> None:
        with self.lock:
            self.last_frame = None

    def update(self, **kw: float) -> None:
        with self.lock:
            for name, value in kw.items():
                self.v["camerapi_" + name] = float(value)

    def is_healthy(self) -> bool:
        with self.lock:
            return self.last_frame is not None and time.monotonic() - self.last_frame <= self.stall_sec

    def render(self) -> str:
        with self.lock:
            age = time.monotonic() - self.last_frame if self.last_frame is not None else self.stall_sec + 1
            values = dict(self.v)
            values["camerapi_sender_healthy"] = float(age <= self.stall_sec)
            values["camerapi_frames_total"] = float(self.frames_total)
            values["camerapi_last_frame_age_seconds"] = age
        labels = f'pi="{self.pi_id}"'
        lines = []
        for name, help_text, kind in self.FIELDS:
            lines += [f"# HELP {name} {help_text}", f"# TYPE {name} {kind}", f"{name}{{{labels}}} {values[name]:g}"]
        return "\n".join(lines) + "\n"


class MonitorHandler(BaseHTTPRequestHandler):
    def _send(self, code: int, body: bytes, ctype: str, head: bool = False) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _route(self, head: bool) -> None:
        metrics = self.server.metrics
        if self.path == "/healthz":
            ok = metrics.is_healthy()
            self._send(200 if ok else 503, b"ok\n" if ok else b"no encoder frames\n",
                       "text/plain; charset=utf-8", head)
        elif self.path == "/metrics":
            self._send(200, metrics.render().encode(), "text/plain; version=0.0.4; charset=utf-8", head)
        else:
            self._send(404, b"not found\n", "text/plain; charset=utf-8", head)

    def do_GET(self):  # noqa: N802
        self._route(False)

    def do_HEAD(self):  # noqa: N802
        self._route(True)

    def log_message(self, _format, *_args):
        return


class MonitoringServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, metrics):
        self.metrics = metrics
        super().__init__(address, MonitorHandler)


def start_monitoring(metrics: RuntimeMetrics, bind: str, port: int):
    if port == 0:
        return None
    try:
        server = MonitoringServer((bind, port), metrics)
    except OSError as exc:
        log.warning("HTTP-Monitoring auf %s:%d nicht verfügbar: %s", bind, port, exc)
        return None
    threading.Thread(target=server.serve_forever, name="camerapi-monitor", daemon=True).start()
    log.info("HTTP-Monitoring aktiv auf %s:%d (/healthz, /metrics)", bind, port)
    return server


# --------------------------------------------------------------------------- systemd
def sd_notify(msg: str) -> None:
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.connect(addr)
            sock.sendall(msg.encode())
    except OSError as exc:
        log.warning("sd_notify fehlgeschlagen: %s", exc)


class Health:
    """Überwacht den Encoder-Framefluss und füttert den Watchdog bei aktiver Capture-Pipeline."""

    def __init__(self, Gst, parse_elem, stall_sec, on_stall, status_cb, metrics):
        self.frames = self.seen = 0
        self.ready = False
        self.last_ok = time.monotonic()
        self.stall, self.on_stall, self.status_cb, self.metrics = stall_sec, on_stall, status_cb, metrics
        self._ok = Gst.PadProbeReturn.OK
        parse_elem.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, self._probe)

    def _probe(self, _pad, _info):
        self.frames += 1
        self.metrics.record_frame()
        return self._ok

    def tick(self) -> bool:
        now = time.monotonic()
        if self.frames != self.seen:
            self.seen, self.last_ok = self.frames, now
            if not self.ready:
                self.ready = True
                sd_notify("READY=1")
                log.info("Encoder liefert Frames - READY")
            sd_notify("WATCHDOG=1")
            sd_notify("STATUS=" + self.status_cb())
            return True
        if now - self.last_ok > self.stall:
            log.error("Keine Frames seit %s s - starte Capture-Pipeline neu", self.stall)
            self.on_stall()
            return False
        return True


# --------------------------------------------------------------------------- Transport-Tick
def sample_from_callers(callers) -> tuple[Sample, int]:
    primary = select_primary(callers)
    if primary is None:
        return Sample(False), 0
    return Sample(
        True,
        packets_sent=primary.get("packets-sent", 0.0),
        packets_retransmitted=primary.get("packets-retransmitted", 0.0),
        packets_lost=primary.get("packets-sent-lost", 0.0),
        packets_dropped=primary.get("packets-sent-dropped", 0.0),
        bytes_sent=primary.get("bytes-sent", 0.0),
        rtt_ms=primary.get("rtt-ms", 0.0),
        bandwidth_mbps=primary.get("bandwidth-mbps", 0.0),
    ), len(callers)


@dataclass
class SendRateMeter:
    """Misst die SRT-Senderate aus dem kumulativen bytes-sent-Zähler."""

    _prev_bytes: float | None = None
    _prev_t: float | None = None

    def update(self, sample: Sample, now: float) -> float:
        if not sample.connected:
            self._prev_bytes = self._prev_t = None
            return 0.0
        if self._prev_bytes is None or self._prev_t is None or sample.bytes_sent < self._prev_bytes:
            self._prev_bytes, self._prev_t = sample.bytes_sent, now
            return 0.0
        dt = max(now - self._prev_t, 0.5)
        rate_kbps = max(sample.bytes_sent - self._prev_bytes, 0.0) * 8 / dt / 1000
        self._prev_bytes, self._prev_t = sample.bytes_sent, now
        return rate_kbps


def video_bitrate_metric_kbps(cfg: Config, rate_bps: int) -> float:
    """H.264-Passthrough hat keinen lokalen Encoder-Sollwert."""
    return 0.0 if cfg.input_format == "h264" else rate_bps / 1000


# --------------------------------------------------------------------------- main
def run(cfg: Config, args) -> int:
    import gi

    gi.require_version("Gst", "1.0")
    from gi.repository import GLib, Gst

    Gst.init(None)
    for warning in check_platform(cfg, Gst, require_device=False):
        log.warning(warning)

    proven = load_proven(cfg.state_file, cfg.state_max_age_sec)
    ctl = None
    if not cfg.fixed:
        ctl = RateController(cfg.min_kbps * 1000, cfg.max_kbps * 1000, cfg.latency_ms, start_bps=cfg.start_bps,
                             proven_bps=proven, params=Params(bw_cap=cfg.bw_cap))
        start_bps = ctl.rate
    else:
        start_bps = cfg.max_kbps * 1000
    selector = ProfileSelector(cfg.low_below_kbps * 1000 if cfg.low_profile_enabled else 0,
                               down_after_s=cfg.low_down_after, up_after_s=cfg.low_up_after)

    if args.print_pipeline:
        print(build_pipeline(cfg, start_bps))
        return 0

    loop = GLib.MainLoop()
    rc = {"v": 0}

    def fail(code: int = 1) -> None:
        rc["v"] = code
        loop.quit()

    def guarded(name, callback):
        def wrapper():
            try:
                return callback()
            except Exception as exc:  # noqa: BLE001
                log.exception("FEHLER in %s: %s", name, exc)
                fail()
                return False
        return wrapper

    metrics = RuntimeMetrics(cfg.pi_id, cfg.stall_sec)
    metrics.update(video_bitrate_kbps=video_bitrate_metric_kbps(cfg, start_bps))
    monitor_server = start_monitoring(metrics, cfg.metrics_bind, cfg.metrics_port)
    for sig in (signal.SIGINT, signal.SIGTERM):
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, lambda: (loop.quit(), False)[1])

    mem = {"callers": 0, "saved_bps": proven or 0, "saved_at": 0.0, "last_log": 0.0, "last_state": "",
           "raw_done": False}
    phase_no = {STARTUP: 0, RECOVER: 1, PROBE: 2}
    send_rate_meter = SendRateMeter()
    runtime = {"pipeline": None, "enc": None, "sink": None, "health": None, "retry_pending": False,
               "waiting_for_device": False}

    def schedule_retry() -> None:
        if runtime["retry_pending"]:
            return
        runtime["retry_pending"] = True

        def retry() -> bool:
            runtime["retry_pending"] = False
            sd_notify("WATCHDOG=1")
            start_pipeline()
            return False

        GLib.timeout_add_seconds(1, retry)

    def recover_pipeline(reason: str) -> None:
        pipeline = runtime["pipeline"]
        if pipeline is None:
            return
        log.warning("%s; Capture-Pipeline wird in 1 s erneut gestartet", reason)
        runtime.update(pipeline=None, enc=None, sink=None, health=None)
        metrics.mark_unhealthy()
        metrics.update(srt_send_rate_kbps=0, srt_stats_available=0, srt_callers=0, srt_rtt_ms=0,
                       srt_packets_sent_total=0, srt_packets_retransmitted_total=0,
                       srt_packets_lost_total=0, srt_packets_dropped_total=0)
        send_rate_meter.update(Sample(False), time.monotonic())
        try:
            pipeline.get_bus().remove_signal_watch()
        except Exception:
            log.exception("GStreamer-Bus-Watch konnte nicht beendet werden")
        try:
            pipeline.set_state(Gst.State.NULL)
        except Exception:
            log.exception("Capture-Pipeline konnte nicht angehalten werden")
        sd_notify("STATUS=Warte auf Videokamera")
        schedule_retry()

    def on_message(candidate, _bus, msg):
        if runtime["pipeline"] is not candidate:
            return True
        if msg.type == Gst.MessageType.ERROR:
            err, dbg = msg.parse_error()
            log.error("%s (%s)", err.message, dbg)
            hint = v4l2_buffer_size_hint(cfg.input_format, err.message)
            if hint:
                log.error("%s", hint)
            recover_pipeline("GStreamer-Fehler")
        elif msg.type == Gst.MessageType.EOS:
            recover_pipeline("GStreamer-EOS")
        elif msg.type == Gst.MessageType.WARNING and cfg.debug:
            warn, dbg = msg.parse_warning()
            log.warning("GStreamer: %s (%s)", warn.message, dbg)
        return True

    def start_pipeline() -> None:
        if cfg.input_format in {"mjpeg", "raw", "h264"} and not os.path.exists(cfg.device):
            if not runtime["waiting_for_device"]:
                log.warning("Videogerät %s nicht verfügbar - Monitoring bleibt aktiv; warte auf Kamera", cfg.device)
                runtime["waiting_for_device"] = True
            metrics.mark_unhealthy()
            sd_notify("STATUS=Warte auf Videokamera")
            schedule_retry()
            return

        try:
            description = build_pipeline(cfg, ctl.rate if ctl else start_bps)
            log.debug("Pipeline: %s", description)
            pipeline = Gst.parse_launch(description)
            enc = pipeline.get_by_name("enc")
            sink = pipeline.get_by_name("sink")
            parse = pipeline.get_by_name("parse")
            runtime.update(pipeline=pipeline, enc=enc, sink=sink)
            runtime["health"] = Health(
                Gst, parse, cfg.stall_sec,
                lambda: recover_pipeline(f"Keine Frames seit {cfg.stall_sec} s"),
                status, metrics,
            )
            bus = pipeline.get_bus()
            bus.add_signal_watch()
            bus.connect("message", lambda source, msg: on_message(pipeline, source, msg))
            if pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
                recover_pipeline("GStreamer-Pipeline konnte nicht gestartet werden")
                return
            if runtime["waiting_for_device"]:
                log.info("Videogerät %s wieder verfügbar - starte Bildübertragung", cfg.device)
            runtime["waiting_for_device"] = False
            log.info("Capture-Pipeline gestartet")
            sd_notify("STATUS=Capture-Pipeline aktiv")
        except Exception:
            log.exception("Capture-Pipeline konnte nicht gestartet werden")
            if runtime["pipeline"] is not None:
                recover_pipeline("Pipeline-Start fehlgeschlagen")
            else:
                metrics.mark_unhealthy()
                schedule_retry()

    def transport_tick() -> bool:
        now = time.monotonic()
        sink = runtime["sink"]
        if sink is None:
            send_rate_meter.update(Sample(False), now)
            return True
        stats = sink.get_property("stats")
        if cfg.debug and not mem["raw_done"] and stats is not None:
            mem["raw_done"] = True
            log.debug("RAW-STATS: %s", stats.to_string())
        callers = read_callers(stats)
        sample, n_callers = sample_from_callers(callers)
        send_kbps = send_rate_meter.update(sample, now)
        if n_callers > 1 and mem["callers"] != n_callers:
            log.warning("%d SRT-Caller verbunden - der Regler folgt dem am längsten verbundenen.", n_callers)
        mem["callers"] = n_callers

        rate = ctl.rate if ctl else start_bps
        if ctl:
            d = ctl.update(sample, now)
            if d.changed:
                apply_bitrate(Gst, cfg, runtime["enc"], d.rate_bps)
            rate = d.rate_bps
            line = (f"{d.state:5s} rate={rate / 1000:6.0f} kbit/s send={d.send_kbps:6.0f} rtt={d.rtt_ms:5.0f} ms "
                    f"loss={d.loss * 100:4.1f} % dropped={d.dropped} phase={d.phase}")
            noteworthy = d.state in {"SOFT", "HARD", "NEW"} or (d.state == "UP" and mem["last_state"] != "UP")
            if noteworthy or now - mem["last_log"] >= 10:
                log.info(line)
                mem["last_log"] = now
            else:
                log.debug(line)
            mem["last_state"] = d.state
            if ctl.proven_bps and abs(ctl.proven_bps - mem["saved_bps"]) > 0.05 * max(mem["saved_bps"], 1) \
                    and now - mem["saved_at"] >= 15:
                save_proven(cfg.state_file, ctl.proven_bps)
                mem["saved_bps"], mem["saved_at"] = ctl.proven_bps, now
            if cfg.low_profile_enabled:
                change = selector.update(rate, now)
                if change is not None:
                    set_profile(Gst, runtime["pipeline"], cfg, change)

        metrics.update(
            video_bitrate_kbps=video_bitrate_metric_kbps(cfg, rate),
            srt_send_rate_kbps=send_kbps, srt_stats_available=int(bool(callers)),
            srt_callers=n_callers, srt_rtt_ms=sample.rtt_ms, srt_packets_sent_total=sample.packets_sent,
            srt_packets_retransmitted_total=sample.packets_retransmitted, srt_packets_lost_total=sample.packets_lost,
            srt_packets_dropped_total=sample.packets_dropped,
            controller_phase=phase_no.get(ctl.phase, 0) if ctl else 0,
            profile_reduced=int(selector.reduced),
        )
        return True

    GLib.timeout_add_seconds(1, guarded("Transport-Tick", transport_tick))

    def status() -> str:
        if runtime["pipeline"] is None:
            return "Warte auf Videokamera"
        return f"{ctl.rate // 1000} kbit/s adaptiv" if ctl else f"{start_bps // 1000} kbit/s fix"

    def health_tick() -> bool:
        health = runtime["health"]
        if health is not None:
            health.tick()
        return True

    GLib.timeout_add_seconds(1, guarded("Health-Check", health_tick))

    log.info("Start: pi=%s eingang=%s encoder=%s %dx%d@%d srt=%s:%d latency=%d ms "
             "bitrate=%s start=%d kbit/s", cfg.pi_id, cfg.input_format,
             cfg.encoder if cfg.input_format != "h264" else "(durchgereicht)", cfg.width, cfg.height, cfg.fps,
             cfg.bind, cfg.port, cfg.latency_ms,
             "fix" if cfg.fixed else f"{cfg.min_kbps}-{cfg.max_kbps} kbit/s", start_bps // 1000)
    sd_notify("READY=1\nSTATUS=Monitoring aktiv; warte auf Videokamera")
    start_pipeline()
    try:
        loop.run()
    except Exception as exc:  # noqa: BLE001
        log.exception("FEHLER in der Hauptschleife: %s", exc)
        rc["v"] = 1
    finally:
        # Hängt das Herunterfahren (z. B. blockierter v4l2-ioctl), hart beenden -> systemd startet neu
        killer = threading.Timer(8.0, lambda: os._exit(rc["v"] or 1))
        killer.daemon = True
        killer.start()
        sd_notify("STOPPING=1")
        pipeline = runtime["pipeline"]
        if pipeline is not None:
            pipeline.get_bus().remove_signal_watch()
            pipeline.set_state(Gst.State.NULL)
        if ctl and ctl.proven_bps:
            save_proven(cfg.state_file, ctl.proven_bps)
        if monitor_server is not None:
            monitor_server.shutdown()
            monitor_server.server_close()
    return rc["v"]


def check(cfg: Config) -> int:
    import gi

    gi.require_version("Gst", "1.0")
    from gi.repository import Gst

    Gst.init(None)
    model = read_pi_model()
    print(f"Plattform: {model or 'unbekannt (kein Raspberry Pi?)'}")
    try:
        warnings = check_platform(cfg, Gst, model)
    except ConfigError as exc:
        print(f"FEHLER: {exc}")
        return EXIT_CONFIG
    for warning in warnings:
        print(f"WARNUNG: {warning}")
    print("OK: Konfiguration und Plattform sind gültig.")
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        cfg, args = parse_config(argv)
    except ConfigError as exc:
        sys.stderr.write(f"Konfigurationsfehler: {exc}\n")
        return EXIT_CONFIG
    setup_logging(cfg.debug)
    try:
        if args.check:
            return check(cfg)
        return run(cfg, args)
    except DeviceUnavailable as exc:
        log.error("%s", exc)
        return 1
    except ConfigError as exc:
        log.error("Konfigurationsfehler: %s", exc)
        return EXIT_CONFIG


if __name__ == "__main__":
    sys.exit(main())
