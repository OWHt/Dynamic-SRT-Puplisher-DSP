# Monitoring

Der Sender stellt zwei HTTP-Endpunkte auf `METRICS_BIND:METRICS_PORT` bereit (Standard `127.0.0.1:9108`):

- `/healthz` liefert HTTP 200 nur, solange Encoder-Frames innerhalb von `STALL_SEC` ankommen, sonst 503. Der Sender
  und `/metrics` bleiben auch ohne angeschlossene Kamera aktiv; nach erneutem Anschluss startet er die Pipeline
  automatisch wieder.
- `/metrics` liefert Prometheus-Metriken (siehe Tabelle).

Für Zugriff von außen `METRICS_BIND` auf die **Tailscale-/WireGuard-IP** des Pi setzen und Port 9108 per Firewall auf den
Monitoring-Server beschränken. Die Endpunkte sind unauthentifiziertes HTTP.

## Uptime Kuma

Pro Pi einen HTTP(s)-Monitor anlegen, benannt nach der festen Zuordnung, z. B. `pi-01 / camera-left`.
Ziel `http://<PI-IP>:9108/healthz`, erwartet HTTP 200. Beim Booten eine kleine Wiederholungstoleranz einplanen:
der Endpunkt bleibt 503, bis der erste Frame da ist.

Das prüft den Capture-/Encoder-Frame-Fluss, **nicht** die Dekodierung beim Empfänger. Ohne Kamera bleibt der Monitor
erreichbar und zeigt HTTP 503, bis wieder Frames ankommen. Für Ende-zu-Ende-Alarme
zusätzlich den Empfangsserver prüfen (oder die Metrik `camerapi_srt_callers`, siehe unten).

## Prometheus, Alerts und Grafana

1. `prometheus.yml.example` als Grundlage für die Prometheus-Konfiguration nehmen. Die Pis stehen in
   `targets.example.yml` (als `targets.yml` ablegen, `file_sd`): neue Pis eintragen genügt, Prometheus liest die Datei
   automatisch neu ein, kein Reload.
2. `alerts.yml.example` als `alerts.yml` ablegen (Regeln: Pi unerreichbar, keine Encoder-Frames, kein Empfänger
   verbunden, Bitrate dauerhaft am Minimum, SRT-Drops, reduziertes Profil). Den Schwellwert in `CameraPiBitrateAtFloor`
   an `MIN_KBPS` anpassen. Die Regeln wurden nicht mit `promtool` geprüft.
3. In Grafana Prometheus als Datenquelle hinzufügen und `camerapi-srt-dashboard.json` importieren.

## Metriken

| Metrik | Bedeutung |
|---|---|
| `camerapi_sender_healthy` | 1 = Encoder liefert Frames |
| `camerapi_frames_total` | ausgegebene Frames (Counter) |
| `camerapi_last_frame_age_seconds` | Alter des letzten Frames |
| `camerapi_video_bitrate_kbps` | **Sollwert** der Encoder-Bitrate (Regler-Ausgang); bei `INPUT_FORMAT=h264` ohne lokalen Encoder immer 0 |
| `camerapi_srt_send_rate_kbps` | **gemessene** SRT-Senderate aus `bytes-sent` (inkl. TS-/SRT-Header, ca. 1,15 × Video), auch im Fixed- und H.264-Passthrough-Modus |
| `camerapi_srt_callers` | verbundene SRT-Caller (0 = kein Empfänger) |
| `camerapi_srt_stats_available` | 1 = SRT-Statistik eines Callers vorhanden |
| `camerapi_srt_rtt_ms` | SRT-Round-Trip-Time |
| `camerapi_srt_packets_sent_total` / `_retransmitted_total` / `_lost_total` / `_dropped_total` | Paketzähler des primären Callers (setzen sich bei neuer Verbindung zurück; `rate()` kommt damit klar) |
| `camerapi_controller_phase` | 0 Start (Slow Start), 1 Erholung, 2 Probe |
| `camerapi_profile_reduced` | 1 = reduziertes Qualitätsprofil aktiv |

`camerapi_srt_callers` ist der günstigste Hinweis auf „kommt beim Server an“: solange ein Caller verbunden ist, besteht
die SRT-Verbindung. Ob der Empfänger den Stream auch dekodiert, zeigt nur eine Prüfung am Empfangsserver.
