#!/usr/bin/env bash
# Auf der Grafana-VM (Aufruf über: sudo ./install.sh server | all)
set -Eeuo pipefail
DIR="$(cd "$(dirname "$0")/.." && pwd)"
PIS="${PIS:-camerapi1 camerapi2 camerapi3 camerapi4}"
CFG="${PROM_CFG:-/etc/prometheus/prometheus.yml}"
GP="${GRAFANA_PROV:-/etc/grafana/provisioning}"
DASH="${DASH_DIR:-/var/lib/grafana/dashboards/camerapi}"
[[ -d "$GP" ]] || { echo "ERROR: Grafana nicht gefunden ($GP fehlt)." >&2; exit 1; }

command -v promtool >/dev/null || { apt-get update; DEBIAN_FRONTEND=noninteractive apt-get install -y prometheus; }

if grep -Eq 'job_name: *.?camerapi' "$CFG"; then
    echo "Prometheus: camerapi-Jobs sind schon vorhanden, $CFG bleibt unverändert."
else
    NEW="$(mktemp)"
    cp "$CFG" "$NEW"
    grep -q '^scrape_configs:' "$NEW" || printf '\nscrape_configs:\n' >>"$NEW"
    printf '\n' >>"$NEW"
    for job in "camerapi 9108" "camerapi_node 9100"; do
        read -r name port <<<"$job"
        printf '  - job_name: %s\n    scrape_interval: 5s\n    static_configs:\n' "$name" >>"$NEW"
        for pi in $PIS; do
            printf '      - targets: ["%s:%s"]\n        labels: {pi: %s}\n' "$pi" "$port" "$pi" >>"$NEW"
        done
    done
    promtool check config "$NEW" >/dev/null || { echo "ERROR: $CFG nicht geändert, bitte Jobs von Hand eintragen ($NEW)." >&2; exit 1; }
    cp "$CFG" "$CFG.bak-camerapi"
    cat "$NEW" >"$CFG"
    rm "$NEW"
fi
systemctl enable prometheus
systemctl restart prometheus

install -d "$GP/datasources" "$GP/dashboards" "$DASH"
cat >"$GP/datasources/camerapi.yaml" <<'Y'
apiVersion: 1
datasources:
  - name: CameraPi Prometheus
    uid: camerapi-prom
    type: prometheus
    access: proxy
    url: http://localhost:9090
Y
cat >"$GP/dashboards/camerapi.yaml" <<Y
apiVersion: 1
providers:
  - name: camerapi
    type: file
    options:
      path: $DASH
Y
install -m 0644 "$DIR/monitoring/camerapi-kacheln.json" "$DASH/"
chmod 0644 "$GP/datasources/camerapi.yaml" "$GP/dashboards/camerapi.yaml"
systemctl restart grafana-server
echo "Dashboard: http://$(hostname):3000/d/camerapi-kacheln/?theme=light&kiosk"
