"""
Google Calendar Implementation.

Provides real integration with Google Calendar API.
"""

import datetime
import logging
import os
import os.path
import pickle

from google.auth.transport.requests import Request
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

from .providers import CalendarEvent, CalendarProvider


def _rfc3339_utc(value: datetime.datetime) -> str:
    """A ``timeMin``/``timeMax`` the Calendar API accepts.

    Appending ``Z`` to an AWARE value's ``isoformat()`` gives ``...+02:00Z``, which is
    not RFC 3339, and the request is rejected. Aware values are converted to UTC; a
    naive value keeps its old meaning (already UTC) and just gets the ``Z``.
    """
    if value.tzinfo is not None and value.utcoffset() is not None:
        return value.astimezone(datetime.timezone.utc).replace(tzinfo=None).isoformat() + "Z"
    return value.isoformat() + "Z"

logger = logging.getLogger(__name__)

# If modifying these scopes, delete the file token.pickle.
SCOPES = ["https://www.googleapis.com/auth/calendar"]

# The OAuth token file stores a google-auth Credentials object. A stock
# pickle.load() on this file is an RCE sink if another local user can write to
# it; restrict unpickling to the credential class plus plain data/datetime types.
_SAFE_TOKEN_GLOBALS: frozenset[tuple[str, str]] = frozenset(
    {
        ("google.oauth2.credentials", "Credentials"),
        ("builtins", "dict"),
        ("builtins", "list"),
        ("builtins", "tuple"),
        ("builtins", "set"),
        ("builtins", "frozenset"),
        ("builtins", "str"),
        ("builtins", "bytes"),
        ("builtins", "int"),
        ("builtins", "float"),
        ("builtins", "bool"),
        ("builtins", "NoneType"),
        ("datetime", "datetime"),
        ("datetime", "date"),
        ("datetime", "time"),
        ("datetime", "timezone"),
        ("datetime", "timedelta"),
    }
)


class _RestrictedTokenUnpickler(pickle.Unpickler):
    """Unpickler restricted to the OAuth credential class and plain data types."""

    def find_class(self, module: str, name: str):  # noqa: ANN206
        if (module, name) in _SAFE_TOKEN_GLOBALS:
            return super().find_class(module, name)
        raise pickle.UnpicklingError(
            f"Refusing to unpickle disallowed global: {module}.{name}"
        )


class GoogleCalendar(CalendarProvider):
    """Google Calendar implementation."""

    def __init__(
        self,
        credentials_path: str = "credentials.json",
        token_path: str = "token.pickle",
    ):
        self.creds = None
        self.service = None
        self.credentials_path = credentials_path
        self.token_path = token_path
        self._authenticate()

    def _authenticate(self):
        """Authenticate with Google API."""
        if os.path.exists(self.token_path):
            try:
                with open(self.token_path, "rb") as token:
                    self.creds = _RestrictedTokenUnpickler(token).load()
            except (pickle.UnpicklingError, OSError, EOFError, AttributeError) as exc:
                # Tampered, corrupt, or incompatible token — discard and re-auth.
                logger.warning(
                    "Ignoring unreadable/untrusted OAuth token at %s: %s",
                    self.token_path,
                    exc,
                )
                self.creds = None

        # If there are no (valid) credentials available, let the user log in.
        if not self.creds or not self.creds.valid:
            if self.creds and self.creds.expired and self.creds.refresh_token:
                self.creds.refresh(Request())
            else:
                if not os.path.exists(self.credentials_path):
                    logger.warning("Credentials file not found. Running in mock mode.")
                    return

                flow = InstalledAppFlow.from_client_secrets_file(self.credentials_path, SCOPES)
                self.creds = flow.run_local_server(port=0)

            # Save the credentials for the next run (owner-only perms)
            with open(self.token_path, "wb") as token:
                pickle.dump(self.creds, token)
            try:
                os.chmod(self.token_path, 0o600)
            except OSError:
                pass

        if self.creds:
            self.service = build("calendar", "v3", credentials=self.creds)

    async def list_events(
        self, start: datetime.datetime, end: datetime.datetime
    ) -> list[CalendarEvent]:
        """List events from primary calendar."""
        if not self.service:
            logger.debug("[GoogleCalendar] Not authenticated, returning empty list.")
            return []

        events_result = (
            self.service.events()
            .list(
                calendarId="primary",
                timeMin=_rfc3339_utc(start),
                timeMax=_rfc3339_utc(end),
                singleEvents=True,
                orderBy="startTime",
            )
            .execute()
        )

        events = events_result.get("items", [])
        result = []

        for event in events:
            # Parse start/end (handling all-day events)
            start_dt = event["start"].get("dateTime", event["start"].get("date"))
            end_dt = event["end"].get("dateTime", event["end"].get("date"))

            # Simple ISO parsing (naive implementation for demo)
            # In production, use dateutil.parser

            result.append(
                CalendarEvent(
                    id=event["id"],
                    title=event.get("summary", "No Title"),
                    start=(
                        datetime.datetime.fromisoformat(start_dt.replace("Z", "+00:00"))
                        if "T" in start_dt
                        else datetime.datetime.strptime(start_dt, "%Y-%m-%d")
                    ),
                    end=(
                        datetime.datetime.fromisoformat(end_dt.replace("Z", "+00:00"))
                        if "T" in end_dt
                        else datetime.datetime.strptime(end_dt, "%Y-%m-%d")
                    ),
                    location=event.get("location"),
                    description=event.get("description"),
                )
            )

        return result

    async def create_event(self, event: CalendarEvent) -> str:
        """Create a new event."""
        if not self.service:
            return "auth-failed"

        event_body = {
            "summary": event.title,
            "location": event.location,
            "description": event.description,
            "start": {
                "dateTime": event.start.isoformat(),
                "timeZone": "UTC",
            },
            "end": {
                "dateTime": event.end.isoformat(),
                "timeZone": "UTC",
            },
            "attendees": [{"email": email} for email in (event.attendees or [])],
        }

        created_event = (
            self.service.events().insert(calendarId="primary", body=event_body).execute()
        )
        return created_event.get("id")
