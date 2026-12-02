"""Bitraten-Regler für den adaptiven SRT-Sender (ohne GStreamer, gut testbar).

Der Regler bekommt einmal pro Sekunde einen ``Sample`` (kumulative SRT-Zähler)
und liefert die neue Ziel-Bitrate des Encoders.

Phasen
------
STARTUP  Slow Start: Bitrate wächst exponentiell (x1,25 je Sekunde), bis zum
         ersten Überlastsignal oder bis zum Maximum. Start nicht mehr auf
         dem Maximum, sondern beim Minimum bzw. bei 70 % der zuletzt
         bewährten Rate (siehe ``proven_bps``).
RECOVER  Nach einer Absenkung: schnelle Rückkehr in Richtung 90 % der Rate
         vor der Absenkung (``w_max``), je Sekunde 30 % der Restlücke.
PROBE    Oberhalb davon vorsichtig additiv: +50 kbit/s oder 2 % je Sekunde
         (der größere Wert).

Überlast
--------
hart   Pakete vom Sender verworfen (zu spät für die SRT-Latenz) oder
       RTT > 50 % der SRT-Latenz            -> Bitrate x0,6
weich  Retransmit-/Verlustquote > 3 % oder RTT > 2 x Basis-RTT + 80 ms
                                            -> Bitrate x0,8
Die Basis-RTT ist das Minimum der letzten 30 s (statt eines driftenden
Mittelwerts). Nach jeder Absenkung gilt eine Sperrzeit (6 s) ohne Anhebung.

Tatsächliche Senderate
----------------------
Aus ``bytes-sent`` wird die real gesendete Rate berechnet. Liegt sie deutlich
unter der Zielrate (Encoder füllt das Ziel nicht, z. B. statisches Bild),
wird die Zielrate nicht weiter angehoben ("application-limited") und eine
Absenkung bezieht sich auf die real gesendete Rate.

Hinweis: ``bandwidth-mbps`` (Paketpaar-Schätzung von libsrt) schwankt auf
Funkstrecken extrem (gemessen: 12 bis 1900 Mbit/s auf Loopback). Sie ist
deshalb nur optional (``Params.bw_cap``) und standardmäßig AUS.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

STARTUP, RECOVER, PROBE = "STARTUP", "RECOVER", "PROBE"


@dataclass(frozen=True)
class Params:
    soft_down: float = 0.80
    hard_down: float = 0.60
    up_step_bps: int = 50_000
    up_step_frac: float = 0.02
    probe_accel_max: float = 4.0   # Probe-Schritt wächst bis auf das n-fache ...
    probe_accel_ticks: float = 15.0  # ... (+1x je 15 ungestörten Sekunden)
    startup_gain: float = 1.25
    recover_frac: float = 0.90
    recover_gain: float = 0.30
    good_ticks: int = 3
    cooldown_s: float = 6.0        # nach Absenkung keine Anhebung
    settle_s: float = 1.0          # Folgesignale derselben Überlast-Episode nicht erneut absenken
    stable_s: float = 20.0
    min_packets: int = 20          # darunter keine Verlustquote bewerten (Rauschen)
    loss_soft: float = 0.03
    rtt_soft_factor: float = 2.0
    rtt_soft_margin_ms: float = 80.0
    rtt_hard_frac: float = 0.5     # Anteil der SRT-Latenz
    rtt_window_s: float = 30.0
    overhead: float = 1.15         # MPEG-TS + SRT-Header über Video-Bitrate
    app_limited_util: float = 0.6  # darunter: Zielrate nicht anheben
    min_conn_ticks: int = 3        # so viele Samples, bevor 'util' zählt
    bw_cap: bool = False           # libsrt-Bandbreitenschätzung als Deckel (experimentell)
    bw_headroom: float = 0.9
    reconnect_frac: float = 0.70   # Startrate nach (Wieder-)Verbindung relativ zu bewährter Rate


@dataclass
class Sample:
    """Momentaufnahme des primären Callers (Zähler kumulativ seit Verbindung)."""

    connected: bool
    packets_sent: float = 0.0
    packets_retransmitted: float = 0.0
    packets_lost: float = 0.0
    packets_dropped: float = 0.0
    bytes_sent: float = 0.0
    rtt_ms: float = 0.0
    bandwidth_mbps: float = 0.0


@dataclass
class Decision:
    state: str            # IDLE, NEW, OK, UP, HOLD, APPL, SETL, SOFT, HARD
    rate_bps: int
    changed: bool
    loss: float = 0.0
    rtt_ms: float = 0.0
    dropped: int = 0
    send_kbps: float = 0.0
    util: float = 0.0
    phase: str = STARTUP


@dataclass
class RateController:
    lo_bps: int
    hi_bps: int
    latency_ms: int
    start_bps: int | None = None      # fester Start (überstimmt alles)
    proven_bps: int | None = None     # Rate, die zuletzt >= stable_s ohne Überlast lief
    params: Params = field(default_factory=Params)

    def __post_init__(self):
        p = self.params
        if self.start_bps:
            rate = self.start_bps
        elif self.proven_bps:
            rate = self.proven_bps * p.reconnect_frac
        else:
            rate = self.lo_bps
        self.rate = int(self._clamp(rate))
        self.phase = STARTUP
        self.w_max = float(self.proven_bps or 0)
        self._prev: Sample | None = None
        self._prev_t = 0.0
        self._good = 0
        self._conn_ticks = 0
        self._probe_ticks = 0
        self._last_cut = float("-inf")
        self._rtt_hist: deque[tuple[float, float]] = deque()
        self._rate_hist: deque[tuple[float, int]] = deque()
        self._window_start: float | None = None

    # ------------------------------------------------------------------ helpers
    def _clamp(self, bps: float) -> float:
        return max(self.lo_bps, min(self.hi_bps, bps))

    def _rtt_base(self, now: float, rtt: float) -> float | None:
        if rtt > 0:
            self._rtt_hist.append((now, rtt))
        while self._rtt_hist and now - self._rtt_hist[0][0] > self.params.rtt_window_s:
            self._rtt_hist.popleft()
        return min((r for _, r in self._rtt_hist), default=None)

    def _update_proven(self, now: float, app_limited: bool) -> None:
        """Bewährte Rate = Minimum der Zielrate über die letzten stable_s ohne Überlast."""
        p = self.params
        self._rate_hist.append((now, self.rate))
        while self._rate_hist and now - self._rate_hist[0][0] > p.stable_s:
            self._rate_hist.popleft()
        if app_limited or self._window_start is None:
            return
        if now - self._window_start >= p.stable_s:
            self.proven_bps = int(min(r for _, r in self._rate_hist))

    def disconnect(self) -> None:
        self._prev = None
        self._good = 0
        self._conn_ticks = 0
        self._rtt_hist.clear()
        self._rate_hist.clear()
        self._window_start = None

    # --------------------------------------------------------------------- main
    def update(self, s: Sample, now: float) -> Decision:
        p = self.params
        if not s.connected:
            self.disconnect()
            return Decision("IDLE", self.rate, False, phase=self.phase)

        if self._prev is None or s.packets_sent < self._prev.packets_sent:
            # neue Verbindung bzw. Zähler zurückgesetzt
            self._prev, self._prev_t = s, now
            self._conn_ticks = 0
            self._window_start = now
            self._rate_hist.clear()
            old = self.rate
            memory = self.proven_bps or self.w_max
            if self.start_bps:
                self.rate = int(self._clamp(self.start_bps))
            elif memory:
                self.rate = int(self._clamp(memory * p.reconnect_frac))
            self.phase = STARTUP
            self._good = 0
            return Decision("NEW", self.rate, self.rate != old, phase=self.phase)

        prev, dt = self._prev, max(now - self._prev_t, 0.5)
        self._prev, self._prev_t = s, now
        self._conn_ticks += 1

        d_sent = s.packets_sent - prev.packets_sent
        d_retr = s.packets_retransmitted - prev.packets_retransmitted
        d_lost = s.packets_lost - prev.packets_lost
        d_drop = int(s.packets_dropped - prev.packets_dropped)
        d_bytes = max(s.bytes_sent - prev.bytes_sent, 0.0)

        loss = max(d_retr, d_lost, 0.0) / d_sent if d_sent >= p.min_packets else 0.0
        send_kbps = d_bytes * 8 / dt / 1000
        util = send_kbps / (self.rate / 1000 * p.overhead) if self.rate else 0.0
        rtt = s.rtt_ms
        base = self._rtt_base(now, rtt)

        hard = d_drop > 0 or rtt > p.rtt_hard_frac * self.latency_ms
        soft = loss > p.loss_soft or (
            rtt > 0 and base is not None and rtt > p.rtt_soft_factor * base + p.rtt_soft_margin_ms
        )
        measured = self._conn_ticks >= p.min_conn_ticks
        app_limited = measured and 0 < util < p.app_limited_util

        state, new = "OK", float(self.rate)
        if (hard or soft) and now - self._last_cut <= p.settle_s:
            # Folgesignal derselben Überlast-Episode (RTT/Verluste klingen verzögert ab):
            # nicht erneut absenken, sonst kaskadieren die Schnitte.
            state = "SETL"
            self._good = 0
        elif hard or soft:
            # Referenz: reale Senderate, falls der Encoder das Ziel nicht erreicht
            ref = float(self.rate)
            if measured and 0 < util < 1.0:
                ref = max(float(self.lo_bps), self.rate * util)
            self.w_max = ref
            new = ref * (p.hard_down if hard else p.soft_down)
            state = "HARD" if hard else "SOFT"
            self.phase = RECOVER
            self._good = 0
            self._probe_ticks = 0
            self._last_cut = now
            self._window_start = now
            self._rate_hist.clear()
            if self.proven_bps and self.proven_bps > ref:
                self.proven_bps = int(ref * 0.9)
        else:
            self._good += 1
            in_cooldown = now - self._last_cut <= p.cooldown_s
            if in_cooldown or self._good < p.good_ticks:
                state = "HOLD"
            elif app_limited:
                state = "APPL"
            else:
                new = self._grow(float(self.rate))
                if new > self.rate:
                    state = "UP"
                if p.bw_cap and s.bandwidth_mbps > 0:
                    cap = s.bandwidth_mbps * 1e6 * p.bw_headroom / p.overhead
                    new = max(float(self.rate), min(new, cap))

        new_i = int(self._clamp(new))
        changed = new_i != self.rate
        self.rate = new_i
        self._update_proven(now, app_limited)
        return Decision(state, self.rate, changed, loss, rtt, d_drop, send_kbps, util, self.phase)

    def _grow(self, rate: float) -> float:
        p = self.params
        if self.phase == STARTUP:
            if rate >= self.hi_bps:
                self.phase = PROBE
            return rate * p.startup_gain
        if self.phase == RECOVER:
            target = p.recover_frac * self.w_max
            # 1 % Toleranz: die Rate wird auf ganze bit/s gekürzt und würde das
            # Ziel sonst nie exakt erreichen (Regler bliebe in RECOVER hängen).
            if rate < target * 0.99:
                step = max(p.up_step_bps, (target - rate) * p.recover_gain)
                return min(rate + step, target)
            self.phase = PROBE
        # PROBE: Schritt wird mit ungestörter Dauer größer (bis probe_accel_max)
        self._probe_ticks += 1
        accel = min(p.probe_accel_max, 1.0 + self._probe_ticks / p.probe_accel_ticks)
        new = rate + max(p.up_step_bps, p.up_step_frac * accel * rate)
        self.w_max = max(self.w_max, new)
        return new


@dataclass
class ProfileSelector:
    """Hysterese für den optionalen Qualitäts-Fallback (Auflösung/FPS).

    Wechselt auf das reduzierte Profil, wenn die Zielrate ``down_after_s``
    lang höchstens ``low_below_bps`` betrug, und zurück, wenn sie
    ``up_after_s`` lang mindestens ``low_below_bps * up_factor`` betrug.
    ``low_below_bps == 0`` schaltet die Funktion ab.
    """

    low_below_bps: int
    down_after_s: float = 10.0
    up_after_s: float = 30.0
    up_factor: float = 1.5
    reduced: bool = False

    def __post_init__(self):
        self._since: float | None = None

    def update(self, rate_bps: int, now: float) -> bool | None:
        """Neuer Zustand (True = reduziert), falls er sich ändert, sonst None."""
        if self.low_below_bps <= 0:
            return None
        if not self.reduced:
            want = rate_bps <= self.low_below_bps
            wait = self.down_after_s
        else:
            want = rate_bps >= self.low_below_bps * self.up_factor
            wait = self.up_after_s
        if not want:
            self._since = None
            return None
        if self._since is None:
            self._since = now
        if now - self._since >= wait:
            self.reduced = not self.reduced
            self._since = None
            return self.reduced
        return None
