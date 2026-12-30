#!/usr/bin/env bash
# Installer für den adaptiven SRT-Sender (Raspberry Pi 4; Raspberry Pi 5 nur experimentell).
#
# Empfohlen: auf ein festes Release/einen festen Commit pinnen statt "main" zu laden:
#   curl -fsSL https://raw.githubusercontent.com/OWHt/Dynamic-SRT-Puplisher-DSP/<TAG-ODER-COMMIT>/install.sh \
#     | sudo CAMERAPI_REF=<TAG-ODER-COMMIT> bash
#
# Aus einem lokalen Projektordner (sudo ./install.sh) werden die Dateien DIESES Ordners
# installiert, ohne Download. Mit gesetztem CAMERAPI_REF wird immer von GitHub geladen.
#
# Umgebungsvariablen:
#   CAMERAPI_REF=<tag|branch|commit>   Version, die installiert wird (Standard: main)
#   CAMERAPI_NO_RESTART=1              Dienst nach Update NICHT neu starten (Stream bleibt ungestört)
set -Eeuo pipefail
 
REPOSITORY="OWHt/Dynamic-SRT-Puplisher-DSP"
REF="${CAMERAPI_REF:-main}"
APP_DIR="/opt/camerapi"
SERVICE_PATH="/etc/systemd/system/srt-sender.service"
TEMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TEMP_DIR"' EXIT
 
fail() {
    printf 'ERROR: %s\n' "$*" >&2
    exit 1
}
 
warn() {
    printf 'WARNING: %s\n' "$*" >&2
}
 
if [[ "${EUID}" -ne 0 ]]; then
    fail "Run this installer as root, for example: curl ... | sudo bash"
fi
 
for command_name in apt-get curl tar systemctl install; do
    command -v "$command_name" >/dev/null 2>&1 || fail "Required command not found: $command_name"
done
 
if [[ ! -r /etc/os-release ]] || ! grep -Eq '^(ID|ID_LIKE)=.*(debian|raspbian)' /etc/os-release; then
    fail "This installer supports Debian-based Raspberry Pi OS only."
fi
 
PI_MODEL=""
if [[ -r /proc/device-tree/model ]]; then
    PI_MODEL="$(tr -d '\0' </proc/device-tree/model)"
fi
IS_PI5=0
[[ "$PI_MODEL" == *"Raspberry Pi 5"* ]] && IS_PI5=1
if [[ -n "$PI_MODEL" ]]; then
    printf 'Detected hardware: %s\n' "$PI_MODEL"
fi
if [[ "$IS_PI5" -eq 1 ]]; then
    warn "Raspberry Pi 5 has NO H.264 hardware encoder (v4l2h264enc does not exist there)."
    warn "Only the Raspberry Pi 4 is supported with the hardware encoder. Falling back to the experimental"
    warn "software encoder (ENCODER=x264enc, high CPU load, not tested on Pi 5 hardware)."
fi
 
PACKAGES=(
    ca-certificates
    prometheus-node-exporter
    prometheus-node-exporter-collectors-   # "-" am Ende = nicht installieren
    prometheus   # läuft nur im Agent-Modus (camerapi-push)
    curl
    python3
    python3-gi
    gir1.2-gstreamer-1.0
    gir1.2-gst-plugins-base-1.0
    gstreamer1.0-tools
    gstreamer1.0-plugins-base
    gstreamer1.0-plugins-good
    gstreamer1.0-plugins-bad
    gstreamer1.0-plugins-ugly   # x264enc (Software-Encoder)
)
apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y "${PACKAGES[@]}"
 
# Liegt das Skript in einem Projektordner, dessen Dateien verwenden.
# Bei "curl ... | sudo bash" ist BASH_SOURCE leer -> Download.
LOCAL_DIR=""
if [[ -z "${CAMERAPI_REF:-}" && -f "${BASH_SOURCE[0]:-}" ]]; then
    LOCAL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fi
 
if [[ -n "$LOCAL_DIR" && -f "$LOCAL_DIR/src/srt_sender_adaptive.py" ]]; then
    SOURCE_DIR="$LOCAL_DIR"
    REF="lokal: $LOCAL_DIR"
    printf 'Installing from local folder %s\n' "$LOCAL_DIR"
else
    if [[ "$REF" == "main" ]]; then
        warn "Installing the moving 'main' branch. For reproducible installs set CAMERAPI_REF to a tag or commit."
    fi
    ARCHIVE_URL="https://github.com/${REPOSITORY}/archive/${REF}.tar.gz"
    curl --fail --location --silent --show-error "$ARCHIVE_URL" --output "$TEMP_DIR/source.tar.gz" \
        || fail "Could not download ${REPOSITORY} (${REF}) from GitHub."
    mkdir "$TEMP_DIR/source"
    tar -xzf "$TEMP_DIR/source.tar.gz" --strip-components=1 -C "$TEMP_DIR/source"
    SOURCE_DIR="$TEMP_DIR/source"
fi
 
for required_file in \
    src/srt_sender_adaptive.py \
    src/rate_controller.py \
    src/srt_stats.py \
    deploy/srt-sender.service \
    deploy/camerapi-power.sh \
    deploy/camerapi-power.service \
    deploy/camerapi-power.timer \
    deploy/camerapi-push.sh \
    deploy/camerapi-push.service \
    config/srt-sender.env.example \
    install.sh \
    README.md \
    LICENSE; do
    [[ -f "$SOURCE_DIR/$required_file" ]] || fail "Repository archive is missing $required_file"
done
 
getent group video >/dev/null || fail "The video group is missing; install the Raspberry Pi video device packages first."
if ! id camerapi >/dev/null 2>&1; then
    useradd --system --user-group --no-create-home --shell /usr/sbin/nologin camerapi
