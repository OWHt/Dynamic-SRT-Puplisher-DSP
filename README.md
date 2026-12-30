# Dynamic SRT Publisher (DSP) – adaptiver SRT-Sender für Raspberry Pi 4

Python/GStreamer-Dienst, der **eine** Videoquelle (USB-/HDMI-Capture) per **SRT** über LTE sendet – mit **fester Latenz**
und **bestmöglicher, automatisch geregelter Bitrate**. Der Pi ist SRT-Listener; der Server verbindet sich als Caller.
Bricht die Verbindung zum Server ab, läuft der Sender einfach weiter und nimmt den nächsten Verbindungsaufbau an.

```
 HDMI/USB-Capture ──► Raspberry Pi 4 (GStreamer, SRT-Listener :8001) ◄── LTE + Tailscale/WireGuard ◄── Server (SRT-Caller)
                       Encoder · adaptive Bitrate · Watchdog                                          z. B. nginx → HDMI
                       /healthz · /metrics ──► Uptime Kuma / Prometheus / Grafana
```

## Installation mit Monitoring (ein Aufruf)

Auf der Grafana-VM im Projektordner:

    sudo PI_USER=<ssh-benutzer> bash install.sh all

Richtet Prometheus und das Kachel-Dashboard ein und installiert danach Sender und Monitoring per SSH auf
`camerapi1`–`camerapi4` (Streams werden dabei kurz unterbrochen). Nur ein Pi: `sudo bash install.sh`.
Nur die VM: `sudo bash install.sh server`. Andere Pi-Namen: `PIS="..."` setzen und die Namen im Dashboard anpassen.
Port 9100 (node_exporter) und 9108 nur im Tailnet/LAN erreichbar lassen.

## Unterstützte Hardware

| Hardware | Status | Hinweis |
|---|---|---|
| **Raspberry Pi 4** | ✅ **unterstützt**| Nutzt den H.264-**Hardware**-Encoder `v4l2h264enc`. |
| **Raspberry Pi 5** | ⛔ **Standard-Konfiguration läuft nicht** | Der Pi 5 hat **keinen H.264-Hardware-Encoder**; `v4l2h264enc` existiert dort nicht. Der Dienst beendet sich mit Exit-Code 78 und einer klaren Meldung und startet **nicht** endlos neu. Nur mit `ENCODER=x264enc`. |
| x86-PC / Entwicklungsrechner | 🧪 nur zum Entwickeln | `ENCODER=x264enc`, optional `INPUT_FORMAT=test` (Testbild ohne Kamera). |

Der Installer erkennt den Pi 5, warnt und trägt `ENCODER=x264enc` in die neue `.env` ein. `--check` (siehe unten) prüft die
Plattform, bevor der Dienst läuft.

### CPU-Last durch MJPEG-Dekodierung

Die meisten günstigen HDMI-Capture-Sticks liefern 1080p30 nur als **MJPEG**. Der Pi muss das mit `jpegdec` **in Software**
dekodieren und mit `videoconvert` umrechnen – bei 1080p30 ist das auf dem Pi 4 **erhebliche CPU-Last**. Die Alternativen
(`INPUT_FORMAT`) haben jeweils Nachteile:

| `INPUT_FORMAT` | Wer rechnet? | Vorteil | Nachteil / Voraussetzung |
|---|---|---|---|
| `mjpeg` (Standard) | Pi dekodiert JPEG (CPU) | funktioniert mit praktisch jeder Capture-Karte, auch USB 2 | hohe CPU-Last bei 1080p30 |
| `raw` (YUY2/NV12) | Pi: nur Farbraum-Umrechnung | kein JPEG-Decoder, deutlich weniger CPU | **braucht viel USB-Bandbreite**: 1080p30 YUY2 ≈ 995 Mbit/s, NV12 ≈ 746 Mbit/s. USB 2.0 (480 Mbit/s brutto) reicht dafür **nicht**; nur mit USB 3 und passender Karte oder bei kleinerer Auflösung/FPS. |
| `h264` | Capture-Karte kodiert | Pi muss weder dekodieren noch kodieren | **keine adaptive Bitrate** (die Karte bestimmt sie) – der Regler ist dann aus; nur feste SRT-Latenz und Wiederverbindung wirken. Bildqualität hängt vom Encoder der Karte ab. Der V4L2-Treiber muss außerdem eine gültige Buffer-Groesse (`sizeimage`) melden. Bei `sizeimage=0` bricht `v4l2src` ab; das lässt sich nicht in der Sender-Pipeline beheben. |
| `test` | – | Testbild ohne Kamera | nur für Inbetriebnahme/Empfängertest |

