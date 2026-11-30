"""Trip planning: real itineraries instead of a model's sense of the map.

Transit trips come from Transitous, a public trip planner built on the agencies' own schedules
(MTA subway, buses, LIRR and Metro-North, NJ Transit) with live arrivals where the agency
publishes them. It does not carry the JFK AirTrain or PATH, so trips to and from JFK are
planned to the AirTrain stations and the AirTrain leg is added from the Port Authority's own
figures, and PATH is named as not covered rather than left out silently.

Car trips use what taxi and app rides between the same two taxi zones took at the same hour,
from the lake (agg_trip_times_zone_pair). That is history, not live traffic, and the summary
says so.
"""

from __future__ import annotations

import json
import math
import re
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from . import Tool, ToolResult, bridges, failed, railfares
from .http import env, get_json

NY = ZoneInfo("America/New_York")
TRANSITOUS = "https://api.transitous.org/api/v5/plan"
GEO = Path(__file__).resolve().parents[3] / "web" / "static" / "geo"
# The region a trip may start or end in: the five boroughs and the nearby suburbs and airports.
BOX = (-74.6, 40.35, -73.4, 41.2)

AIRTRAIN_URL = "https://www.jfkairport.com/to-from-airport/air-train"
JFK = {
    "name": "JFK Airport",
    "lat": 40.6441,
    "lon": -73.7823,
    "stations": [
        ("Howard Beach-JFK Airport station", 40.6604, -73.8303),
        ("Jamaica station (Sutphin Blvd-Archer Av, LIRR)", 40.7003, -73.8080),
    ],
}
# From the Port Authority's AirTrain page: any terminal in under 20 minutes from Jamaica or
# Howard Beach, trains every 5 to 15 minutes, $8.75 one way.
AIRTRAIN = {"minutes": (8, 20), "fare_usd": 8.75}
EWR_URL = "https://www.newarkairport.com/to-from-airport/air-train"
EWR = {
    "name": "Newark Airport",
    "lat": 40.6895,
    "lon": -74.1745,
    "station": ("Newark Liberty International Airport train station", 40.7046, -74.1906),
}
JFK["code"], EWR["code"] = "jfk", "ewr"
# The AirTrain stop by the Q3, Q10 and B15. The fare is charged only at Jamaica and Howard
# Beach (jfkairport.com AirTrain page, read 28 November 2026), so riding from here is free.
LEFFERTS = {"name": "Lefferts Blvd AirTrain station", "lat": 40.66151, "lon": -73.824104}
LEFFERTS_KEY = "jfk:Lefferts Blvd"
LGA_TERMINALS = {"A": (40.7728, -73.8862), "B": (40.7729, -73.8725), "C": (40.7703, -73.8645)}
# JFK's AirTrain stops at each terminal, from OpenStreetMap.
JFK["terminals"] = {
    "1": (40.64307, -73.78907),
    "4": (40.64392, -73.78241),
    "5": (40.64681, -73.77986),
    "7": (40.64823, -73.78319),
    "8": (40.64675, -73.78886),
}
AIRPORT_WORDS = {
    "jfk": JFK,
    "kennedy": JFK,
    "john f kennedy": JFK,
    "ewr": EWR,
    "newark airport": EWR,
    "newark liberty": EWR,
    "newark international": EWR,
}
NAMED = {
    "lga": ("LaGuardia Airport", 40.7729, -73.8725),
    "laguardia": ("LaGuardia Airport", 40.7729, -73.8725),
    "la guardia": ("LaGuardia Airport", 40.7729, -73.8725),
    "jamaica station": ("Jamaica station (LIRR, AirTrain)", 40.6996, -73.8085),
    "atlantic terminal": ("Atlantic Terminal (LIRR)", 40.6840, -73.9776),
    "fulton center": ("Fulton Center", 40.7102, -74.0079),
    "oculus": ("World Trade Center Oculus", 40.7115, -74.0110),
    "hudson yards": ("Hudson Yards", 40.7554, -74.0010),
    "moynihan": ("Moynihan Train Hall", 40.7516, -73.9962),
    "jamaica center": ("Jamaica Center-Parsons/Archer", 40.7022, -73.8010),
    "bed stuy": ("Bedford-Stuyvesant", 40.6872, -73.9418),
    "bedstuy": ("Bedford-Stuyvesant", 40.6872, -73.9418),
    # Said alone, Grand Army Plaza is Brooklyn's, at the top of Prospect Park.
    "grand army plaza": ("Grand Army Plaza, Brooklyn", 40.6744, -73.9701),
    # A bare cross street means Manhattan's: 42nd Street is Times Square to Grand Central.
    "42nd street": ("42nd St, Midtown", 40.7553, -73.9844),
    "42nd st": ("42nd St, Midtown", 40.7553, -73.9844),
    "34th street": ("34th St-Herald Square", 40.7497, -73.9878),
    "34th st": ("34th St-Herald Square", 40.7497, -73.9878),
    "14th street": ("14th St-Union Square", 40.7347, -73.9904),
    "14th st": ("14th St-Union Square", 40.7347, -73.9904),
    "125th street": ("125th St, Harlem", 40.8075, -73.9454),
    "125th st": ("125th St, Harlem", 40.8075, -73.9454),
    "midtown": ("Midtown Manhattan", 40.7549, -73.9840),
    "times square": ("Times Square", 40.7580, -73.9855),
    "penn station": ("Penn Station", 40.7506, -73.9935),
    "grand central": ("Grand Central Terminal", 40.7527, -73.9772),
    "port authority": ("Port Authority Bus Terminal", 40.7570, -73.9903),
    "downtown brooklyn": ("Downtown Brooklyn", 40.6928, -73.9903),
    "lower manhattan": ("Lower Manhattan", 40.7075, -74.0113),
    "financial district": ("Financial District", 40.7075, -74.0113),
    # Hoboken said alone is its terminal (PATH, NJ Transit, the ferry), where almost every trip
    # there arrives; the middle of town is a 15 min walk on, past where the reader gets off.
    "hoboken": ("Hoboken Terminal", 40.73586, -74.02922),
    "jersey city": ("Jersey City, NJ", 40.7178, -74.0431),
}


def _now() -> datetime:
    return datetime.now(NY)


# Stations and street corners -------------------------------------------------------------------


# Transit ---------------------------------------------------------------------------------------


def _decode(points: str, precision: int) -> list[list[float]]:
    """Google encoded polyline to [lon, lat] pairs."""
    coords, idx, lat, lon, f = [], 0, 0, 0, 10**precision
    while idx < len(points):
        for which in (0, 1):
            shift = result = 0
            while True:
                b = ord(points[idx]) - 63
                idx += 1
                result |= (b & 0x1F) << shift
                shift += 5
                if b < 0x20:
                    break
            delta = ~(result >> 1) if result & 1 else result >> 1
            if which == 0:
                lat += delta
            else:
                lon += delta
        coords.append([round(lon / f, 5), round(lat / f, 5)])
    return coords


def _hm(iso: str) -> str:
    t = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(NY)
    return t.strftime("%-I:%M %p")


_MODE = {
    "SUBWAY": "subway",
    "METRO": "subway",
    "BUS": "bus",
    "REGIONAL_RAIL": "train",
    "LONG_DISTANCE": "train",  # Amtrak
    "HIGHSPEED_RAIL": "train",
    "RAIL": "train",
    "SUBURBAN": "train",
    "FERRY": "ferry",
    "TRAM": "tram",
    "COACH": "bus",
}


_AGENCY = {
    "Long Island Rail Road": "LIRR",
    "Metro-North Railroad": "Metro-North",
    "NJ TRANSIT RAIL": "NJ Transit",
    "NY Waterway": "NY Waterway",
    "NYC Ferry": "NYC Ferry",
    "New York City Department of Transportation": "Staten Island Ferry",  # its only ferry
    "PATH": "PATH",
    "Port Authority Trans-Hudson": "PATH",
    "Port Authority Trans-Hudson Corporation": "PATH",
}


def _kind(leg: dict) -> str | None:
    """The kind of ride. The Staten Island Railway is a train on the map and the subway in
    everything a rider does: the same fare, with the same free transfer."""
    if leg.get("agencyName") == "MTA New York City Transit" and leg.get("mode") == "REGIONAL_RAIL":
        return "subway"
    if _AGENCY.get(leg.get("agencyName") or "") == "PATH":
        # The planner may call PATH a subway and name its runs by an inside code (ATW); riders,
        # the fare and the step-free check all treat it as PATH.
        return "train"
    return _MODE.get(leg.get("mode", ""))


HBLR = "Light Rail"  # Hudson-Bergen, short enough for a badge


def _leg_text(leg: dict, end: str) -> str:
    mode = leg.get("mode", "")
    mins = round(leg.get("duration", 0) / 60)
    if mode == "WALK":
        to = end if leg["to"]["name"] == "END" else leg["to"]["name"]
        return f"walk {mins} min to {to}" if mins >= 1 else ""
    kind = _kind(leg) or mode.lower()
    name = leg.get("routeShortName") or leg.get("displayName") or ""
    agency = leg.get("agencyName") or ""
    if kind == "subway":
        # The feeds call the rush hour express runs FX, 6X and 7X; riders say F express.
        what = f"{name[0]} express train" if re.fullmatch(r"[0-9A-Z]X", name) else f"{name} train"
    elif kind == "bus":
        what = f"{name} bus"
    elif kind == "train" and _AGENCY.get(agency) == "PATH":
        what = "PATH train"
    elif kind == "train":
        what = f"{agency} train" + (
            f" ({leg.get('routeLongName')})" if leg.get("routeLongName") else ""
        )
    elif kind == "ferry":
        ferry = _AGENCY.get(agency, agency)
        what = ferry if "erry" in ferry else f"{ferry} ferry"
    else:
        what = f"{agency} {kind}".strip()
    stops = len(leg.get("intermediateStops") or []) + 1
    toward = f" toward {_headsign(leg, name)}" if leg.get("headsign") else ""
    live = ", live times" if leg.get("realTime") else ""
    return (
        f"{what}{toward} from {leg['from']['name']} at {_hm(leg['startTime'])} to "
        f"{leg['to']['name']}, {stops} stop{'s' if stops > 1 else ''}, {mins} min{live}"
    )


# A trip for someone who cannot rush or use stairs gets more time at every change.
_STEP_FREE: ContextVar[bool] = ContextVar("step_free", default=False)
_FAR_WALK: ContextVar[bool] = ContextVar("far_walk", default=False)


def _slack() -> dict:
    """Time allowed to change trains: the planner's own minimum is a sprint between
    platforms, so at least 3 minutes, and 5 at double pace for a step-free trip."""
    far = {"maxPreTransitTime": 1800, "maxPostTransitTime": 1800} if _FAR_WALK.get() else {}
    if _STEP_FREE.get():
        return {"minTransferTime": 5, "transferTimeFactor": 2, **far}
    return {"minTransferTime": 3, **far}


def _plan(a: dict, b: dict, when: datetime, arrive_by: bool, n: int = 5) -> list[dict]:
    base = {
        "fromPlace": f"{a['lat']:.5f},{a['lon']:.5f}",
        "toPlace": f"{b['lat']:.5f},{b['lon']:.5f}",
        "time": when.astimezone(NY).isoformat(timespec="minutes"),
        "arriveBy": "true" if arrive_by else "false",
        **_slack(),
    }

    def simplest(cap: int) -> list[dict]:
        params = {**base, "numItineraries": n, "maxTransfers": cap}
        return get_json(TRANSITOUS, params, ttl_s=120).get("itineraries") or []

    # Most longer trips change trains, and then the one-seat rides are asked for as well: both at
    # once, instead of one after the other.
    early = None
    if _metres(a, b) > 3000:
        pool = ThreadPoolExecutor(max_workers=1)
        early = pool.submit(simplest, 0)
        pool.shutdown(wait=False)
    # Step-free trips drop routes with stairs, so they need more to choose from.
    many = {**base, "numItineraries": n * (4 if _STEP_FREE.get() else 2)}
    its = list(get_json(TRANSITOUS, many, ttl_s=120).get("itineraries") or [])
    # When every option changes trains, ask for the simplest ones too: one seat all the way (a
    # reader with bags or a stroller takes the direct F over a faster change), or one change.
    fewest = min((it.get("transfers", 0) for it in its), default=0)
    for cap in ([0] if fewest >= 1 else []) + ([1] if fewest >= 2 else []):
        try:
            its += early.result(timeout=20) if early and cap == 0 else simplest(cap)
        except Exception:  # noqa: BLE001
            pass

    its = [it for it in its if not _cancelled(it) and not _shuttle_only(it)]
    out, seen = [], set()

    # Best first, where each transfer counts as five extra minutes: people prefer one seat.
    def rides(it: dict) -> list[dict]:
        return [lg for lg in _tidy(it["legs"]) if lg.get("mode") != "WALK"]

    def arrival(it: dict) -> float:
        return datetime.fromisoformat(it["endTime"].replace("Z", "+00:00")).timestamp()

    def departure(it: dict) -> float:
        return datetime.fromisoformat(it["startTime"].replace("Z", "+00:00")).timestamp()

    # Arriving by a time: leave as late as possible. Otherwise arrive as early as possible.
    # Either way each ride after the first costs five minutes, since people prefer one seat.
    ranked = sorted(
        its,
        key=lambda it: (-departure(it) if arrive_by else arrival(it)) + 300 * len(rides(it)),
    )
    for it in ranked:
        rides_ = rides(it)
        sig = tuple(lg.get("routeShortName") or lg.get("agencyName") for lg in rides_)
        if sig in seen:
            continue
        seen.add(sig)
        out.append(it)
    return out


def _shuttle_only(it: dict) -> bool:
    """A ride on NY Waterway's Manhattan buses without its ferry: they are shuttles for ferry
    riders (Chinatown to the Intrepid was sent on the 59th St shuttle "plus the bus fare")."""
    legs = it.get("legs") or []

    def waterway(lg: dict) -> bool:
        return "waterway" in (lg.get("agencyName") or "").lower()

    bus = any(waterway(lg) and lg.get("mode") == "BUS" for lg in legs)
    return bus and not any(waterway(lg) and lg.get("mode") == "FERRY" for lg in legs)


def _cancelled(it: dict) -> bool:
    """The planner carries live cancellations: a ride that is cancelled, or whose boarding or
    drop-off stop is, is not a plan. Only rides count: the planner also puts the flag on the
    walks between them, and reading those threw out every itinerary for some trips."""
    return any(
        lg.get("cancelled")
        or (lg.get("from") or {}).get("cancelled")
        or (lg.get("to") or {}).get("cancelled")
        for lg in it.get("legs") or []
        if lg.get("mode") != "WALK"
    )


def _metres(a: dict, b: dict) -> float:
    dy = (a["lat"] - b["lat"]) * 111_320
    dx = (a["lon"] - b["lon"]) * 111_320 * math.cos(math.radians(a["lat"]))
    return math.hypot(dx, dy)


