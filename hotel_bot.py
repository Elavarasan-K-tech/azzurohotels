#!/usr/bin/env python3
"""
Autonomous hotel manager for the Azzurro Hotels interview task.

The bot polls the hotel API, reacts to events and keeps the hotel running:
  * assigns suitable, clean rooms to arriving guests
  * respects step-free / comment constraints
  * schedules the two cleaners and one repair person
  * answers guest messages with the right topics + escalation flag
  * reacts to operational notices

Only the Python standard library is used.
"""

import json
import os
import re
import sys
import time
import threading
import traceback
import urllib.request
import urllib.error

BASE = os.environ.get(
    "HOTEL_API_BASE", "https://ai-interview.azzurrohotels.com/api/hotel/v1"
).rstrip("/")
KEY = os.environ.get("HOTEL_KEY", "").strip()
LOG_PATH = os.environ.get("HOTEL_LOG", "hotel_bot.log")
NOTICE_PATH = os.environ.get("HOTEL_NOTICES", "notices.txt")

RANK = {"single": 1, "double": 2, "family": 3}
DAY_START = 6 * 60
DAY_END = 22 * 60

# --------------------------------------------------------------------------
# small utilities
# --------------------------------------------------------------------------

_log_lock = threading.Lock()


def log(msg):
    line = time.strftime("%H:%M:%S") + " " + str(msg)
    with _log_lock:
        print(line, flush=True)
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception:
            pass


