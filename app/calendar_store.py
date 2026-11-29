import threading
import uuid
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

SLOT_STEP = timedelta(minutes=30)
BOOKING_WINDOW_DAYS = 60


class BookingError(Exception):
    """A user-facing problem with a scheduling request."""


class CalendarStore:
    """In-memory calendar. Replace with a database for production."""

    def __init__(self, business: dict):
        self.business = business
        self.tz = ZoneInfo(business["timezone"])
        self.services = {s["id"]: s for s in business["services"]}
        self.staff = {s["id"]: s for s in business["staff"]}
        self.lock = threading.RLock()

        self.bookings: list[dict] = []          # confirmed bookings
        self.drafts: dict[str, dict] = {}       # session_id -> held booking awaiting confirmation
        self.last_search: dict[str, dict] = {}  # session_id -> last availability result
        self.response_ids: dict[str, str] = {}  # session_id -> last Responses API id

        self._seed_demo_calendar()

    # ---------- time helpers ----------

    def now(self) -> datetime:
        return datetime.now(self.tz)

    def today(self) -> date:
        return self.now().date()

    def _is_open_day(self, day: date) -> bool:
        return day.weekday() not in self.business["closed_weekdays"]

    def _open_close(self, day: date) -> tuple[datetime, datetime]:
        oh, om = map(int, self.business["hours"]["open"].split(":"))
        ch, cm = map(int, self.business["hours"]["close"].split(":"))
        return (
            datetime.combine(day, time(oh, om), tzinfo=self.tz),
            datetime.combine(day, time(ch, cm), tzinfo=self.tz),
        )

    def _parse_day(self, value: str) -> date:
        try:
            day = date.fromisoformat(value)
        except (TypeError, ValueError):
            raise BookingError(f"Invalid date '{value}'. Use YYYY-MM-DD.")
        today = self.today()
        if day < today:
            raise BookingError("That date has already passed.")
        if day > today + timedelta(days=BOOKING_WINDOW_DAYS):
            raise BookingError(f"Bookings open up to {BOOKING_WINDOW_DAYS} days ahead.")
        return day

    # ---------- lookups ----------

    def _get_service(self, service_id: str) -> dict:
        if service_id not in self.services:
            raise BookingError(f"Unknown service '{service_id}'.")
        return self.services[service_id]

    def _get_staff(self, staff_id: str) -> dict:
        if staff_id not in self.staff:
            raise BookingError(f"Unknown staff member '{staff_id}'.")
        return self.staff[staff_id]

    def _overlaps(self, staff_id: str, start: datetime, end: datetime) -> bool:
        return any(
            b["staff_id"] == staff_id and b["start"] < end and start < b["end"]
            for b in self.bookings
        )

    def service_list(self) -> list[dict]:
        return list(self.services.values())

    # ---------- availability ----------

    def availability(self, service_id: str, day_str: str, staff_id: str | None = None) -> dict:
        with self.lock:
            service = self._get_service(service_id)
            day = self._parse_day(day_str)
            if staff_id:
                self._get_staff(staff_id)

            base = {
                "service_id": service_id,
                "service_name": service["name"],
                "date": day.isoformat(),
                "open": True,
                "slots": [],
            }
            if not self._is_open_day(day):
                base.update(open=False, note="Closed that day.")
                return base

            open_dt, close_dt = self._open_close(day)
            duration = timedelta(minutes=service["minutes"])
            now = self.now()
            staff_ids = [staff_id] if staff_id else list(self.staff)

            t = open_dt
            while t + duration <= close_dt:
                if t > now:
                    for sid in staff_ids:
                        if not self._overlaps(sid, t, t + duration):
                            base["slots"].append({
                                "time": t.strftime("%H:%M"),
                                "staff_id": sid,
                                "staff_name": self.staff[sid]["name"],
                            })
                t += SLOT_STEP
            return base

    # ---------- holds and confirmation ----------

    def _make_booking(self, service_id, staff_id, start, customer_name, customer_phone, status, source) -> dict:
        minutes = self.services[service_id]["minutes"]
        return {
            "id": f"BK-{uuid.uuid4().hex[:6].upper()}",
            "service_id": service_id,
            "staff_id": staff_id,
            "start": start,
            "end": start + timedelta(minutes=minutes),
            "customer_name": customer_name,
            "customer_phone": customer_phone,
            "status": status,  # "held" or "confirmed"
            "source": source,  # "demo", "voice", or "ui"
        }

    def prepare_booking(self, session_id, service_id, day_str, time_str,
                        staff_id, customer_name, customer_phone) -> dict:
        """Hold a slot for this session. Does NOT save. Replaces any previous hold."""
        with self.lock:
            service = self._get_service(service_id)
            day = self._parse_day(day_str)
            if not self._is_open_day(day):
                raise BookingError("We're closed that day.")

            try:
                hh, mm = map(int, time_str.split(":"))
                start = datetime.combine(day, time(hh, mm), tzinfo=self.tz)
            except (ValueError, AttributeError):
                raise BookingError("Invalid time. Use HH:MM in 24-hour format.")

            end = start + timedelta(minutes=service["minutes"])
            open_dt, close_dt = self._open_close(day)
            if start < open_dt or end > close_dt:
                raise BookingError("That appointment falls outside business hours.")
            if start <= self.now():
                raise BookingError("That time has already passed.")

            name = (customer_name or "").strip()
            if not name:
                raise BookingError("A customer name is required before holding a time.")

            if staff_id:
                self._get_staff(staff_id)
                candidates = [staff_id]
            else:
                candidates = list(self.staff)
            chosen = next((s for s in candidates if not self._overlaps(s, start, end)), None)
            if not chosen:
                raise BookingError("That time is no longer available.")

            draft = self._make_booking(service_id, chosen, start, name,
                                       (customer_phone or "").strip() or None,
                                       status="held", source="voice")
            self.drafts[session_id] = draft
            return self._serialize(draft)

    def confirm_draft(self, session_id: str) -> dict:
        with self.lock:
            draft = self.drafts.get(session_id)
            if not draft:
                raise BookingError("There is no held booking to confirm.")
            if draft["start"] <= self.now():
                del self.drafts[session_id]
                raise BookingError("That time has already passed. Please pick another.")
            if self._overlaps(draft["staff_id"], draft["start"], draft["end"]):
                del self.drafts[session_id]
                raise BookingError("Sorry, that slot was just taken. Please choose another time.")

            booking = {**draft, "status": "confirmed", "source": "voice"}
            self.bookings.append(booking)
            del self.drafts[session_id]
            return self._serialize(booking)

    def discard_draft(self, session_id: str) -> None:
        with self.lock:
            self.drafts.pop(session_id, None)

    # ---------- views ----------

    def _serialize(self, b: dict) -> dict:
        svc = self.services[b["service_id"]]
        return {
            "id": b["id"],
            "status": b["status"],
            "source": b.get("source"),
            "service_id": b["service_id"],
            "service": svc["name"],
            "price": svc["price"],
            "minutes": svc["minutes"],
            "staff_id": b["staff_id"],
            "staff": self.staff[b["staff_id"]]["name"],
            "date": b["start"].strftime("%Y-%m-%d"),
            "day_label": b["start"].strftime("%a %b %d"),
            "time": b["start"].strftime("%H:%M"),
            "customer_name": b["customer_name"],
            "customer_phone": b["customer_phone"],
        }

    def state(self, session_id: str) -> dict:
        with self.lock:
            draft = self.drafts.get(session_id)
            confirmed = sorted(
                (b for b in self.bookings if b["status"] == "confirmed"),
                key=lambda b: b["start"],
            )
            return {
                "today": self.today().isoformat(),
                "last_search": self.last_search.get(session_id),
                "draft": self._serialize(draft) if draft else None,
                "bookings": [self._serialize(b) for b in confirmed],
            }

    # ---------- demo data ----------

    def _seed_demo_calendar(self) -> None:
        today = self.today()
        seeds = [
            (0, "10:00", "sam", "haircut", "Jordan Lee"),
            (0, "13:30", "priya", "haircut-beard", "Chris Park"),
            (1, "11:00", "sam", "beard-trim", "Alex Morgan"),
            (1, "15:00", "priya", "haircut", "Taylor Brooks"),
            (2, "09:30", "sam", "haircut", "Morgan Reed"),
            (3, "16:00", "sam", "haircut-beard", "Dana Kim"),
        ]
        for offset, hhmm, staff_id, service_id, name in seeds:
            day = today + timedelta(days=offset)
            if not self._is_open_day(day):
                continue
            hh, mm = map(int, hhmm.split(":"))
            start = datetime.combine(day, time(hh, mm), tzinfo=self.tz)
            b = self._make_booking(service_id, staff_id, start, name, None,
                                   status="confirmed", source="demo")
            self.bookings.append(b)
