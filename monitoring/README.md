# Monitoring

## Auf jedem Pi

    sudo bash install.sh

Jeder Pi wird gleich eingerichtet: `.env` kommt aus `config/srt-sender.env.example` (alte Datei wird als
`.env.bak-<Zeit>` gesichert, `CAMERAPI_KEEP_ENV=1` behält sie). `camerapi-push` sendet die Werte per remote_write an
`MONITOR_URL` (in `deploy/camerapi-push.service`), mit dem Hostnamen als `pi` und der Tailscale-IP als `instance`.
**Jeder Pi braucht einen eigenen Hostnamen.**

## Grafana-VM (einmalig von Hand)

1. `sudo apt install prometheus`
2. In `/etc/default/prometheus` setzen: `ARGS="--web.enable-remote-write-receiver"`
3. `sudo systemctl restart prometheus`
4. In Grafana Prometheus als Datenquelle anlegen (`http://localhost:9090`), `camerapi-kacheln.json` importieren.

Scrape-Jobs für die Pis sind nicht nötig; früher eingetragene `camerapi`-Jobs entfernen.
Port 9090 nur im Tailnet/LAN erreichbar lassen. Neue Pis erscheinen automatisch als Kachel.

| Kachel | Bedeutung |
|---|---|
| Grün | alles in Ordnung |
| Gelb | ab 70 °C, ab 2 % Paketverlust, RTT ab 200 ms, verworfene Pakete, Bitrate bis 3150 kbit/s, Unterspannung seit dem Start |
| Orange | reduziertes Profil (720p) aktiv |
| Rot | ab 80 °C, ab 10 % Verlust, Unterspannung, Drosselung, Sender nicht erreichbar, keine Frames, kein Empfänger |
| Grau | Pi nicht erreichbar |

- Ein Pi, der länger als 24 Stunden nichts sendet, verschwindet aus dem Dashboard.
- Die 3150 kbit/s gelten für `MIN_KBPS=3000`.
- Der 720p-Fallback greift nur, wenn `LOW_PROFILE_BELOW_KBPS` mindestens `MIN_KBPS` ist.
- Der Pi 4 meldet Unterspannung nur als Ja/Nein, die 5-V-Spannung kann er nicht messen.

## HTTP-Endpunkte des Senders

- `/healthz` liefert HTTP 200 nur, solange Encoder-Frames innerhalb von `STALL_SEC` ankommen, sonst 503.
- `/metrics` liefert Prometheus-Metriken (siehe Tabelle unten).

## Hinweis zu den alten Beispieldateien

`alerts.yml.example`, `prometheus.yml.example`, `targets.example.yml` und `camerapi-srt-dashboard.json` sind für die
Abfrage durch den Server geschrieben. Beim Push-Setup lösen die Alerts für ausgefallene Pis nicht aus.
Uptime Kuma braucht zusätzlich `METRICS_BIND` auf der Tailscale-IP (der Installer setzt `127.0.0.1`).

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
