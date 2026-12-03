# Show guest lists in descriptions

## Context

A User may want to see who was invited while reading a projected event. Native Google Calendar
and Outlook attendee fields attach meeting semantics to the event. Microsoft Graph sends
invitations when creating events with attendees (ADR 0034). Publishing descriptions also changes
who can read guest identities, especially when the Destination Calendar is shared.

## Decision

A Details Projection can append a Guest List as text to its source description. The setting
belongs to the Directional Sync Rule and defaults to off. It applies consistently across
providers. List each guest's display name and email address when the source supplies a name, or
the address alone. Leave the list out when the provider hides or truncates it. The native
attendee fields stay empty and the usual ownership and invitation write guards still apply.

Changing the setting requires a fresh Rule Preview, which names the destination audience.
Reprojection rebuilds descriptions from their sources, including recurring exceptions, so
turning off the option removes the generated text. The guest data used to compose that text
stays in memory. Source Observations still track sealed addresses for Activity (ADR 0017).

## Consequences

Anyone who can see event details in the destination can read the published Guest List. The
original invitations and responses continue to live on the source. Existing rules opt in
individually after migration.
