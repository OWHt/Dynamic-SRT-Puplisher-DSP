#!/usr/bin/env python3
"""Einfache LTE-Strecken-Simulation zum Vergleich der Regler.

ACHTUNG: Das ist ein Modell (Warteschlange mit Bufferbloat, Verlust bei Überlauf,
SRT-Drop bei Überschreitung der Latenz), KEINE Messung an echtem LTE. Es dient
dazu, Regelverhalten (Anlaufen, Erholung, Überschwingen) reproduzierbar zu
vergleichen und Regressionen zu erkennen.

Aufruf:  python3 tests/simulate_link.py
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from rate_controller import RateController, Sample  # noqa: E402

PKT_BYTES = 1316 + 44  # MPEG-TS-Nutzlast + SRT-Header
OVERHEAD = 1.15


class LegacyController:
    """Nachbau des ursprünglichen Reglers (Start auf Maximum, +50 kbit/s je Tick)."""

    SOFT_DOWN, HARD_DOWN, UP_STEP, GOOD_TICKS, COOLDOWN = 0.80, 0.60, 50_000, 5, 8.0

    def __init__(self, lo_bps, hi_bps, latency_ms):
        self.lo, self.hi, self.latency = lo_bps, hi_bps, latency_ms
        self.rate = hi_bps
        self.prev = None
        self.good = 0
        self.last_down = 0.0
        self.rtt_base = None

    def update(self, s: Sample, now: float):
        if not s.connected:
            self.prev, self.good = None, 0
            return
        cur = (s.packets_sent, s.packets_retransmitted, s.packets_dropped)
        if self.prev is None or cur[0] < self.prev[0]:
            self.prev = cur
            return
        d_sent, d_retr, d_drop = (c - p for c, p in zip(cur, self.prev))
        self.prev = cur
        rtt = s.rtt_ms
        loss = d_retr / max(d_sent, 1)
        if rtt > 0:
            self.rtt_base = rtt if self.rtt_base is None else min(self.rtt_base + 0.5, rtt)
        hard = d_drop > 0 or rtt > 0.5 * self.latency
        soft = loss > 0.03 or (rtt > 0 and self.rtt_base is not None and rtt > 2 * self.rtt_base + 80)
        new = self.rate
        if hard:
            new, self.good, self.last_down = self.rate * self.HARD_DOWN, 0, now
        elif soft:
            new, self.good, self.last_down = self.rate * self.SOFT_DOWN, 0, now
        else:
            self.good += 1
            if self.good >= self.GOOD_TICKS and now - self.last_down > self.COOLDOWN:
                new = self.rate + self.UP_STEP
        self.rate = int(max(self.lo, min(self.hi, new)))


@dataclass
class Result:
    name: str
    avg_delivered_kbps: float
    avg_video_kbps: float
    bad_latency_s: int       # Sekunden mit RTT > 400 ms
    drop_s: int              # Sekunden mit SRT-Drops
    recovery_s: list[float]  # Zeit bis 90 % des erreichbaren Werts nach jedem Anstieg


def simulate(make_controller, trace, base_rtt_ms=60.0, latency_ms=800, hi_bps=10_000_000,
             lo_bps=1_000_000, content_factor=1.0):
    """trace: Liste (Sekunde, Kapazität kbit/s) - stückweise konstant."""
    total = trace[-1][0]
    ctl = make_controller(lo_bps, hi_bps, latency_ms)
    q = 0.0  # Warteschlange in kbit
    cum = dict(sent=0.0, retr=0.0, drop=0.0, bytes=0.0)
    delivered = video = 0.0
    bad_lat = drops = 0
    series = []
    for t in range(total):
        cap = [c for start, c in trace if start <= t][-1]
        rate_bps = ctl.rate
        send_kbps = rate_bps / 1000 * OVERHEAD * content_factor
        q = max(q + (send_kbps - cap), 0.0)
        qmax = 2.0 * cap  # 2 s Puffer (Bufferbloat)
        overflow = max(q - qmax, 0.0)
        q = min(q, qmax)
        rtt = base_rtt_ms + q / cap * 1000
        drop_kbit = max(q - cap * latency_ms / 1000, 0.0)
        q -= drop_kbit
        pps = send_kbps * 1000 / 8 / PKT_BYTES
        loss_frac = min((overflow + 0.3 * drop_kbit) / max(send_kbps, 1), 1.0)
        cum["sent"] += pps
        cum["retr"] += pps * (0.003 + loss_frac)
        cum["drop"] += drop_kbit * 1000 / 8 / PKT_BYTES
        cum["bytes"] += send_kbps * 1000 / 8
        sample = Sample(True, cum["sent"], cum["retr"], 0.0, cum["drop"], cum["bytes"], rtt)
        ctl.update(sample, float(t))
        delivered += min(send_kbps, cap)
        video += rate_bps / 1000
        bad_lat += rtt > 400
        drops += drop_kbit > 0
        series.append((t, cap, rate_bps / 1000, rtt))
    # Erholungszeit: nach jedem Anstieg der Kapazität bis Video-Rate >= 90 % des Erreichbaren
    recov = []
    prev_cap = trace[0][1]
    for start, cap in trace[1:]:
        if cap > prev_cap:
            reach = min(cap / OVERHEAD, hi_bps / 1000) * 0.9
            end = next((s for s, *_ in series if s > start and s >= start and
                        series[s][2] >= reach), None)
            recov.append(float("inf") if end is None else end - start)
        prev_cap = cap
    return Result(getattr(ctl, "__class__").__name__, delivered / total, video / total,
                  bad_lat, drops, recov), series


TRACE_STEPS = [(0, 6000), (40, 2500), (70, 8000), (130, 4000), (160, 9500), (220, 5000), (260, 5000)]
TRACE_DIP = [(0, 9000), (50, 800), (58, 9000), (120, 9000)]  # kurzes Funkloch


def main():
    makers = {
        "alt": lambda lo, hi, lat: LegacyController(lo, hi, lat),
        "neu": lambda lo, hi, lat: RateController(lo, hi, lat),
    }
    for label, trace in (("Treppe", TRACE_STEPS), ("Funkloch", TRACE_DIP)):
        print(f"\n== Szenario {label} ==")
        print(f"{'Regler':8} {'geliefert':>10} {'Video':>8} {'RTT>400ms':>10} {'Drop-s':>7}  Erholung [s]")
        for name, mk in makers.items():
            r, _ = simulate(mk, trace)
            rec = ", ".join("inf" if x == float("inf") else f"{x:.0f}" for x in r.recovery_s)
            print(f"{name:8} {r.avg_delivered_kbps:10.0f} {r.avg_video_kbps:8.0f} "
                  f"{r.bad_latency_s:10d} {r.drop_s:7d}  {rec}")


if __name__ == "__main__":
    main()