def _coords(lg: dict) -> list[list[float]]:
    """A leg's path: the planner's geometry when it has a real one, otherwise the stops it
    passes in order (or a straight walk), so no leg is missing from the map."""
    if "_coords" in lg:
        return lg["_coords"]
    g = lg.get("legGeometry")
    line = _decode(g["points"], g.get("precision", 6)) if g and g.get("points") else []
    stops = [lg.get("from") or {}, *(lg.get("intermediateStops") or []), lg.get("to") or {}]
    by_stop = [[round(x["lon"], 5), round(x["lat"], 5)] for x in stops if "lat" in x]
    return line if len(line) > len(by_stop) else by_stop


def _tidy(legs: list[dict]) -> list[dict]:
    """A planner chasing the earliest arrival will ride a bus one stop to save a minute. A
    person walks it, so short hops become walking, and walks next to each other are merged
    (with their paths joined, so the map shows the whole walk)."""
    out: list[dict] = []
    for lg in legs:
        lg = {**lg, "_coords": _coords(lg)}
        hop = (
            lg.get("mode") == "BUS"
            and not lg.get("intermediateStops")
            and lg.get("duration", 0) <= 300
        )
        if hop:
            lg = {**lg, "mode": "WALK", "duration": _metres(lg["from"], lg["to"]) * 1.25 / 1.35}
        if lg.get("mode") == "WALK" and out and out[-1].get("mode") == "WALK":
            out[-1] = {
                **out[-1],
                "to": lg["to"],
                "duration": out[-1]["duration"] + lg["duration"],
                "_coords": out[-1]["_coords"] + lg["_coords"],
            }
            continue
        out.append(lg)
    return out


def _itinerary(
    it: dict, end: str, extra: tuple[str, int, int] | None = None, before: bool = False
) -> dict:
    """One planner itinerary as the guide reads it. `extra` is a leg the planner does not carry
    (the AirTrain): its text and its shortest and longest minutes, ridden after the planned trip,
    or before it when `before`. Leave, arrive and the door to door minutes all include it."""
    it = {**it, "legs": _tidy(it["legs"])}
    it["transfers"] = max(0, sum(lg["mode"] != "WALK" for lg in it["legs"]) - 1)
    legs = [x for x in (_leg_text(lg, end) for lg in it["legs"]) if x]
    # Leaving and arriving follow the walks as merged above, so "leave 9:29, walk 14 min, train
    # at 9:40" cannot happen: leave = first ride minus the walk to it.
    rides = [i for i, lg in enumerate(it["legs"]) if lg["mode"] != "WALK"]

    def ts(x: str) -> float:
        return datetime.fromisoformat(x.replace("Z", "+00:00")).timestamp()

    if rides:
        first, last = rides[0], rides[-1]
        leave_ts = ts(it["legs"][first]["startTime"]) - sum(
            lg["duration"] for lg in it["legs"][:first]
        )
        end_ts = ts(it["legs"][last]["endTime"]) + sum(
            lg["duration"] for lg in it["legs"][last + 1 :]
        )
    else:
        leave_ts, end_ts = ts(it["startTime"]), ts(it["endTime"])
    lo = hi = round((end_ts - leave_ts) / 60)
    arrive = datetime.fromtimestamp(end_ts, NY).strftime("%-I:%M %p")
    if extra:
        lo, hi = lo + extra[1], hi + extra[2]
        if before:  # from the terminals: leave early enough for the slow end of the AirTrain
            legs.insert(0, extra[0])
            leave_ts -= 60 * extra[2]
            lo = hi  # leave and arrive are both fixed, so the trip takes what lies between
        else:  # to the terminals: arrival is a window
            legs.append(extra[0])
            a, b = (datetime.fromtimestamp(end_ts + 60 * m, NY) for m in extra[1:])
            arrive = (
                f"{a.strftime('%-I:%M')} to {b.strftime('%-I:%M %p')} at the terminals "
                f"(train station {arrive})"
            )
            end_ts += 60 * extra[2]
    walk = round(sum(lg["duration"] for lg in it["legs"] if lg["mode"] == "WALK") / 60)
    return {
        "minutes": (lo, hi),
        "arrive_ts": end_ts,
        "leave_ts": leave_ts,
        "leave": datetime.fromtimestamp(leave_ts, NY).strftime("%-I:%M %p")
        + (" from the terminals" if extra and before else ""),
        "arrive": arrive,
        "transfers": it.get("transfers", 0),
        "walk_minutes": walk,
        "steps": legs,
        "live": any(lg.get("realTime") for lg in it["legs"]),
        "lines": [
            _line(lg, end)
            for lg in it["legs"]
            if round(lg.get("duration", 0) / 60) >= 1 or lg["mode"] != "WALK"
        ],
    }


def _headsign(lg: dict, name: str) -> str | None:
    """Where a run is headed, without the route name some agencies put first ("108 New York via
    Union City" on the 108)."""
    head = lg.get("headsign")
    if head and name and head.startswith(name + " ") and len(head) > len(name) + 3:
        head = head[len(name) + 1 :]
    if not head:
        return head
    # The Q70 is a loop signed "LaGuardia Link Fare Free Terminals B-C" both ways: from the
    # airport it is headed for the stop it lets you off at, not for where you got on.
    head = re.sub(r"(?i)\s*-?\s*\b(?:Link Fare Free|Exact Fare)\b", "", head).strip()
    head = re.sub(r"(?i)^Select Bus(?: Service)?\s+(?=\S)", "", head)
    start, end = (lg.get("from") or {}).get("name") or "", (lg.get("to") or {}).get("name") or ""
    if start and end and _tokens(start) <= _tokens(head) and _tokens(end) - _tokens(head):
        return end
    return head


_SIGN_SKIP = {"st", "av", "ave", "rd", "the", "and", "station", "of"}


def _tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", text.lower())
    return {w[:-1] if len(w) > 3 and w.endswith("s") else w for w in words} - _SIGN_SKIP


def _line(lg: dict, end: str) -> dict:
    """One leg as the page draws and lists it: mode, line name and colors, where it boards
    and gets off, when, how long, how many stops, and its path."""
    mode = _kind(lg) or ("walk" if lg["mode"] == "WALK" else "other")
    name = (
        lg.get("routeShortName")
        if mode in ("subway", "bus")
        else _AGENCY.get(lg.get("agencyName") or "", lg.get("agencyName") or "")
    )
    if mode == "tram" and lg.get("agencyName") == "NJ TRANSIT RAIL":
        name = HBLR if lg.get("routeShortName") == "HBLR" else "NJ Transit light rail"
    to = end if lg["to"].get("name") == "END" else lg["to"].get("name")
    start = lg["from"].get("name")
    out = {
        "mode": mode,
        "name": name or "",
        "agency": lg.get("agencyName") or "",
        "fare_url": lg.get("agencyFareUrl")
        or FARE_PAGES.get(_AGENCY.get(lg.get("agencyName") or "", "")),
        "color": "#" + lg["routeColor"] if lg.get("routeColor") else None,
        "text_color": "#" + lg["routeTextColor"] if lg.get("routeTextColor") else None,
        "from": None if start == "START" else start,
        "to": to,
        "depart": _hm(lg["startTime"]) if lg.get("startTime") and mode != "walk" else None,
        "depart_ts": (
            datetime.fromisoformat(lg["startTime"].replace("Z", "+00:00")).timestamp()
            if lg.get("startTime") and mode != "walk"
            else None
        ),
        "minutes": max(1, round(lg.get("duration", 0) / 60)),
        "stops": len(lg.get("intermediateStops") or []) + 1 if mode != "walk" else None,
        "headsign": _headsign(lg, name or ""),
        "direction": lg.get("directionId"),
        "live": bool(lg.get("realTime")),
        "coords": _coords(lg),
        "via": [x.get("name") for x in lg.get("intermediateStops") or [] if x.get("name")],
    }
    # The MTA's schedule signs the Q70 "LaGuardia Link Fare Free": no fare, and the subway after
    # it is paid in full.
    if mode == "bus" and re.search(r"(?i)\bfare free\b", lg.get("headsign") or ""):
        out["fare_usd"] = 0.0
    return out


def _airtrain_status(at: datetime) -> list[tuple[bool, str]]:
    """The AirTrain's own MTA alerts, each with whether it applies at the time of the trip."""
    from .live import MTA_ALERTS, _alert_hours, _plain

    try:
        d = get_json(MTA_ALERTS, ttl_s=120)
    except Exception:  # noqa: BLE001
        return []
    now, t = time.time(), at.timestamp()
    out = []
    for ent in d.get("entity", []):
        a = ent.get("alert", {})
        head = _plain(a.get("header_text", {}).get("translation"))
        if "AirTrain" not in head:
            continue
        periods = a.get("active_period") or [{}]
        hours, _ = _alert_hours(periods, now)
        during = any(
            int(p.get("start") or 0) <= t + 3600 and (not p.get("end") or t < int(p["end"]))
            for p in periods
        )
        out.append((during, f"{head} ({hours})"))
    return out


def _shuttle_at(alerts: list[tuple[bool, str]], station: str) -> bool:
    """Whether a shuttle bus replaces the AirTrain from this station at the trip time."""
    key = "howard beach" if "howard" in station.lower() else "jamaica"
    return any(on and key in head.lower() and "shuttle" in head.lower() for on, head in alerts)


@lru_cache(maxsize=1)
def _airtrain_paths() -> dict:
    """AirTrain track from each rail station to the terminals, from OpenStreetMap."""
    return json.loads((GEO / "airtrain.json").read_text())


def _add_airtrain(option: dict, key: str, to_airport: bool) -> None:
    paths = _airtrain_paths()
    coords = paths.get(key)
    if key == LEFFERTS_KEY:  # on the Howard Beach track, from Lefferts Blvd on
        hb = paths.get("jfk:Howard Beach-JFK Airport station") or []
        if hb:
            i = min(
                range(len(hb)),
                key=lambda k: (hb[k][0] - LEFFERTS["lon"]) ** 2 + (hb[k][1] - LEFFERTS["lat"]) ** 2,
            )
            coords = hb[i:]
    if not coords:
        return
    station = key.split(":", 1)[1].replace(" station", "")
    if station == "station":
        station = "Newark Airport station"
    line = {
        "mode": "train",
        "name": "AirTrain",
        "color": "#7b5cc4",
        "text_color": "#ffffff",
        "from": station if to_airport else "Terminals",
        "to": "Terminals" if to_airport else station,
        "depart": None,
        "minutes": AIRTRAIN["minutes"][1] if key.startswith("jfk") else 11,
        "stops": None,
        "headsign": None,
        "live": False,
        "coords": coords if to_airport else coords[::-1],
        "free": key == LEFFERTS_KEY,
    }
    # Getting off the AirTrain onto the train is a change like any other.
    if any(x.get("mode") not in ("walk", None) for x in option["lines"]):
        option["transfers"] = option.get("transfers", 0) + 1
    if to_airport:
        option["lines"].append(line)
    else:
        option["lines"].insert(0, line)


def _lefferts(
    city: dict,
    airport_end: dict,
    to_airport: bool,
    when: datetime,
    arrive_by: bool,
    paid: list[dict],
    status: list[tuple[bool, str]],
) -> list[dict]:
    """The cheapest way to or from JFK: the free AirTrain to Lefferts Blvd, then a local bus
    and the subway on one $3 fare. Offered when it is not much slower than the paid ways."""
    if any(on for on, _ in status):
        return []  # the AirTrain is out or changed: the paid stations carry the details
    pair = (city, LEFFERTS) if to_airport else (LEFFERTS, city)
    air = timedelta(minutes=AIRTRAIN["minutes"][1])
    t0 = when - air if to_airport and arrive_by else when
    t0 = when + air if not to_airport and not arrive_by else t0
    lo, hi = AIRTRAIN["minutes"]
    leg = (
        "AirTrain between Lefferts Blvd and "
        + (
            f"Terminal {airport_end['terminal']}"
            if airport_end.get("terminal")
            else "the terminals"
        )
        + f", {lo} to {hi} min, free (the AirTrain fare is charged only at Jamaica and "
        "Howard Beach)"
    )
    slowest = min((o["minutes"][1] for o in paid), default=None)
    for it in _plan(*pair, t0, arrive_by, n=3)[:3]:
        if not any(lg.get("mode") == "BUS" for lg in it["legs"]):
            continue
        end = "Lefferts Blvd" if to_airport else city["name"]
        o = _itinerary(it, end, (leg, lo, hi), before=not to_airport)
        if slowest is not None and o["minutes"][1] > slowest + 30:
            continue
        _add_airtrain(o, LEFFERTS_KEY, to_airport)
        return [o]
    return []


# NJ Transit's Northern Intrastate bus chart (effective 1 July 2026, linked from
# njtransit.com/adjustedfares): one zone is $1.90, the fare mta.info's Newark airport guide gives
# for the 62 between the terminals and Newark Penn. The go28 makes the same run.
EWR_BUS = {"routes": {"62", "GO28"}, "fare_usd": 1.90}
_EWR_TERMINAL = re.compile(r"^TERMINAL [ABC]\b", re.I)
_NEWARK_PENN_STOP = re.compile(r"NEWARK PENN STATION|RAYMOND BLVD SIDE", re.I)
_NOT_CHEAP = {"NJ Transit", "Amtrak", "Newark Airport Express"}


def _newark_bus(
    city: dict, to_airport: bool, when: datetime, arrive_by: bool, rail: list[dict]
) -> list[dict]:
    """The cheapest way to or from Newark Airport: the 62 or go28 from the terminals to Newark
    Penn on one bus zone, no AirTrain, then PATH or a local bus. Offered when it is not much
    slower than the train."""
    terminals = {"name": "Newark Airport", "lat": EWR["lat"], "lon": EWR["lon"]}
    pair = (city, terminals) if to_airport else (terminals, city)
    fastest = min((o["minutes"][1] for o in rail), default=None)
    for it in _plan(*pair, when, arrive_by, n=5)[:5]:
        o = _itinerary(it, "Newark Airport" if to_airport else city["name"])
        rides = [x for x in o.get("lines") or [] if x.get("mode") != "walk"]
        if not rides or any(x.get("name") in _NOT_CHEAP for x in rides):
            continue
        bus = rides[-1] if to_airport else rides[0]
        ends = (bus.get("from") or "", bus.get("to") or "")
        airport, penn = (ends[1], ends[0]) if to_airport else ends
        if not (
            bus.get("mode") == "bus"
            and str(bus.get("name") or "").upper() in EWR_BUS["routes"]
            and _EWR_TERMINAL.search(airport)
            and _NEWARK_PENN_STOP.search(penn)
        ):
            continue
        if fastest is not None and o["minutes"][1] > fastest + 30:
            continue
        bus["fare_usd"] = EWR_BUS["fare_usd"]
        if " plus " in _fare(o) or _fare(o).startswith("plus"):
            continue  # another NJ Transit bus after it: not a price that can be given
        return [o]
    return []


