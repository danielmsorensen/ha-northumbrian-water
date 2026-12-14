"""Constants for the Northumbrian Water integration."""

from __future__ import annotations

DOMAIN = "northumbrian_water"

CONF_ACCOUNT_ID = "account_id"
CONF_PREMISE_ID = "premise_id"
CONF_PERSON_ID = "person_id"
CONF_METER_SERIAL = "meter_serial"
CONF_ADDRESS = "address"
CONF_LOOKBACK_DAYS = "lookback_days"
CONF_COST_STATISTIC = "cost_statistic"

# The portal only publishes smart-meter reads after a delay of a couple of days,
# and occasionally backfills an hour it previously reported as empty. A refresh
# therefore re-imports, from up to this many days back, every day not yet seen
# complete with actual reads, and recomputes the running sum, so late arrivals
# correct themselves instead of being lost.
DEFAULT_LOOKBACK_DAYS = 10

# Days always re-imported, complete or not, while the portal may still revise
# them: it publishes a day or two late, plus a day's margin.
REVISION_DAYS = 3

# Whether to write the cost statistic. Off suits unmetered accounts billed by
# rateable value, where the portal's per-hour cost is notional.
DEFAULT_COST_STATISTIC = True

# How far back the initial import reaches on first setup.
DEFAULT_INITIAL_DAYS = 30

# After downtime, how far back a refresh may reach to import the gap since the
# last stored statistic. Each day is one portal call, and an older gap is left
# empty while the running sum still carries across it.
MAX_BACKFILL_DAYS = 90

# The portal serves naive local timestamps.
SITE_TIMEZONE = "Europe/London"

# Northumbrian Water bills in sterling, so the cost statistic is always GBP
# regardless of what this Home Assistant instance is configured to use.
CURRENCY_GBP = "GBP"

UPDATE_INTERVAL_HOURS = 6

# After a failed refresh, retry after each of these in turn, then every update
# interval; a success starts the schedule again. Soon enough that a portal blip
# costs minutes, backing off so a long outage does not hammer the portal.
RETRY_DELAYS_MINUTES = (15, 30, 60, 120, 240)

# After a portal lock on the account with no stated end, wait at least this
# long before logging in again.
LOCKOUT_RETRY_HOURS = 1

# Data entities keep their last values this long after the last successful
# refresh, so a failed one does not blank dashboards of day-old data anyway.
DATA_GRACE_HOURS = 24

# Fired once when a newer complete day of readings is published.
EVENT_NEW_DATA = f"{DOMAIN}_new_data"
# Supply incidents come and go within hours, so they are polled on their own,
# shorter cycle. One small request, no login.
INCIDENT_UPDATE_INTERVAL_MINUTES = 60