Prüfe mit `v4l2-ctl --list-formats-ext -d /dev/video0`, welche
Formate in welcher Auflösung/FPS angeboten werden. Für H.264 zusätzlich das aktive Format samt Puffergröße mit
`v4l2-ctl --get-fmt-video -d /dev/video0` prüfen. Meldet der Treiber `Size Image: 0`, kann der Sender die nötige
Puffergröße nicht sicher erraten: Treiber/Firmware korrigieren oder MJPEG verwenden. Miss auch die CPU-Last
(`top`, `vcgencmd measure_temp`). Liefert deine
Karte 1080p30 nur als MJPEG, ist `mjpeg` die einzige Option – dann hilft nur eine geringere Auflösung/FPS.

## Sicherheit

Der SRT-Stream ist **nicht verschlüsselt**.
Netz (Tailscale/WireGuard), `SRT_BIND` auf die IP dieses Netzes setzen und Ports (8001, 9108) per Firewall auf Server und
Monitoring-Host beschränken. `SRT_BIND=0.0.0.0` (Standard) lauscht auf allen Schnittstellen, auch auf der LTE-Seite.

## Installation

ToDo: für die Pis 4B einen Branch fixeieren. (Wenn ich Lust hab^^)
```bash
curl -fsSL "https://raw.githubusercontent.com/OWHt/Dynamic-SRT-Puplisher-DSP/<TAG-ODER-COMMIT>/install.sh" \
  | sudo CAMERAPI_REF=<TAG-ODER-COMMIT> bash
```

Ohne `CAMERAPI_REF` wird `main` installiert (der Installer warnt dann). Bei Updates kann derselbe Befehl erneut laufen;
eine vorhandene `/opt/camerapi/.env` bleibt erhalten, neue Optionen werden gemeldet. Ein Update startet den Dienst neu
(kurze Stream-Unterbrechung); mit `CAMERAPI_NO_RESTART=1` bleibt der laufende Dienst unberührt.

Der Installer legt unter `/opt/camerapi/` ab: die drei Python-Module (`srt_sender_adaptive.py`, `rate_controller.py`,
`srt_stats.py`), `.env` (lokale Einstellungen, Rechte 0600), `.env.example`, die systemd-Unit und `monitoring/`. Zum Schluss
führt er `--check` aus und zeigt Probleme sofort an.

Pro Pi mindestens `PI_ID` und `VIDEO_DEVICE` (am besten `/dev/v4l/by-id/...`) prüfen. Alle Optionen sind in
`config/srt-sender.env.example` kommentiert. Die `.env` verwendet einfache `KEY=value`-Zeilen (keine Shell-Syntax).

## Konfiguration (Auszug)