FERRY_AREA = "https://api.transitous.org/api/v1/map/stops"
FERRY_TIMES = TRANSITOUS.replace("/plan", "/stoptimes")
FERRY_TRIP = TRANSITOUS.replace("/plan", "/trip")


def _when(x: str) -> float:
    return datetime.fromisoformat(x.replace("Z", "+00:00")).timestamp()


def _landing(p: dict, within: float = 2500) -> dict | None:
    """The ferry landing nearest a place, if one is a short walk or bus ride away."""
    d = within / 111000
    box = {
        "min": f"{p['lat'] - d:.4f},{p['lon'] - d * 1.35:.4f}",
        "max": f"{p['lat'] + d:.4f},{p['lon'] + d * 1.35:.4f}",
    }
    best = None
    for st in get_json(FERRY_AREA, box, ttl_s=86400) or []:
        if "FERRY" not in (st.get("modes") or []):
            continue
        m = _metres(p, st)
        if m <= within and (best is None or m < best[0]):
            best = (m, st)
    return best[1] if best else None


def _one(a: dict, b: dict, t: datetime, arrive_by: bool, **extra) -> dict | None:
    """The planner's best itinerary between two points: the soonest there, or with a deadline
    the latest to leave. A walk counts when it is the best way."""
    params = {
        "fromPlace": f"{a['lat']:.5f},{a['lon']:.5f}",
        "toPlace": f"{b['lat']:.5f},{b['lon']:.5f}",
        "time": t.astimezone(NY).isoformat(timespec="minutes"),
        "arriveBy": "true" if arrive_by else "false",
        "numItineraries": 2,
        **_slack(),
        **extra,
    }
    got = get_json(TRANSITOUS, params, ttl_s=120)
    its = (got.get("itineraries") or []) + ([] if extra else got.get("direct") or [])
    its = [it for it in its if not _cancelled(it)]
    if extra.get("transitModes") == "FERRY":
        its = [it for it in its if any(lg["mode"] == "FERRY" for lg in it["legs"])]
    if not its:
        return None
    # Each change counts as five minutes, as in the planner's own lists.
    if arrive_by:
        return max(its, key=lambda it: _when(it["startTime"]) - 300 * it.get("transfers", 0))
    return min(its, key=lambda it: _when(it["endTime"]) + 300 * it.get("transfers", 0))


def _ferry_option(a: dict, b: dict, t: datetime, arrive_by: bool) -> dict | None:
    """A trip that rides a ferry, for a reader who asks for one: the planner only offers the
    boat when it is the fastest way, and the Rockaway ferry rarely is. The landing nearest the
    end, the runs that call there, and of the landings they call at first, the one that gets
    there soonest from the start (East 34th Street for Midtown, on the Rockaway run)."""
    d = _landing(b)
    if not d or _metres(a, d) < 1500:
        return None
    gap = timedelta(minutes=3)
    times = get_json(
        FERRY_TIMES,
        {
            "stopId": d["stopId"],
            "time": t.astimezone(NY).isoformat(timespec="minutes"),
            "n": 8,
            "arriveBy": "true" if arrive_by else "false",
        },
        ttl_s=300,
    )
    routes, boards = set(), {}
    for x in times.get("stopTimes") or []:
        if x.get("mode") != "FERRY" or x.get("cancelled") or x.get("tripCancelled"):
            continue
        if x.get("routeId") in routes or not x["place"].get("arrival"):
            continue
        routes.add(x.get("routeId"))
        trip = get_json(FERRY_TRIP, {"tripId": x["tripId"]}, ttl_s=3600)
        stops = []
        for lg in trip.get("legs") or []:
            stops += [lg["from"], *(lg.get("intermediateStops") or []), lg["to"]]
        at = next(
            (
                i
                for i, st in enumerate(stops)
                if st.get("stopId") == d["stopId"] and st.get("arrival") == x["place"]["arrival"]
            ),
            None,
        )
        if at is None:
            continue
        # A run can loop through the landing more than once: only since its last call there.
        since = max((i for i in range(at) if stops[i].get("stopId") == d["stopId"]), default=-1)
        for st in stops[since + 1 : at]:
            if st.get("lat") is not None and st.get("stopId") != d["stopId"]:
                boards.setdefault(st["stopId"], st)
        if len(routes) == 2:
            break
    near = sorted(boards.values(), key=lambda st: _metres(a, st))[:2]
    if not near:
        return None
    last_leg = None
    if arrive_by:
        if _metres(d, b) > 300:
            last_leg = _one(d, b, t, True)
            if not last_leg:
                return None
        end_by = datetime.fromtimestamp(_when(last_leg["startTime"]), NY) if last_leg else t
    best = None
    for st in near:
        if arrive_by:
            boat = _one(st, d, end_by - gap, True, transitModes="FERRY", maxTransfers=0)
            if not boat:
                continue
            board = next(lg for lg in boat["legs"] if lg["mode"] == "FERRY")
            first = _one(a, st, datetime.fromtimestamp(_when(board["startTime"]), NY) - gap, True)
            score = -_when(first["startTime"]) if first else None
        else:
            first = _one(a, st, t, False)
            if not first:
                continue
            ready = datetime.fromtimestamp(_when(first["endTime"]), NY) + gap
            boat = _one(st, d, ready, False, transitModes="FERRY", maxTransfers=0)
            score = _when(boat["endTime"]) if boat else None
        if score is not None and (best is None or score < best[0]):
            best = (score, st, first, boat)
    if not best:
        return None
    _, st, first, boat = best
    board = next(lg for lg in boat["legs"] if lg["mode"] == "FERRY")
    if not arrive_by:
        # Leave no later than needed: reach the landing a few minutes before the boat.
        boards_at = datetime.fromtimestamp(_when(board["startTime"]), NY) - gap
        first = _one(a, st, boards_at, True) or first
    if _metres(d, b) > 300:
        # And go on from the landing when the boat gets in, not at the last moment.
        on = _one(d, b, datetime.fromtimestamp(_when(boat["endTime"]), NY), False)
        if on and (not arrive_by or _when(on["endTime"]) <= t.timestamp()):
            last_leg = on
    legs = first["legs"] + boat["legs"] + (last_leg["legs"] if last_leg else [])
    end = (last_leg or boat)["endTime"]
    return _itinerary({"startTime": first["startTime"], "endTime": end, "legs": legs}, b["name"])


def _dollars(o: dict) -> float:
    """About what an itinerary costs one adult, for ordering: the lower of two prices, and a
    commuter train's usual city fare when its own is not known."""
    fare = _fare(o)
    if fare in ("", "free"):
        return 0.0
    paid = 0.0
    for part in fare.split(" plus "):
        prices = [float(x) for x in re.findall(r"\$(\d+\.\d\d)", part)]
        paid += min(prices) if prices else 20.0 if "Amtrak" in part else 5.25
    return paid


def _effort(o: dict, cheapest: float) -> float:
    """What an option costs beyond its hours, in seconds: five minutes for each change, since
    people prefer one seat, two for each dollar over the cheapest way there, and half a minute
    more for each minute on foot."""
    return (
        300 * o.get("transfers", 0) + 120 * (_dollars(o) - cheapest) + 30 * o.get("walk_minutes", 0)
    )


def _soonest(options: list[dict]) -> dict | None:
    """The option to call "arrives first", or None when it beats the best one by under five
    minutes at the price of another change: two minutes sooner by the E to 5 Av/53 St, a walk
    to Grand Central and the shuttle is not worth naming over one seat on the 7."""
    quick = min(options, key=lambda o: o["arrive_ts"])
    top = options[0]
    if (
        quick is not top
        and quick["arrive_ts"] > top["arrive_ts"] - 300
        and quick["transfers"] > top["transfers"]
    ):
        return None
    return quick


def _for_deadline(options: list[dict], when: datetime, arrive_by: bool) -> list[dict]:
    """Arriving by a time: drop options that get in after it, latest leave first unless a few
    minutes more at home cost another change or a dearer train."""
    if not arrive_by:
        return options
    ok = [o for o in options if o["arrive_ts"] <= when.timestamp() + 60]
    if not ok:
        return options
    cheapest = min(_dollars(o) for o in ok)
    ok.sort(key=lambda o: _effort(o, cheapest) - o["leave_ts"])
    # A train hours before the one that still makes it is no plan (1:44 AM for 8:30 AM).
    latest = max(o["leave_ts"] for o in ok)
    return [o for o in ok if o["leave_ts"] >= latest - 45 * 60]


def _newark(a: dict, b: dict, when: datetime, arrive_by: bool) -> tuple[list[dict], list[str]]:
    """Trips to and from Newark Airport go by rail to the airport's train station, then the
    AirTrain. The planner has the trains; the AirTrain leg is from the Port Authority."""
    to_airport = b.get("airport") == "ewr"
    city = a if to_airport else b
    name, lat, lon = EWR["station"]
    st = {"name": name, "lat": lat, "lon": lon}
    pair = (city, st) if to_airport else (st, city)
    air = timedelta(minutes=20)
    t0 = when - air if to_airport and arrive_by else when
    t0 = when + air if not to_airport and not arrive_by else t0
    leg = (
        "AirTrain between the train station and the terminals: about 7 min to Terminal C, "
        "11 min to Terminal B; Terminal A is about 20 min (AirTrain then a walk or shuttle)"
    )
    options = [
        _itinerary(it, name if to_airport else city["name"], (leg, 7, 20), before=not to_airport)
        for it in _plan(*pair, t0, arrive_by, n=4 if arrive_by else 8)
        if any(lg.get("mode") in ("REGIONAL_RAIL", "RAIL", "SUBURBAN") for lg in it["legs"])
    ]
    for o in options:
        _add_airtrain(o, "ewr:station", to_airport)
    # The first few the planner finds can be a train one stop and two buses at midnight, with the
    # train to Newark Penn and PATH further down. Rank them like any other trip, and keep a
    # four-change trip only when there is nothing simpler. A deadline keeps the planner's order.
    if options and not arrive_by:  # eight options can run to the first trains of the morning
        first = min(_first_ride_ts(o) for o in options)
        options = [o for o in options if _first_ride_ts(o) <= first + 90 * 60]
        simple = [o for o in options if o.get("transfers", 0) < 4]
        options = simple if len(simple) >= 2 else options
        cheapest = min(_dollars(o) for o in options)
        options.sort(key=lambda o: o["arrive_ts"] + _effort(o, cheapest))
    options = options[:3]
    cheap = _newark_bus(city, to_airport, when, arrive_by, options)
    notes = [
        "The AirTrain leg is from the Port Authority. Its $8.75 fee is included in an NJ "
        "Transit or Amtrak ticket to the airport station; riders arriving another way pay it at "
        "the station. From 11 PM to 5 AM AirTrains run every 15 minutes."
    ]
    if not options:
        notes.append("No rail itinerary to the airport station was found for that time.")
    if cheap:
        notes.append(
            "The option by the 62 or go28 bus runs between the terminals and Newark Penn "
            "Station for one NJ Transit bus zone, $1.90, with no AirTrain fee: the cheapest way, "
            "on a local bus with any luggage."
        )
    return _for_deadline(options, when, arrive_by) + cheap, notes


def _first_ride_ts(o: dict) -> float:
    """When the first vehicle of an itinerary leaves (its stated leave time can be a guess)."""
    for x in o.get("lines") or []:
        if x.get("mode") != "walk" and x.get("depart_ts"):
            return x["depart_ts"]
    return o.get("leave_ts", 0)


def _hours_away(options: list[dict], when: datetime, arrive_by: bool) -> bool:
    """Every option is hours from the time asked: the sign of ends the planner cannot link."""
    if not options:
        return False
    if arrive_by:
        return min(o["arrive_ts"] for o in options) - when.timestamp() > 2 * 3600
    return min(_first_ride_ts(o) for o in options) - when.timestamp() > 2.5 * 3600


def _gap_before(a: dict, b: dict, options: list[dict], when: datetime) -> str | None:
    """With a deadline the latest ride can get in long before it (the last train of the night):
    say the next one is too late, so the reader is not left asking about a later train."""
    last = max(options, key=lambda o: o["arrive_ts"])
    early = (when.timestamp() - last["arrive_ts"]) / 60
    if early < 60:
        return None
    gone = datetime.fromtimestamp(_first_ride_ts(last), NY)
    try:
        later, _ = _transit(a, b, gone + timedelta(minutes=2), False)
    except Exception:  # noqa: BLE001 - the options stand without it
        return None
    later = [o for o in later if _first_ride_ts(o) > gone.timestamp()]
    if not later:
        return None
    nxt = min(later, key=_first_ride_ts)
    if nxt["arrive_ts"] <= when.timestamp() + 60:
        return None  # the deadline search missed it: say nothing rather than something wrong
    leaves = datetime.fromtimestamp(_first_ride_ts(nxt), NY)
    h, m = divmod(round(early), 60)
    ahead = f"{h} h {m} min" if h else f"{m} min"
    return (
        f"No later ride arrives by {when:%-I:%M %p}: after the one at {gone:%-I:%M %p}, the next "
        f"leaves at {leaves:%-I:%M %p} and arrives {nxt['arrive']}, too late. The latest option "
        f"above gets in about {ahead} early."
    )


def _sane(options: list[dict]) -> list[dict]:
    """Drop itineraries that take several times as long as the best one (a ride glued to a
    connection the next morning), and ones that start many hours after the soonest (a direct
    train to Montauk on Monday afternoon, asked on Saturday morning)."""
    if len(options) < 2:
        return options
    best = min(o["minutes"][0] for o in options)
    first = min(_first_ride_ts(o) for o in options)
    return [
        o
        for o in options
        if o["minutes"][0] <= max(180, 3 * best) and _first_ride_ts(o) <= first + 6 * 3600
    ]


def _nearest_station(p: dict) -> dict | None:
    """The subway station nearest a point, within a 20 minute walk."""
    from .access import _stations

    best = None
    for s in _stations():
        try:
            q = {"lat": float(s["gtfs_latitude"]), "lon": float(s["gtfs_longitude"])}
        except (KeyError, TypeError, ValueError):
            continue
        d = _metres(p, q)
        if d < 1500 and (best is None or d < best[0]):
            best = (d, {**q, "name": f"{s['stop_name']} station"})
    return best[1] if best else None


