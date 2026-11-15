#!/usr/bin/env python3
"""Weather-driven control of a solar + electric water heater (Fetaya Smart / Tuya).

Runs every few minutes (GitHub Actions). Each run:
  1. Downloads the last 3 days + next 2 days of hourly weather from Open-Meteo
     (air temperature and solar radiation) for the configured location.
  2. Replays a small thermal model of the tank over those 3 days to estimate
     the water temperature right now (sun heats, usage and cold air cool,
     and the electric element heats whenever this same policy switched it on).
  3. Decides whether the electric element should be ON or OFF right now
     and sends that to the switch through the Tuya cloud API.

The run is stateless: the estimate is recomputed from weather history every
time, so nothing has to be stored between runs.

Only the Python standard library is used.
"""
import argparse
import datetime as dt
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

STEP_MIN = 15
WATER_J_PER_L_K = 4186.0
USE_TEMP_C = 40.0
REPLAY_DAYS = 3


def http_json(url, method="GET", headers=None, body=None, retries=3):
    data = body.encode() if body else None
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, data=data, method=method,
                                         headers={"User-Agent": "boiler-control/1.0", **(headers or {})})
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode())
        except Exception as exc:  # network hiccup: retry
            last = exc
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"request failed: {url.split('?')[0]}: {last}")


# ---------------------------------------------------------------- weather

def fetch_weather(cfg, cache_path=None, max_age_min=55):
    """Hourly {time: (air_c, radiation_w_m2)}. Results are merged into a small
    cache file so a weather-service outage does not blind the controller: the
    cached forecast keeps it going for up to two days."""
    loc = cfg["location"]
    tz = ZoneInfo(loc["timezone"])
    cache = {"fetched": 0, "hours": {}}
    if cache_path and Path(cache_path).exists():
        try:
            cache = json.loads(Path(cache_path).read_text())
        except ValueError:
            pass
    if time.time() - cache.get("fetched", 0) > max_age_min * 60:
        query = urllib.parse.urlencode({
            "latitude": loc["latitude"],
            "longitude": loc["longitude"],
            "hourly": "temperature_2m,shortwave_radiation",
            "past_days": REPLAY_DAYS,
            "forecast_days": 2,
            "timezone": loc["timezone"],
        })
        try:
            hourly = http_json("https://api.open-meteo.com/v1/forecast?" + query)["hourly"]
            for t, temp, rad in zip(hourly["time"], hourly["temperature_2m"], hourly["shortwave_radiation"]):
                if temp is not None:
                    cache["hours"][t] = [float(temp), float(rad or 0.0)]
            cache["fetched"] = time.time()
        except Exception as exc:
            print(f"warning: weather download failed, using cached data: {exc}")
        oldest = (dt.datetime.now(tz) - dt.timedelta(days=REPLAY_DAYS + 2)).strftime("%Y-%m-%dT%H:%M")
        cache["hours"] = {k: v for k, v in cache["hours"].items() if k >= oldest}
        if cache_path:
            Path(cache_path).parent.mkdir(parents=True, exist_ok=True)
            Path(cache_path).write_text(json.dumps(cache))
    weather = {dt.datetime.fromisoformat(k).replace(tzinfo=tz): tuple(v) for k, v in cache["hours"].items()}
    now = dt.datetime.now(tz)
    if not weather or max(weather) < now:
        raise RuntimeError("no current weather data available (download failed and cache is empty or stale)")
    return weather


class Weather:
    """Hourly weather lookup. Radiation at hour H is the mean of the hour before H."""

    def __init__(self, table):
        self.table = table
        self.first = min(table)
        self.last = max(table)

    def _get(self, stamp):
        stamp = min(max(stamp, self.first), self.last)
        while stamp not in self.table:  # DST gaps
            stamp -= dt.timedelta(hours=1)
        return self.table[stamp]

    def air(self, when):
        return self._get(when.replace(minute=0, second=0, microsecond=0))[0]

    def radiation(self, when):
        hour = when.replace(minute=0, second=0, microsecond=0) + dt.timedelta(hours=1)
        return self._get(hour)[1]

    def mean_air(self, start, end):
        vals = [v[0] for k, v in self.table.items() if start <= k <= end]
        return sum(vals) / len(vals) if vals else self.air(end)


# ------------------------------------------------------------------ model

