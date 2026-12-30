#!/bin/sh
# Schreibt Spannungs-/Drosselstatus für den node_exporter.
command -v vcgencmd >/dev/null || exit 0
T=$(vcgencmd get_throttled | cut -d= -f2)
V=$(vcgencmd measure_volts | cut -d= -f2 | tr -d V)
F=/var/lib/prometheus/node-exporter/camerapi.prom
{
  echo "camerapi_undervoltage_now $(( (T & 1) != 0 ))"
  echo "camerapi_undervoltage_boot $(( (T & 0x10000) != 0 ))"
  echo "camerapi_throttled_now $(( (T & 6) != 0 ))"
  echo "camerapi_core_volts $V"
} > "$F.tmp" && mv "$F.tmp" "$F"