| Variable | Standard | Bedeutung |
|---|---|---|
| `INPUT_FORMAT` | `mjpeg` | `mjpeg`, `raw`, `h264`, `test` (siehe oben) |
| `ENCODER` | `v4l2h264enc` | `v4l2h264enc` = Pi-4-Hardware, `x264enc` = Software (experimentell) |
| `X264_PRESET` | `ultrafast` | nur `x264enc`: `ultrafast`, `superfast`, `veryfast` |
| `X264_THREADS` | `0` | nur `x264enc`: Encoder-Threads, `0` = automatisch |
| `VIDEO_WIDTH/HEIGHT/FPS` | 1920/1080/25 | Eingangsformat |
| `SRT_BIND` / `SRT_PORT` | `0.0.0.0` / `8001` | Listener |
| `SRT_LATENCY_MS` | `800` | feste SRT-Latenz |
| `MIN_KBPS` / `MAX_KBPS` | `3000` / `10000` | Bereich des Reglers |
| `START_KBPS` | `0` | 0 = automatisch (70 % der zuletzt bewährten Rate, sonst `MIN_KBPS`); ein expliziter Wert gilt auch nach (Wieder-)Verbindung |
| `FIXED_MODE` | `0` | `1` = Regler aus, konstant `MAX_KBPS` |
| `STALL_SEC` | `10` | keine Frames so lange → Selbstbeendigung → Neustart |
| `METRICS_BIND` / `METRICS_PORT` | `127.0.0.1` / `9108` | Monitoring (`0` = aus) |
| `LOW_PROFILE_BELOW_KBPS` | `0` | experimentell: Qualitäts-Fallback (aus) |

**Latenz einstellen:** Faustregel für SRT ist mindestens das 4-Fache der RTT, auf Funkstrecken mit Verlusten eher mehr. Die
tatsächlich wirksame Latenz ist das Maximum aus Sender- und Empfängereinstellung – am Caller (Server) also **nicht
kleiner** setzen als hier.

## Der Bitraten-Regler

Details und Parameter stehen in `src/rate_controller.py`. Einmal pro Sekunde wertet der Sender die SRT-Statistik des
verbundenen Callers aus:

- **Start:** nicht mehr auf dem Maximum, sondern beim Minimum bzw. bei 70 % der zuletzt bewährten Rate (wird über Neustarts
  hinweg gespeichert). Danach **Slow Start** (×1,25 pro Sekunde) bis zum ersten Überlastsignal.
- **Überlast hart** (SRT verwirft Pakete oder RTT > 50 % der Latenz): Bitrate ×0,6. **Weich** (Retransmits/Verluste > 3 %
  oder RTT > 2 × Basis-RTT + 80 ms): ×0,8. Die Basis-RTT ist das Minimum der letzten 30 s. Nach einer Absenkung gibt es 1 s
  „Beruhigungszeit“ (keine Kaskade durch verzögert abklingende Signale) und 6 s Sperre gegen Anheben.
- **Erholung:** schnell zurück auf 90 % der Rate vor der Absenkung (je Sekunde 30 % der Lücke), danach vorsichtig weiter
  (+50 kbit/s oder 2 %, der Schritt wächst mit ungestörter Dauer bis auf das 4-Fache).
- **Tatsächliche Senderate:** aus `bytes-sent` berechnet. Füllt der Encoder das Ziel nicht (z. B. statisches Bild), wird das
  Ziel nicht weiter angehoben, und eine Absenkung bezieht sich auf die real gesendete Rate.
- Bei mehreren verbundenen Callern folgt der Regler dem am längsten verbundenen; `camerapi_srt_callers` zeigt die Anzahl.

Die libsrt-Bandbreitenschätzung (`bandwidth-mbps`) wird standardmäßig **nicht** genutzt, weil sie auf Funkstrecken extrem
schwankt (`BW_CAP=1` aktiviert sie experimentell). Einen Sendepuffer-Füllstand stellt GStreamers `srtsink` nicht bereit.

### Experimentell: Qualitäts-Fallback

Mit `LOW_PROFILE_BELOW_KBPS=<kbit/s>` wechselt der Sender bei dauerhaft niedriger Bitrate auf ein kleineres Profil
(`LOW_WIDTH`×`LOW_HEIGHT` @ `LOW_FPS`, Standard 720p15) und bei Erholung (≥ 1,5 × Schwelle, 30 s) zurück. Das Umschalten läuft
im laufenden Stream (Caps-Wechsel vor dem Encoder). **Mit `x264enc` ist das getestet; ob der Pi-4-Hardware-Encoder
`v4l2h264enc` einen Auflösungswechsel im Betrieb sauber übersteht, ist NICHT getestet.** Fällt der Encoder aus, greift der
Frame-Watchdog (Neustart im Hauptprofil). Standardmäßig aus.

