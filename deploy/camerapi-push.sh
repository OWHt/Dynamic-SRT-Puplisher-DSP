#!/bin/sh
# Erzeugt die Agent-Konfiguration mit der Tailscale-IP dieses Pi und pusht per remote_write.
set -e
IP=$(tailscale ip -4 | head -n1)
[ -n "$IP" ] || { echo "Keine Tailscale-IP"; exit 1; }
NAME=$(hostname)
CFG=/run/camerapi-push/push.yml
{
  printf 'global:\n  scrape_interval: 5s\nscrape_configs:\n'
  for job in camerapi:9108 camerapi_node:9100; do
    printf '  - job_name: %s\n    static_configs:\n      - targets: ["127.0.0.1:%s"]\n' "${job%:*}" "${job#*:}"
    printf '    relabel_configs:\n      - {target_label: instance, replacement: "%s"}\n      - {target_label: pi, replacement: "%s"}\n' "$IP" "$NAME"
  done
  printf 'remote_write:\n  - url: "%s"\n    write_relabel_configs:\n' "$MONITOR_URL"
  printf '      - source_labels: [__name__]\n        action: keep\n'
  printf '        regex: "up|camerapi_.*|node_thermal_zone_temp|node_cpu_seconds_total|node_memory_Mem(Available|Total)_bytes|node_filesystem_(avail|size)_bytes|node_boot_time_seconds"\n'
} > "$CFG"
if prometheus --version 2>&1 | grep -q 'version 3\.'; then MODE=--agent; else MODE=--enable-feature=agent; fi
exec prometheus "$MODE" --config.file="$CFG" --storage.agent.path=/var/lib/camerapi-push \
    --web.listen-address=127.0.0.1:9095