def transit(a: dict, b: dict, when: datetime, arrive_by: bool) -> tuple[list[dict], list[str]]:
    options, notes = _transit(a, b, when, arrive_by)
    options = _sane(options)
    if (not options and _metres(a, b) > 1500) or _hours_away(options, when, arrive_by):
        # The planner walks 15 minutes at most to or from a stop, unless asked for more: the
        # Queens Zoo is farther than that, and no trip to it was found at any hour.
        token = _FAR_WALK.set(True)
        try:
            farther, more = _transit(a, b, when, arrive_by)
            farther = _sane(farther)
        except Exception:  # noqa: BLE001 - keep what there is
            farther, more = [], []
        finally:
            _FAR_WALK.reset(token)
        if farther and not _hours_away(farther, when, arrive_by):
            return farther, more
    if not _hours_away(options, when, arrive_by) or a.get("airport") or b.get("airport"):
        return options, notes
    # Ends the planner cannot reach on foot (inside a gated yard, a pier, a park) send it to
    # whatever ride reaches them, often a ferry the next morning. From the nearest stations:
    a2 = (_nearest_station(a) or a) if not a.get("name", "").endswith("station") else a
    b2 = (_nearest_station(b) or b) if not b.get("name", "").endswith("station") else b
    if a2 is a and b2 is b:
        return options, notes
    try:
        again, more = _transit(a2, b2, when, arrive_by)
    except Exception:  # noqa: BLE001 - keep what there is
        return options, notes
    again = _sane(again)
    if again and not _hours_away(again, when, arrive_by):
        moved = [f"{p['name']} for {q['name']}" for p, q in ((a2, a), (b2, b)) if p is not q]
        return again, more + [
            "Planned from or to the nearest station (" + "; ".join(moved) + "), since the "
            "places themselves could not be linked at that hour; add the walk at that end."
        ]
    return options, notes


def _transit(a: dict, b: dict, when: datetime, arrive_by: bool) -> tuple[list[dict], list[str]]:
    notes: list[str] = []
    if a.get("airport") == "jfk" or b.get("airport") == "jfk":
        to_airport = b.get("airport") == "jfk"
        city = a if to_airport else b
        airport_end = b if to_airport else a
        status = _airtrain_status(when)
        options = []
        for name, lat, lon in JFK["stations"]:
            st = {"name": name, "lat": lat, "lon": lon}
            pair = (city, st) if to_airport else (st, city)
            # Plan the rail part against the slow end of the AirTrain: arriving by a time means
            # reaching the station that much earlier, leaving the terminals that much later.
            air = timedelta(minutes=AIRTRAIN["minutes"][1])
            t0 = when - air if to_airport and arrive_by else when
            t0 = when + air if not to_airport and not arrive_by else t0
            short = name.split(" (")[0]
            leg = (
                f"free shuttle bus replacing the AirTrain between {short} and the terminals "
                "(AirTrain suspended at this time; the bus takes longer than the AirTrain's "
                f"{AIRTRAIN['minutes'][0]} to {AIRTRAIN['minutes'][1]} min)"
                if _shuttle_at(status, short)
                else f"AirTrain between {short} and "
                + (
                    f"Terminal {airport_end['terminal']}"
                    if airport_end.get("terminal")
                    else "the terminals"
                )
                + f", {AIRTRAIN['minutes'][0]} to {AIRTRAIN['minutes'][1]} min, "
                f"${AIRTRAIN['fare_usd']:.2f}"
            )
            for it in _plan(*pair, t0, arrive_by, n=3)[:2]:
                end = short if to_airport else city["name"]
                o = _itinerary(it, end, (leg, *AIRTRAIN["minutes"]), before=not to_airport)
                _add_airtrain(o, f"jfk:{short}", to_airport)
                options.append(o)
        free = _lefferts(city, airport_end, to_airport, when, arrive_by, options, status)
        notes.append(
            "The AirTrain leg is from the Port Authority: any terminal in under 20 minutes "
            "from Jamaica or Howard Beach, trains every 5 to 15 minutes, $8.75 one way."
        )
        for on, head in status:
            notes.append(
                "AirTrain alert, "
                f"{'in effect at the time of this trip' if on else 'not in effect then'}"
                f": {head}."
            )
        # Soonest there first, counting changes, walking and dollars like any other trip (by
        # ride length alone a later, dearer LIRR train went before the A that arrives sooner).
        cheapest = min((_dollars(o) for o in options), default=0.0)
        options.sort(key=lambda o: o["arrive_ts"] + _effort(o, cheapest))
        # The free AirTrain and buses come last: cheapest, rarely the way off a long flight.
        if free:
            notes.append(
                "The option via Lefferts Blvd rides the AirTrain free and takes local buses "
                "from there: the cheapest way, one $3 fare, usually slower."
            )
        return _for_deadline(options[:3] + free, when, arrive_by)[:4], notes
    if a.get("airport") == "ewr" or b.get("airport") == "ewr":
        return _newark(a, b, when, arrive_by)
    options = [_itinerary(it, b["name"]) for it in _plan(a, b, when, arrive_by)[:8]]
    try:
        by_path = _path_options(a, b, when, arrive_by)
    except Exception:  # noqa: BLE001 - the planner's own options still stand
        by_path = []
    if by_path:
        notes.append(
            "PATH runs 24 hours a day, every day. "
            "PATH lines: on weekdays from about 6 AM to 11 PM all four lines run direct; from "
            "about 11 PM to 6 AM on weeknights, and on weekends outside 10 AM to 9 PM, the "
            "Journal Square-33rd Street line runs via Hoboken. These options already use the "
            "right pattern for the trip time."
        )
        notes.append(
            "PATH times marked live use PATH's own next-train times; the others use its "
            "scheduled ride times between stations plus a typical wait."
        )

    cheapest = min((_dollars(o) for o in options + by_path), default=0.0)

    # Best first: soonest arrival, or with a deadline the latest departure that makes it.
    def best(o: dict) -> float:
        if arrive_by and o["arrive_ts"] <= when.timestamp() + 60:
            return -o.get("leave_ts", 0) + _effort(o, cheapest)
        return o["arrive_ts"] + _effort(o, cheapest) + (1e9 if arrive_by else 0)

    options.sort(key=best)
    by_path.sort(key=best)
    merged = sorted(options[:3] + by_path, key=best)
    out = _for_deadline(merged, when, arrive_by)[:4]
    # The simplest ride always makes the list (the direct B, not only faster changes), unless
    # it is far slower than the best.
    pool = _for_deadline(options + by_path, when, arrive_by)
    if out and pool:
        easy = min(pool, key=lambda o: (o["transfers"], o["arrive_ts"]))
        slowest_ok = out[0]["minutes"][1] + 20
        if (
            easy["transfers"] < min(o["transfers"] for o in out)
            and easy["minutes"][0] <= slowest_ok
        ):
            out = out[:3] + [easy]
        # So does the quickest ride, which an earlier or dearer train can be.
        quick = min(pool, key=lambda o: o["minutes"][1])
        if quick["minutes"][1] + 8 <= min(o["minutes"][1] for o in out):
            out = out[:3] + [quick]
    return out, notes


def bike(a: dict, b: dict) -> dict | None:
    return direct(a, b, "BIKE")


def calmer_bike(a: dict, b: dict, ride: dict) -> dict | None:
    """A bike route through a protected lane or greenway near the way, when it keeps the ride
    much more on protected lanes for a few minutes more."""
    from . import bikelanes

    lanes = ride.get("lanes") or {}
    if not lanes or lanes["protected"] >= 70:
        return None
    best = None
    vias = bikelanes.calmer_vias(ride.get("coords") or [], lanes.get("protected_streets") or [])
    for street, (lat, lon) in vias:
        p = {"lat": lat, "lon": lon}
        one = direct(a, p, "BIKE")
        two = direct(p, b, "BIKE") if one else None
        if not two:
            continue
        coords = one["coords"] + two["coords"]
        found = bikelanes.along(coords)
        minutes = one["minutes"] + two["minutes"]
        if (
            not found
            or found["protected"] < lanes["protected"] + 15
            or minutes > ride["minutes"] * 1.3 + 2
        ):
            continue
        if best is None or found["protected"] > best["lanes"]["protected"]:
            best = {
                "minutes": minutes,
                "km": one["km"] + two["km"],
                "coords": coords,
                "streets": f"by way of {street}",
                "lanes": found,
                "via": street,
            }
    return best


def direct(a: dict, b: dict, how: str) -> dict | None:
    """A walk or a bike ride the whole way, on the planner's street network."""
    d = get_json(
        TRANSITOUS,
        {
            "fromPlace": f"{a['lat']:.5f},{a['lon']:.5f}",
            "toPlace": f"{b['lat']:.5f},{b['lon']:.5f}",
            "directModes": how,
            "transitModes": "WALK",
            "maxDirectTime": 7200,
        },
        ttl_s=600,
    )
    it = (d.get("direct") or [None])[0]
    if not it:
        return None
    legs = it["legs"]
    coords = [
        c
        for lg in legs
        if lg.get("legGeometry")
        for c in _decode(lg["legGeometry"]["points"], lg["legGeometry"].get("precision", 6))
    ]
    names = []
    for lg in legs:
        for step in lg.get("steps") or []:
            nm = step.get("streetName")
            if nm and nm not in names and step.get("distance", 0) > 250:
                names.append(nm)
    return {
        "minutes": round(it["duration"] / 60),
        "km": sum(lg.get("distance") or 0 for lg in legs) / 1000,
        "coords": coords,
        "streets": "mostly along " + ", ".join(names[:5]) if names else "street names not given",
    }


# Driving ---------------------------------------------------------------------------------------


@lru_cache(maxsize=1)
def _zones() -> list[tuple[int, str, list]]:
    feats = json.loads((GEO / "taxi_zones.json").read_text())["features"]
    out = []
    for f in feats:
        g = f["geometry"]
        polys = g["coordinates"] if g["type"] == "MultiPolygon" else [g["coordinates"]]
        out.append((f["properties"]["id"], f["properties"]["name"], polys))
    return out