## Dienst, Fehlerverhalten und Prüfung

Dienst `srt-sender`: `Restart=always`, unbegrenzte Neustartversuche nach Abstürzen, Watchdog-Timeouts und Frame-Stalls;
**ausgenommen** Exit-Code 78 (Konfigurationsfehler/nicht unterstützte Hardware) – ein Neustart würde dort nichts ändern.
Fehlt das konfigurierte Videogerät, beendet sich der Sender mit Exit-Code 1; systemd versucht den Start nach 3 Sekunden
erneut. `--check` meldet ein fehlendes Gerät weiterhin als Konfigurationsfehler.

```bash
systemctl status srt-sender
journalctl -u srt-sender -f
curl -i http://127.0.0.1:9108/healthz
curl http://127.0.0.1:9108/metrics

# Konfiguration und Plattform prüfen (ohne den Dienst zu starten):
sudo python3 /opt/camerapi/srt_sender_adaptive.py --env-file /opt/camerapi/.env --check
# Pipeline ansehen:
sudo python3 /opt/camerapi/srt_sender_adaptive.py --env-file /opt/camerapi/.env --print-pipeline
```

`READY=1` und `/healthz` bestätigen nur, dass Encoder-Ausgabepuffer ankommen. Dass der Empfänger den Stream dekodiert,
bestätigen sie nicht; `camerapi_srt_callers` zeigt immerhin, ob ein Empfänger verbunden ist.

Logs: Der Regler schreibt bei Zustandswechseln und höchstens alle 10 s eine Zeile (nicht mehr jede Sekunde); mit `DEBUG=1`
jede Sekunde sowie die rohe SRT-Statistik. Unter systemd erscheinen Meldungen mit passender Priorität im Journal.

**Empfänger testen** (Rechner mit GStreamer, `<PI-IP>` anpassen):

```bash
gst-launch-1.0 srtsrc uri="srt://<PI-IP>:8001?mode=caller&latency=800" ! tsdemux ! h264parse ! avdec_h264 ! autovideosink
```

## Monitoring

Siehe [`monitoring/README.md`](monitoring/README.md): Uptime Kuma, Prometheus (`file_sd`, Alert-Regeln) und das
Grafana-Dashboard. Metriken u. a.: Sollbitrate, **gemessene** Senderate, RTT, Paketzähler, verbundene Caller, Regler-Phase.

## Entwicklung und Tests

```bash
python3 -m unittest discover -s tests -p "test_*.py"   # Unit-Tests (Regler, Statistik-Parser, Konfiguration)
python3 tests/e2e_loopback.py                          # Ende-zu-Ende mit Testbild + x264enc + SRT-Loopback
python3 tests/simulate_link.py                         # Regler-Vergleich alt/neu in einer LTE-Simulation
```

Der E2E-Test benötigt GStreamer mit den Plugin-Paketen base/good/bad/ugly und `python3-gi`.

### Was getestet ist – und was nicht

- Regler-Logik (Unit-Tests, Simulation), Statistik-Parser gegen **echte** `srtsink`-Ausgabe (GStreamer 1.24.2),
  Konfiguration/Plattformprüfung, Pipelines mit Testbild + `x264enc`, SRT-Loopback inkl. Metriken, sauberes Beenden,
  Profilwechsel im laufenden Stream (mit `x264enc`).
- **Nicht** getestet: `v4l2h264enc` und die Capture-Pipeline auf echter Pi-Hardware, echtes LTE, die
  systemd-Unit auf einem Pi (Härtungsoptionen), Raspberry Pi 5, Capture-Karten im Modus `raw`/`h264`. Die Simulation
  ist ein Modell, keine Messung.

## Für Faule: 

**env** liegt unter /opt/camerapi/.env

## Lizenz

MIT, siehe [`LICENSE`](LICENSE).
