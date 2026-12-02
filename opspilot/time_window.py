"""Deterministic Phase 1 time resolution."""

# Search the question for text that looks like a time.
import re

# Build a result object with named fields that the API can read.
from dataclasses import dataclass

# UTC is the shared time zone. A datetime is a point in time. A timedelta is a length of
# time.
from datetime import UTC, datetime, timedelta

# The API uses this type for a time that includes its time zone.
from pydantic import AwareDatetime


# Generate the constructor from the fields below. Freeze the values once the window is
# built.
@dataclass(frozen=True)
# Keep the chosen time and both comparison periods together.
class ResolvedWindow:
    anchor_at: datetime  # The instant the investigation is centered on.
    anchor_source: str  # How we chose that instant.
    # Start we wanted before allowing for delayed data.
    requested_start: datetime | None
    requested_end: datetime | None  # End we wanted before allowing for delayed data.
    incident_start: datetime  # Start of the period the worker will investigate.
    incident_end: datetime  # End the worker can actually query.
    baseline_start: datetime  # Start of the earlier period used for comparison.
    baseline_end: datetime  # Where the comparison ends and the incident begins.
    ingestion_lag_seconds: int  # How much time we allowed for data to arrive.


# Build this search pattern once. It recognizes times like 2026-11-30T10:30:00Z.
# Seconds and fractions of a second are optional. The final Z or offset gives the time
# zone.
ISO_TIME = re.compile(
    r"\b\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:\d\d)\b"
)
# Match phrases like “20 minutes ago”. Group 1 holds the number and group 2 holds the
# unit.
# The number can have one to four digits. re.I also accepts words like “HOURS”.
AGO = re.compile(
    r"\b(\d{1,4})\s+(minute|minutes|min|hour|hours|day|days)\s+ago\b", re.I
)


# Choose the time the user meant, then build the incident and baseline periods around
# it.
def resolve_window(
    question: str,  # The text the user entered in the chat box.
    received_at: datetime,  # When the API received this question.
    # Optional time sent separately by the time picker.
    explicit_at: AwareDatetime | None,
    *,  # Arguments after this must be passed by name.
    # By default, allow two minutes for data to arrive.
    ingestion_lag_seconds: int = 120,
) -> ResolvedWindow:  # The caller gets one object containing all the times.
    # Use UTC throughout so times from different zones can be compared on the same
    # clock.
    received_at = received_at.astimezone(UTC)
    # First choice: use the time supplied separately, even if the question mentions a
    # time.
    if explicit_at:
        # Keep the same instant and express it in UTC.
        anchor = explicit_at.astimezone(UTC)
        # Record where the anchor came from so the caller can explain the choice.
        source = "explicit_time"
    else:
        # Look for the first timestamp in the text. A missing match gives None.
        absolute = ISO_TIME.search(question)
        # Also look for a phrase that counts back from the arrival time.
        relative = AGO.search(question)
        # If both kinds appear, the timestamp wins because it names an exact instant.
        if absolute:
            # Turn the matched timestamp text into a datetime.
            anchor = datetime.fromisoformat(
                # Read the whole match and spell UTC as an offset.
                absolute.group().replace("Z", "+00:00")
            ).astimezone(UTC)  # Convert the parsed time to the shared clock.
            source = "question_time"  # The chosen time came from the text.
        # Use the “ago” match when there is no timestamp in the question.
        elif relative:
            # Read the number as an integer so Python can do time arithmetic with it.
            amount = int(relative.group(1))
            # Make words like “Hours” lowercase so the checks below work the same way.
            unit = relative.group(2).lower()
            # Build the amount of time to subtract. The pattern only allows minutes,
            # hours, or days.
            delta = (
                timedelta(minutes=amount)
                if unit.startswith("min")  # Covers min, minute, and minutes.
                else timedelta(hours=amount)
                if unit.startswith("hour")  # Covers hour and hours.
                # The remaining allowed units are day and days.
                else timedelta(days=amount)
            )
            # For example, 20 minutes before a 10:30 arrival gives a 10:10 anchor.
            anchor, source = received_at - delta, "question_time"
        else:
            # With no recognized time, use the moment the API received the question.
            anchor, source = received_at, "request_time"
    # Plan the incident search around the time chosen above.
    planned_incident_start = anchor - timedelta(minutes=15)
    planned_incident_end = anchor + timedelta(minutes=5)

    # At 10:30 with a two-minute delay, we can query telemetry up to 10:28.
    telemetry_cutoff = received_at - timedelta(seconds=ingestion_lag_seconds)
    incident_query_start = planned_incident_start
    incident_query_end = min(planned_incident_end, telemetry_cutoff)
    if incident_query_start >= incident_query_end:
        raise ValueError("The requested time window is not queryable yet")

    # Compare against an equally long period immediately before the incident.
    incident_query_duration = incident_query_end - incident_query_start
    baseline_query_end = incident_query_start
    baseline_query_start = baseline_query_end - incident_query_duration

    # The API saves the planned bounds so we can see whether the cutoff shortened
    # the search. The worker uses the incident and baseline bounds to collect data.
    # The baseline ends exactly where the incident starts.
    # The planned incident starts 15 minutes before the anchor and ends 5 after.
    return ResolvedWindow(
        anchor_at=anchor,  # The report includes the time chosen for the question.
        anchor_source=source,  # The chat explains when we used the arrival time.
        requested_start=planned_incident_start,
        requested_end=planned_incident_end,
        incident_start=incident_query_start,
        incident_end=incident_query_end,
        baseline_start=baseline_query_start,
        baseline_end=baseline_query_end,
        ingestion_lag_seconds=ingestion_lag_seconds,
    )