def parse_hhmm(text):
    h, m = text.split(":")
    return int(h) * 60 + int(m)


def in_quiet_hours(cfg, when):
    start = parse_hhmm(cfg["quiet_hours"]["start"])
    end = parse_hhmm(cfg["quiet_hours"]["end"])
    minute = when.hour * 60 + when.minute
    if start <= end:
        return start <= minute < end
    return minute >= start or minute < end


def solar_power_w(cfg, tank_c, air_c, rad):
    s = cfg["solar"]
    gain = s["collector_area_m2"] * (s["optical_efficiency"] * rad - s["loss_w_per_m2k"] * (tank_c - air_c))
    return max(0.0, gain)


def step_passive(cfg, weather, when, tank_c, cold_c, heater_on):
    """Advance the tank temperature by one step. Returns the new temperature."""
    seconds = STEP_MIN * 60
    capacity = cfg["tank"]["liters"] * WATER_J_PER_L_K
    air = weather.air(when)
    energy = solar_power_w(cfg, tank_c, air, weather.radiation(when)) * seconds
    energy -= cfg["tank"]["heat_loss_w_per_k"] * (tank_c - air) * seconds
    if heater_on and tank_c < cfg["comfort"]["thermostat_temp_c"]:
        energy += cfg["tank"]["heater_kw"] * 1000.0 * seconds
    liters = cfg["usage"]["liters_at_40c_by_hour"].get(str(when.hour), 0) * STEP_MIN / 60.0
    if liters:
        drawn_at = min(tank_c, USE_TEMP_C)
        energy -= liters * WATER_J_PER_L_K * max(0.0, drawn_at - cold_c)
    new = tank_c + energy / capacity
    return max(min(new, 95.0), min(air, cold_c))


def sun_will_cover(cfg, weather, when, tank_c, cold_c):
    """True if, with the element off, the sun keeps the tank above the minimum
    for the whole look-ahead window and ends it warmer than it is now."""
    steps = int(cfg["solar"]["lookahead_hours"] * 60 / STEP_MIN)
    temp = tank_c
    t = when
    for _ in range(steps):
        temp = step_passive(cfg, weather, t, temp, cold_c, False)
        if temp < cfg["comfort"]["min_temp_c"]:
            return False
        t += dt.timedelta(minutes=STEP_MIN)
    return temp > tank_c


def decide(cfg, weather, when, tank_c, cold_c, was_on):
    """Policy: returns (heater_on, reason)."""
    c = cfg["comfort"]
    if in_quiet_hours(cfg, when):
        return False, "quiet hours"
    if tank_c < c["min_temp_c"]:
        return True, "below minimum temperature"
    if was_on and tank_c < c["heat_to_temp_c"]:
        if sun_will_cover(cfg, weather, when, tank_c, cold_c):
            return False, "sun will finish the heating"
        return True, "heating up to target"
    return False, "water is hot enough"


def simulate(cfg, weather, now):
    """Replay the last days and return (tank_c, heater_on, reason, cold_c, trace)."""
    step = dt.timedelta(minutes=STEP_MIN)
    now = now.replace(minute=now.minute - now.minute % STEP_MIN, second=0, microsecond=0)
    start = max(weather.first, now - dt.timedelta(days=REPLAY_DAYS))
    start = start.replace(minute=0, second=0, microsecond=0)
    # Mains water follows the multi-day average air temperature.
    cold_c = min(25.0, max(10.0, weather.mean_air(start, now)))
    tank_c = float(cfg["comfort"]["min_temp_c"])
    heater_on = False
    trace = []
    when = start
    while True:
        heater_on, reason = decide(cfg, weather, when, tank_c, cold_c, heater_on)
        trace.append((when, tank_c, heater_on))
        if when >= now:
            return tank_c, heater_on, reason, cold_c, trace
        tank_c = step_passive(cfg, weather, when, tank_c, cold_c, heater_on)
        when += step


# ------------------------------------------------------------------- tuya

