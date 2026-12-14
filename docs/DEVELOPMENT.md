# Northumbrian Water integration: developer guide

This is the technical companion to the user-facing [README](../README.md). It covers how the integration is put together, the reverse-engineered portal API it depends on, and how to test changes. Nothing here is needed to install or use the integration.

## Repository layout

| Path | What it is |
| --- | --- |
| `custom_components/northumbrian_water/api.py` | Standalone portal client. No Home Assistant imports, so the tools can load it directly. |
| `custom_components/northumbrian_water/coordinator.py` | `DataUpdateCoordinator` that fetches the window and writes external statistics. |
| `custom_components/northumbrian_water/sensor.py` | The summary and diagnostic sensors, and the history import status. |
| `custom_components/northumbrian_water/binary_sensor.py` | Leak and high usage alerts, supply incident near home. |
| `custom_components/northumbrian_water/entity.py` | Base entity: unique id, device info, and availability that rides out failed refreshes for 24 hours. |
| `custom_components/northumbrian_water/sensor.py` | Usage summary, account (billing and meter) and diagnostic sensors. |
| `custom_components/northumbrian_water/config_flow.py` | Setup, meter picker, reauth, and the options flow (lookback days). |
| `custom_components/northumbrian_water/diagnostics.py` | Diagnostics download, with credentials and identifiers redacted. |
| `custom_components/northumbrian_water/const.py` | Tunables: lookback (10 days), initial import (30 days), backfill cap (90 days), refresh interval (6 hours), retry backoff after a failed refresh (15 minutes doubling to 4 hours, then 6 hours), data grace (24 hours), incident poll (60 minutes). |
| `custom_components/northumbrian_water/store.py` | Versioned dataclass store (HA `Store`) for the coordinator state saved across restarts. |
| `custom_components/northumbrian_water/statistics_plan.py` | Pure, HA-free decisions for each refresh: how far back to fetch and which sum to continue from. |
| `custom_components/northumbrian_water/brand/` | Icons and logos that HA 2026.3+ serves directly. Keep the `@2x` icons: HA's fallback for `dark_icon@2x.png` skips `dark_icon.png`, so without them dark mode shows the navy icon. |
| `tools/` | Offline parsing tests and live diagnostic scripts (see [Testing](#testing)). |
| `.github/workflows/validate.yml` | HACS and hassfest validation. |

## Architecture

```
config entry ──► NorthumbrianWaterClient (api.py)       one aiohttp session + cookie jar
                        │
                        ▼
              NorthumbrianWaterCoordinator              every 6 h
                ├─ fetch hourly readings from the oldest unsettled day (UK local days)
                ├─ read the newest stored statistic; reach back to it after downtime
                ├─ read baseline sum just before the window from the recorder
                ├─ async_add_external_statistics  → northumbrian_water:water_<serial>       (L)
                ├─ async_add_external_statistics  → northumbrian_water:water_cost_<serial>  (GBP)
                ├─ alert status (failure → alerts None, refresh still succeeds)
                ├─ GetAccountDetails → AccountInfo (billing, meter status, location);
                │    failure only makes the account sensors unavailable
                ├─ GetMDMMeterReads → newest register read; failure only makes
                │    the meter reading sensor unavailable
                ├─ GetBillsPayments → last payment; GetPaymentPlan → instalments;
                │    each failure only hides its own sensors / attributes
                └─ ImportResult ──► sensors, binary sensors
                        │ .location (last known premise grid reference); listener
                        ▼ triggers the first poll once known
              NorthumbrianWaterIncidentCoordinator      every 60 min
                └─ page load (token) + GetEvents → [SupplyIncident] ──► binary sensor
```

The incident coordinator needs the location: setup polls it at once when a saved location exists, otherwise a listener on the readings coordinator triggers its first poll once the background import supplies it. A failure only leaves its sensor unavailable.

### Setup

`async_setup_entry` builds a dedicated client session with its own `aiohttp.CookieJar`, so the portal's cookies never mix with the rest of Home Assistant. It then calls `async_bind_account` before the first refresh, because the usage endpoints only work after the account walk (see [API traps](#api-traps)).

That login is the only part setup waits for. It proves the credentials and the account in a few seconds, so bad credentials still fail setup (reauth) and an unreachable portal still retries setup (`ConfigEntryNotReady`). The coordinator does it (`coordinator.async_bind_account`): while a saved lock is running it skips the login, and a lockout from the login does not fail setup. Either way setup completes with the saved state, the repair is raised, and the first refresh binds the account once the lock ends (see [Login lockouts](#login-lockouts)). The first refresh, one portal call per day of a 30 day window and typically 2 to 3 minutes, then runs as a config entry background task: the config flow dialog closes straight away with a message saying the import is running, and Home Assistant startup does not wait for it. On a first install entities are unknown (alerts unavailable) until it lands; after a restart or reload they show the saved state meanwhile. Because setup no longer covers it, a failed first import retries on the backoff schedule (see [Error model](#error-model)) like any failed refresh, and an auth failure starts reauth through the coordinator's `config_entry`.

### Saved state

One versioned HA `Store` per entry (`.storage/northumbrian_water.<entry_id>`, private) holds `coordinator.SavedState`: the last `ImportResult`, complete and settled days, location, last announced full day, backfilled-from row, last success time, and while the portal has the account locked the time before which no login is made (`locked_until`) and whether only the website clears the lock (`lock_website`). Written after each successful refresh and each lockout; loaded at setup before the login and the platforms.

- The result is restored only within the 24 h data grace; the grace runs from the saved success time.
- `EVENT_NEW_DATA` compares against the saved last full day, so a restart does not repeat a day but announces one published while HA was down.
- Missing state, another version, or anything that does not decode is ignored (debug log): setup carries on as a fresh install. A field added with a default needs no version bump.
- Removed in `async_remove_entry`. The file holds the location: never log it or put it in diagnostics.

### Statistics, not entity state

The portal publishes readings a day or two late, so there is no live value to record as state. The coordinator writes **external statistics** instead, which lets each hour land at its true start time.

- Statistic ids are `northumbrian_water:water_<slug>` and `northumbrian_water:water_cost_<slug>`. The slug is the meter serial, lower-cased, with non-alphanumerics replaced by `_`.
- Every refresh re-imports its window and recomputes cumulative `sum`, continuing from the last `sum` recorded before the window. Late backfills and corrections are therefore absorbed rather than lost.
- The baseline comes from the newest stored row (`get_last_statistics`). If that row predates the window and has a `sum`, that is the baseline, however old it is. Otherwise the row just before the window is looked up, first in the 30 days before it, then across all history (a long hole in the portal's data). The total never resets after downtime.
- Each statistic takes its own baseline. The window follows the older of the two newest rows, so neither is left with a gap.
- The cost sum is rounded to 2 dp at each step so float error never shows as fractions of a penny.
- Metadata sets `mean_type` (HA 2025.2+) or the older `has_mean` flag, whichever the core supports, and `unit_class` (`"volume"` for litres, `None` for currency). From 2026.11 a write without `unit_class` is refused.
- If the instance currency is not GBP, a `currency_mismatch` repair issue is raised, because the Energy dashboard will not accept the cost statistic.

### Refresh window

| Situation | Days requested |
| --- | --- |
| First refresh while a statistic being written has no rows (new install, cost just switched on) | `max(lookback, 30)` + today |
| Routine refresh | From the oldest unsettled day in the last `lookback` days (default 10, options range 2 to 60), at least 3 days (`REVISION_DAYS`), + today |
| Newest stored statistic older than the above | Back to that statistic's local day, capped at 90 days (`MAX_BACKFILL_DAYS`) + today |

A day is settled once a fetch found it complete (`full_day_hours`) with no estimated hour, and the statistics from that fetch were written. Settled days older than `REVISION_DAYS` are not fetched again; any other day in the lookback (empty, partial, estimated) is, until it settles or leaves the lookback. The window stays contiguous up to today, since sums are recomputed from its first hour, and also keeps the newest complete day, which the last-full-day sensors read. Typically 3 to 4 days instead of 11. Day status is saved with the rest of the coordinator state (see [Saved state](#saved-state)), so a restart or reload fetches only the unsettled days; without saved state the first refresh fetches the whole lookback. Pure logic in `statistics_plan.unsettled_window_days`.

After more than 90 days of downtime the older part of the gap stays empty, but the sum still carries across it. A gap is reached for once per newest stored row: if the portal returns nothing newer (a meter that stopped reporting), later refreshes go back to the usual window instead of repeating the long fetch every 6 hours. Each day is one portal call, so the cap bounds how long the catch-up takes.

Day boundaries come from `Europe/London`, not the HA instance's timezone, so the right portal day is always requested.

A day with no data is simply absent. A failed request aborts the **whole** refresh (`UpdateFailed`). Silently dropping a day that was imported earlier would lower every later `sum`, and the Energy dashboard would read that as a meter reset.

### Sensors

| Key | Source | Notes |
| --- | --- | --- |
| `last_full_day_usage` | Litres for the newest local day with 24 or more hours | No `state_class`, so the Energy dashboard never offers it as a source and HA does not record duplicate statistics. |
| `last_full_day_cost` | GBP for the same day | No `state_class`, same reasoning. |
| `last_reading_time` | Start of newest imported hour | Diagnostic, disabled by default. |
| `history_import` | `coordinator.progress`, updated after every day fetched | Diagnostic, **enabled**. Enum `importing` / `complete` / `retrying` / `failed`. Attributes `progress` (%), `days_done`, `days_total`, `estimated_finish` (from the mean time per day so far), `next_attempt` (after a failure). Always available, so a failed refresh still shows. |
| `this_month_usage`, `this_month_cost` | Yearly endpoint from the 1st of this month | No `state_class`. 0 when the call succeeds with no data. All period sensors: unknown when their call fails; fetched after the import, failures never fail the refresh. |
| `last_month_usage`, `last_month_cost` | Monthly endpoint from the 1st of last month | No `state_class`. Unknown when the portal has no bucket for that month. |
| `this_year_usage`, `this_year_cost` | Yearly endpoint from 1 Jan | No `state_class`. |
| `hours_in_last_import` | Row count of last window | Diagnostic, disabled by default. `MEASUREMENT`. Attributes: `statistic_id`, `cost_statistic_id`, `days_with_data`. |
| `meter_reading` | Newest `GetMDMMeterReads` read of the last 7 days, m³ | Diagnostic. No `state_class`, so it is never a second Energy source. Unavailable if the call fails or the week holds no read. Attributes `read_time`, `read_type`. |

"Complete day" matters because during BST the newest local day often holds only a single hour. The newest partial day is used only when no complete day exists yet.

### Binary sensors

| Key | Device class | On when |
| --- | --- | --- |
| `leak` | `moisture` | `usageAlertState` contains `0` |
| `high_usage` | `problem` | `usageAlertState` contains `1` |

Fetched after the hourly window on every refresh, so it rides on the token the readings just used. A failed alert call does not fail the refresh: `ImportResult.alerts` is `None`, both entities go unavailable (as they do, unlike the data entities, as soon as a whole refresh fails), and it is logged at info once when it starts failing and once when it recovers. Any body other than a code list with a null `Status` is treated as a failure, never as "no alerts", and an in-band `Status.Code` of `Unauthorized` rotates the token like the hourly calls. A hard 401 on the alert call rebuilds the session like any usage call, so a portal that persistently refuses alerts would cost one extra login per refresh. Both expose `alert_codes`, so a code the integration does not know yet is still visible.
Account sensors come from `GetAccountDetails`, called once per refresh after the statistics are written. If that call fails, they show unavailable and the import still counts as a success.

| Key | Source (`accountDetailField`) | Notes |
| --- | --- | --- |
| `account_balance` | `Payment.AccountBalance`, **sign flipped** | Positive = in credit, as the website shows it. The portal's own sign is the reverse. |
| `next_payment` | `Payment.NextInstalmentAmount` | GBP. Attributes `instalments` (`[{due_date, amount}]`, due today or later) and `plan_remaining` (their sum) from `GetPaymentPlan`; `[]` / 0 with no plan; left out if that call fails. |
| `next_payment_date` | `Payment.NextInstalmentDate` | Date. |
| `last_bill` | `Account.LastBillAmount` | GBP. Attributes `period_start`, `period_end`. |
| `next_bill_date` | `Account.NextBillDueDate` | Date. |
| `last_payment` | `GetBillsPayments`, newest `TransactionType` 2 row, `-Amount` | GBP, positive. Attribute `payment_method` (`TenderType`). Unknown if no payment in the last 400 days; unavailable if the call fails. |
| `last_payment_date` | same row, `Date` | Date. |
| `meter_status` | `Meters[serial].smartStatus` | Diagnostic enum: `COMM` → `commissioned`, `PEND` → `pending`, blank → `none`. Unknown code → unknown state, raw code in `status_code`. Attributes: status date, installed date, location. |
| `billing_basis` | `Premise.Measured` | Diagnostic enum `metered` / `unmetered`. Attribute `rateable_value`. |
| `occupiers` | `Account.NumberOfOccupiers` | Diagnostic. 5 means five or more. |

The monetary sensors have no `state_class`: they are statements about the account, not measurements.

`usage_per_person` and `usage_band` (`usage.py`, no HA imports) use the household's mean litres per day over the complete local days among the 7 ending at the newest complete day. Complete = every hour present (23 on the spring clock-change day; 24 on the autumn one, as the portal skips the repeated hour). Missing days are left out, not counted as zero. Hours before a short lookback window come from the stored statistic (`state` column). Per person = mean / `occupiers`. The band compares the **household** mean against `window.averageUsage(value, occupiers)` from the site's JS (litres/household/day, `<=` each limit; nothing on the site calls it, so unofficial):

| Occupiers | low | average | above_average | high |
| --- | --- | --- | --- | --- |
| 1 | ≤110 | ≤192 | ≤367 | more |
| 2 | ≤192 | ≤247 | ≤492 | more |
| 3 | ≤260 | ≤342 | ≤602 | more |
| 4 | ≤315 | ≤411 | ≤684 | more |
| 5+ | ≤370 | ≤466 | ≤766 | more |

Both are unavailable while the account details are; `usage_per_person` has `state_class: measurement` (a rate, which the Energy dashboard never offers, so nothing double-counts).

`supply_incident` (binary sensor, `PROBLEM`) comes from `GetEvents` on its own hourly coordinator: incidents last hours, so the 6-hour import cycle would miss most. On when any event is in progress. Attribute `incidents`: `name`, `started` (ISO), `planned` (true/false/null), oldest first. Unavailable until an account read has supplied the premise location, or when the call fails. It does not use `NorthumbrianWaterEntity` (tied to the readings coordinator) but declares the same device.

Unique ids are `<serial>_<key>`, and the device identifier is `(northumbrian_water, <serial>)`.

### Repair issues

Ids are `<kind>_<serial slug>`. None is fixable from HA; each clears itself when its condition goes, and `async_remove_entry` deletes them with the entry.

| Kind | Raised when | Cleared when |
| --- | --- | --- |
| `meter_not_commissioned` | `meter_status` is `pending` or `none`: the portal publishes no usage. An unknown status code leaves it as it was | `meter_status` is `commissioned` |
| `stale_readings` | A successful refresh finds the newest imported hourly reading more than 7 days old. Not raised while nothing has been imported since start-up (new or uncommissioned meter) | A refresh imports a reading from the last 7 days |
| `currency_mismatch` | A successful refresh finds the instance currency is not GBP | A successful refresh finds it is GBP |
| `account_closed` | `Account.AccountType` is 3 (closed; the site's "SmartClosed"). Severity error: remove the entry. A missing account type leaves it as it was | The account type is anything else |
| `account_locked` | A login is refused with a lockout (`NWLAccountLockedError`), at setup or in a refresh, or a saved lock is still running. Text says until when; the `account_locked_website` text (same id) says to sign in on the website | The next successful refresh (it logged in) |

A failed refresh never raises `stale_readings`: a portal outage shows as unavailable entities instead, once the 24 hour grace runs out.

### Error model

| Exception (api.py) | Meaning | Setup maps to | Refresh maps to | Config flow shows |
| --- | --- | --- | --- | --- |
| `NWLSessionError` (subclass of `NWLAuthError`) | Portal dropped server-side session state | `ConfigEntryNotReady` | `UpdateFailed` | `cannot_connect` |
| `NWLAuthError` | Credentials refused (966, 938, unknown or missing code) | `ConfigEntryAuthFailed` → reauth | `ConfigEntryAuthFailed` → reauth | `invalid_auth` |
| `NWLAccountLockedError` (not an `NWLAuthError`) | Portal locked the account for a while (1198); `.locked_until` when it said | Setup completes, repair, no login before the lock ends | `UpdateFailed`, repair, next attempt after the lock | `account_locked` (`{until}` HH:MM), or `account_locked_unknown` without an end |
| `NWLAccountLockedWebsiteError` (subclass of `NWLAccountLockedError`) | Locked until signed in on the website (1132 CAPTCHA, 1148 security answer, 991 blocked) | as above, 1 h wait | as above, 1 h wait | `account_locked_website` |
| `NWLNoAccountsError` (subclass of `NWLApiError`) | Login has no accounts | – (discovery only) | – | `no_accounts` |
| `NWLAccountNotSupportedError` (subclass of `NWLApiError`) | No account has an importable smart meter; `.reason` says why | – (discovery only) | – | `.reason`: `no_smart_meter`, `account_closed`, `landlord_account` or `no_supported_meter` |
| `NWLApiError` | Anything else unexpected: HTTP ≥ 400, timeouts, bad JSON | `ConfigEntryNotReady` | `UpdateFailed` | `cannot_connect` |
| any other exception | Bug or unexpected shape | – | – | `unknown` (logged with traceback) |

`NWLSessionError` is always caught **before** `NWLAuthError`. A dropped session must never prompt the user for a new password. Only a 401/403 from `/api/Auth/Login` itself raises `NWLAuthError`. A 401/403 from any other endpoint raises `NWLSessionError`.

A refresh that fails with `UpdateFailed` retries after 15 minutes, then 30 minutes, 1, 2 and 4 hours, then every 6 hours (`RETRY_DELAYS_MINUTES`); a success resets the schedule. A failed session rebuild is not retried inside the client: the next scheduled attempt logs in afresh. Reauth stops polling as Home Assistant does. Data entities stay available for 24 hours (`DATA_GRACE_HOURS`) after the coordinator's `last_success_time`, failed refreshes or not; a timer re-checks them when that runs out. The leak and high usage alerts follow plain `last_update_success`, so they go unavailable at once. The history import sensor stays available and shows `retrying` with `next_attempt`. HA's coordinator logs the first failure of a run at error and the recovery at info, not every retry.

Exception messages carry only the path and HTTP status, never portal response text (except a login refusal's LoginRadius code and description, with the email and password blanked out), because setup and refresh pass them to the UI and log. The first 300 characters of an error body (200 of a non-JSON one) go to the debug log instead.

### Login lockouts

A refused login is classified by `parse_login_refusal` from `RestException.ErrorCode` (int or numeric string), `.Description` and, for 1198, `.Data.LoginLockedTimeout` (ISO; no offset = UK time, as the browser reads it). The refusal is read from an HTTP 200 reply (what the site's JavaScript expects) and from a 401/403 on `/api/Auth/Login` alike. Background and sources: LoginRadius attack protection; the site's reCAPTCHA is client-side only and never sent, so it is not what locks the account.

The coordinator never turns a lockout into reauth. It holds off logging in until the lock ends (`locked_until`), or for an hour or the backoff schedule's next delay, whichever is longer, when there is no stated end or only the website can unlock; the next attempt is one minute after that (`LOCK_END_MARGIN`), as HA may fire a scheduled refresh slightly early. A refresh asked for during the hold fails without a portal call. The hold is saved, so a restart or reload during it makes no login. A lockout hit by a session rebuild in a later call of the refresh (account, alerts, billing...) is not swallowed with that call's other errors: it stops the refresh, as every later call would log in again. Lock times show as local HH:MM, with the date when not today (`lock_end_text`).

### Config flow

- The unique id is the meter serial. Adding the same meter twice aborts with `already_configured`.
- Discovery runs `classify_account` on each account's `GetAccountDetails` and offers only importable meters. The markers come from the site's JavaScript (see [Account types](#account-types)). Setup fails only when no account qualifies. It shows that account's reason, or `no_supported_meter` if the reasons differ (`unsupported_reason`). If no account could be read at all, it is a portal fault: `cannot_connect`. Skipped accounts are logged at debug by position, not id.
- Reauth re-runs discovery and aborts with `wrong_account` if the credentials resolve to a different meter, or shows `meter_missing` if the stored serial is no longer listed.
- The options flow subclasses `OptionsFlowWithReload`, so the entry reloads itself when lookback changes. This is why the minimum HA version is 2025.8.
- Each discovery attempt gets a throwaway session with its own cookie jar, created with `auto_cleanup=False` and detached in a `finally`. A flow has no entry to unload, so an auto-cleaned session would live until HA stops; `close()` is not an option because HA turns it into a warning on its sessions.

## Portal API

Everything here was reverse engineered from the site's network traffic and its own JavaScript. The portal is an ASP.NET site that proxies a LoginRadius identity provider and an internal smart-metering service. Base URL: `https://www.nwl.co.uk`.

### Requirements for every call

- Header `X-Requested-With: XMLHttpRequest`. Without it every `/api` call returns 401.
- One cookie jar for the whole conversation, **primed** by a `GET /account/` first, so the site issues `.AspNetCore.Session` and the Azure affinity cookies. The client re-primes before every login.
- The client also sends a browser `User-Agent`, `Origin` and `Referer` and `Content-Type: application/json` (see `DEFAULT_HEADERS`).
- Several responses are `text/plain`, and some are a JSON string that itself contains JSON. `_loads` unwraps one extra layer.

### Call sequence

| Step | Call | Body / params | Returns |
| --- | --- | --- | --- |
| 0 | `GET /account/` | – | Session and affinity cookies |
| 1 | `POST /api/Auth/Login` | `{email, password}` | `Response.{access_token, expires_in, refresh_token, Profile}`. No `Response` means refused. |
| 2 | `POST /api/Auth/SaveUserProfile` | `{access_token, expires_in, refresh_token}` | Profile incl. `PersonId` and tokens. Binds the tokens to the session. |
| 3 | `GET /api/Customer/GetAccountSummary` | `?personId=` | `Accounts[].{accountIDField, premiseIDField, propertyAddressField}` |
| 4 | `POST /api/Customer/AddOrUpdateCustomerSession` | `["PersonId:<id>", "AccountId:<id>"]` | Sets the active account in the session |
| 5 | `POST /api/Customer/GetAccountDetails` | `{AccountId, PremiseId, PersonId}` | `Meters[].BadgeNumber` is the meter serial |
| 6 | `POST /api/Customer/GetSmartAuthToken` | `{access_token}` | `{Access_token, Refresh_token, Id_token, Expires_in}`. Both tokens rotate. |
| 7 | `POST /api/Customer/GetHourlyWaterUsage` | `{AccountId, Authorization: <Id_token>, MeterSerial, StartDate: "YYYY-MM-DDT00:00:00"}` | Up to 24 hourly rows |
| 8 | `POST /api/Customer/GetSmartMeterAlertStatus` | As step 7, but `StartDate` is the account start date (`accountField.startDateField` from step 5) | `{"usageAlertState": [codes], "Status": null}`. `0` leak, `1` high usage, as the site's `highConsumptionandLeaksNotification()` reads them. |

After step 1 the client writes the cookies the site's JavaScript would set itself (`loginInfoSuccess`, `userProfile`, `smartTokenInfo`), percent-encoded the way `jquery.cookie` does. After step 6 it writes `smartUserTokenInfo` as the raw response.

Field names are inconsistent between endpoints. Most objects appear both as `Meters` and as `metersField`, so the client reads whichever is populated (`_first`).

### Hourly row shape

```json
{
  "Date": "2026-08-14T01:00:00",
  "LitreValue": 1,
  "MonetaryValue": 0.07,
  "Key": "12:00 AM|1:00 AM",
  "ReadingType": 1,
  "Status": null
}
```

- `Date` is the **end** of the hour, as a naive UK wall-clock time. The client resolves it to an instant in `Europe/London` and *then* subtracts one hour of elapsed time.
- `ReadingType` 1 is an actual read. Any other value, including a non-numeric one, is flagged `estimated` on `HourlyReading`; a missing one counts as actual. The flag is not used when writing statistics, only for the `estimated_hours` attribute. (The site's JS only special-cases `ReadingType == 0`.)
- `MonetaryValue` is rounded to the penny per hour at source.

### Account types

`GetAccountDetails` → `accountDetailField` carries the markers the site's JavaScript uses to decide what the usage page shows. `classify_account` rejects an account only on an explicit marker (the first three are in `accountField`):

| Marker | Meaning | Reason |
| --- | --- | --- |
| `accountTypeField == 3` | Closed ("SmartClosed") | `account_closed` |
| `ownerTypeField == 6` or `customerClassField == "SCHED-L"` | Landlord; site blocks daily usage | `landlord_account` |
| `smartMeterField` false (unless `smartMeterFieldSpecified` is false too) | No smart meter | `no_smart_meter` |
| no meter in `Meters`/`metersField` with a `BadgeNumber` | Unmetered, no meter (issue #5) | `no_smart_meter` |

Numbers and flags are also accepted as strings. A missing field counts as "not rejected", because no non-smart account's detail has been captured yet. Accounts with a smart meter that is still pending (`metersField[0].smartStatusField == "PEND"`) or unmetered billing (`premiseField.measuredField == false`) are accepted: the first starts publishing once commissioned, and the second gets real usage with a notional metered cost. `accountTypeField == 2` (summonsed) still shows usage.
### Account detail fields

Captured 2026-12-09. `accountDetailField` carries each section twice, as `Account` / `accountField`, `Meters` / `metersField`, `Payment` / `paymentField`, `Person` / `personField` and `Premise` / `premiseField`, with matching field names (`AccountBalance` / `accountBalanceField`). Dates are naive `YYYY-MM-DDT00:00:00` (`smartStatusDate` has no time). Amounts are JSON numbers. Per the site's JavaScript, `statusField.codeField` is `"0"` on success and any other code means no account detail.

- `Payment.AccountBalance` is negative when the account is in **credit**. The website shows the same figure unsigned, next to "Why is my account in credit?".
- `Meters[].LastRead` is the last *billing* read, not the live register. It can be months old.

### Bills, payments and payment plan

Captured 2026-12-09. Both need only the bound session (no `Id_token`, no CSRF token), both casings as usual, `Status.Code` `"0"` on success. Read-only: the same controller also creates plans and takes payments, which this client never calls.

- `POST /api/BillsPayments/GetBillsPayments` `{AccountID, DateFrom, DateTo, TransactionGroup: 0}`, dates `YYYY-MM-DDT00:00:00`; the window is honoured (client asks for 400 days). Returns `BillsAndPayments[]` newest first, or `null` for an empty window. Row: `Date`, `TransactionType`, `Amount`, `AccountBalance` (running, negative = credit), `TenderType` (`"Direct debit"` on payments, blank on bills), `BillId`, `CancelledDate` (only when cancelled), `DatePrinted`, `adjustmentType`.
  - `TransactionType`: 1 bill (+, has `BillId`), 2 payment (−), 3 positive Direct Debit row (returned or refunded payment), 4 cancelled bill (+, `BillId` and `CancelledDate`). Seen over 39 rows of one account; others may exist.
- `GET /api/BillsPayments/GetPaymentPlan?accountId=` returns `PaymentPlans[] {DueDate, AmountDue, AmountRemaining}`, earliest first (all in the future when captured; the sensor filters past ones anyway). `AmountRemaining` is what is left *after* that instalment (0 on the last). The first row matches `Payment.NextInstalmentAmount` / `NextInstalmentDate`. Per the site's JavaScript, status `114` means no active plan.

### Meter register reads

`POST /api/Customer/GetMDMMeterReads` with `{badgeNumberField, startTimeField, endTimeField, estimatesField: "Y"}`, times as JavaScript `toISOString()`. It needs the session but **no** `Id_token`. Captured 2026-12-09:

- `processResponse.{spId, mrId, meterReads[], Status.{Code, Message}}`, `Code` `"0"` on success. Rows carry both field casings.
- Row: `startDateTime` (`...Z`, UTC), `read` (integer m³), `readType` (`"60"` routine; `"35"` seen on the newest read). Newest first.
- About one read a day, the newest stamped today 00:00 UTC, so it is fresher than the hourly usage. Whole cubic metres make it far too coarse for statistics.
- `Meters[].LastRead` in the account detail is a different, older billing read.

### Supply incidents (`GetEvents`)

Captured 2026-12-09, anonymous session. No login needed.

1. `GET /check-your-area/` (any page works; the token is in the site layout). Sets `.AspNetCore.Antiforgery.*` and session cookies. Scrape `<input id="VerificationToken" type="hidden" value="…">` (`parse_verification_token`).
2. `POST /api/ActivityManagement/GetEvents` with header `RequestVerificationToken: <token>` and the usual XHR headers. Body, as the account page sends it: `{area: "N", postcode, lat: 0, lng: 0, easting, northing, recLimit}`.
   - `easting` / `northing` = `Premise.GisX` / `GisY` (OS grid metres, digit strings). `postcode` = last comma part of `Premise.PropertyAddress`. Without a grid reference the site geocodes the address with Google; the client does not, and the sensor stays unavailable.
   - No token, or a token without the cookie from the same page load → HTTP 400 `ProblemDetails`. The client reuses its token and fetches a new one once when a call fails.
3. Response: `{"Event": null, "Status": null, …}` when nothing is near. Per the site's JS (`initUiEventRequest`), `Event[]` rows have `ID, name, dateStarted, closed, planned`; shown when `dateStarted <= now && closed == "0"`. No live incident was found to confirm the populated shape (10 towns checked); `parse_supply_incidents` follows the JS and treats a naive `dateStarted` as UK time.

The location is private: `PremiseLocation` hides its fields from `repr`, the request body is never logged, and diagnostics show only whether a location is known.

The public check-your-area page uses `GetIYASummary` instead (`{area, postcode, lat, lng, radius, recLimit}` → `Works[0].Roadwork[]`, `Events[0].Event[]`, `WaterQualityZones`, `Status.Code` `"400"` = outside NWL). Not used: it needs lat/lng, and road works are not supply incidents.

### Other granularities

`GetDailyWaterUsage`, `GetWeeklyWaterUsage`, `GetMonthlyWaterUsage` and `GetYearlyWaterUsage` take the same payload and return the same row shape. The site sends `StartDate` = the account start (`accountField.startDateField`), not a date far in the past. Empty answers are the JSON literal `null`. Captured 2026-12-09 (winter, so UTC vs UK local bucketing is unverified for these; daily is UTC, see below). Samples: `tools/fixtures/period_usage.json`.

| Endpoint | `Date` / `Key` | `StartDate` | Current period |
| --- | --- | --- | --- |
| Hourly | interval end, UK local / `"12:00 AM\|1:00 AM"` | the day to report on | - |
| Daily | the day / `"Wed\n02 Dec"` | **ignored**: always the last ~6 days | newest day partial (`ReadingType` 0) |
| Weekly | Sunday / `"09 Nov - 15 Nov"` | odd: last ~4 weeks, first bucket trimmed to one day for a later `StartDate` | excluded |
| Monthly | last day of month / `"Nov"` (no year) | inclusive lower bound on days: a mid-month date trims that month | **excluded** |
| Yearly | 31 Dec / `"2026"` | inclusive lower bound on days | **included**, up to the newest (even estimated) day |

So yearly with `StartDate` = the 1st of this month is this month so far; it equalled yearly-from-start minus the complete months to the litre and penny. Period costs are sums of rounded sub-period costs, not litres x one rate. The integration wraps monthly and yearly (`async_get_monthly`, `async_get_yearly`, parser `parse_period_usage`) for the period sensors: yearly from 1 Jan (this year), yearly from the 1st of the month (this month; skipped in January), monthly from the 1st of last month (last month). Daily is wrapped only for cross-checking by `tools/compare_daily.py`; weekly is not used.

### API traps

- **Steps 3 to 5 are mandatory, not discovery.** The usage endpoints read state the portal writes while answering them. Log in and call step 7 directly, and you get a hard 401 however valid the token is. Walk the account pages first and the identical request succeeds. A re-login must replay the whole walk (`_prepare_account_locked`), not just step 4. The failure looks like an authentication problem but is really missing session state.
- **Step 6 is keyed on the access token, not the refresh token.** The site's `getSmartAuthToken()` posts the `access_token` from `smartTokenInfo`. Send the wrong field and you get HTTP 200 with no `Id_token` in the body, a missing token rather than a rejection. The client treats that as `NWLSessionError`.
- **Tokens rotate on every step 6 call.** The response's `Access_token` and `Refresh_token` supersede the ones sent. Rotation is serialised with `_auth_lock` because two concurrent rotations would invalidate each other.
- **The advertised lifetime is wrong.** `Expires_in` says 3598 s, but the `Id_token` JWT's `exp` claim is 600 s. The client trusts `exp` (with a 60 s safety margin), falls back to `min(Expires_in, 600)` if the JWT cannot be decoded, and still retries once as a backstop.
- **There are two kinds of 401, and they need different fixes.**
  - HTTP 200 with a single-element array whose `Status.Code` is `Unauthorized` means a stale `Id_token`. Rotate it.
  - A real HTTP 401 with an RFC 7235 `ProblemDetails` body means the session state is gone. Rotating won't help; `async_rebuild_session` logs in again and replays the walk. This happens routinely, because the portal session idles out between 6-hourly polls.
- **`PersonId` sent to step 4** is whatever step 2 returned. The site itself sometimes stores the literal string `"PersonId"`, and the backend resolves the person from the session. That is not a bug.
- **Daily totals are UTC days while hourly stamps are UK local.** During BST the portal's daily figure for day D equals the hourly rows from 01:00 on D to 01:00 on D+1. The integration uses local days.
- **Clock-change days.** Spring forward returns 23 rows, and the first is stamped 02:00. Autumn returns **24** rows, not 25: one half of the repeated hour is never published. `full_day_hours()` encodes this, and the coordinator uses it to decide which day is the last complete one. If a duplicate stamp ever appears it is resolved with `fold=1`, and any residual collision is shifted forward or discarded with a warning, because statistics keyed on the same start would overwrite each other.
- **Failed logins lock the account.** After several failed attempts LoginRadius locks it for a while (code 1198, see [Login lockouts](#login-lockouts)). Avoid test loops with bad credentials.

Essex & Suffolk Water appears to run the same platform on a different hostname. Pointing `BASE_URL` at it might work but has not been tested.

### Sessions and the browser

Each login gets its own token chain, so the integration and a user's browser session should not interfere. If opening the usage graph in a browser starts failing shortly after the integration refreshes, the chain is shared per account rather than per login, and that would need investigating.

### A note on method

The site sets several cookies from JavaScript, so captured HTTP traffic alone does not explain how it authenticates. Deleting a cookie mid-session proves little once the portal has cached the identity against the session. Reading the site's own scripts, and diffing a working session against a failing one, both beat inferring from a single failing request.

## Testing

All tools load `api.py` (and `statistics_plan.py`) through `tools/_load_api.py`, so they need **no Home Assistant install**. Only `aiohttp` is required, and Python 3.11+.

### Offline parsing tests (no credentials, no network)

```bash
python tools/test_parsing.py
```

These use response shapes captured from the live site, and cover:

- a normal BST day (end-of-hour → start-of-hour conversion)
- the autumn change (24 rows), including a hypothetical duplicated stamp
- the spring change (23 rows, first stamped 02:00)
- the estimated-reading flag, including a non-numeric `ReadingType`
- complete-day length (23 rows in spring, 24 otherwise)
- in-band `Unauthorized` detection
- double-encoded JSON unwrapping
- JWT `exp` decoding
- skipping malformed rows
- alert status codes (none, leak, high usage, both, string, float and junk codes, double encoding, stale-token and error bodies)
- the account start date from `GetAccountDetails`
- account classification (closed, landlord, no smart meter, no meter listed), leniency for missing or string-typed fields, and the reason shown when nothing can be imported
- the refresh window after downtime (local-day gap, 90 day cap) and the baseline chosen from the newest stored statistic
- account detail: balance sign, dates, meter status codes, billing basis, account type, both field casings, failed status codes
- bills and payments: newest payment, empty windows, both casings; payment plan: order, status 114
- usage (`usage.py`): 7-day average of complete days incl. clock-change days and gaps, per person, band limits
- meter register reads: newest wins regardless of order, empty window, failed status, malformed rows
- monthly/yearly buckets from `tools/fixtures/period_usage.json` (null = none, period selection, month-so-far arithmetic)
- premise location (grid reference, postcode) and that it stays out of `repr`
- anti-forgery token scraping from page HTML
- login refusals: int and string codes, lock end with and without offset, missing fields; the error each code raises on HTTP 200, 401 and 403, and no credentials in any message
- `GetEvents`: the captured empty answer, open/closed/future/incomplete events, naive and offset stamps, failure bodies

The script exits non-zero if any check fails. Add a case here whenever parsing changes.

### Home Assistant test suite (no credentials, no network)

`tests/` runs the integration inside a real Home Assistant core via `pytest-homeassistant-custom-component`, with `NorthumbrianWaterClient` mocked at the class boundary and an in-memory recorder. Covers the config, reauth and options flows, setup/unload and its error mapping, the sensors, diagnostics redaction, and the statistics import (sums continuous and never decreasing across re-imports, backfills and failed refreshes), failure resilience (retry backoff, 24 hour grace, alerts unavailable at once, reauth stops polling), and saved state (values before any fetch after a reload, unsettled days only, 30 days only with an empty recorder, unusable state ignored, new-data event not repeated, removed with the entry), and login lockouts (repair, no reauth, no login before the lock ends, across reloads and at setup, lockout errors on every flow form).

Needs Linux or WSL (HA does not run natively on Windows) and the Python version the pinned core wants (3.13 for 2025.8):

```bash
pip install -r requirements_test.txt
pytest --cov=custom_components.northumbrian_water --cov-report=term-missing
```

`requirements_test.txt` pins the core matching `hacs.json`'s minimum. Bump it together with that minimum.

### Type checking

The package is checked with `mypy --strict` (config in `pyproject.toml`), against the minimum core: in the same environment, `pip install mypy` then `mypy`. Newer cores type flow schemas as `probatio`, HA's voluptuous replacement, which the code cannot satisfy on both cores, so only those errors appear there.

### Live tools (need a real account)

Each tool prompts for the password with `getpass`, so it is never echoed or stored. You can also set `NWL_EMAIL` / `NWL_PASSWORD`, or pass `--email`. Output masks or omits identifiers, so it is safe to paste into an issue.

| Command | Purpose |
| --- | --- |
| `python tools/probe.py [--days 7] [--debug]` | End-to-end check: login, discovery, a usage call on the warm session, then a **cold** session bound the way HA does it, then N days of hourly data. `--debug` logs every request, status and cookie count. |
| `python tools/compare_daily.py [--days 30] [--start YYYY-MM-DD]` | Compares the portal's daily totals with same-day and one-hour-shifted sums of its hourly rows, and reports the cost rounding shortfall. Use a winter `--start` to test outside BST. |
| `python tools/inspect_dst.py` | Fetches the 2026-03-29 and 2025-10-26 clock-change days plus control days, to confirm the timestamps are UK local time. |

Use the live tools sparingly. Each run is a real login, and repeated failures lock the account.

### Testing in Home Assistant

1. Copy `custom_components/northumbrian_water` into a test instance's `config/custom_components/` and restart.
2. Enable debug logging for `custom_components.northumbrian_water`.
3. Check **Developer tools > Statistics** for both statistic ids, and enable the two diagnostic sensors.
4. Reload the entry: the sensors keep their values throughout, and `hours_in_last_import` reads roughly 100 (only unsettled days), not 700 (the 30 day first import).
5. Download diagnostics and confirm nothing identifying survives redaction.

### Continuous integration

`.github/workflows/validate.yml` runs on push, on pull requests, weekly and on demand:

- **hassfest** validates `manifest.json`, translations and the rest of the integration layout.
- **HACS validation** is skipped while the repository is private, because `hacs/action` reads files over unauthenticated raw URLs. No checks are ignored: the `brands` check passes from `custom_components/northumbrian_water/brand/`.
- **Lint and offline tests** runs `ruff check .`, `ruff format --check .` and `python tools/test_parsing.py` on Python 3.13, with only `aiohttp` and `ruff` installed.

`.github/workflows/tests.yml` runs the pytest suite with coverage on push and pull requests, against the minimum core (`requirements_test.txt`) and the newest core with a `pytest-homeassistant-custom-component` release (pinned in the workflow; bump by hand). The minimum-core job also runs `mypy`.

## Releasing

- Bump `version` in `manifest.json`.
- Keep `hacs.json`'s `homeassistant` minimum in step with the newest core API the code imports (currently `OptionsFlowWithReload`, 2025.8).
- `strings.json` and `translations/en.json` must stay identical.
