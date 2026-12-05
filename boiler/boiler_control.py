#!/usr/bin/env python3
"""Plans tomorrow's on/off hours of a solar + electric water heater from the weather forecast.

Runs once a day, in the evening (GitHub Actions). Each run:
  1. Downloads hourly weather for the home from Open-Meteo: the last 3 days
     (to estimate how hot the tank is now) and the next days (forecast of air
     temperature and sunshine).
  2. Simulates the tank in 15-minute steps: the sun heats it through the
     collectors, hot-water use and cold air cool it, the electric element heats
     it when switched on.
  3. Chooses the electric heating slots so the water stays hot all day
     (except during the quiet hours), heats only shortly before it is needed,
     and leaves the work to the sun whenever the forecast says the sun will do it.
  4. Writes the plan into the switch itself as dated on/off timers (Tuya
     cloud timers), replacing the previous plan. The switch then runs it on its
     own; nothing has to stay running. The plan covers tomorrow and the day
     after, so one missed evening run still leaves a working plan.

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
TIMER_CATEGORY = "weather_plan"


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

def fetch_weather(cfg, cache_path=None, max_age_min=30):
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
            "forecast_days": 4,
            "timezone": loc["timezone"],
        })
        # Same data from two Open-Meteo servers; the second one is a backup.
        for host in ("api.open-meteo.com", "historical-forecast-api.open-meteo.com"):
            try:
                hourly = http_json(f"https://{host}/v1/forecast?" + query)["hourly"]
            except Exception as exc:
                print(f"warning: weather download from {host} failed: {exc}")
                continue
            for t, temp, rad in zip(hourly["time"], hourly["temperature_2m"], hourly["shortwave_radiation"]):
                if temp is not None:
                    cache["hours"][t] = [float(temp), float(rad or 0.0)]
            cache["fetched"] = time.time()
            break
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


def step(cfg, weather, when, tank_c, cold_c, heater_on):
    """Advance the tank temperature by one 15-minute step."""
    seconds = STEP_MIN * 60
    capacity = cfg["tank"]["liters"] * WATER_J_PER_L_K
    air = weather.air(when)
    energy = solar_power_w(cfg, tank_c, air, weather.radiation(when)) * seconds
    energy -= cfg["tank"]["heat_loss_w_per_k"] * (tank_c - air) * seconds
    if heater_on and tank_c < cfg["comfort"]["thermostat_temp_c"]:
        energy += cfg["tank"]["heater_kw"] * 1000.0 * seconds
    liters = cfg["usage"]["liters_at_40c_by_hour"].get(str(when.hour), 0) * STEP_MIN / 60.0
    if liters:
        energy -= liters * WATER_J_PER_L_K * max(0.0, min(tank_c, USE_TEMP_C) - cold_c)
    new = tank_c + energy / capacity
    return max(min(new, 95.0), min(air, cold_c))


def run_model(cfg, weather, slots, heat, cold_c, start_c):
    """Simulates the tank over `slots` with the given heater on/off list.
    Returns the temperature at the start of each slot."""
    temps = []
    temp = start_c
    for when, on in zip(slots, heat):
        temps.append(temp)
        temp = step(cfg, weather, when, temp, cold_c, on)
    return temps


def plan(cfg, weather, now, until):
    """Finds when the electric element must be on, from the replay start to
    `until`. Just-in-time rule: whenever the water would drop below the minimum
    (outside the quiet hours), switch on the latest possible 15-minute slot
    before that moment, and repeat. Heating late wastes the least heat and gives
    the sun the first chance. Returns (slots, heat, temps)."""
    stride = dt.timedelta(minutes=STEP_MIN)
    start = max(weather.first, now - dt.timedelta(days=REPLAY_DAYS)).replace(minute=0, second=0, microsecond=0)
    slots = []
    t = start
    while t < until:
        slots.append(t)
        t += stride
    cold_c = min(25.0, max(10.0, weather.mean_air(start, now)))
    # Plan a few degrees above the minimum: the model is only an estimate.
    minimum = cfg["comfort"]["min_temp_c"] + cfg["comfort"].get("safety_margin_c", 0)
    thermostat = cfg["comfort"]["thermostat_temp_c"]
    max_lead = int(cfg["plan"]["max_preheat_hours"] * 60 / STEP_MIN)
    quiet = [in_quiet_hours(cfg, w) for w in slots]
    heat = [False] * len(slots)
    given_up = set()  # moments that cannot be fixed even with full heating
    first = 1
    while True:
        temps = run_model(cfg, weather, slots, heat, cold_c, float(minimum))
        bad = next((i for i in range(first, len(slots))
                    if temps[i] < minimum and not quiet[i] and i not in given_up), None)
        if bad is None:
            return slots, heat, temps
        first = bad
        j = next((k for k in range(bad - 1, max(-1, bad - 1 - max_lead), -1)
                  if not heat[k] and not quiet[k] and temps[k] < thermostat - 0.5), None)
        if j is None:
            given_up.add(bad)
        else:
            heat[j] = True


def heating_slots(slots, heat, day_start, day_end, merge_gap_min):
    """On-intervals [(start, end)] within one day, merging short gaps."""
    out = []
    stride = dt.timedelta(minutes=STEP_MIN)
    for when, on in zip(slots, heat):
        if not on or not (day_start <= when < day_end):
            continue
        if out and when - out[-1][1] <= dt.timedelta(minutes=merge_gap_min):
            out[-1][1] = when + stride
        else:
            out.append([when, when + stride])
    return [tuple(x) for x in out]


# ------------------------------------------------------------------- tuya

class Tuya:
    def __init__(self, endpoint, access_id, access_secret):
        self.endpoint = endpoint.rstrip("/")
        self.access_id = access_id
        self.secret = access_secret
        self.token = ""

    def request(self, method, path, body=None):
        payload = json.dumps(body, separators=(",", ":")) if body is not None else ""
        t = str(int(time.time() * 1000))
        to_sign = "\n".join([method, hashlib.sha256(payload.encode()).hexdigest(), "", path])
        message = self.access_id + self.token + t + to_sign
        sign = hmac.new(self.secret.encode(), message.encode(), hashlib.sha256).hexdigest().upper()
        headers = {"client_id": self.access_id, "sign": sign, "t": t,
                   "sign_method": "HMAC-SHA256", "Content-Type": "application/json"}
        if self.token:
            headers["access_token"] = self.token
        result = http_json(self.endpoint + path, method=method, headers=headers, body=payload or None)
        if not result.get("success"):
            raise RuntimeError(f"Tuya API error on {method} {path}: {result.get('code')} {result.get('msg')}")
        return result.get("result")

    def login(self):
        self.token = ""
        self.token = self.request("GET", "/v1.0/token?grant_type=1")["access_token"]

    def switch_code(self, device_id):
        functions = self.request("GET", f"/v1.0/devices/{device_id}/functions").get("functions", [])
        codes = [f["code"] for f in functions]
        for code in ("switch", "switch_1"):
            if code in codes:
                return code
        found = next((c for c in codes if c.startswith("switch")), None)
        if found is None:
            raise RuntimeError(f"no on/off function found on the device (functions: {codes})")
        return found

    def replace_plan(self, device_id, tz_name, slots):
        """Deletes the previous plan and writes one dated on/off timer pair per slot."""
        code = self.switch_code(device_id)
        try:
            self.request("DELETE", f"/v1.0/devices/{device_id}/timers/categories/{TIMER_CATEGORY}")
        except RuntimeError as exc:
            print(f"note: no previous plan deleted ({exc})")
        offset = dt.datetime.now(ZoneInfo(tz_name)).strftime("%z")
        offset = offset[:3] + ":" + offset[3:]
        instruct = []
        for start, end in slots:
            for when, value in ((start, True), (end, False)):
                instruct.append({"date": when.strftime("%Y%m%d"), "time": when.strftime("%H:%M"),
                                 "functions": [{"code": code, "value": value}]})
        if not instruct:
            return 0
        self.request("POST", f"/v1.0/devices/{device_id}/timers", {
            "category": TIMER_CATEGORY,
            "alias_name": "weather plan",
            "loops": "0000000",
            "timezone_id": tz_name,
            "time_zone": offset,
            "instruct": instruct,
        })
        return len(instruct)


# ------------------------------------------------------------------- main

def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", default=str(Path(__file__).with_name("config.json")))
    parser.add_argument("--cache", default=str(Path(__file__).with_name(".cache") / "weather.json"))
    parser.add_argument("--dry-run", action="store_true", help="print the plan only, do not touch the switch")
    parser.add_argument("--trace", action="store_true", help="print the simulated tank temperature per hour")
    args = parser.parse_args()

    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    tz_name = cfg["location"]["timezone"]
    tz = ZoneInfo(tz_name)
    now = dt.datetime.now(tz)
    weather = Weather(fetch_weather(cfg, args.cache))

    tomorrow = (now + dt.timedelta(days=1)).date()
    days = [tomorrow + dt.timedelta(days=i) for i in range(cfg["plan"]["days"])]
    day_bounds = [(dt.datetime.combine(d, dt.time(), tz), dt.datetime.combine(d + dt.timedelta(days=1), dt.time(), tz))
                  for d in days]
    now_slot = now.replace(minute=now.minute - now.minute % STEP_MIN, second=0, microsecond=0)
    slots, heat, temps = plan(cfg, weather, now_slot, day_bounds[-1][1])
    thermostat = cfg["comfort"]["thermostat_temp_c"]
    slot_kwh = cfg["tank"]["heater_kw"] * STEP_MIN / 60.0

    lines = []
    all_slots = []
    for (d_start, d_end), day in zip(day_bounds, days):
        if d_end - dt.timedelta(hours=1) > weather.last:
            lines.append(f"{day:%a %d/%m}: no forecast available")
            continue
        day_slots = heating_slots(slots, heat, d_start, d_end, cfg["plan"]["merge_gap_minutes"])
        all_slots += day_slots
        idx = [i for i, w in enumerate(slots) if d_start <= w < d_end]
        # Energy actually drawn: the tank's own thermostat cuts power once the water is hot.
        kwh = sum(slot_kwh for i in idx if heat[i] and temps[i] < thermostat)
        hours = sum((e - b).total_seconds() for b, e in day_slots) / 3600
        sun = sum(weather.radiation(d_start + dt.timedelta(hours=h)) for h in range(24)) / 1000
        air = [weather.air(d_start + dt.timedelta(hours=h)) for h in range(24)]
        awake = [temps[i] for i in idx if not in_quiet_hours(cfg, slots[i])]
        text = ", ".join(f"{b:%H:%M}-{e:%H:%M}" for b, e in day_slots) or "no electric heating needed"
        lines.append(f"{day:%a %d/%m}: air {min(air):.0f}-{max(air):.0f}C, sun {sun:.1f} kWh/m2 -> "
                     f"heater {hours:.2f} h (~{kwh:.1f} kWh): {text}; water {min(awake):.0f}-{max(awake):.0f}C")

    if args.trace:
        for when, temp, on in zip(slots, temps, heat):
            if when >= now_slot - dt.timedelta(hours=1) and when.minute == 0:
                print(f"{when:%a %d/%m %H:%M}  tank {temp:5.1f}C  air {weather.air(when):5.1f}C  "
                      f"sun {weather.radiation(when):4.0f}W/m2  heater {'ON' if on else 'off'}")
    print(f"plan made {now:%Y-%m-%d %H:%M} for {cfg['location']['name']}")
    for line in lines:
        print(line)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write("\n".join(["### Boiler plan", ""] + [f"- {l}" for l in lines]) + "\n")

    if args.dry_run:
        return 0
    access_id = os.environ.get("TUYA_ACCESS_ID")
    secret = os.environ.get("TUYA_ACCESS_SECRET")
    device_id = os.environ.get("TUYA_DEVICE_ID")
    if not (access_id and secret and device_id):
        print("error: TUYA_ACCESS_ID / TUYA_ACCESS_SECRET / TUYA_DEVICE_ID are not set "
              "(use --dry-run to only print the plan)", file=sys.stderr)
        return 2
    tuya = Tuya(os.environ.get("TUYA_ENDPOINT") or cfg["tuya"]["endpoint"], access_id, secret)
    tuya.login()
    count = tuya.replace_plan(device_id, tz_name, all_slots)
    print(f"wrote {count} timers to the switch")
    return 0


if __name__ == "__main__":
    sys.exit(main())