class Tuya:
    def __init__(self, endpoint, access_id, access_secret):
        self.endpoint = endpoint.rstrip("/")
        self.access_id = access_id
        self.secret = access_secret
        self.token = ""

    def _request(self, method, path, body=None):
        payload = json.dumps(body, separators=(",", ":")) if body is not None else ""
        t = str(int(time.time() * 1000))
        to_sign = "\n".join([method, hashlib.sha256(payload.encode()).hexdigest(), "", path])
        message = self.access_id + self.token + t + to_sign
        sign = hmac.new(self.secret.encode(), message.encode(), hashlib.sha256).hexdigest().upper()
        headers = {
            "client_id": self.access_id,
            "sign": sign,
            "t": t,
            "sign_method": "HMAC-SHA256",
            "Content-Type": "application/json",
        }
        if self.token:
            headers["access_token"] = self.token
        result = http_json(self.endpoint + path, method=method, headers=headers, body=payload or None)
        if not result.get("success"):
            raise RuntimeError(f"Tuya API error on {path}: {result.get('code')} {result.get('msg')}")
        return result["result"]

    def login(self):
        self.token = ""
        self.token = self._request("GET", "/v1.0/token?grant_type=1")["access_token"]

    def switch(self, device_id, on, countdown_seconds=0):
        functions = self._request("GET", f"/v1.0/devices/{device_id}/functions").get("functions", [])
        codes = [f["code"] for f in functions]
        switch_code = next((c for c in ("switch", "switch_1") if c in codes), None)
        if switch_code is None:
            switch_code = next((c for c in codes if c.startswith("switch")), None)
        if switch_code is None:
            raise RuntimeError(f"no on/off function found on device (functions: {codes})")
        self._request("POST", f"/v1.0/devices/{device_id}/commands",
                      {"commands": [{"code": switch_code, "value": bool(on)}]})
        # Failsafe: if this script ever stops running, the switch turns itself off.
        countdown_code = switch_code.replace("switch", "countdown")
        if on and countdown_seconds and countdown_code in codes:
            try:
                self._request("POST", f"/v1.0/devices/{device_id}/commands",
                              {"commands": [{"code": countdown_code, "value": int(countdown_seconds)}]})
            except RuntimeError as exc:
                print(f"warning: could not set failsafe countdown: {exc}")
        return switch_code


# ------------------------------------------------------------------- main

def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", default=str(Path(__file__).with_name("config.json")))
    parser.add_argument("--cache", default=str(Path(__file__).with_name(".cache") / "weather.json"),
                        help="weather cache file")
    parser.add_argument("--dry-run", action="store_true", help="decide only, do not touch the switch")
    parser.add_argument("--trace", action="store_true", help="print the replayed hourly history")
    args = parser.parse_args()

    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    tz = ZoneInfo(cfg["location"]["timezone"])
    now = dt.datetime.now(tz)
    weather = Weather(fetch_weather(cfg, args.cache))
    tank_c, heater_on, reason, cold_c, trace = simulate(cfg, weather, now)

    if args.trace:
        for when, temp, on in trace:
            if when.minute == 0:
                print(f"{when:%a %d/%m %H:%M}  tank {temp:5.1f}C  air {weather.air(when):5.1f}C  "
                      f"sun {weather.radiation(when):4.0f}W/m2  heater {'ON' if on else 'off'}")
        on_hours = sum(1 for _, _, on in trace if on) * STEP_MIN / 60.0
        print(f"heater-on time over the replay: {on_hours:.1f} h "
              f"(~{on_hours * cfg['tank']['heater_kw'] / REPLAY_DAYS:.1f} kWh/day)")

    state = "ON" if heater_on else "OFF"
    line = (f"{now:%Y-%m-%d %H:%M} {cfg['location']['name']}: air {weather.air(now):.1f}C, "
            f"sun {weather.radiation(now):.0f} W/m2, estimated tank {tank_c:.1f}C "
            f"-> heater {state} ({reason})")
    print(line)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    if args.dry_run:
        return 0
    access_id = os.environ.get("TUYA_ACCESS_ID")
    secret = os.environ.get("TUYA_ACCESS_SECRET")
    device_id = os.environ.get("TUYA_DEVICE_ID")
    if not (access_id and secret and device_id):
        print("error: TUYA_ACCESS_ID / TUYA_ACCESS_SECRET / TUYA_DEVICE_ID are not set "
              "(use --dry-run to only print the decision)", file=sys.stderr)
        return 2
    tuya = Tuya(os.environ.get("TUYA_ENDPOINT") or cfg["tuya"]["endpoint"], access_id, secret)
    tuya.login()
    tuya.switch(device_id, heater_on, cfg["tuya"].get("failsafe_countdown_seconds", 0))
    print(f"switch set to {state}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
