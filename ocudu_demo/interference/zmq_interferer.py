#!/usr/bin/env python3
"""UL channel emulator for the oCUDU ZMQ radio: thermal noise floor + controllable narrowband interference.

Sits between srsUE's TX socket and the gNB's RX socket:

    srsUE tx (REP, bind :4001)  <--REQ--  [this broker]  <--REQ--  gNB rx (connects :4101, broker binds REP)

For every request from the gNB the broker requests one burst from the UE, adds the precomputed noise +
interference waveform (a circular buffer, so it is continuous across bursts) and forwards it to the gNB.

The interference is band-limited complex Gaussian noise occupying a PRB range of the UL carrier
(optionally pulsed with a duty cycle, e.g. to mimic a radar or an intermittent jammer).

REST control (default http://127.0.0.1:8190):
    GET  /status                       current settings + measured UE signal power
    POST /interference  {"enabled": true, "prb_start": 60, "prb_stop": 80, "inr_db": 20, "duty_cycle": 1.0}
    POST /noise         {"noise_dbfs": -60}
"""

import argparse
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
import zmq

SCS_HZ = 15e3
SC_PER_PRB = 12


class ChannelEmulator:
    def __init__(self, srate, nof_prb, buf_len, noise_dbfs, seed=1):
        self.srate = srate
        self.nof_prb = nof_prb
        self.buf_len = buf_len
        self.rng = np.random.default_rng(seed)
        self.lock = threading.Lock()
        self.settings = {
            "noise_dbfs": noise_dbfs,
            "interference": {"enabled": False, "prb_start": 20, "prb_stop": 36, "inr_db": 25.0, "duty_cycle": 1.0,
                             "period_ms": 10.0},
        }
        self.add_buf = None
        self.pos = 0
        self.sig_pow = 0.0
        self.stats = {"bursts": 0, "samples": 0, "started": time.time(), "changes": []}
        self._rebuild()

    # ---------------------------------------------------------------- waveform synthesis
    def _band_noise(self, f_lo, f_hi, power):
        """Complex Gaussian noise with flat PSD in [f_lo, f_hi) Hz and total power `power`."""
        n = self.buf_len
        spec = (self.rng.standard_normal(n) + 1j * self.rng.standard_normal(n)).astype(np.complex64)
        freqs = np.fft.fftfreq(n, d=1.0 / self.srate)
        mask = (freqs >= f_lo) & (freqs < f_hi)
        spec[~mask] = 0
        x = np.fft.ifft(spec).astype(np.complex64)
        p = np.mean(np.abs(x) ** 2)
        return x * np.sqrt(power / p) if p > 0 else x

    def prb_to_freq(self, prb):
        # Subcarrier k of the carrier sits at (k - N/2) * SCS from the carrier centre (baseband DC).
        n_sc = self.nof_prb * SC_PER_PRB
        return (prb * SC_PER_PRB - n_sc / 2) * SCS_HZ

    def _rebuild(self):
        s = self.settings
        noise_var = 10 ** (s["noise_dbfs"] / 10)
        # Thermal floor over the full sampled band.
        buf = (self.rng.standard_normal(self.buf_len) + 1j * self.rng.standard_normal(self.buf_len)).astype(
            np.complex64) * np.float32(np.sqrt(noise_var / 2))
        itf = s["interference"]
        if itf["enabled"] and itf["prb_stop"] > itf["prb_start"]:
            f_lo, f_hi = self.prb_to_freq(itf["prb_start"]), self.prb_to_freq(itf["prb_stop"])
            # inr_db is the interference-to-noise ratio per RE inside the interfered PRBs.
            frac = (f_hi - f_lo) / self.srate
            power = noise_var * 10 ** (itf["inr_db"] / 10) * frac
            x = self._band_noise(f_lo, f_hi, power)
            dc = float(itf.get("duty_cycle", 1.0))
            if dc < 1.0:
                period = max(1, int(self.srate * itf.get("period_ms", 10.0) / 1e3))
                on = (np.arange(self.buf_len) % period) < int(period * dc)
                x = x * on
            buf = buf + x.astype(np.complex64)
        self.add_buf = np.concatenate([buf, buf[: 1 << 16]])  # wrap-around tail for cheap slicing

    def update(self, noise=None, interference=None):
        with self.lock:
            if noise is not None:
                self.settings["noise_dbfs"] = float(noise)
            if interference is not None:
                itf = self.settings["interference"]
                for k in ("enabled", "prb_start", "prb_stop", "inr_db", "duty_cycle", "period_ms"):
                    if k in interference:
                        itf[k] = type(itf[k])(interference[k]) if k != "enabled" else bool(interference[k])
                itf["prb_start"] = max(0, min(self.nof_prb, itf["prb_start"]))
                itf["prb_stop"] = max(itf["prb_start"], min(self.nof_prb, itf["prb_stop"]))
            self._rebuild()
            self.stats["changes"].append({"t": time.time(), "settings": json.loads(json.dumps(self.settings))})
            self.stats["changes"] = self.stats["changes"][-50:]
        return self.status()

    def status(self):
        return {
            "settings": self.settings,
            "ue_signal_dbfs": round(10 * np.log10(self.sig_pow), 2) if self.sig_pow > 0 else None,
            "bursts": self.stats["bursts"],
            "uptime_s": round(time.time() - self.stats["started"], 1),
            "changes": self.stats["changes"][-10:],
        }

    # ---------------------------------------------------------------- per-burst processing
    def process(self, raw: bytes) -> bytes:
        x = np.frombuffer(raw, dtype=np.complex64)
        n = x.size
        if n == 0:
            return raw
        buf = self.add_buf
        L = self.buf_len
        p = self.pos
        if n <= (1 << 16):
            add = buf[p:p + n]
        else:
            idx = (np.arange(n) + p) % L
            add = buf[idx]
        self.pos = (p + n) % L
        # Track UE signal power on bursts that actually carry energy.
        pw = float(np.mean(x.real ** 2 + x.imag ** 2))
        if pw > 0:
            self.sig_pow = pw if self.sig_pow == 0 else 0.99 * self.sig_pow + 0.01 * pw
        self.stats["bursts"] += 1
        y = (x + add).astype(np.complex64)
        if self.stats["bursts"] % 10 == 0:
            self._spectrum(x, y)
        return y.tobytes()

    # ---------------------------------------------------------------- spectrum analyser (per-PRB periodogram)
    def _spectrum(self, x, y):
        nfft = int(round(self.srate / SCS_HZ))  # 15 kHz bins
        nseg = x.size // nfft
        if nseg == 0:
            return
        win = np.hanning(nfft).astype(np.float32)
        n_sc = self.nof_prb * SC_PER_PRB
        first = nfft // 2 - n_sc // 2  # after fftshift, bin of subcarrier 0
        def per_prb(v):
            seg = v[: nseg * nfft].reshape(nseg, nfft) * win
            psd = np.mean(np.abs(np.fft.fftshift(np.fft.fft(seg, axis=1), axes=1)) ** 2, axis=0)
            return psd[first:first + n_sc].reshape(self.nof_prb, SC_PER_PRB).mean(axis=1)
        a, b = per_prb(x), per_prb(y)
        if getattr(self, "psd_ue", None) is None:
            self.psd_ue, self.psd_rx = a, b
        else:
            self.psd_ue = 0.9 * self.psd_ue + 0.1 * a
            self.psd_rx = 0.9 * self.psd_rx + 0.1 * b

    def spectrum(self):
        if getattr(self, "psd_ue", None) is None:
            return {"error": "no samples yet"}
        db = lambda v: [round(float(10 * np.log10(max(e, 1e-20))), 1) for e in v]  # noqa: E731
        return {"nof_prb": self.nof_prb, "unit": "dB (relative, per 15 kHz bin)",
                "ue_tx_db": db(self.psd_ue), "gnb_rx_db": db(self.psd_rx)}