def _in_ring(lon: float, lat: float, ring: list) -> bool:
    inside = False
    for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1], strict=False):
        if (y1 > lat) != (y2 > lat) and lon < (x2 - x1) * (lat - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside


@lru_cache(maxsize=1)
def _boroughs() -> dict[int, str]:
    feats = json.loads((GEO / "taxi_zones.json").read_text())["features"]
    return {f["properties"]["id"]: f["properties"]["borough"] for f in feats}


def _zone_borough(zone_id: int) -> str | None:
    return _boroughs().get(zone_id)


def zone_of(lat: float, lon: float) -> tuple[int, str] | None:
    for zid, name, polys in _zones():
        for poly in polys:
            if _in_ring(lon, lat, poly[0]) and not any(_in_ring(lon, lat, h) for h in poly[1:]):
                return zid, name
    return None


_lake_con = None


def _lake():
    global _lake_con
    if _lake_con is None:
        from .. import lake
        from ..config import Settings

        s = Settings.from_env()
        _lake_con = lake.connect(s, threads=1)
    return _lake_con


TLC_FARES = "https://www.nyc.gov/site/tlc/passengers/taxi-fare.page"


def _taxi_out_of_city(a: dict, b: dict) -> str | None:
    """How a yellow taxi from the city prices a ride that ends outside it, from the TLC fare page
    (read 28 November 2026). Nassau and Westchester double the meter past the city line; other
    places have no meter rate at all. Newark Airport is a taxi zone, priced from past trips."""
    if not zone_of(a["lat"], a["lon"]) or zone_of(b["lat"], b["lon"]):
        return None
    lat, lon = b["lat"], b["lon"]
    if lon > -73.78 or (lat > 40.88 and lon > -73.93):  # east of Queens, or north of the Bronx
        return (
            "Yellow taxi out of the city: the meter runs at double the rate from the city line "
            "to Nassau or Westchester, plus tolls (TLC). App rides price the trip up front."
        )
    return (
        "Yellow taxi out of the city: there is no metered rate past the city line except to "
        "Nassau, Westchester and Newark Airport. The fare is a flat price agreed with the driver "
        "before the trip, and the driver may decline it (TLC). App rides price the trip up front."
    )


MIN_FARE_TRIPS = 30


def _usual_fare(rows: list, at: list, kind: str) -> float | None:
    """The usual fare of one kind of ride: the hour's median when enough rides back it, else
    the median over every hour weighted by rides. Fifteen rides from Yankee Stadium after
    summer night games are surge prices, not what a ride there usually costs."""
    here = [r for r in at if r[0] == kind]
    if here and here[0][2] >= MIN_FARE_TRIPS:
        return here[0][6]
    pool = sorted((r[6], r[2]) for r in rows if r[0] == kind and r[6] is not None)
    total = sum(n for _, n in pool)
    if total < MIN_FARE_TRIPS:
        return None
    seen = 0
    for fare, n in pool:
        seen += n
        if seen * 2 >= total:
            return fare
    return None


def drive(a: dict, b: dict, when: datetime) -> dict | None:
    za, zb = zone_of(a["lat"], a["lon"]), zone_of(b["lat"], b["lon"])
    if not za or not zb or za[0] == zb[0]:
        return None
    # A holiday's traffic is a weekend's.
    quiet = when.weekday() >= 5 or railfares._holiday(when.date())
    day = "weekend" if quiet else "weekday"
    rows = (
        _lake()
        .execute(
            """
            select ride_kind, pickup_hour, trips, minutes_p25, minutes_median, minutes_p75,
                   fare_usd_median, since_month
            from gold.agg_trip_times_zone_pair
            where pickup_zone_id = ? and dropoff_zone_id = ? and day_type = ?
            """,
            [za[0], zb[0], day],
        )
        .fetchall()
    )
    if not rows:
        return None

    def near(hrs: list[int]) -> int:
        return min(hrs, key=lambda h: min(abs(h - when.hour), 24 - abs(h - when.hour)))

    hour = near(sorted({r[1] for r in rows}))
    if min(abs(hour - when.hour), 24 - abs(hour - when.hour)) > 2:
        return None  # nothing near that hour: 7 AM trips say little about a 3 AM one
    at = [r for r in rows if r[1] == hour]
    # Trip time from all rides at that hour, weighted by how many there were.
    n = sum(r[2] for r in at)
    minutes = tuple(round(sum(r[k] * r[2] for r in at) / n) for k in (3, 4, 5))
    fares = {k: _usual_fare(rows, at, k) for k in {r[0] for r in rows}}
    by_hour: dict[int, list] = {}
    for r in rows:
        by_hour.setdefault(r[1], []).append(r)
    slowest = max(
        by_hour, key=lambda h: sum(r[4] * r[2] for r in by_hour[h]) / sum(r[2] for r in by_hour[h])
    )
    slow_rows = by_hour[slowest]
    return {
        "from_zone": za[1],
        "to_zone": zb[1],
        "day": day,
        "hour": hour,
        "trips": n,
        "minutes": minutes,
        "taxi_fare_usd": fares.get("taxi"),
        "app_fare_usd": fares.get("app"),
        "since": str(at[0][7])[:7],
        "slowest_hour": slowest,
        "slowest_minutes": round(
            sum(r[4] * r[2] for r in slow_rows) / sum(r[2] for r in slow_rows)
        ),
    }


_DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")


def _take_date(raw: str, today) -> tuple[str, object]:
    """Pull a calendar date ("2026-10-24", "October 24", "Oct 24th, 2026", "10/24") out of the
    text, so its digits are not read as the clock time. Returns the rest and the date, or None.
    A date without a year that has already passed this year means next year."""
    pats = [
        (r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", lambda g: (int(g[0]), int(g[1]), int(g[2]))),
        (
            r"\b("
            + "|".join(_MONTHS)
            + r")[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b(?:,?\s+(\d{4}))?",
            lambda g: (int(g[2]) if g[2] else None, _MONTHS.index(g[0]) + 1, int(g[1])),
        ),
        (
            r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b",
            lambda g: (
                (int(g[2]) + 2000 if len(g[2]) == 2 else int(g[2])) if g[2] else None,
                int(g[0]),
                int(g[1]),
            ),
        ),
    ]
    for pat, parts in pats:
        m = re.search(pat, raw)
        if not m:
            continue
        y, mo, d = parts(m.groups())
        try:
            dt = date(y or today.year, mo, d)
            if y is None and dt < today - timedelta(days=1):
                dt = date(today.year + 1, mo, d)
        except ValueError:
            continue
        return raw[: m.start()] + " " + raw[m.end() :], dt
    return raw, None


def parse_when(text: str | None) -> datetime | None:
    """A travel time from an ISO string or plain words: "now", "at 10", "tonight 11:30pm",
    "Saturday 10 PM", "tomorrow morning". The next such time from now, in New York."""
    now = _now()
    raw = (text or "now").strip().lower()
    if raw in ("", "now", "right now", "asap"):
        return now
    rel = re.search(r"\bin\s+(\d+|an|a|half an)\s*(min|minute|minutes|hr|hour|hours)\b", raw)
    if rel:
        n = {"an": 1, "a": 1, "half an": 0.5}.get(rel.group(1)) or float(rel.group(1))
        return now + timedelta(minutes=n * (60 if rel.group(2).startswith(("h", "hr")) else 1))
    try:
        t = datetime.fromisoformat(
            raw.upper().replace(" ", "T") if re.match(r"\d{4}-", raw) else "x"
        )
        return t.replace(tzinfo=NY) if t.tzinfo is None else t.astimezone(NY)
    except ValueError:
        pass
    day, named = now.date(), False
    raw, dated = _take_date(raw, now.date())
    small = re.search(r"\b(12|[0-4])(?::\d\d)?\s*a\.?m\b|\bmidnight\b", raw)
    weekday = any(re.search(rf"\b{d[:3]}\w*\b", raw) for d in _DAYS)
    if (
        not dated
        and not weekday  # "after midnight into Friday": Friday's small hours, said below
        and small
        and re.search(r"\btonight\b|after midnight", raw)
        and now.hour >= 5
    ):
        # "tonight 12:30 AM", "after midnight into Friday": the small hours after this evening
        dated = now.date() + timedelta(days=1)
    if dated:
        day = dated
    else:
        for i, name in enumerate(_DAYS):
            if re.search(rf"\b{name[:3]}\w*\b", raw):
                day, named = day + timedelta(days=(i - now.weekday()) % 7), True
                break
        else:
            if "tomorrow" in raw:
                day = day + timedelta(days=1)
        # "Saturday night 1 AM" and "Friday at midnight" are after that day's evening. ("1 AM
        # Saturday" and "after midnight into Friday" are that day's small hours.)
        night = re.search(r"\bnight\b(?<!tonight)", raw) and (named or "tomorrow" in raw)
        if small and (night or (named and "midnight" in raw and not re.search(r"into|after", raw))):
            day += timedelta(days=1)
    words = {
        "noon": (12, 0),
        "midnight": (0, 0),
        "morning": (8, 0),
        "afternoon": (14, 0),
        "evening": (18, 0),
        "tonight": (20, 0),
        "night": (20, 0),
    }
    m = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)?", raw)
    if m and int(m.group(1)) <= 24:
        h, mi, ap = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").replace(".", "")
        if ap == "pm" and h < 12:
            h += 12
        if ap == "am" and h == 12:
            h = 0
        if not ap and "tonight" in raw or not ap and "evening" in raw:
            h = h + 12 if h < 12 else h
    else:
        key = next((k for k in words if k in raw), None)
        if key is None:
            return None
        h, mi = words[key]
        ap = "x"
    t = datetime(day.year, day.month, day.day, h % 24, mi, tzinfo=NY)
    if dated or re.search(r"\btoday\b", raw):  # a day the reader named is kept as said
        return t
    if t < now - timedelta(minutes=10):
        if not m or m.group(3) or h >= 12:
            if day == now.date():  # "at 9 PM" said at 10 PM means tomorrow, or next week
                t += timedelta(days=7 if named else 1)
        else:
            t += timedelta(hours=12)  # "at 10" said at 11 AM means 10 PM
            if t < now:
                t += timedelta(hours=12)
    return t


def car_route(a: dict, b: dict, when: datetime) -> dict | None:
    """Driving time with traffic from TomTom: live traffic for trips leaving now, TomTom's
    traffic forecast for later ones, plus the road path for the map."""
    key = env("TOMTOM_API_KEY")
    if not key:
        return None
    params = {
        "key": key,
        "traffic": "true",
        "travelMode": "car",
        "routeRepresentation": "polyline",
        "computeTravelTimeFor": "all",
    }
    later = (when - _now()).total_seconds() > 900
    if later:
        params["departAt"] = when.isoformat(timespec="seconds")
    try:
        d = get_json(
            "https://api.tomtom.com/routing/1/calculateRoute/"
            f"{a['lat']:.5f},{a['lon']:.5f}:{b['lat']:.5f},{b['lon']:.5f}/json",
            params,
            ttl_s=300,
        )
        r = d["routes"][0]
    except Exception:  # noqa: BLE001
        return None
    sm = r["summary"]
    pts = [p for lg in r["legs"] for p in lg.get("points") or []]
    step = max(1, len(pts) // 400)  # enough points for a smooth line, not a heavy one
    return {
        "minutes": round(sm["travelTimeInSeconds"] / 60),
        "delay_minutes": round((sm.get("trafficDelayInSeconds") or 0) / 60),
        "free_minutes": round((sm.get("noTrafficTravelTimeInSeconds") or 0) / 60) or None,
        "miles": sm["lengthInMeters"] / 1609.34,
        "forecast": later,
        "coords": [[round(p["longitude"], 5), round(p["latitude"], 5)] for p in pts[::step]]
        + ([[round(pts[-1]["longitude"], 5), round(pts[-1]["latitude"], 5)]] if pts else []),
    }


def _free_flow(a: dict, b: dict) -> tuple[int, float] | None:
    """Driving minutes and miles with no traffic, for trips the lake has no record of."""
    try:
        d = get_json(
            f"https://router.project-osrm.org/route/v1/driving/"
            f"{a['lon']:.5f},{a['lat']:.5f};{b['lon']:.5f},{b['lat']:.5f}",
            {"overview": "false"},
            ttl_s=86400,
        )
        r = d["routes"][0]
    except Exception:  # noqa: BLE001
        return None
    return round(r["duration"] / 60), r["distance"] / 1609.34


def _hour(h: int) -> str:
    return datetime(2000, 1, 1, h).strftime("%-I %p")


def _station_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower().replace("street", "st"))


def _same_stop(name: str, said: str) -> bool:
    """ "176 St All trains board from..." says 176 St, and "161 St" is 161 St-Yankee Stadium."""
    name = name.lower()
    return bool(re.match(rf"{re.escape(name)}(?![\w-])", said)) or name.startswith(said + "-")


def _skipped_end(al: dict, head: str, legs: list[dict]) -> str | None:
    """The station where this ride boards or gets off that its line does not stop at: the alert
    says trains skip it both ways, or in the direction of the ride."""
    from . import access

    kind = (al.get("transit_realtime.mercury_alert") or {}).get("alert_type") or ""
    skips = re.search(r"\bskips?\b(.*)", head, re.I | re.S)
    if not skips or not re.search(r"skip", f"{kind} {head}", re.I):
        return None
    both = "both directions" in head.lower()
    named = [
        x.strip().lower()
        for x in re.split(r",|;|\band\b|\bin both directions\b", skips.group(1))
        if x.strip()
    ]
    gone = {
        (x.get("route_id"), x.get("stop_id"), x.get("direction_id"))
        for x in al.get("informed_entity") or []
    }
    try:
        stops = {r.get("gtfs_stop_id"): r for r in access._stations()}
    except Exception:  # noqa: BLE001
        return None
    for lg in legs:
        ends = (lg["coords"][0], lg["coords"][-1]) if lg.get("coords") else ()
        for route, stop, way in gone:
            r = stops.get(stop)
            if route != lg.get("name") or not r:
                continue
            if not both and (way is None or str(way) != str(lg.get("direction"))):
                continue
            # The stops listed include the ones at either end, which are served.
            if not any(_same_stop(r["stop_name"], x) for x in named):
                continue
            spot = {"lat": float(r["gtfs_latitude"]), "lon": float(r["gtfs_longitude"])}
            if any(_metres({"lat": lat, "lon": lon}, spot) < 250 for lon, lat in ends):
                return str(r["stop_name"])
    return None


def _for_leg(al: dict, leg: dict) -> bool:
    """Whether an alert is about the line a leg rides, in the direction it rides it: work on the
    Manhattan-bound R says nothing about a ride away from Manhattan."""
    ways = {
        x.get("direction_id")
        for x in al.get("informed_entity") or []
        if x.get("route_id") == leg.get("name")
    }
    if not ways:
        return False
    known = leg.get("direction") is not None and None not in ways
    return not known or str(leg["direction"]) in {str(w) for w in ways}


def _changes(option: dict, at: datetime) -> list[str]:
    """Service changes on the subway lines, buses and ferries an option rides."""
    from . import busalerts

    t0 = option.get("leave_ts") or at.timestamp()
    found = _line_changes(option, at)
    found += busalerts.changes(option, t0, option.get("arrive_ts") or t0)
    if any(lg.get("mode") == "ferry" for lg in option.get("lines") or []):
        from . import ferryalerts, live

        try:
            events = live._ny511_events()[0] if live._ny511_configured() else []
        except Exception:  # noqa: BLE001 - the trip stands without them
            events = []
        found += ferryalerts.changes(option, events, NY)
    # A change that names this ride before one somewhere on the line.
    return sorted(found, key=lambda x: not x.startswith("Affects"))[:4]


_ENTRANCES = re.compile(
    r"(?i)^(?:some |the |an? )?(?:entrances?|exits?|stairs?|stairways?)\b"
    r"|\b(?:entrances?|exits?|stairs?|stairways?)\b[^.]{0,240}\bclosed\b"
    r"|\bclosed\b[^.]{0,40}\b(?:entrances?|exits?|stairs?)\b"
)


def _line_changes(option: dict, at: datetime) -> list[str]:
    """MTA service changes on the subway lines an option rides that are in effect at the time
    of the trip (planned work the schedules may not show). One that names a station this ride
    uses ("no 7 at Flushing-Main St") is marked as affecting it, and the option is flagged."""
    from .live import MTA_ALERTS, _plain

    legs = [lg for lg in option.get("lines") or [] if lg.get("mode") == "subway"]
    routes = {lg.get("name") for lg in legs} - {None}
    if not routes:
        return []
    stations = {
        _station_key(n)
        for lg in legs
        for n in [lg.get("from"), lg.get("to"), *(lg.get("via") or [])]
        if n
    } - {""}
    # Closed entrances matter only where the ride goes in or comes out.
    ends = {_station_key(n) for n in (legs[0].get("from"), legs[-1].get("to")) if n} - {""}
    try:
        d = get_json(MTA_ALERTS, ttl_s=120)
    except Exception:  # noqa: BLE001
        return []
    # The ride's own window, from leaving to arriving, not the time asked about: an arrive-by
    # trip rides well before its deadline.
    t0 = option.get("leave_ts") or at.timestamp()
    t1 = option.get("arrive_ts") or t0
    out = []
    for ent in d.get("entity", []):
        al = ent.get("alert", {})
        hit = {lg.get("name") for lg in legs if _for_leg(al, lg)}
        # An alert with no end is about now (delays): it says nothing about a trip hours away.
        soon = t0 - time.time() < 90 * 60
        during = any(
            int(p.get("start") or 0) <= t1 and (t0 < int(p["end"]) if p.get("end") else soon)
            for p in al.get("active_period") or [{}]
        )
        full = _plain(al.get("header_text", {}).get("translation"))
        head = full[:220]
        if "AirTrain" in head:
            continue  # the AirTrain's own alerts are read against its leg, not the subway line
        if hit and during and head:
            text = re.sub(r"[^a-z0-9]", "", head.lower().replace("street", "st"))
            touches = any(len(k) >= 4 and k in text for k in stations)
            if _ENTRANCES.search(head):
                touches = any(len(k) >= 4 and k in text for k in ends)
                if not touches:
                    continue
            line = (
                f"{'Affects this ride' if touches else 'Service change'} on the "
                f"{'/'.join(sorted(hit))} at that time: {head}"
            )
            if touches:
                option["affected"] = True
            skipped = _skipped_end(al, full, legs)
            if skipped:
                option["skipped"] = f"the {'/'.join(sorted(hit))} does not stop at {skipped} then"
                option["skipped_stop"] = skipped
            if line not in out:
                out.append(line)
    out.sort(key=lambda x: not x.startswith("Affects"))
    return out[:3]


def _around_skipped(
    a: dict, b: dict, t: datetime, arrive_by: bool, unusable: list[dict]
) -> list[tuple[dict, list[str]]]:
    """When trains do not stop at the station of one end: rides to (or from) the nearest stations
    that are served, with the walk between. Each with its service changes."""
    from . import access

    stop = next((o["skipped_stop"] for o in unusable if o.get("skipped_stop")), None)
    leg = next((lg for o in unusable for lg in o["lines"] if lg.get("mode") == "subway"), None)
    if not stop or not leg:
        return []
    # Which end it is: the one the skipped station is next to.
    try:
        rows = access._stations()
    except Exception:  # noqa: BLE001
        return []

    def spot(r: dict) -> dict:
        return {
            "name": r["stop_name"],
            "lat": float(r["gtfs_latitude"]),
            "lon": float(r["gtfs_longitude"]),
        }

    here = [spot(r) for r in rows if r.get("stop_name") == stop]
    if not here:
        return []
    at_end = min(_metres(b, s) for s in here) <= min(_metres(a, s) for s in here)
    end = b if at_end else a
    near = sorted(
        (s for s in map(spot, rows) if s["name"] != stop and _metres(end, s) < 2200),
        key=lambda s: _metres(end, s),
    )
    return _by_stations(a, b, t, arrive_by, near, at_end, lambda *x: _transit(*x)[0], want=2)


def _around_stairs(a: dict, b: dict, t: datetime, arrive_by: bool) -> list[tuple[dict, list[str]]]:
    """When every ride found has stairs or is upset by a service change: rides to (or from) the
    nearest stations with elevators, with the walk between. The planner only knows the stops next
    door, so Columbus Circle is never offered for a place at 72nd Street."""
    from . import access

    try:
        rows = [r for r in access._stations() if str(r.get("ada")) == "1"]
        spots = [
            {
                "name": r["stop_name"],
                "lat": float(r["gtfs_latitude"]),
                "lon": float(r["gtfs_longitude"]),
            }
            for r in rows
        ]
    except Exception:  # noqa: BLE001 - what was found stands
        return []
    for end, at_end in ((b, True), (a, False)):
        near = sorted((s for s in spots if _metres(end, s) < 1500), key=lambda s: _metres(end, s))
        if not near or _metres(end, near[0]) < 200:
            continue  # this end has an elevator: the other one is the trouble
        found = _by_stations(
            a,
            b,
            t,
            arrive_by,
            near,
            at_end,
            lambda *x: _only("SUBWAY", *x),
            want=1,
            good=lambda o: bool(_sure([o])),
        )
        if found:
            return found
    # Every bus kneels or has a ramp: the last sure way without stairs, however long the walk.
    try:
        return [(o, _changes(o, t)) for o in _sane(_only("BUS", a, b, t, arrive_by))]
    except Exception:  # noqa: BLE001 - what was found stands
        return []


def _sure(options: list[dict]) -> list[dict]:
    """The options with no stairs, no elevator out and no service change in the way."""
    found = [o for o in options if not o.get("affected") and not o.get("skipped")]
    return [o for o in _step_free_first(found) if o.get("step_free_ok")]


def _by_stations(
    a: dict,
    b: dict,
    t: datetime,
    arrive_by: bool,
    near: list[dict],
    at_end: bool,
    ride,
    want: int,
    good=lambda o: not o.get("skipped"),
) -> list[tuple[dict, list[str]]]:
    """Rides to (or from) the first stations of a list that work out, and the walk there. One after
    another: the public planner answers one request at a time."""
    end = b if at_end else a
    out, tried = [], []
    for s in near:
        if len(out) == want or len(tried) == want + 2:
            break
        if any(_metres(s, x) < 250 for x in tried):
            continue
        tried.append(s)
        try:
            walk = direct(s, b, "WALK") if at_end else direct(a, s, "WALK")
            if not walk or walk["minutes"] > 35:
                continue
            gap = timedelta(minutes=walk["minutes"])
            if at_end:
                rides = ride(a, s, t - gap if arrive_by else t, arrive_by)
            else:
                rides = ride(s, b, t if arrive_by else t + gap, arrive_by)
        except Exception:  # noqa: BLE001 - another station may do
            continue
        for o in _sane(rides)[:3]:
            found = _changes(o, t)
            if good(o):
                out.append((_with_walk(o, walk, s["name"], end["name"], at_end), found))
                break
    return sorted(out, key=lambda x: (x[0]["minutes"][0], x[0]["walk_minutes"]))


def _only(mode: str, a: dict, b: dict, t: datetime, arrive_by: bool) -> list[dict]:
    """A few options with one kind of ride (SUBWAY, BUS), in a single small request."""
    params = {
        "fromPlace": f"{a['lat']:.5f},{a['lon']:.5f}",
        "toPlace": f"{b['lat']:.5f},{b['lon']:.5f}",
        "time": t.astimezone(NY).isoformat(timespec="minutes"),
        "arriveBy": "true" if arrive_by else "false",
        "transitModes": mode,
        "numItineraries": 3,
        **_slack(),
    }
    if mode == "BUS":
        params |= {"maxPreTransitTime": 1800, "maxPostTransitTime": 1800}
    its = get_json(TRANSITOUS, params, ttl_s=120).get("itineraries") or []
    return [_itinerary(it, b["name"]) for it in its if not _cancelled(it)]


def _with_walk(o: dict, walk: dict, station: str, place: str, after: bool) -> dict:
    """An option with a walk added at one end."""
    m = walk["minutes"]
    lo, hi = o["minutes"]
    line = {
        **dict.fromkeys(next(iter(o["lines"]), {})),
        "mode": "walk",
        "name": "",
        "agency": "",
        "from": station if after else place,
        "to": place if after else station,
        "minutes": m,
        "live": False,
        "coords": walk["coords"],
        "via": [],
    }
    o = {**o, "minutes": (lo + m, hi + m), "walk_minutes": o["walk_minutes"] + m}
    if after:
        ts = o["arrive_ts"] + 60 * m
        step = f"walk {m} min from {station} to {place}"
        o |= {"arrive_ts": ts, "arrive": datetime.fromtimestamp(ts, NY).strftime("%-I:%M %p")}
        o |= {"steps": [*o["steps"], step], "lines": [*o["lines"], line]}
    else:
        ts = o["leave_ts"] - 60 * m
        step = f"walk {m} min to {station}"
        o |= {"leave_ts": ts, "leave": datetime.fromtimestamp(ts, NY).strftime("%-I:%M %p")}
        o |= {"steps": [step, *o["steps"]], "lines": [line, *o["lines"]]}
    return o


def _step_free_first(options: list[dict]) -> list[dict]:
    """Check every subway station an option boards or leaves at, and put the options with no
    stairs (and no elevator out) first."""
    from . import access

    def check(o: dict) -> int:
        seen, texts, bad, subway = set(), [], 0, False
        unsure = 0
        for lg in o.get("lines") or []:
            if lg.get("mode") not in ("subway", "bus", "ferry", "walk"):
                # A railroad station nobody checked is not a step-free one.
                unsure += 1
                texts.append(
                    f"stairs at the {lg.get('name') or 'rail'} stations ({lg.get('from')} and "
                    f"{lg.get('to')}) were not checked"
                )
                continue
            if lg.get("mode") != "subway":
                continue
            subway = True
            ends = (lg["coords"][0], lg["coords"][-1]) if lg.get("coords") else ()
            if not ends:
                bad += 1
                texts.append(f"{lg.get('from') or 'a station'}: could not be checked")
                continue
            for lon, lat in ends:
                try:
                    ts = lg.get("depart_ts")
                    at = datetime.fromtimestamp(ts, NY) if ts else None
                    rec = access.station("", lat, lon, lg.get("name"), at)
                except Exception:  # noqa: BLE001
                    rec = None
                if not rec:
                    # Not verified is not step-free: an unchecked station counts against it.
                    bad += 1
                    texts.append("a station on this ride could not be checked")
                    continue
                if rec["id"] in seen:
                    continue
                seen.add(rec["id"])
                texts.append(access.describe(rec))
                bad += rec["step_free"] != "yes" or bool(rec["out"]) or not rec["outages_known"]
        o["access"] = (
            "; ".join(texts)
            if texts
            else "no subway on this option"
            if not subway
            else "could not be checked"
        )
        o["step_free_ok"] = False if bad else None if unsure else True
        return 2 * bad + unsure

    bad = {id(o): check(o) for o in options}
    good = [o for o in options if not bad[id(o)]]
    # Options with stairs are left out when a step-free one exists.
    return good or sorted(options, key=lambda o: bad[id(o)])


# The tool --------------------------------------------------------------------------------------


def _typical_drive(a: dict, b: dict, t: datetime, arrive_by: bool) -> dict | None:
    d = drive(a, b, t)
    if d and arrive_by:
        # A deadline's trip starts earlier: the typical time for the hour it leaves.
        d = drive(a, b, t - timedelta(minutes=d["minutes"][2])) or d
    return d


def trip_plan(
    origin: str,
    destination: str,
    mode: str = "all",
    when: str | None = None,
    arrive_by: bool = False,
    step_free: bool = False,
    calm_bike: bool = False,
    by_ferry: bool = False,
) -> ToolResult:
    """Real routes and times between two places in and around NYC: transit itineraries from
    the agencies' schedules (with live times where published) and typical taxi or car times
    for that hour from recent trips."""
    mode = (mode or "both").strip().lower()
    mode = {"all": "both", "car": "drive", "walking": "walk"}.get(mode, mode)
    if mode not in ("both", "transit", "drive", "bike", "walk"):
        return failed("mode must be all, transit, drive, walk or bike")
    a, b = locate(origin), locate(destination)
    notes_placed: list[str] = []
    if a and b:  # a bridge is entered on the side one comes from, and left on the side one goes
        whole = (a, b)
        a, b = bridges.nearer(a, b, _metres), bridges.nearer(b, a, _metres)
        for place, got in zip(whole, (a, b), strict=True):
            others = [e["name"] for e in place.get("ends") or [] if e.get("gate") and e is not got]
            if others:
                # Holiday Lights closes the zoo's Asia Gate: the model can only plan around a
                # closed gate it knows was a pick, with the others it could name instead.
                notes_placed.append(
                    f"{got['name']} is the gate nearest the other end, picked from "
                    f"{len(others) + 1} (the others: {'; '.join(others)}). If a source says it "
                    "is closed at that "
                    "time, plan again to an open gate by name before answering."
                )
    if not a or not b:
        missing = origin if not a else destination
        return failed(f"could not place {missing!r}; name a station, landmark, address or area")
    if _metres(a, b) < 150 and (a.get("gate") or b.get("gate")):
        # The Brooklyn Museum is next to the Botanic Garden's Eastern Parkway gate.
        walk = max(1, round(_metres(a, b) * 1.3 / 80))
        return ToolResult(
            summary=f"{a['name']} and {b['name']} are next to each other, about "
            f"{round(_metres(a, b), -1):.0f} m apart: a walk of about {walk} min.",
            data={"from": a, "to": b, "walk_minutes": walk},
        )
    if _metres(a, b) < 150:
        return failed(
            f"both ends were placed at {a['name']}; name the destination more exactly "
            "(its address or a nearby station)"
        )
    t = parse_when(when)
    if t is None:
        return failed("when must be a New York time like 2026-10-16T17:30, 'Saturday 10 PM' or now")
    if t.tzinfo is None:
        t = t.replace(tzinfo=NY)
    if t < _now() - timedelta(minutes=10):
        return failed(
            f"{t:%a %b %-d %-I:%M %p} has already passed (it is now {_now():%-I:%M %p}); "
            "tell the reader, and ask whether they mean a later time"
        )
    for asked, got, end in ((origin, a, "start"), (destination, b, "end")):
        # Also when a street was named without a number and one point on it was picked.
        picked = re.match(r"\d", got["name"]) and not re.search(r"\d", asked)
        if (
            not (_words(_norm(asked)) & _words(_norm(got["name"])))
            or got["name"].startswith("near")
            or picked
        ):
            notes_placed.append(
                f"The {end} '{asked}' was placed at {got['name']}. If that is not where the reader "
                "means, say so and ask for the address or a nearby station rather than treating it "
                "as theirs."
            )
    for got, end in ((a, "start"), (b, "end")):
        if got["name"] == "LaGuardia Airport":
            notes_placed.append(
                f"No terminal was named for the {end}: planned for Terminal B. Say so in a few "
                "words; Terminals A and C have stops of their own."
            )
        if got.get("around"):
            notes_placed.append(
                f"The {end}, {got['name']}, is a whole neighborhood: planned for {got['around']}, "
                "in the middle of it. Say so in a few words."
            )
    lines = [
        f"Trip from {a['name']} to {b['name']}, "
        + ("arriving by " if arrive_by else "leaving ")
        + f"{t:%a %b %-d %-I:%M %p}."
    ]
    lines += notes_placed
    data: dict = {"from": a, "to": b, "when": t.isoformat(), "step_free": step_free}
    sources: list[dict] = []
    layers: list[dict] = []
    # Walking, biking and the two car lookups do not depend on transit: start them now, so they
    # run while the transit planner works instead of after it.
    gap = _metres(a, b)
    pool = ThreadPoolExecutor(max_workers=4)
    later: dict = {}
    for how, limit, label in (("WALK", 5000, "walk"), ("BIKE", 16000, "bike")):
        if mode == label or (mode == "both" and gap <= limit):
            later[label] = pool.submit(direct, a, b, how)
    if mode in ("both", "drive"):
        later["car"] = pool.submit(car_route, a, b, t)
        later["drive"] = pool.submit(_typical_drive, a, b, t, arrive_by)
    pool.shutdown(wait=False)

    def ready(name: str):
        try:
            return later[name].result(timeout=40)
        except Exception:  # noqa: BLE001 - that mode is just left out
            return None

    if mode in ("both", "transit"):
        token = _STEP_FREE.set(step_free)
        try:
            options, notes = transit(a, b, t, arrive_by)
            # Never offer a plan that should already have left. If nothing is left, plan from
            # now, and for a deadline say it can no longer be made.
            gone = _now().timestamp() - 120
            if options and any(o.get("leave_ts", gone + 1) < gone for o in options):
                still = [o for o in options if o.get("leave_ts", gone + 1) >= gone]
                if still:
                    options = still
                else:
                    try:
                        soon, more = transit(a, b, _now(), False)
                    except Exception:  # noqa: BLE001
                        soon, more = [], []
                    notes = (
                        [
                            f"Leaving now, no transit option arrives by {t:%-I:%M %p}: every "
                            "one would have had to leave already. The options below leave now "
                            "and arrive as soon as possible."
                        ]
                        if arrive_by
                        else ["Those departures have gone; the options below leave from now."]
                    ) + more
                    options = soon
        except Exception as e:  # noqa: BLE001 - the drive half can still answer
            options, notes = [], [f"Transit planner unavailable: {str(e)[:80]}"]
        finally:
            _STEP_FREE.reset(token)
        if by_ferry and not any(
            lg.get("mode") == "ferry" for o in options for lg in o.get("lines") or []
        ):
            try:
                boat = _ferry_option(a, b, t, arrive_by)
            except Exception:  # noqa: BLE001 - the other options stand
                boat = None
            if boat:
                options = options[:3] + [boat]
                notes.append(
                    "The option marked by ferry is there as asked: the planner left it out because "
                    "another way is quicker. It is a whole trip, door to door: give it with its "
                    "times and say how it compares, without planning the ferry again in parts."
                )
            else:
                notes.append(
                    "No trip by ferry was found for this at that time (no landing within 2.5 km "
                    "of the end, or no boat then): say so, and give the options above."
                )
        changes = {id(o): _changes(o, t) for o in options}
        # A ride that boards or ends where its train does not stop cannot be taken.
        unusable = [o for o in options if o.get("skipped")]
        if unusable:
            why = "; ".join(dict.fromkeys(o["skipped"] for o in unusable))
            if len(unusable) < len(options):
                options = [o for o in options if not o.get("skipped")]
                notes.append(f"Left out, not possible at that time: {why}.")
            else:
                around = _around_skipped(a, b, t, arrive_by, unusable)
                changes.update({id(o): found for o, found in around})
                options = [o for o, _ in around]
                notes.append(
                    f"The direct rides do not work at that time: {why}. "
                    + (
                        "The options above use the nearest station with service and walk the rest."
                        if options
                        else "Plan again from or to another station."
                    )
                )
        if options and step_free:
            before = options
            options = _step_free_first(options)
            if not any(o.get("step_free_ok") and not o.get("affected") for o in options):
                token = _STEP_FREE.set(True)
                try:
                    around = _around_stairs(a, b, t, arrive_by)
                finally:
                    _STEP_FREE.reset(token)
                changes.update({id(o): found for o, found in around})
                sure = _sure([o for o, _ in around])
                if sure:  # what has stairs is left out now, what a change upsets goes last
                    options = sure + [o for o in options if o.get("step_free_ok")]
            # The order by access stands, unless all of them are sure to be step-free.
            if all(o.get("step_free_ok") for o in options):
                options = _affected_last(options, arrive_by)
            # Say what was left out and why: "can she use the 6" needs the elevator that is out.
            kept = {id(o) for o in options}
            why = [o["access"] for o in before if id(o) not in kept and o.get("access")]
            if why:
                notes.append(
                    "Left out for stairs or an elevator out at the time of the trip: "
                    + "; ".join(list(dict.fromkeys(why))[:3])
                    + "."
                )
        else:
            options = _affected_last(options, arrive_by)
        data["transit"] = options
        late = _hours_away(options, t, arrive_by)
        if options and arrive_by and not late:
            gap = _gap_before(a, b, options, t)
            if gap:
                notes.append(gap)
        if options and late:
            notes.append(
                "Every transit option found is hours away from the time asked. That usually "
                "means the planner could not link these exact points then, not that nothing "
                "runs: plan again from or to the nearest station before telling the reader "
                "there is no service or the deadline cannot be met."
            )
        if options:
            lines.append("Transit options (best first):")
            # Name the quickest and the simplest, so a reader who wants fewer changes (luggage,
            # a stroller, stairs) is not handed the bus-bus-train option because it saves a minute.
            # With a deadline the useful one is the latest to leave, not the first to arrive.
            quick = (
                max(options, key=lambda o: o.get("leave_ts", 0))
                if arrive_by
                else min(options, key=lambda o: o["arrive_ts"])
            )
            first = "leaves latest" if arrive_by else "arrives first"
            easy = min(options, key=lambda o: (o["transfers"], o["arrive_ts"]))
            if not arrive_by:
                quick = _soonest(options)
            for i, o in enumerate(options, 1):
                lo, hi = o["minutes"]
                span = f"{lo} min" if lo == hi else f"{lo} to {hi} min"
                tag = ", ".join(t for t, x in ((first, quick), ("fewest changes", easy)) if o is x)
                if by_ferry and any(lg.get("mode") == "ferry" for lg in o.get("lines") or []):
                    tag = ", ".join(x for x in (tag, "by ferry, as asked") if x)
                lines.append(
                    f"{i}.{f' [{tag}]' if tag else ''} {span} door to door, leave {o['leave']}, "
                    f"arrive {o.get('arrive', '?')}, {o['transfers']} transfer"
                    f"{'s' if o['transfers'] != 1 else ''}, {o['walk_minutes']} min walking: "
                    + "; ".join(o["steps"])
                    + (f". Fare: {_fare(o)}" if _fare(o) else "")
                )
                if step_free and o.get("access") is not None:
                    lines.append("   Step-free check: " + o["access"])
                for warn in changes[id(o)]:
                    lines.append("   " + warn)
            # Commuter rail is priced by zone, peak or off-peak: point to each agency's own fare
            # page instead of guessing a price.
            pages, rail_ts = {}, {}
            for o in options:
                for x in o.get("lines") or []:
                    if x.get("mode") in ("train", "bus") and x.get("fare_url") and x.get("name"):
                        if (
                            x["name"] != "AirTrain"
                            and (x["name"] != "PATH" or _stale("path"))
                            and not _MTA.search(x.get("agency", ""))
                        ):
                            pages.setdefault(x["name"], x["fare_url"])
                            if x.get("depart_ts"):
                                rail_ts.setdefault(x["name"], x["depart_ts"])
            for name, page in list(pages.items())[:3]:
                if name in ("LIRR", "Metro-North"):
                    day = railfares.off_peak_all_day(rail_ts[name]) if name in rail_ts else ""
                    off = (
                        f" Off-peak fares hold on every train for {day}, so these are off-peak "
                        "prices."
                        if day
                        else ""
                    )
                    lines.append(
                        f"{name} prices are one-way adult fares bought ahead, from the MTA's fare "
                        f"charts; tickets bought on board cost more: {page}.{off}"
                    )
                elif name == "PATH":
                    lines.append(f"PATH fares changed in January, see {page}")
                else:
                    lines.append(f"{name} fares depend on zones and time of day: {page}")
                sources.append({"kind": "official", "title": f"{name} fares", "url": page})
            if step_free:
                lines.append(
                    "Step-free checks use the MTA's list of accessible subway stations and its "
                    "live elevator outages. Every MTA bus kneels or has a ramp. LIRR, Metro-North, "
                    "NJ Transit and PATH stations are not checked here."
                )
                sources.append(
                    {
                        "kind": "live",
                        "title": "MTA accessible stations and elevator status",
                        "url": "https://new.mta.info/elevator-escalator-status",
                    }
                )
            sources.append(
                {
                    "kind": "live",
                    "title": "Transitous trip planner (agency schedules and live times)",
                    "url": "https://transitous.org",
                }
            )
        elif not notes:
            lines.append("No transit itinerary was found for that time.")
        lines += notes
        if b.get("airport") or "airport" in (b.get("name") or "").lower():
            lines.append(
                "For a flight: the TSA advises being at the airport at least 2 hours before a "
                "domestic departure, and airlines advise 3 hours for international. The times "
                "above end at the terminal entrance, before check-in, security and the walk to "
                "the gate; count back from the flight with that margin."
            )
            sources.append(
                {
                    "kind": "official",
                    "title": "TSA: arrive early for your flight",
                    "url": "https://www.tsa.gov/travel/frequently-asked-questions",
                }
            )
        if any(x.get("airport") == "jfk" for x in (a, b)):
            sources.append(
                {"kind": "official", "title": "AirTrain JFK (Port Authority)", "url": AIRTRAIN_URL}
            )
        if any("PATH train" in step for o in options for step in o["steps"]):
            sources.append(
                {
                    "kind": "official",
                    "title": "PATH schedules and live train times (Port Authority)",
                    "url": "https://www.panynj.gov/path/en/schedules-maps/weekend-schedules.html",
                }
            )
        if any(x.get("airport") == "ewr" for x in (a, b)):
            sources.append(
                {"kind": "official", "title": "AirTrain Newark (Port Authority)", "url": EWR_URL}
            )
    for label in ("walk", "bike"):
        if label not in later:
            continue
        r = ready(label)
        data[label] = r
        if r:
            lines.append(
                f"{'Walking' if label == 'walk' else 'By bike'}: about {r['minutes']} min for "
                f"{r['km']:.1f} km"
                + (
                    " on the route a bike planner picks (bike lanes and quieter streets where "
                    f"it can), at an easy pace; {r['streets']}."
                    if label == "bike"
                    else "."
                )
            )
            if label == "bike":
                from . import bikelanes

                try:
                    lanes = bikelanes.along(r.get("coords") or [])
                except Exception:  # noqa: BLE001 - the ride stands without it
                    lanes = None
                if lanes:
                    r["lanes"] = lanes
                    calm = None
                    if calm_bike:
                        try:
                            calm = calmer_bike(a, b, r)
                        except Exception:  # noqa: BLE001 - the quickest ride stands
                            calm = None
                    if calm:
                        lines[-1] = (
                            f"By bike, calmer route by way of {calm['via']}: about "
                            f"{calm['minutes']} min for {calm['km']:.1f} km, at an easy pace. "
                            f"The quickest bike route is {r['minutes']} min for {r['km']:.1f} km "
                            f"with {lanes['protected']}% on protected lanes or greenways; "
                            f"{r['streets']}."
                        )
                        r = data[label] = calm
                        lanes = calm["lanes"]
                    elif calm_bike:
                        lines[-1] += " No calmer route with more protected lanes was found nearby."
                    lines.append(bikelanes.describe(lanes))
                    sources.append(
                        {"kind": "official", "title": "NYC DOT bike routes", "url": bikelanes.PAGE}
                    )
                try:
                    ends = _citibike_ends(a, b)
                except Exception:  # noqa: BLE001 - the ride stands without it
                    ends = None
                if ends:
                    lines.append(ends)
                    sources.append(CITIBIKE_SOURCE)
            rides = [o["minutes"][0] for o in data.get("transit") or []]
            if label == "walk" and rides and r["minutes"] <= min(rides):
                lines.append(
                    "Walking the whole way is as fast as any transit option above: say so."
                )
        elif mode == label:
            lines.append(f"No {label} route was found between these places.")
    if mode in ("both", "drive"):
        car = ready("car")
        data["car"] = car
        if car:
            delay = (
                f", about {car['delay_minutes']} min of it from traffic"
                if car["delay_minutes"] >= 2
                else ", traffic is light"
            )
            lines.append(
                f"By car {'(traffic forecast for that time)' if car['forecast'] else 'right now'}"
                f": about {car['minutes']} min for {car['miles']:.0f} miles{delay} (TomTom)."
            )
            sources.append(
                {
                    "kind": "live",
                    "title": "TomTom traffic and routing",
                    "url": "https://www.tomtom.com",
                }
            )
        d = ready("drive")
        data["drive"] = d
        if arrive_by and (car or d):
            # A deadline needs a time to leave, from the slow end of a normal trip.
            slow = max(([car["minutes"]] if car else []) + ([d["minutes"][2]] if d else []))
            leave = t - timedelta(minutes=slow + 10)
            lines.append(
                f"By car, to arrive by {t:%-I:%M %p}: leave by about {leave:%-I:%M %p} (the slow "
                "end of a normal trip at that hour, plus 10 minutes)."
            )
        if d:
            p25, med, p75 = d["minutes"]
            fares = "; ".join(
                f"{label} about ${d[k]:.0f}"
                for label, k in (
                    ("taxi", "taxi_fare_usd"),
                    ("Uber or Lyft", "app_fare_usd"),
                )
                if d.get(k)
            )
            # Say which one is missing, so one fare is never read as both.
            gone = [
                lbl
                for lbl, k in (("yellow taxi", "taxi_fare_usd"), ("Uber or Lyft", "app_fare_usd"))
                if not d.get(k)
            ]
            if fares and gone:
                fares += f" (that is not a {' or '.join(gone)} price: none is known for this pair)"
            lines.append(
                f"By taxi or car: usually {med} min ({p25} to {p75} min for most trips) from "
                f"{d['from_zone']} to {d['to_zone']} around {_hour(d['hour'])} on a {d['day']}, "
                f"from {d['trips']} taxi and app trips since {d['since']}. Typical paid before "
                f"tip, with tolls and fees: {fares or 'not known'}. The slowest hour is around "
                f"{_hour(d['slowest_hour'])} at about {d['slowest_minutes']} min. These are past "
                "trips; use them for fares and for what is normal at that hour."
                + (
                    f" The trip card shows TomTom's {car['minutes']} min for this drive, so give "
                    f"that as the time and the {med} min as what past trips took."
                    if car and abs(car["minutes"] - med) >= 5
                    else ""
                )
            )
            sources.append(
                {
                    "kind": "lake",
                    "title": "NYC TLC trip records (typical trip times)",
                    "url": "https://www.nyc.gov/site/tlc/about/tlc-trip-record-data.page",
                }
            )
        elif car:
            lines.append(
                "No record of past taxi trips covers this pair, so there is no typical fare."
            )

        else:
            free = _free_flow(a, b)
            if free:
                lines.append(
                    f"By car: at least {free[0]} min for {free[1]:.0f} miles with no traffic "
                    "(OpenStreetMap routing). That is a floor, not a typical time: no record of "
                    "past trips covers this pair, and rush hour adds more."
                )
                sources.append(
                    {
                        "kind": "live",
                        "title": "OSRM routing on OpenStreetMap",
                        "url": "https://project-osrm.org",
                    }
                )
            else:
                lines.append("No car trip time is available for this pair of places.")
        rule = _taxi_out_of_city(a, b) if not d else None
        if rule:
            lines.append(rule)
            sources.append({"kind": "official", "title": "Taxi fares (NYC TLC)", "url": TLC_FARES})
    quickest = _by_time(data)
    if quickest:
        lines.append(quickest)
    layers.append(_trip_layer(a, b, t, arrive_by, mode, data))
    # The planner first: a fact cited to the first source should not point at a fare page.
    sources.sort(
        key=lambda s: (not s["title"].startswith("Transitous"), s["title"].endswith(" fares"))
    )
    return ToolResult(summary="\n".join(lines), data=data, sources=sources, map=layers)


def _by_time(data: dict) -> str | None:
    """The ways to go in order of time, so "fastest" is never said of the wrong one."""
    times = {}
    if data.get("transit"):
        times["transit"] = min(o["minutes"][0] for o in data["transit"])
    if data.get("car"):
        times["car"] = data["car"]["minutes"]
    elif data.get("drive"):
        times["car"] = data["drive"]["minutes"][1]
    for how in ("bike", "walk"):
        if data.get(how):
            times["walking" if how == "walk" else how] = data[how]["minutes"]
    if len(times) < 2:
        return None
    ranked = sorted(times.items(), key=lambda x: x[1])
    return (
        "Door to door, quickest first: "
        + ", ".join(f"{how} {m} min" for how, m in ranked)
        + f". Only {ranked[0][0]} may be called the fastest way."
    )


SOONER_S = 45 * 60

# One-way fares as of November 2026 (MTA from Jan 4 2026, PATH from May 4 2026, NYC Ferry
# from Oct 19 2026, Hudson-Bergen Light Rail from Jul 1 2026). Commuter rail is priced by zone and
# time, in railfares.py.
# The agencies' own fare pages, for the rides priced by zone and time of day.
FARE_PAGES = {
    "LIRR": "https://www.mta.info/fares-tolls/lirr-metro-north",
    "Metro-North": "https://www.mta.info/fares-tolls/lirr-metro-north",
    "NJ Transit": "https://www.njtransit.com/fares",
    "PATH": "https://www.panynj.gov/path/en/fares.html",
}
# PATH goes up 25 cents every January through 2029; after this day its price is left out
# until the table is updated with the new one.
FARES_UNTIL = {"path": date(2026, 12, 31)}
FARES = {
    "local": 3.00,
    "express": 7.25,
    "path": 3.25,
    "nyc_ferry": 5.00,
    "airtrain": 8.75,
    "hblr": 2.65,
}
_EXPRESS = re.compile(r"^(?:BxM|BM|QM|SIM|X)\d", re.I)
_MTA = re.compile(r"\bMTA\b|New York City Transit|NYCT|MTA Bus", re.I)
_BUS_AGENCY = {"NJ TRANSIT BUS": "NJ Transit", "Greyhound-us": "Greyhound", "FlixBus-us": "FlixBus"}


def _rail_prices(o: dict) -> dict[int, str | None]:
    """The fare of each LIRR, Metro-North and NJ Transit ride, by leg. One ticket covers trains
    changed on the way, so the first leg carries the price and the rest an empty string."""
    out: dict[int, str | None] = {}
    trip: list[dict] = []

    def close() -> None:
        if not trip:
            return
        a, z = trip[0], trip[-1]
        price = None
        if a.get("from") and z.get("to") and a.get("depart_ts") and z.get("depart_ts"):
            price = railfares.fare(
                a["name"], a["from"], z["to"], a["depart_ts"], z["depart_ts"] + 60 * z["minutes"]
            )
        out[id(a)] = price
        for x in trip[1:]:
            out[id(x)] = "" if price is not None else None
        trip.clear()

    for x in o.get("lines") or []:
        if x.get("mode") == "walk":
            continue
        rides = x.get("mode") == "train" and x.get("name") in (
            "LIRR",
            "Metro-North",
            "NJ Transit",
        )
        if trip and (not rides or x["name"] != trip[-1]["name"]):
            close()
        if rides:
            trip.append(x)
    close()
    return out


def _stale(kind: str, today: date | None = None) -> bool:
    until = FARES_UNTIL.get(kind)
    today = today or datetime.now(ZoneInfo("America/New_York")).date()
    return until is not None and today > until


def _fare(o: dict) -> str:
    """What one adult pays for an itinerary, as far as fixed fares go: "$3.00", or "$3.00 plus
    the LIRR fare" when a zone-priced train is in it. Empty when it cannot be said."""
    total, rail, local, path, light, either = 0.0, [], False, False, False, []
    priced = _rail_prices(o)
    legs = [x for x in o.get("lines") or [] if x.get("mode") != "walk"]
    names = {x.get("name") or "" for x in legs}
    nj_rail = "NJ Transit" in names
    for x in legs:
        mode, name = x.get("mode"), x.get("name") or ""
        if x.get("fare_usd") is not None:  # a ride priced where it was planned
            total += x["fare_usd"]
        elif name == "AirTrain":
            # Newark's AirTrain fee is part of the NJ Transit ticket to the airport station.
            total += 0 if nj_rail or x.get("free") else FARES["airtrain"]
        elif name == "PATH":
            if not path:  # changing PATH trains is free
                path = True
                if _stale("path"):
                    rail.append("PATH")
                else:
                    total += FARES["path"]
        elif mode == "ferry":
            low = name.lower()
            if "staten" in low or "st george" in low or "whitehall" in low:
                continue
            if name == "NYC Ferry":
                total += FARES["nyc_ferry"]
            else:
                rail.append(name or "ferry")
        elif mode == "bus" and x.get("agency") and not _MTA.search(x["agency"]):
            # NJ Transit, Bee-Line, NICE, intercity coaches: their own fares.
            rail.append(_BUS_AGENCY.get(x["agency"], x["agency"]) + " bus")
        elif mode == "bus" and _EXPRESS.match(name):
            total += FARES["express"]  # includes the transfer to a local bus or the subway
            local = True
        elif mode == "tram" and x.get("agency") == "NJ TRANSIT RAIL":
            if name != HBLR:
                rail.append(name)
            elif not light:  # changing light rail trains is free
                total += FARES["hblr"]
                light = True
        elif mode in ("subway", "bus", "tram"):
            if not local:  # one fare, with free transfers between subway and local buses
                total += FARES["local"]
                local = True
        elif mode == "train":
            price = priced.get(id(x))
            if price == "":
                continue  # a change of trains on the ticket already counted
            if price is None:
                rail.append(name or "commuter rail")
            elif " or " in price:
                either.append(f"{name} {price}")
            else:
                total += float(price.lstrip("$"))
        else:  # nothing known about it, so the total must not look complete
            rail.append(name or "other")
    if not legs:
        return ""
    if not total and not rail and not either:
        return "free"
    if either:
        # One price cannot be told from the other, so nothing is added up for that ride.
        parts = [f"${total:.2f}"] if total else []
        parts += either + ([f"the {' and '.join(dict.fromkeys(rail))} fare"] if rail else [])
        return " plus ".join(parts)
    named = f"the {' and '.join(dict.fromkeys(rail))} fare"
    if not rail:
        return f"${total:.2f}"
    return f"${total:.2f} plus {named}" if total else f"plus {named}"


def _affected_last(options: list[dict], arrive_by: bool) -> list[dict]:
    """A ride a service change runs into goes after the ones it does not. But not behind a
    ride that gets there far later: the 12:31 AM train with a change on its line still comes
    before the 5:30 AM bus, since the first option is the one the page opens and draws."""
    clean = [o for o in options if not o.get("affected")]
    if not clean or len(clean) == len(options):
        return options
    first_clean = min(o["arrive_ts"] for o in clean)

    def later(o: dict) -> bool:
        if not o.get("affected"):
            return False
        return arrive_by or first_clean - o["arrive_ts"] <= SOONER_S

    return sorted(options, key=later)


def _trip_layer(a: dict, b: dict, t: datetime, arrive_by: bool, mode: str, data: dict) -> dict:
    """Everything the page needs to show the trip the way map apps do: a switch between
    transit, car, walking and bike with each one's time, route cards for transit, and every
    path drawn from start to finish."""
    modes: dict = {}
    options = data.get("transit") or []
    if options:
        # With a deadline the useful one is the latest to leave, as in the text the guide reads.
        quick = max(options, key=lambda o: o.get("leave_ts", 0)) if arrive_by else _soonest(options)
        first = "Leaves latest" if arrive_by else "Arrives first"
        easy = min(options, key=lambda o: (o["transfers"], o["arrive_ts"]))
        modes["transit"] = {
            "minutes": options[0]["minutes"][0],
            "options": [
                {
                    "minutes": list(o["minutes"]),
                    "leave": o["leave"],
                    "arrive": o.get("arrive"),
                    "transfers": o["transfers"],
                    "walk_minutes": o["walk_minutes"],
                    "fare": _fare(o),
                    "live": o.get("live", False),
                    "tags": [t for t, x in ((first, quick), ("Fewest changes", easy)) if o is x],
                    # Only set on a step-free search: whether every station on it checked out.
                    "step_free": o.get("step_free_ok"),
                    "access": o.get("access"),
                    "legs": [x for x in o["lines"] if x.get("coords")],
                }
                for o in options
            ],
        }
    car, typical = data.get("car"), data.get("drive")
    if car or typical:
        modes["drive"] = {
            "minutes": car["minutes"] if car else typical["minutes"][1],
            "live": bool(car) and not car.get("forecast"),
            "delay": car["delay_minutes"] if car else None,
            "miles": round(car["miles"], 1) if car else None,
            "coords": car["coords"] if car else [],
            "typical": typical["minutes"][1] if typical else None,
            "taxi_fare": typical.get("taxi_fare_usd") if typical else None,
            "app_fare": typical.get("app_fare_usd") if typical else None,
        }
    for label in ("walk", "bike"):
        r = data.get(label)
        if r:
            modes[label] = {"minutes": r["minutes"], "km": round(r["km"], 1), "coords": r["coords"]}
    default = mode if mode in modes else next(iter(modes), None)
    return {
        "type": "trip",
        "label": f"{a['name']} to {b['name']}",
        "from": {"name": a["name"], "lat": a["lat"], "lon": a["lon"]},
        "to": {"name": b["name"], "lat": b["lat"], "lon": b["lon"]},
        # A trip for now is not given a clock time: the routes below leave a few minutes later.
        "when": "Leaving now"
        if not arrive_by and abs(t.timestamp() - time.time()) < 600
        else ("Arrive by " if arrive_by else "Leave ") + t.strftime("%a %-I:%M %p"),
        "modes": modes,
        "default": default,
        "step_free": bool(data.get("step_free")),
    }


TOOLS = [
    Tool(
        "trip_plan",
        "live",
        "Routes and travel times between two places in and around NYC. Transit: real "
        "itineraries from the agencies' schedules with live times where published (subway, "
        "bus, LIRR, Metro-North, NJ Transit; trips to JFK include the AirTrain leg). Car or "
        "taxi: typical time and fare for that hour from recent taxi and app trips (not live "
        "traffic). Use for every 'how do I get to', 'how long does it take', 'fastest way' or "
        "airport question, and with mode bike for bike rides; never estimate routes or times "
        "yourself. Set `when` to the time the reader will travel. Plan the whole trip in one "
        "call from the real start to the real end: separate calls for each leg do not line up "
        "in time, and stitching them leaves people waiting.",
        {
            "type": "object",
            "properties": {
                "origin": {"type": "string", "description": "station, landmark, address or area"},
                "destination": {"type": "string"},
                "mode": {
                    "type": "string",
                    "enum": ["all", "transit", "drive", "walk", "bike"],
                    "description": "all (default) gives every way at once, for the reader to "
                    "switch between",
                },
                "when": {
                    "type": "string",
                    "description": "New York time like 2026-10-16T17:30, or now (default)",
                },
                "arrive_by": {"type": "boolean"},
                "step_free": {
                    "type": "boolean",
                    "description": "the reader cannot use stairs (wheelchair, stroller, heavy "
                    "luggage): checks each subway station and elevator outages",
                },
                "calm_bike": {
                    "type": "boolean",
                    "description": "the rider wants protected lanes or to keep away from cars "
                    "(safest, calm, with kids, new rider): also tries a route through a "
                    "protected lane or greenway nearby",
                },
                "by_ferry": {
                    "type": "boolean",
                    "description": "the reader asks to go by ferry or boat (the Rockaway ferry, "
                    "NYC Ferry, a water taxi): also plans the best trip that rides one, which "
                    "the planner leaves out when another way is quicker",
                },
            },
            "required": ["origin", "destination"],
        },
        trip_plan,
    ),
]


# Citi Bike right now -------------------------------------------------------------------------

GBFS = "https://gbfs.lyft.com/gbfs/1.1/bkn/en"


CITIBIKE_SOURCE = {
    "kind": "live",
    "title": "Citi Bike station list",
    "url": "https://citibikenyc.com/system-data",
}


def _citibike_nearest(p: dict) -> tuple[float, str]:
    info = get_json(f"{GBFS}/station_information.json", ttl_s=3600)["data"]["stations"]
    return min((_metres(p, {"lat": st["lat"], "lon": st["lon"]}), st["name"]) for st in info)


def _citibike_ends(a: dict, b: dict) -> str | None:
    """A Citi Bike can only be left at a dock. When one end of a ride is past the service
    area (Coney Island, the Rockaways, most of Staten Island), say so in the bike line, so a
    rider is not sent off on a Citi Bike with nowhere to return it."""
    (da, na), (db, nb) = _citibike_nearest(a), _citibike_nearest(b)
    if da <= 1200 and db <= 1200:
        return None
    if da > 1200 and db > 1200:
        return (
            "Citi Bike: no station within 1.2 km of either end, so this ride needs a bike of "
            "your own."
        )
    end, d, name = ("start", da, na) if da > 1200 else ("end", db, nb)
    return (
        f"Citi Bike: no station within 1.2 km of the {end}, so a Citi Bike cannot be "
        f"{'picked up' if end == 'start' else 'docked'} there. The nearest station to it is "
        f"{name}, {d / 1000:.1f} km away; the bike times above are for a bike of your own."
    )


def citibike_now(near: str, n: int = 5) -> ToolResult:
    """Bikes, e-bikes and open docks at the Citi Bike stations nearest a place, live from
    Citi Bike's own feed."""
    p = locate(near)
    if not p:
        return failed(f"could not place {near!r}; name a station, landmark, address or area")
    try:
        info = get_json(f"{GBFS}/station_information.json", ttl_s=3600)["data"]["stations"]
        status = get_json(f"{GBFS}/station_status.json", ttl_s=60)
    except Exception as e:  # noqa: BLE001
        return failed(f"Citi Bike's live feed did not answer: {str(e)[:80]}")
    live = {s["station_id"]: s for s in status["data"]["stations"]}
    rows = []
    for st in info:
        s = live.get(st["station_id"])
        if not s or not s.get("is_installed"):
            continue
        rows.append((_metres(p, {"lat": st["lat"], "lon": st["lon"]}), st, s))
    if not rows:
        return failed("Citi Bike's live feed listed no stations")
    rows.sort(key=lambda r: r[0])
    asof = datetime.fromtimestamp(status.get("last_updated") or time.time(), NY)
    if rows[0][0] > 1200:
        # Past the edge of the service area (Coney Island, the Rockaways) the rider still
        # needs to know where the last dock is, and how far it leaves them to go.
        d, st, s = rows[0]
        rows = rows[:1]
        lines = [
            f"No Citi Bike station within 1.2 km of {p['name']}"
            + ("; it is outside the service area" if d > 3000 else "")
            + f". The nearest station is {d / 1000:.1f} km away (live, {asof:%-I:%M %p}):"
        ]
    else:
        rows = [r for r in rows if r[0] <= 1200][: max(1, min(int(n or 5), 8))]
        lines = [f"Citi Bike right now near {p['name']} (live, {asof:%-I:%M %p}):"]
    points = []
    for d, st, s in rows:
        bikes, ebikes = s.get("num_bikes_available", 0), s.get("num_ebikes_available", 0)
        docks = s.get("num_docks_available", 0)
        renting = "" if s.get("is_renting") else " (not renting right now)"
        lines.append(
            f"- {st['name']}, {round(d * 1.3 / 80)} min walk: {bikes} bikes ({ebikes} e-bikes), "
            f"{docks} open docks{renting}"
        )
        points.append(
            {
                "lat": st["lat"],
                "lon": st["lon"],
                "label": st["name"],
                "value": bikes,
                "detail": f"{bikes} bikes, {ebikes} e-bikes, {docks} docks",
            }
        )
    return ToolResult(
        summary="\n".join(lines),
        data=[{"name": st["name"], **s} for _, st, s in rows],
        sources=[
            {
                "kind": "live",
                "title": "Citi Bike live station status",
                "url": "https://citibikenyc.com/system-data",
                "updated_at": asof.isoformat(),
            }
        ],
        map=[{"type": "points", "label": "Citi Bike now", "unit": "bikes", "points": points}],
    )


TOOLS.append(
    Tool(
        "citibike_now",
        "live",
        "Bikes, e-bikes and open docks at the Citi Bike stations nearest a place, live. Use "
        "for any 'is there a bike' or 'can I dock' question about now; the lake's Citi Bike "
        "data is history.",
        {
            "type": "object",
            "properties": {
                "near": {"type": "string", "description": "station, landmark, address or area"},
                "n": {"type": "integer", "minimum": 1, "maximum": 8},
            },
            "required": ["near"],
        },
        citibike_now,
    )
)


# Place names (stations, corners, landmarks, towns) live in their own module too.
# The PATH engine lives in its own module; imported last, since it reaches back here.
from .path_trains import (  # noqa: E402
    _path_options,
)
from .placenames import _norm, _words, locate  # noqa: E402