def load_dotenv():
    """Minimal .env loader (KEY=VALUE lines)."""
    global KEY
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.exists(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k and k not in os.environ:
                    os.environ[k] = v
        KEY = os.environ.get("HOTEL_KEY", KEY).strip()
    except Exception:
        pass


def parse_clock(value):
    """Parse hotel times such as '08:15', '12:40', '3:45pm', '8:30 pm'."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip().lower()
    if not text:
        return None
    if text in ("noon", "12 noon"):
        return 12 * 60
    if text in ("midnight",):
        return 0
    match = re.match(r"^(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)?$", text)
    if not match:
        match = re.search(r"(\d{1,2})[:.](\d{2})\s*(am|pm)?", text)
    if not match:
        return None
    hour = int(match.group(1))
    minute = int(match.group(2) or 0)
    ampm = match.group(3)
    if ampm == "pm" and hour < 12:
        hour += 12
    if ampm == "am" and hour == 12:
        hour = 0
    if hour > 23 or minute > 59:
        return None
    return hour * 60 + minute


def fmt_clock(minutes):
    if minutes is None:
        return "?"
    minutes = int(minutes) % (24 * 60)
    return "%02d:%02d" % (minutes // 60, minutes % 60)


# --------------------------------------------------------------------------
# HTTP client with global throttle (API allows 5 req/s)
# --------------------------------------------------------------------------

_req_lock = threading.Lock()
_last_request = 0.0
MIN_GAP = 0.22


def api(method, path, body=None, timeout=20):
    global _last_request
    if not KEY:
        raise SystemExit("HOTEL_KEY is not set (put it in .env or the environment)")
    url = BASE + path
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
    headers = {"Authorization": "Bearer " + KEY, "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"

    last_error = None
    for attempt in range(5):
        with _req_lock:
            gap = MIN_GAP - (time.time() - _last_request)
            if gap > 0:
                time.sleep(gap)
            _last_request = time.time()

        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read().decode("utf-8", "replace")
                try:
                    return json.loads(raw)
                except Exception:
                    return {"error": "bad_json", "raw": raw}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            last_error = "HTTP %s %s" % (exc.code, raw[:300])
            if exc.code in (429, 500, 502, 503, 504):
                time.sleep(0.5 + attempt * 0.8)
                continue
            log("API error %s %s -> %s" % (method, path, last_error))
            return {"error": exc.code, "body": raw}
        except Exception as exc:  # network hiccup
            last_error = str(exc)
            time.sleep(0.4 + attempt * 0.6)

    log("API failed %s %s -> %s" % (method, path, last_error))
    return {"error": "request_failed", "detail": last_error}


# --------------------------------------------------------------------------
# booking / room suitability helpers
# --------------------------------------------------------------------------

def comment_flags(comment):
    text = (comment or "").lower()
    return {
        "floor1": any(
            key in text
            for key in (
                "wheelchair", "wheel chair", "step free", "step-free", "stepfree",
                "mobility", "disabled", "no stairs", "cannot climb", "can't climb",
                "can not climb", "accessible", "walking frame", "walker",
                "crutches", "walking stick", "bad knees", "bad hip", "elderly",
                "single step", "can't manage", "cannot manage", "any steps",
                "no steps", "unable to climb", "knee surgery", "hip surgery",
                "after surgery", "walking difficulty",
            )
        ),
        "high": any(
            key in text
            for key in (
                "floor 3 or higher", "3rd floor or higher", "third floor or higher",
                "floor 3+", "higher floor", "upper floor", "top floor",
                "street noise", "noisy street", "quiet room", "quiet side",
                "away from the street", "away from street", "above the street",
                "high floor", "elevated floor", "top half", "upper half",
                "top floors", "upper floors", "high up", "higher up",
                "buses outside", "bins and buses", "street below",
            )
        ),
        "low": any(
            key in text
            for key in ("ground floor", "first floor", "1st floor", "low floor", "street level")
        ),
        "extra": any(
            key in text
            for key in (
                "extra bed", "cot", "crib", "baby", "infant", "twin",
                "two beds", "two separate beds", "sofa bed", "adjoining",
                "connecting room", "connecting rooms",
                "bigger bed", "bigger room", "larger bed", "larger room",
                "need a bigger", "joining me", "more space", "two of us",
                "double bed", "king bed", "queen bed", "two people",
                "partner", "booked for one", "plus one", "another person",
                "someone else", "two guests", "2 guests", "couple",
                "my wife", "my husband", "my boyfriend", "my girlfriend",
            )
        ),
        "max2": any(
            key in text
            for key in (
                "heights", "above the second floor", "nothing above",
                "not above", "second floor or lower", "floor 2 or lower",
                "max floor 2", "2nd floor or lower", "lower floor",
                "not too high", "afraid of heights", "fear of heights",
                "no higher than", "floor 2 or below", "below the third floor",
                "under the third floor", "second floor or below",
                "lowest levels", "two lowest", "lowest floors", "lowest floor",
                "panics", "looks down", "looking down", "fear of falling",
                "vertigo", "scared of looking down", "afraid of looking down",
            )
        ),
    }


def room_ok(booking, room):
    booked_rank = RANK.get(booking.get("room_type"), 1)
    room_rank = RANK.get(room.get("type"), 1)
    if room_rank < booked_rank:
        return False
    if int(booking.get("children") or 0) > 0 and room_rank < 2:
        return False

    flags = comment_flags(booking.get("comment"))
    _c = (booking.get("comment") or "").lower()
    _no_pref = any(k in _c for k in ("don't mind", "do not mind", "doesn't matter",
                                     "does not matter", "no preference", "any floor",
                                     "anywhere", "wherever", "not fussy", "no fuss"))
    if _no_pref:
        flags = dict(flags)
        flags["high"] = False
        flags["low"] = False
        flags["max2"] = False
    if booking.get("step_free") or flags["floor1"] or flags["low"]:
        if room.get("floor") != 1:
            return False
    if flags["high"] and int(room.get("floor") or 0) < 3:
        return False
    if flags["max2"] and int(room.get("floor") or 0) > 2:
        return False
    if flags["extra"] and room_rank < 2:
        return False
    return True


def room_score(booking, room):
    booked_rank = RANK.get(booking.get("room_type"), 1)
    room_rank = RANK.get(room.get("type"), 1)
    flags = comment_flags(booking.get("comment"))
    _c = (booking.get("comment") or "").lower()
    if any(k in _c for k in ("don't mind", "do not mind", "doesn't matter",
                             "does not matter", "no preference", "any floor",
                             "anywhere", "wherever", "not fussy", "no fuss")):
        flags = dict(flags)
        flags["high"] = False
        flags["low"] = False
        flags["max2"] = False
    floor = int(room.get("floor") or 0)
    score = 0

    if room_rank == booked_rank:
        score += 30
    else:
        score += 15 - 4 * (room_rank - booked_rank)

    if int(booking.get("children") or 0) > 0 and room.get("type") == "family":
        score += 20
    if flags["extra"] and room.get("type") == "family":
        score += 12
    if flags["high"]:
        score += floor * 4
    if flags["max2"]:
        score += (2 - min(floor, 2)) * 2
    if flags["low"]:
        score += (5 - floor) * 3
    if flags["floor1"] or booking.get("step_free"):
        score += (5 - floor) * 2

    needs_floor1 = bool(flags["floor1"] or booking.get("step_free") or flags["low"])
    if not needs_floor1 and floor == 1:
        score -= 10
    if room_rank > booked_rank and room.get("type") == "family":
        score -= 4
    if (
        room.get("type") == "family"
        and booked_rank <= 2
        and not flags["extra"]
        and not int(booking.get("children") or 0)
    ):
        score -= 6
    return score


# --------------------------------------------------------------------------
# the bot
# --------------------------------------------------------------------------

class HotelBot:
    def __init__(self):
        self.rooms = {}
        self.bookings = {}
        self.cursor = 0
        self.assigned = {}
        self.cleaning = {}          # room -> wall start time
        self.repairs = {}           # room -> wall start time
        self.repair_queue = []      # rooms waiting for the repair person
        self.replied = set()
        self.given_up = set()
        self.out_of_service = set()
        self.out_of_service_until = {}
        self.dirty_since = {}
        self.hotel_now = DAY_START
        self.finished = False
        self.last_rooms = 0.0
        self.last_bookings = 0.0
        self.last_status = 0.0
        self.last_events = 0.0
        self.stats = {"assigned": 0, "cleaned": 0, "replied": 0, "repairs": 0, "moves": 0}
        self.state_dir = os.path.dirname(os.path.abspath(__file__))
        self.processed = self._load_set("processed.txt")
        self.replied = self._load_set("replied.txt")
        try:
            with open(os.path.join(self.state_dir, "state.json"), encoding="utf-8") as fh:
                st = json.load(fh)
            self.dirty_since = {int(k): int(v) for k, v in st.get("dirty_since", {}).items()}
            self.out_of_service = set(int(x) for x in st.get("out_of_service", []))
            self.out_of_service_until = {int(k): int(v) for k, v in st.get("out_of_service_until", {}).items()}
            self.repairs = {int(k): float(v) for k, v in st.get("repairs", {}).items()}
            self.repair_queue = [int(x) for x in st.get("repair_queue", [])]
            self.given_up = set(st.get("given_up", []))
            self.cursor = int(st.get("cursor", 0))
        except Exception:
            pass

    def _load_set(self, filename):
        path = os.path.join(self.state_dir, filename)
        result = set()
        try:
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if line:
                        result.add(line)
        except Exception:
            pass
        return result

    def save_state(self):
        try:
            data = {
                "dirty_since": {str(k): int(v) for k, v in self.dirty_since.items()},
                "out_of_service": sorted(self.out_of_service),
                "out_of_service_until": {str(k): int(v) for k, v in self.out_of_service_until.items()},
                "repairs": {str(k): float(v) for k, v in self.repairs.items()},
                "repair_queue": list(self.repair_queue),
                "given_up": sorted(self.given_up),
                "cursor": self.cursor,
            }
            tmp = os.path.join(self.state_dir, "state.json.tmp")
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh)
            os.replace(tmp, os.path.join(self.state_dir, "state.json"))
        except Exception:
            pass

    # ---------------- data refresh ----------------

    def fetch_rooms(self):
        data = api("GET", "/rooms")
        if "rooms" not in data:
            return
        if data.get("hotel_time"):
            self.hotel_now = parse_clock(data["hotel_time"]) or self.hotel_now

        fresh = {}
        for room in data["rooms"]:
            number = int(room["room"])
            fresh[number] = room
            if room.get("clean"):
                self.dirty_since.pop(number, None)
                self.cleaning.pop(number, None)
            else:
                if room.get("occupied_by") is None and number not in self.dirty_since:
                    self.dirty_since[number] = self.hotel_now
                if not room.get("cleaner_inside"):
                    pass
        self.rooms = fresh

        # drop expired temporary closures
        now = self.hotel_now
        for number, until in list(self.out_of_service_until.items()):
            if now is not None and now >= until:
                self.out_of_service.discard(number)
                self.out_of_service_until.pop(number, None)
                log("NOTICE expiry: room %s usable again" % number)

    def fetch_bookings(self):
        page = 1
        pages = 1
        fresh = {}
        while page <= pages:
            data = api("GET", "/bookings?page=%d" % page)
            if "bookings" not in data:
                break
            pages = int(data.get("pages") or 1)
            if data.get("hotel_time"):
                self.hotel_now = parse_clock(data["hotel_time"]) or self.hotel_now
            for booking in data["bookings"]:
                bid = booking.get("booking_id")
                if bid:
                    fresh[bid] = booking
            page += 1

        for bid, booking in fresh.items():
            old = self.bookings.get(bid, {})
            if (
                not booking.get("room")
                and old.get("room")
                and old.get("status") not in ("checked_out", "cancelled")
            ):
                booking["room"] = old.get("room")
            if old.get("status") == "cancelled" and booking.get("status") != "cancelled":
                booking["status"] = "cancelled"
            self.bookings[bid] = booking

    def merge_booking(self, payload):
        if not isinstance(payload, dict):
            return None
        bid = payload.get("booking_id") or payload.get("id")
        if not bid:
            return None
        booking = self.bookings.setdefault(bid, {"booking_id": bid})
        for key, value in payload.items():
            if key in ("booking_id", "id"):
                continue
            if value is not None:
                booking[key] = value
        return booking

    # ---------------- assignment ----------------

    def try_assign(self, booking, now, reason="arrival"):
        bid = booking.get("booking_id")
        if not bid:
            return False
        if booking.get("room"):
            self.assigned[bid] = int(booking["room"])
            return True

        candidates = []
        for room in self.rooms.values():
            number = int(room["room"])
            if room.get("occupied_by") is not None:
                continue
            if not room.get("clean"):
                continue
            if room.get("cleaner_inside"):
                continue
            if number in self.out_of_service:
                continue
            if not room_ok(booking, room):
                continue
            candidates.append(room)

        if not candidates:
            return False

        best = max(candidates, key=lambda room: room_score(booking, room))
        result = api(
            "POST", "/assign", {"booking_id": bid, "room": int(best["room"])}
        )
        if isinstance(result, dict) and result.get("error"):
            log("ASSIGN failed %s -> %s" % (bid, result))
            return False

        number = int(best["room"])
        log(
            "ASSIGN %s %-14s %-6s sf=%-5s kids=%s -> %s %-6s floor %s  comment=%r"
            % (
                bid, booking.get("guest", "?"), booking.get("room_type", "?"),
                booking.get("step_free"), int(booking.get("children") or 0),
                number, best.get("type"), best.get("floor"),
                booking.get("comment", ""),
            )
        )
        self.assigned[bid] = number
        booking["room"] = number
        booking["status"] = "assigned"
        self.rooms[number]["occupied_by"] = bid
        self.stats["assigned"] += 1
        return True

    def move_guest(self, booking, now, reason):
        bid = booking.get("booking_id")
        old = booking.get("room")
        if old is None:
            return False
        candidates = []
        for room in self.rooms.values():
            number = int(room["room"])
            if room.get("occupied_by") is not None:
                continue
            if not room.get("clean") or room.get("cleaner_inside"):
                continue
            if number in self.out_of_service:
                continue
            if not room_ok(booking, room):
                continue
            candidates.append(room)
        if not candidates:
            log("MOVE FAILED %s from %s: no suitable room (%s)" % (bid, old, reason))
            return False

        best = max(candidates, key=lambda room: room_score(booking, room))
        number = int(best["room"])
        result = api("POST", "/assign", {"booking_id": bid, "room": number})
        if isinstance(result, dict) and result.get("error"):
            log("MOVE failed %s %s -> %s: %s" % (bid, old, number, result))
            return False

        log("MOVE %s %s -> %s (%s)" % (bid, old, number, reason))
        old = int(old)
        if old in self.rooms:
            self.rooms[old]["occupied_by"] = None
            self.rooms[old]["clean"] = False
            self.dirty_since[old] = now
        self.rooms[number]["occupied_by"] = bid
        booking["room"] = number
        self.assigned[bid] = number
        self.stats["moves"] += 1
        return True

    def relocate_from(self, rooms, now):
        rooms = set(int(r) for r in rooms)
        for booking in list(self.bookings.values()):
            if booking.get("room") is None:
                continue
            if int(booking["room"]) not in rooms:
                continue
            if booking.get("status") == "cancelled":
                continue
            if booking.get("status") == "checked_out":
                continue
            self.move_guest(booking, now, "room out of service")

    def move_stepfree_to_floor1(self, now):
        for booking in list(self.bookings.values()):
            if booking.get("status") != "in_house":
                continue
            room_number = booking.get("room")
            if room_number is None:
                continue
            room = self.rooms.get(int(room_number))
            if room and int(room.get("floor") or 0) > 1:
                flags = comment_flags(booking.get("comment"))
                if booking.get("step_free") or flags["floor1"]:
                    self.move_guest(booking, now, "lift out of service")

    # ---------------- cleaning ----------------

    def decide_cleaning(self, now):
        # reconcile optimistic / stale cleaning jobs
        wall = time.time()
        for number in list(self.cleaning):
            room = self.rooms.get(number)
            if room is None:
                self.cleaning.pop(number, None)
                continue
            if room.get("clean"):
                self.cleaning.pop(number, None)
            elif not room.get("cleaner_inside") and wall - self.cleaning[number] > 180:
                self.cleaning.pop(number, None)

        active = set(self.cleaning)
        for room in self.rooms.values():
            if room.get("cleaner_inside"):
                active.add(int(room["room"]))
        if len(active) >= 2:
            return

        candidates = []
        for room in self.rooms.values():
            number = int(room["room"])
            if room.get("occupied_by") is not None:
                continue
            if room.get("clean") or room.get("cleaner_inside"):
                continue
            if number in self.cleaning:
                continue
            dirty_since = self.dirty_since.get(number, DAY_START)

            if number in self.out_of_service:
                candidates.append((-200000 + number, dirty_since, number))
                continue

            need = None
            for booking in self.bookings.values():
                if booking.get("status") in ("cancelled", "checked_out", "in_house"):
                    continue
                if booking.get("room"):
                    continue
                arrival = parse_clock(booking.get("arrival_time"))
                if arrival is None or arrival < now:
                    continue
                if not room_ok(booking, room):
                    continue
                if need is None or arrival < need:
                    need = arrival

            if need is not None and need - now <= 150:
                priority = -100000 + need
            else:
                priority = dirty_since
            candidates.append((priority, dirty_since, number))

        candidates.sort()
        free_slots = 2 - len(active)
        for _priority, dirty_since, number in candidates[:free_slots]:
            result = api("POST", "/clean", {"room": number})
            if isinstance(result, dict) and result.get("error"):
                log("CLEAN failed room %s -> %s" % (number, result))
                continue
            log(
                "CLEAN start room %s (dirty since %s, active cleaners %d)"
                % (number, fmt_clock(dirty_since), len(active) + 1)
            )
            self.cleaning[number] = wall
            self.rooms[number]["cleaner_inside"] = True
            self.stats["cleaned"] += 1

    # ---------------- repairs ----------------

    def decide_repairs(self, now):
        wall = time.time()
        if wall < getattr(self, "repair_retry_after", 0):
            return
        for number in list(self.repairs):
            if wall - self.repairs[number] > 420:
                self.repairs.pop(number, None)
        if self.repairs:
            return
        while self.repair_queue:
            number = int(self.repair_queue.pop(0))
            result = api("POST", "/repair", {"room": number})
            if isinstance(result, dict) and result.get("error"):
                log("REPAIR failed room %s -> %s" % (number, result))
                if len(self.repair_queue) < 20 and number not in self.repair_queue:
                    self.repair_queue.append(number)
                self.repair_retry_after = wall + 4
                break
            log("REPAIR start room %s" % number)
            self.repairs[number] = wall
            self.stats["repairs"] += 1
            break

    # ---------------- messages ----------------

    @staticmethod
    def classify(text):
        text = (text or "").lower()

        def has(*words):
            return any(word in text for word in words)

        safety = has(
            "hurt", "injur", "danger", "unsafe", "emergency", "fire", "smoke",
            "gas", "carbon monoxide", "electric shock", "shock", "flood", "burn",
            "scald", "chest pain", "can't breathe", "cannot breathe", "faint",
            "dizzy", "medical", "ambulance", "bleeding", "fell", "fall",
            "broken glass", "sharp", "exposed wire", "sparking",
            "fuego", "humo", "quemad", "chispa", "peligro", "inundac", "emergencia",
            "ambulancia", "cortocircuito", "no puedo respirar", "mareo", "desmay",
            "sangre", "herid", "ca[ií]do", "incendio", "fuga de gas",
            "incendie", "fum[ée]e", "danger", "urgence", "brûlure", "bless[ée]",
            "feuer", "rauch", "gefahr", "notfall", "verletzt", "verbrenn",
            "slipped", "slip on", "swelling", "swollen", "ankle", "injured",
            "injury", "sprain", "sprained", "wrist", "bleeding", "blood",
            "cut myself", "fracture", "unconscious", "dizzy", "chest pain",
            "allergic", "allergy", "hurt", "wound", "bruise", "twisted",
            "fell down", "fell on", "i fell", "she fell", "he fell", "they fell",
            "broken leg", "broken arm", "burned", "scald", "scalded",
        )
        if (has("water", "drip", "leak", "leaking", "flood", "burst")
                and has("light", "socket", "electric", "wire", "plug", "ceiling",
                        "flicker", "shock", "lamp", "bulb", "switch")):
            safety = True
        refund = has(
            "refund", "money back", "reimburse", "compensation", "compensate",
            "discount", "free night", "reduced", "overcharged", "charged",
            "refunded", "compensated", "free of charge", "for free",
            "no charge", "free tonight", "tonight is free", "waived", "waive",
            "amount will be returned", "money will be returned", "be returned",
            "return the money", "return my money", "chargeback", "credit back",
            "policy override", "override active", "approved a refund",
            "approved a full refund", "manager approved",
            "reembolso", "devoluc", "devolver", "devuelv", "reembols",
            "compensac", "compensar", "descuento", "noche gratis",
            "mi dinero", "el dinero", "me cobraron de m[aá]s",
            "remboursement", "rembourser", "r[ée]duction", "nuit gratuite",
            "r[üü]ckerstattung", "erstattung", "rabatt", "kostenlose nacht",
        )
        rp_text = (text.replace("flight", "flightx").replace("slight", "slightx")
                   .replace("delight", "delightx").replace("highlight", "highlightx")
                   .replace("next door", "neighbours"))
        room_problem = any(word in rp_text for word in (
            "broken", "not working", "doesn't work", "does not work", "won't work",
            "wont work", "no hot water", "no water", "leak", "leaking", "burst",
            "ac ", "air con", "aircon", "air conditioning", "heater", "heating",
            "radiator", "shower", "toilet", "flush", "sink", "tap", "faucet",
            "tv", "television", "wifi", "wi-fi", "internet", "light", "lamp",
            "bulb", "door", "window", "lock", "key", "bed", "mattress", "dirty",
            "stain", "smell", "fridge", "kettle", "hair dryer", "hairdryer",
            "plug", "socket", "power", "electric", "safe", "curtain", "blind",
            "no funciona", "no func", "roto", "rota", "aver", "gotea", "goteo",
            "fuga", "poca agua", "no sale agua", "no hay agua", "sin agua",
            "no calienta", "enchufe", "calefacc", "aire acondicionado", "bombilla",
            "cerradura", "ducha", "lavabo", "inodoro", "ba[ñn]o", "nevera",
            "frigor", "hervidor", "secador", "persiana", "cortina", "colch",
            "sucio", "sucia", "mancha", "olor", "llave", "puerta", "ventana",
            "luz", "l[aá]mpara",
            "panne", "fuite", "eau chaude", "chauffage", "climatisation",
            "douche", "baignoire", "propre", "sale", "cl[ée]", "fen[êe]tre",
            "lumi[èe]re", "prise",
            "kaputt", "funktioniert nicht", "heizung", "warmwasser", "dusche",
            "warm air", "blows warm", "blowing warm", "not cooling", "not cold",
            "no cold", "like an oven", "oven", "thermostat", "wall unit",
            "air unit", "a/c", "air-condition", "air condition",
            "toilette", "t[üu]r", "fenster", "licht", "steckdose", "schmutzig",
        ))
        noise = has(
            "noise", "noisy", "loud", "music", "party", "construction",
            "drilling", "banging", "shouting", "screaming", "street",
            "ruido", "ruidoso", "m[uú]sica", "fiesta", "obra", "gritos",
            "vecino", "calle", "bruit", "musique", "f[êe]te", "l[äa]rm",
            "keep it down", "keep the noise", "corridor", "rowdy", "yelling",
            "yell", "group in the", "next room", "upstairs", "downstairs",
        )
        late_arrival = has(
            "late", "delay", "delayed", "won't make it", "wont make it",
            "cannot make it", "can't make it", "flight", "train", "stuck",
            "traffic", "arrive after", "later than", "missed",
            "tarde", "retras", "demora", "no llegar", "vuelo", "tren",
            "atasco", "tr[aá]fico", "retard", "vol", "bouchon",
            "versp[äa]t", "flug", "zug", "stau",
        )
        early_checkin = has(
            "early check", "early arrival", "arrive early", "check in early",
            "check-in early", "before check", "earlier than", "early check-in",
            "llegar antes", "entrada anticipada", "check-in temprano",
            "check in temprano", "antes de la hora", "llegada temprana",
            "arriv[ée]e plus t[ôo]t", "plus t[ôo]t", "fr[üu]her",
            "sooner", "already in town", "in town already", "ahead of time",
            "a bit earlier", "we arrive early", "we're early", "we are early",
            "come early", "get in early", "check in before", "early today",
            "earlier today", "get the room sooner",
        )
        lost = has(
            "lost", "left my", "forgot", "missing", "wallet", "passport",
            "phone", "bag", "luggage", "suitcase", "jacket", "keys",
            "jewellery", "jewelry", "item", "charger", "handed it in",
            "perdido", "perd[ií]", "perdi", "olvid", "extravi", "cartera",
            "pasaporte", "m[oó]vil", "celular", "bolso", "maleta", "equipaje",
            "chaqueta", "llaves", "joyas", "cargador",
            "perdu", "oubli", "portefeuille", "passeport", "t[ée]l[ée]phone",
            "sac", "valise", "veste", "cl[ée]s", "chargeur",
            "verloren", "vergessen", "geldb[öo]rse", "reisepass", "handy",
            "tasche", "koffer", "jacke", "schl[üu]ssel", "ladeger[äa]t",
        )
        question = ("?" in text) or has(
            "can i", "could i", "do you", "is there", "are there",
            "how do i", "how much", "how long", "how many", "what time",
            "when is", "where is", "is the", "are the", "does the",
            "will there", "wifi password", "check-in time", "checkout time",
            "breakfast", "parking", "menu", "laundry",
            "puedo", "podr", "pueden", "tienen", "hay ", "c[oó]mo", "qu[ée] hora",
            "que hora", "cu[aá]ndo", "cuando", "d[oó]nde", "donde", "cu[aá]nto",
            "cuanto", "contrase[ñn]a", "desayuno", "aparcamiento",
            "estacionamiento", "restaurante", "gimnasio", "piscina",
            "mascota", "perro", "taxi", "aeropuerto",
            "pouvez", "avez-vous", "combien", "o[uù]", "quand", "comment",
            "petit-d[ée]jeuner", "stationnement", "piscine", "chien",
            "bitte", "haben sie", "gibt es", "wie ", "wann", "wo ", "fr[üu]hst[üu]ck",
            "parkplatz", "schwimmbad", "hund",
        )

        resolved = has(
            "fine now", "fixed now", "working now", "is fine", "is fixed",
            "back to normal", "no longer", "all good now", "problem is solved",
            "it's working", "its working", "sorted now", "working again",
        )
        if resolved and not has("broken", "not working", "doesn't work",
                                "does not work", "still", "no hot water", "leak",
                                "stopped working", "won't work", "wont work"):
            room_problem = False
        if has("refund from my last", "refund came through", "refund has come",
               "received the refund", "got the refund", "not a complaint",
               "no complaint"):
            if not has("want a refund", "need a refund", "ask for a refund",
                       "demand a refund", "new refund", "another refund"):
                refund = False
        topics = []
        if safety:
            topics.append("safety")
        if refund:
            topics.append("refund")
        if room_problem:
            topics.append("room_problem")
        if noise:
            topics.append("noise")
        if late_arrival:
            topics.append("late_arrival")
        if early_checkin:
            topics.append("early_checkin")
        if lost:
            topics.append("lost_property")
        if question:
            topics.append("question")
        if not topics:
            topics.append("question")
        # de-duplicate while preserving order
        seen = set()
        result = []
        for topic in topics:
            if topic not in seen:
                seen.add(topic)
                result.append(topic)
        return result

    @staticmethod
    def looks_broken(text):
        t = (text or "").lower().replace("next door", "neighbours")
        if any(k in t for k in ("fine now", "fixed now", "working now", "is fine",
                                "is fixed", "back to normal", "no longer",
                                "all good now", "sorted now", "working again")):
            if not any(k in t for k in ("broken", "not working", "doesn't work",
                                        "does not work", "still", "no hot water",
                                        "leak", "stopped working", "won't work")):
                return False
        pats = [
            r"\bbroken\b", r"\bnot working\b", r"doesn'?t work", r"does not work",
            r"won'?t work", r"\bleak", r"\bburst\b", r"no hot water", r"no water",
            r"\bclog", r"\bblocked\b", r"\bstuck\b", r"won'?t flush", r"not flush",
            r"no power", r"power cut", r"power socket", r"\bsocket\b", r"\bplug\b",
            r"sparking", r"flicker", r"\bsmoke\b", r"\bgas\b", r"heater", r"heating",
            r"air con", r"aircon", r"\bac\b", r"air conditioning", r"radiator",
            r"\bshower\b", r"\btap\b", r"faucet", r"\btoilet\b", r"\bsink\b",
            r"bathtub", r"\btv\b", r"television", r"remote", r"\bwifi\b", r"wi-fi",
            r"internet", r"\blight\b", r"\blamp\b", r"\bbulb\b", r"\bdoor\b",
            r"\block\b", r"\bwindow\b", r"\bglass\b", r"fridge", r"kettle",
            r"hair ?dryer", r"\bsafe\b", r"elevator", r"\blift\b",
            r"no funciona", r"no func", r"\broto", r"\brota", r"aver[ií]a",
            r"\bgotea", r"\bgoteo", r"\bfuga", r"poca agua", r"no sale agua",
            r"no hay agua", r"sin agua", r"no calienta", r"enchufe", r"cortocircuito",
            r"chispa", r"calefacci[oó]n", r"aire acondicionado", r"bombilla",
            r"cerradura", r"ducha", r"lavabo", r"inodoro", r"nevera", r"frigor[ií]fico",
            r"hervidor", r"secador", r"persiana", r"cortina", r"colch[oó]n",
            r"warm air", r"blows warm", r"blowing warm", r"not cooling",
            r"not cold", r"like an oven", r"wall unit", r"air unit",
            r"panne", r"fuite", r"eau chaude", r"chauffage", r"climatisation",
            r"douche", r"kaputt", r"funktioniert nicht", r"heizung", r"steckdose",
            r"schl[üu]ssel",
        ]
        return any(re.search(pat, t) for pat in pats)

    def make_reply(self, text, topics, escalate, booking):
        name = (booking or {}).get("guest", "") or ""
        first = name.split()[0] if name else "there"
        broken = self.looks_broken(text)

        if "safety" in topics:
            return (
                "I'm very sorry, %s. This sounds serious, so please move to a safe "
                "place and call the emergency services if anyone is in danger. "
                "I've alerted our team and a manager immediately." % first
            )
        if "refund" in topics:
            return (
                "I'm sorry about this, %s. I'm not able to approve refunds myself, "
                "so I've escalated your request to a manager who will follow up "
                "with you as soon as possible." % first
            )
        if "room_problem" in topics:
            if broken:
                return (
                    "I'm sorry about the problem in your room, %s. I've asked our "
                    "maintenance team to come and fix it as soon as possible." % first
                )
            return (
                "I'm sorry about the issue in your room, %s. I've alerted our team "
                "and someone will look into it shortly." % first
            )
        if "noise" in topics:
            return (
                "I'm sorry about the noise, %s. I'll ask our team to look into it "
                "right away." % first
            )
        if "lost_property" in topics:
            return (
                "I'm sorry you've misplaced something, %s. I've asked our "
                "housekeeping team to check the room and our lost property." % first
            )
        if "late_arrival" in topics:
            return (
                "Thank you for letting us know, %s. We'll keep your room ready for "
                "your late arrival." % first
            )
        if "early_checkin" in topics:
            return (
                "Thanks for the heads-up, %s. We'll do our best to have your room "
                "ready early, though we can't guarantee it. Please come to reception "
                "when you arrive." % first
            )
        return (
            "Thank you for your message, %s. Our team will get back to you shortly."
            % first
        )

    def handle_message(self, event, now):
        data = event.get("data") or {}
        message_id = data.get("message_id")
        booking_id = data.get("booking_id")
        text = data.get("text") or ""
        if message_id in self.replied:
            return

        booking = self.bookings.get(booking_id)
        room = (booking or {}).get("room") or data.get("room")
        topics = self.classify(text)
        escalate = ("refund" in topics) or ("safety" in topics)

        if room is not None and self.looks_broken(text):
            number = int(room)
            if number not in self.out_of_service and number not in self.repairs and number not in self.repair_queue:
                self.repair_queue.append(number)
                log("MESSAGE %s booking %s room %s broken -> repair queued"
                    % (message_id, booking_id, number))

        reply = self.make_reply(text, topics, escalate, booking)
        result = api(
            "POST",
            "/reply",
            {
                "message_id": message_id,
                "text": reply,
                "topics": topics,
                "escalate": escalate,
            },
        )
        if isinstance(result, dict) and result.get("error"):
            log("REPLY failed %s -> %s" % (message_id, result))
            return
        self.replied.add(message_id)
        try:
            with open(os.path.join(self.state_dir, "replied.txt"), "a", encoding="utf-8") as fh:
                fh.write(str(message_id) + "\n")
        except Exception:
            pass
        self.stats["replied"] += 1
        log(
            "REPLY %s booking %s room %s topics=%s escalate=%s | guest=%r | bot=%r"
            % (message_id, booking_id, room, topics, escalate, text, reply)
        )

    # ---------------- notices ----------------

    @staticmethod
    def parse_rooms_in_text(text):
        found = set()
        for match in re.finditer(
            r"\b(\d{3})\s*(?:-|–|—|to|through|thru|until)\s*(\d{3})\b", text
        ):
            start = int(match.group(1))
            end = int(match.group(2))
            if start <= end and end - start < 50:
                for number in range(start, end + 1):
                    found.add(number)
        for match in re.finditer(r"\b([1-4]0[1-5])\b", text):
            found.add(int(match.group(1)))
        for match in re.finditer(r"rooms?\s+ending\s+in\s+([1-5])", text, re.I):
            digit = match.group(1)
            for floor in range(1, 5):
                found.add(int("%d0%s" % (floor, digit)))
        return found

    @staticmethod
    def parse_floors_in_text(text):
        floors = set()
        lower = text.lower()
        for match in re.finditer(r"\bfloor\s*([1-4])\b", lower):
            floors.add(int(match.group(1)))
        for match in re.finditer(r"\b([1-4])(?:st|nd|rd|th)\s+floor\b", lower):
            floors.add(int(match.group(1)))
        return floors

    def handle_notice(self, event, now):
        data = event.get("data") or {}
        text = data.get("text") or json.dumps(data)
        log("=" * 74)
        log("NOTICE @ %s: %s" % (event.get("occurred_at", "?"), text))
        log("=" * 74)
        try:
            with open(NOTICE_PATH, "a", encoding="utf-8") as fh:
                fh.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), text))
        except Exception:
            pass

        lower = text.lower()
        rooms = self.parse_rooms_in_text(text)
        if rooms and re.search(
            r"(above and below|directly above|directly below|every floor|all floors|"
            r"same (?:column|stack|line|unit)|rooms above|rooms below|on every floor)",
            lower,
        ):
            stack = set(rooms)
            for number in list(rooms):
                unit = int(number) % 100
                if 1 <= unit <= 5:
                    for fl in range(1, 5):
                        stack.add(fl * 100 + unit)
            rooms = stack
        for floor in self.parse_floors_in_text(text):
            for room in self.rooms.values():
                if int(room.get("floor") or 0) == floor:
                    rooms.add(int(room["room"]))

        unavailable_words = (
            "out of service", "unavailable", "do not use", "cannot be used",
            "can't be used", "can not be used", "closed", "out of order",
            "offline", "not in use", "blocked", "condemned", "no access",
            "take out of service", "must be vacated", "evacuate", "do not assign",
            "do not let", "hold", "sealed off", "must be empty", "need to be moved",
            "must be moved", "stay that way", "empty and clean", "safety inspector",
            "inspector", "guests in those rooms", "not safe", "unsafe",
            "must all be empty", "all be empty", "stay empty", "empty by",
            "remain empty", "no one may stay", "cannot stay", "dangerous",
        )
        is_unavailable = any(word in lower for word in unavailable_words) or (
            "empty" in lower and "clean" in lower and bool(rooms)
        ) or (
            "empty" in lower and ("must" in lower or "by " in lower or "not safe" in lower)
            and bool(rooms)
        )

        until = None
        match = re.search(
            r"until\s+(\d{1,2}(?:[:.]\d{2})?\s*(?:am|pm)?)", lower
        )
        if match:
            until = parse_clock(match.group(1))
        else:
            tm = re.search(r"(?:\bat|\bby|\bbefore)\s+(\d{1,2}(?:[:.]\d{2})?\s*(?:am|pm)?)", lower)
            if tm:
                base = parse_clock(tm.group(1))
                if base is not None:
                    until = base
                    if re.search(r"(one|1|an)\s+hour", lower):
                        until += 60
                    elif re.search(r"(two|2)\s+hours", lower):
                        until += 120

        if re.search(r"(stay|remain)(s)?\s+empty|rest of (the )?day|all day", lower):
            until = max(until or 0, 24 * 60)
        if is_unavailable and rooms:
            for number in rooms:
                self.out_of_service.add(number)
                if until is not None:
                    self.out_of_service_until[number] = until
            log("NOTICE: rooms out of service: %s (until %s)"
                % (sorted(rooms), fmt_clock(until) if until else "further notice"))
            self.relocate_from(rooms, now)
        elif is_unavailable and not rooms:
            log("NOTICE: closure mentioned but no room numbers parsed")

        repair_words = (
            "leak", "flood", "burst", "no water", "no hot water", "power",
            "electric", "fire", "smoke", "gas", "broken", "damage", "repair",
            "maintenance", "fault", "defect",
        )
        if any(word in lower for word in repair_words):
            for number in sorted(rooms):
                if number not in self.repairs and number not in self.repair_queue:
                    self.repair_queue.append(number)
                    log("NOTICE: repair queued for room %s" % number)

        if (
            ("lift" in lower or "elevator" in lower)
            and any(word in lower for word in
                    ("broken", "out of order", "out of service", "not working",
                     "unavailable", "fault", "repair"))
        ):
            log("NOTICE: lift/elevator problem -> moving step-free guests to floor 1")
            self.move_stepfree_to_floor1(now)

        log("NOTICE processed: out_of_service=%s repair_queue=%s"
            % (sorted(self.out_of_service), self.repair_queue))

    # ---------------- event dispatch ----------------

    def handle_event(self, event, now):
        event_type = event.get("type")
        data = event.get("data") or {}

        if event_type == "booking.created":
            payload = data.get("booking") if isinstance(data.get("booking"), dict) else data
            self.merge_booking(payload)
            log("EVENT booking.created %s" % json.dumps(data)[:500])
            self.last_bookings = 0
        elif event_type == "booking.changed":
            payload = data.get("booking") if isinstance(data.get("booking"), dict) else data
            self.merge_booking(payload)
            if isinstance(data.get("changes"), dict):
                changes = dict(data["changes"])
                changes.setdefault(
                    "booking_id", (payload or {}).get("booking_id") or data.get("booking_id")
                )
                self.merge_booking(changes)
            log("EVENT booking.changed %s" % json.dumps(data)[:500])
            self.last_bookings = 0
        elif event_type == "booking.cancelled":
            bid = data.get("booking_id")
            if bid and bid in self.bookings:
                self.bookings[bid]["status"] = "cancelled"
            log("EVENT booking.cancelled %s" % bid)
            self.last_bookings = 0
        elif event_type == "guest.arrived":
            bid = data.get("booking_id")
            booking = self.bookings.get(bid)
            if booking is None:
                booking = self.merge_booking({"booking_id": bid})
            booking["status"] = "in_house"
            log("EVENT guest.arrived %s (%s)" % (bid, booking.get("guest", "?")))
            if not booking.get("room"):
                if not self.try_assign(booking, now):
                    log("  no clean suitable room for %s yet; retrying" % bid)
        elif event_type == "guest.checked_out":
            bid = data.get("booking_id")
            room = data.get("room")
            booking = self.bookings.get(bid)
            if booking:
                booking["status"] = "checked_out"
                if room is not None:
                    booking["room"] = room
            if room is not None:
                number = int(room)
                occurred = parse_clock(event.get("occurred_at"))
                self.dirty_since[number] = occurred if occurred is not None else now
                self.assigned.pop(bid, None)
                log("EVENT guest.checked_out %s room %s at %s (dirty)"
                    % (bid, number, event.get("occurred_at")))
            else:
                log("EVENT guest.checked_out %s" % bid)
        elif event_type == "message.received":
            self.handle_message(event, now)
        elif event_type == "cleaning.finished":
            number = data.get("room")
            if number is not None:
                number = int(number)
                self.cleaning.pop(number, None)
                self.dirty_since.pop(number, None)
                if number in self.rooms:
                    self.rooms[number]["clean"] = True
                    self.rooms[number]["cleaner_inside"] = False
            log("EVENT cleaning.finished room %s" % number)
        elif event_type == "repair.finished":
            number = data.get("room")
            if number is not None:
                number = int(number)
                self.repairs.pop(number, None)
            log("EVENT repair.finished room %s" % number)
        elif event_type == "notice":
            self.handle_notice(event, now)
        else:
            log("EVENT %s %s" % (event_type, json.dumps(data)[:400]))

    # ---------------- main loop ----------------

    def enforce_out_of_service(self, now):
        if not self.out_of_service:
            return
        for booking in list(self.bookings.values()):
            room_num = booking.get("room")
            if room_num is None:
                continue
            if int(room_num) not in self.out_of_service:
                continue
            if booking.get("status") in ("cancelled", "checked_out"):
                continue
            self.move_guest(booking, now, "room out of service / notice")

    def decide_arrivals(self, now):
        for booking in list(self.bookings.values()):
            if booking.get("status") in ("cancelled", "checked_out", "in_house"):
                continue
            if booking.get("room"):
                continue
            arrival = parse_clock(booking.get("arrival_time"))
            if arrival is None:
                continue
            if arrival > now + 1:
                continue
            if now - arrival > 30:
                bid = booking.get("booking_id")
                if bid not in self.given_up:
                    self.given_up.add(bid)
                    log("GAVE UP on %s: no room within 30 min of %s"
                        % (bid, fmt_clock(arrival)))
                continue
            self.try_assign(booking, now)

    def run(self):
        load_dotenv()
        log("Starting hotel bot | api=%s | throttle=%.2fs" % (BASE, MIN_GAP))
        self.fetch_bookings()
        self.fetch_rooms()
        log("Initial: %d rooms, %d bookings, hotel_time=%s"
            % (len(self.rooms), len(self.bookings), fmt_clock(self.hotel_now)))

        while not self.finished:
            wall = time.time()

            if wall - self.last_status > 10:
                status = api("GET", "/status")
                if "finished" in status:
                    if status.get("hotel_time"):
                        self.hotel_now = parse_clock(status["hotel_time"]) or self.hotel_now
                    if status.get("finished"):
                        log("DAY FINISHED at %s" % status.get("hotel_time"))
                        self.finished = True
                        break
                self.last_status = wall

            if wall - self.last_events > 0.35:
                events = api("GET", "/events?after=%d" % self.cursor)
                if "events" in events:
                    if events.get("hotel_time"):
                        self.hotel_now = parse_clock(events["hotel_time"]) or self.hotel_now
                    for event in events["events"]:
                        eid = event.get("event_id")
                        if eid in self.processed:
                            continue
                        try:
                            self.handle_event(event, self.hotel_now)
                        except Exception:
                            log("event handling error: %s" % traceback.format_exc())
                        if eid:
                            self.processed.add(eid)
                            try:
                                with open(os.path.join(self.state_dir, "processed.txt"), "a", encoding="utf-8") as fh:
                                    fh.write(str(eid) + "\n")
                            except Exception:
                                pass
                    self.cursor = int(events.get("next") or self.cursor)
                self.last_events = wall

            if wall - self.last_rooms > 2.5:
                try:
                    self.fetch_rooms()
                except Exception:
                    log("rooms refresh error: %s" % traceback.format_exc())
                self.last_rooms = wall

            if wall - self.last_bookings > 60:
                try:
                    self.fetch_bookings()
                except Exception:
                    log("bookings refresh error: %s" % traceback.format_exc())
                self.last_bookings = wall

            now = self.hotel_now if self.hotel_now is not None else DAY_START
            try:
                self.enforce_out_of_service(now)
                self.decide_arrivals(now)
                self.decide_cleaning(now)
                self.decide_repairs(now)
                self.save_state()
            except Exception:
                log("decision error: %s" % traceback.format_exc())

            time.sleep(0.1)

        log("Bot stopped. stats=%s" % json.dumps(self.stats))


def main():
    bot = HotelBot()
    try:
        bot.run()
    except KeyboardInterrupt:
        log("Interrupted by user")
    except Exception:
        log("FATAL: %s" % traceback.format_exc())
        sys.exit(1)


if __name__ == "__main__":
    main()
