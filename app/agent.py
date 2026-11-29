import json
import logging

from openai import OpenAI

from .calendar_store import BookingError, CalendarStore
from .config import OPENAI_API_KEY, RESPONSES_MODEL

logger = logging.getLogger("front_desk.agent")
MAX_TOOL_ROUNDS = 6

TOOLS = [
    {
        "type": "function",
        "name": "list_services",
        "description": "List the services offered, with durations and prices.",
        "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        "strict": True,
    },
    {
        "type": "function",
        "name": "check_availability",
        "description": "Return open start times for one service on one date. Pass staff_id as null to check every staff member.",
        "parameters": {
            "type": "object",
            "properties": {
                "service_id": {"type": "string"},
                "date": {"type": "string", "description": "YYYY-MM-DD"},
                "staff_id": {"type": ["string", "null"]},
            },
            "required": ["service_id", "date", "staff_id"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "type": "function",
        "name": "prepare_booking",
        "description": (
            "Hold a specific appointment until the customer confirms. This does NOT save the booking. "
            "Calling it again replaces the previous hold."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "service_id": {"type": "string"},
                "date": {"type": "string", "description": "YYYY-MM-DD"},
                "time": {"type": "string", "description": "24-hour HH:MM"},
                "staff_id": {"type": ["string", "null"]},
                "customer_name": {"type": "string"},
                "customer_phone": {"type": ["string", "null"]},
            },
            "required": ["service_id", "date", "time", "staff_id", "customer_name", "customer_phone"],
            "additionalProperties": False,
        },
        "strict": True,
    },
]


def _instructions(store: CalendarStore) -> str:
    b = store.business
    services = "; ".join(f"{s['name']} (id {s['id']}, {s['minutes']} min, {s['price']})" for s in b["services"])
    staff = ", ".join(f"{s['name']} (id {s['id']})" for s in b["staff"])
    today = store.today().strftime("%A, %B %d, %Y")
    return f"""You are the scheduling back end for the front desk of {b['name']} ({b['address']}).
Today is {today}. Time zone: {b['timezone']}.
Services: {services}.
Staff: {staff}.

Rules:
- Call check_availability before saying any time is open. Never invent times.
- Call prepare_booking only once you know the service, date, time, and the customer's name. It only HOLDS the slot.
- Never say a booking is saved or confirmed. Say it is on hold and waiting for the customer's confirmation.
- If the customer changes the service, date, time, or staff, check again and hold the new details.
- If a tool returns an error, explain it briefly and offer alternatives from check_availability.
- Your reply is read aloud on a voice call. Keep it to two or three short sentences, in plain text with no markdown or lists."""


def _dispatch(store: CalendarStore, session_id: str, name: str, raw_args: str) -> dict:
    try:
        args = json.loads(raw_args or "{}")
        if name == "list_services":
            return {"services": store.service_list()}
        if name == "check_availability":
            result = store.availability(args["service_id"], args["date"], args.get("staff_id") or None)
            store.last_search[session_id] = result
            return result
        if name == "prepare_booking":
            hold = store.prepare_booking(
                session_id,
                args["service_id"],
                args["date"],
                args["time"],
                args.get("staff_id") or None,
                args["customer_name"],
                args.get("customer_phone") or None,
            )
            return {"hold": hold}
        return {"error": f"Unknown tool '{name}'."}
    except BookingError as e:
        return {"error": str(e)}
    except (KeyError, TypeError, ValueError) as e:
        return {"error": f"Bad tool arguments: {e}"}


def _create(client: OpenAI, base: dict, **extra):
    return client.responses.create(**base, **{k: v for k, v in extra.items() if v is not None})


def run_front_desk(store: CalendarStore, session_id: str, request_text: str) -> str:
    """Run one turn of the scheduling agent and return a short reply for the voice model."""
    if not OPENAI_API_KEY:
        raise BookingError("The server is missing OPENAI_API_KEY.")

    client = OpenAI(api_key=OPENAI_API_KEY)
    base = {"model": RESPONSES_MODEL, "instructions": _instructions(store), "tools": TOOLS}

    response = _create(
        client, base,
        input=request_text,
        previous_response_id=store.response_ids.get(session_id),
    )

    for _ in range(MAX_TOOL_ROUNDS):
        calls = [item for item in response.output if item.type == "function_call"]
        if not calls:
            break
        outputs = [
            {
                "type": "function_call_output",
                "call_id": c.call_id,
                "output": json.dumps(_dispatch(store, session_id, c.name, c.arguments)),
            }
            for c in calls
        ]
        response = _create(client, base, input=outputs, previous_response_id=response.id)

    store.response_ids[session_id] = response.id
    text = (response.output_text or "").strip()
    if not text:
        logger.warning("Responses agent returned no text for session %s", session_id)
        return "Sorry, I couldn't finish that. Could you say it again?"
    return text