def make_http_handler(emu):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.startswith("/status"):
                return self._send(200, emu.status())
            if self.path.startswith("/spectrum"):
                return self._send(200, emu.spectrum())
            self._send(404, {"error": "not found"})

        def do_POST(self):
            try:
                n = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(n) or b"{}")
            except Exception as e:  # noqa: BLE001
                return self._send(400, {"error": str(e)})
            if self.path.startswith("/interference"):
                return self._send(200, emu.update(interference=body))
            if self.path.startswith("/noise"):
                return self._send(200, emu.update(noise=body.get("noise_dbfs")))
            self._send(404, {"error": "not found"})

    return Handler


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ue-tx", default="tcp://127.0.0.1:4001", help="srsUE TX (REP) address to request from")
    ap.add_argument("--gnb-rx", default="tcp://127.0.0.1:4101", help="address to bind for the gNB RX (REQ)")
    ap.add_argument("--srate", type=float, default=23.04e6)
    ap.add_argument("--nof-prb", type=int, default=106)
    ap.add_argument("--noise-dbfs", type=float, default=-35.0, help="thermal floor power per sample (dBFS)")
    ap.add_argument("--buf-len", type=int, default=1 << 22)
    ap.add_argument("--http", default="127.0.0.1:8190")
    ap.add_argument("--ue-timeout-ms", type=float, default=3000,
                    help="re-create the UE socket if the UE does not answer within this time")
    args = ap.parse_args()

    emu = ChannelEmulator(args.srate, args.nof_prb, args.buf_len, args.noise_dbfs)
    host, port = args.http.rsplit(":", 1)
    srv = ThreadingHTTPServer((host, int(port)), make_http_handler(emu))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"[interferer] REST on http://{args.http}  UE {args.ue_tx} -> gNB {args.gnb_rx}", flush=True)

    ctx = zmq.Context()
    to_gnb = ctx.socket(zmq.REP)
    to_gnb.bind(args.gnb_rx)

    def new_ue_socket():
        s = ctx.socket(zmq.REQ)
        s.setsockopt(zmq.LINGER, 0)
        s.connect(args.ue_tx)
        return s

    from_ue = new_ue_socket()
    poller = zmq.Poller()
    poller.register(from_ue, zmq.POLLIN)
    # The gNB must block while the UE is absent (exactly as with a direct ZMQ link): the lockstep is what keeps the
    # UE's UL sample timeline aligned with the gNB's. If the UE does not answer (not started yet, or restarted and its
    # old peer is gone), re-create the REQ socket and re-send the request, so a dead peer cannot wedge the broker.
    ue_up = False

    last_log = time.time()
    while True:
        req = to_gnb.recv()
        from_ue.send(req)
        while not poller.poll(timeout=int(args.ue_timeout_ms)):
            if ue_up:
                print("[interferer] UE not answering, waiting for it to (re)connect", flush=True)
                ue_up = False
            poller.unregister(from_ue)
            from_ue.close()
            from_ue = new_ue_socket()
            poller.register(from_ue, zmq.POLLIN)
            from_ue.send(req)
        raw = from_ue.recv()
        if not ue_up:
            print("[interferer] UE connected", flush=True)
            ue_up = True
        with emu.lock:
            out = emu.process(raw)
        to_gnb.send(out)
        if time.time() - last_log > 10:
            last_log = time.time()
            st = emu.status()
            print(f"[interferer] bursts={st['bursts']} ue_signal={st['ue_signal_dbfs']} dBFS "
                  f"interference={st['settings']['interference']}", flush=True)


if __name__ == "__main__":
    main()
