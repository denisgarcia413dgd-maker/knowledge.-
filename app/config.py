import os

from dotenv import load_dotenv

load_dotenv()

OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
REALTIME_MODEL = os.environ.get("REALTIME_MODEL", "gpt-realtime")
REALTIME_VOICE = os.environ.get("REALTIME_VOICE", "alloy")
RESPONSES_MODEL = os.environ.get("RESPONSES_MODEL", "gpt-4.1-mini")

# Sample business used for the demo. Swap this out for your own business.
BUSINESS = {
    "id": "maple-barbershop",
    "name": "Maple & Co. Barbershop",
    "address": "42 Maple Street",
    "timezone": "America/New_York",
    "hours": {"open": "09:00", "close": "18:00"},
    "closed_weekdays": [6],  # Monday=0 ... Sunday=6
    "services": [
        {"id": "haircut", "name": "Haircut", "minutes": 30, "price": "$35"},
        {"id": "beard-trim", "name": "Beard trim", "minutes": 20, "price": "$20"},
        {"id": "haircut-beard", "name": "Haircut + beard", "minutes": 50, "price": "$50"},
    ],
    "staff": [
        {"id": "sam", "name": "Sam"},
        {"id": "priya", "name": "Priya"},
    ],
}
