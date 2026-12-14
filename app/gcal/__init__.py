"""Google Calendar integration (SPEC §8).

- OAuth installed-app flow via local redirect server; tokens in secrets/ (0600).
- Scope calendar.app.created: app may only manage calendars IT created.
- Retryable connection test: checks hosts in order, shows which step failed.
- Events carry extendedProperties.private.sakkooPlanner = "1" + stored ids;
  we only ever touch those.
"""