fi
usermod --append --groups video camerapi
 
install -d -o root -g root -m 0755 "$APP_DIR" "$APP_DIR/monitoring"
install -o root -g root -m 0755 "$SOURCE_DIR/src/srt_sender_adaptive.py" "$APP_DIR/srt_sender_adaptive.py"
install -o root -g root -m 0644 "$SOURCE_DIR/src/rate_controller.py" "$APP_DIR/rate_controller.py"
install -o root -g root -m 0644 "$SOURCE_DIR/src/srt_stats.py" "$APP_DIR/srt_stats.py"
install -o root -g root -m 0755 "$SOURCE_DIR/install.sh" "$APP_DIR/install.sh"
install -o root -g root -m 0644 "$SOURCE_DIR/deploy/srt-sender.service" "$APP_DIR/srt-sender.service"
install -o root -g root -m 0644 "$SOURCE_DIR/README.md" "$APP_DIR/README.md"
install -o root -g root -m 0644 "$SOURCE_DIR/LICENSE" "$APP_DIR/LICENSE"
install -o root -g root -m 0644 "$SOURCE_DIR/config/srt-sender.env.example" "$APP_DIR/.env.example"
for monitoring_file in README.md prometheus.yml.example targets.example.yml alerts.yml.example \
    camerapi-srt-dashboard.json; do
    if [[ -f "$SOURCE_DIR/monitoring/$monitoring_file" ]]; then
        install -o root -g root -m 0644 "$SOURCE_DIR/monitoring/$monitoring_file" "$APP_DIR/monitoring/$monitoring_file"
    fi
done
install -o root -g root -m 0644 "$SOURCE_DIR/deploy/srt-sender.service" "$SERVICE_PATH"
 
# Jeder Pi bekommt dieselbe Konfiguration aus dem Repo; die alte .env wird gesichert.
if [[ -e "$APP_DIR/.env" && "${CAMERAPI_KEEP_ENV:-0}" != "1" ]]; then
    mv "$APP_DIR/.env" "$APP_DIR/.env.bak-$(date +%Y%m%d-%H%M%S)"
fi

if [[ ! -e "$APP_DIR/.env" ]]; then
    install -o root -g root -m 0600 "$SOURCE_DIR/config/srt-sender.env.example" "$APP_DIR/.env"
    sed -i "s/^PI_ID=.*/PI_ID=$(hostname)/" "$APP_DIR/.env"
    if [[ "$IS_PI5" -eq 1 ]]; then
        sed -i "s/^ENCODER=.*/ENCODER=x264enc/" "$APP_DIR/.env"
    fi
else
    chown root:root "$APP_DIR/.env"
    chmod 0600 "$APP_DIR/.env"
    # Neue Optionen melden, ohne die bestehende .env anzufassen
    while IFS= read -r line; do
        key="${line%%=*}"
        [[ "$key" =~ ^[A-Z0-9_]+$ ]] || continue
        grep -Eq "^#?[[:space:]]*${key}=" "$APP_DIR/.env" \
            || printf 'NOTE: new option %s is available (see %s/.env.example); the default is used until you add it.\n' \
                "$key" "$APP_DIR"
    done < <(grep -E '^[A-Z0-9_]+=' "$SOURCE_DIR/config/srt-sender.env.example")
fi
 
# --- Monitoring: lokal messen und zur VM pushen (keine offenen Ports am Pi) ---
sed -i 's/^METRICS_BIND=.*/METRICS_BIND=127.0.0.1/' "$APP_DIR/.env"
install -m 0755 "$SOURCE_DIR/deploy/camerapi-power.sh" /usr/local/bin/camerapi-power
install -m 0755 "$SOURCE_DIR/deploy/camerapi-push.sh" /usr/local/bin/camerapi-push
install -m 0644 "$SOURCE_DIR/deploy/camerapi-power.service" "$SOURCE_DIR/deploy/camerapi-power.timer" \
    "$SOURCE_DIR/deploy/camerapi-push.service" /etc/systemd/system/
echo 'ARGS="--web.listen-address=127.0.0.1:9100"' >/etc/default/prometheus-node-exporter
systemctl daemon-reload
systemctl disable --now prometheus 2>/dev/null || true
systemctl restart prometheus-node-exporter
systemctl enable --now camerapi-power.timer
systemctl enable camerapi-push
systemctl restart camerapi-push
tailscale ip -4 >/dev/null 2>&1 || warn "No Tailscale IP yet: run 'tailscale up', pushing starts automatically afterwards."

printf '\nConfiguration check:\n'
if ! python3 "$APP_DIR/srt_sender_adaptive.py" --env-file "$APP_DIR/.env" --check; then
    warn "The check reported a problem (see above). Fix $APP_DIR/.env or the hardware before relying on the service."
fi
 
systemctl daemon-reload
systemctl enable srt-sender
if [[ "${CAMERAPI_NO_RESTART:-0}" == "1" ]] && systemctl is-active --quiet srt-sender; then
    printf 'CAMERAPI_NO_RESTART=1: running service left untouched; restart it later to use the new version.\n'
elif systemctl restart srt-sender; then
    printf 'SRT sender service (re)started.\n'
else
    warn "Service is installed and enabled but did not become ready. Check the device and settings in $APP_DIR/.env and inspect: journalctl -u srt-sender -n 100"
fi
 
printf '\nInstalled %s (%s) to %s\nPer-Pi settings: %s/.env\nService: systemctl status srt-sender\nLogs: journalctl -u srt-sender -f\n' \
    "$REPOSITORY" "$REF" "$APP_DIR" "$APP_DIR"
 
