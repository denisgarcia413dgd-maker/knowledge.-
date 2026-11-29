import logging
from pathlib import Path

import httpx
from fastapi import FastAPI, Header, HTTPException
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .agent import run_front_desk
from .calendar_store import CalendarStore, BookingError
from .config import BUSINESS, OPENAI_API_KEY, REALTIME_MODEL, REALTIME_VOICE

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("front_desk")

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

app = FastAPI(title="Front Desk")
store = CalendarStore(BUSINESS)


class FrontDeskIn(BaseModel):
    request: str = Field(min_length=1, max_length=2000)


def realtime_instructions() -> str:
    today = store.today().strftime("%A, %B %d, %Y")
    name = BUSINESS["name"]
    return f"""You are the voice front desk for {name}. Today is {today}.
Keep the conversation natural and brief: one or two sentences at a time.

Before calling any tool, say a short filler such as "One moment while I check that."

To check times, hold a booking, or change any detail, call front_desk_request with a full summary of everything the customer has asked for so far, including any changes. Use the tool's reply to answer. Never invent availability.

Before booking, read back the service, date, time, staff member if chosen, and name, then ask the customer to say yes. Call confirm_pending_booking only after an explicit yes. If the customer changes anything after a hold, call front_desk_request again and read back the new details.

If the customer interrupts you, stop and listen, then follow their new request.

When the customer is finished, say goodbye and let them know they can end the call."""


REALTIME_TOOLS = [
    {
        "type": "function",
        "name": "front_desk_request",
        "description": (
            "Send the customer's scheduling request to the booking system: check availability, "
            "hold a booking, or change a preference. Include all details given so far."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "request": {"type": "string", "description": "A complete summary of the customer's request."},
            },
            "required": ["request"],
        },
    },
    {
        "type": "function",
        "name": "confirm_pending_booking",
        "description": (
            "Save the held booking. Call ONLY after the customer has explicitly said yes to the "
            "read-back of the service, date, time, staff member, and name."
        ),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
]


@app.get("/api/config")
def config():
    return {"business": BUSINESS, "today": store.today().isoformat(), "services": store.service_list()}


@app.post("/api/realtime/session")
async def realtime_session():
    """Mint a short-lived client secret so the browser can connect without the real API key."""
    if not OPENAI_API_KEY:
        raise HTTPException(500, "The server is missing OPENAI_API_KEY.")

    body = {
        "session": {
            "type": "realtime",
            "model": REALTIME_MODEL,
            "instructions": realtime_instructions(),
            "tools": REALTIME_TOOLS,
            "tool_choice": "auto",
            "audio": {
                "input": {
                    "transcription": {"model": "gpt-4o-transcribe"},
                    "turn_detection": {
                        "type": "server_vad",
                        "create_response": True,
                        "interrupt_response": True,  # lets the customer barge in
                    },
                },
                "output": {"voice": REALTIME_VOICE},
            },
        }
    }
    async with httpx.AsyncClient(timeout=15) as http:
        r = await http.post(
            "https://api.openai.com/v1/realtime/client_secrets",
            headers={"Authorization": f"Bearer {OPENAI_API_KEY}"},
            json=body,
        )
    if r.status_code >= 400:
        logger.error("Client secret request failed: %s %s", r.status_code, r.text[:300])
        raise HTTPException(502, f"Could not start the voice session ({r.status_code}).")

    data = r.json()
    secret = data.get("value") or (data.get("client_secret") or {}).get("value")
    if not secret:
        raise HTTPException(502, "The voice session returned no client secret.")
    return {"client_secret": secret, "expires_at": data.get("expires_at")}


@app.post("/api/front-desk")
def front_desk(body: FrontDeskIn, x_session_id: str = Header(..., min_length=8, max_length=64)):
    try:
        reply = run_front_desk(store, x_session_id, body.request)
    except BookingError as e:
        raise HTTPException(400, str(e))
    except Exception:
        logger.exception("Front desk agent failed")
        raise HTTPException(502, "The scheduling assistant is unavailable right now.")
    return {"reply": reply, "state": store.state(x_session_id)}


@app.get("/api/availability")
def availability(service_id: str, date: str, staff_id: str | None = None):
    try:
        return store.availability(service_id, date, staff_id or None)
    except BookingError as e:
        raise HTTPException(400, str(e))


@app.post("/api/bookings/confirm")
def confirm(x_session_id: str = Header(..., min_length=8, max_length=64)):
    try:
        booking = store.confirm_draft(x_session_id)
    except BookingError as e:
        raise HTTPException(409, str(e))
    return {"booking": booking, "state": store.state(x_session_id)}


@app.post("/api/bookings/discard")
def discard(x_session_id: str = Header(..., min_length=8, max_length=64)):
    store.discard_draft(x_session_id)
    return {"state": store.state(x_session_id)}


@app.get("/api/state")
def state(x_session_id: str = Header(..., min_length=8, max_length=64)):
    return store.state(x_session_id)


app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
