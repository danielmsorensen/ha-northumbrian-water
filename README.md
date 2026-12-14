# Northumbrian Water for Home Assistant

Pulls hourly water consumption and cost data from the Northumbrian Water customer portal (`nwl.co.uk`) and writes it into Home Assistant's statistics, so it appears in the Energy dashboard's water section with each reading on the hour it actually belongs to.

![Hourly water consumption and cost in the Home Assistant Energy dashboard](docs/energy-dashboard.png)

![The NWL Water Meter device page, showing the integration's sensors](docs/device.png)

## Requirements

- A Northumbrian Water online account with a **smart meter**.
- Home Assistant **2025.8 or newer**.

### Supported accounts

The integration can only import what the portal's own usage page shows.

| Account | Supported | Notes |
| --- | --- | --- |
| Smart meter, billed on the meter | Yes | |
| Smart meter, billed on rateable value (unmetered) | Yes | Usage is real. The cost statistic is what the usage *would* cost on a metered tariff, not your bill. |
| Smart meter not yet commissioned | Sets up | Nothing is imported until the portal starts publishing. |
| No smart meter (unmetered, or an ordinary meter) | No | Setup says so. The portal publishes no hourly usage for these. |
| Closed account | No | The portal hides its usage. |
| Landlord account | No | The portal blocks daily usage for landlords. |

## How to Install

### HACS (recommended)

[![Open your Home Assistant instance and open this repository in HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=Garywoo&repository=ha-northumbrian-water&category=integration)

The button opens this repository in HACS on your own Home Assistant, which covers steps 1 to 3. Download it, restart Home Assistant, then continue from step 4. To add it by hand instead:

1. In HACS, open the overflow menu (⋮) and choose **Custom repositories**.
2. Add `https://github.com/Garywoo/ha-northumbrian-water` with type **Integration**.
3. Search HACS for **Northumbrian Water**, download it, then restart Home Assistant.
4. Go to **Settings > Devices & services > Add integration** and search for **Northumbrian Water**, or use this button:

   [![Open your Home Assistant instance and start setting up Northumbrian Water.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=northumbrian_water)

5. Enter the email address and password you use on the website.

### Manual

1. Copy `custom_components/northumbrian_water` into your Home Assistant `config/custom_components/` directory, so you end up with
   `config/custom_components/northumbrian_water/manifest.json`.
2. Restart Home Assistant.
3. Continue from step 4 above.

Setup discovers the account, premise and meter serial automatically. If the login covers more than one meter you get to pick one; add the integration again to track another.

### Setup parameters

| Parameter | What it is for |
| --- | --- |
| Email address | The email you sign in to nwl.co.uk with. Identifies the login whose meters are listed. |
| Password | Your nwl.co.uk password. Stored in Home Assistant so it can sign in again whenever the portal session expires. |

### Options

Under the integration's **Configure** button:

| Option | Default | What it does |
| --- | --- | --- |
| Days to re-import on every refresh | 10 | How far back a refresh re-checks days still incomplete or estimated, 2 to 60. See [How it behaves](#how-it-behaves). |
| Import water cost | On | Writes the cost statistic. Turn off if you pay by rateable value (smart meter fitted but not billed on it): the portal still prices each hour, but that is not what you pay. Off stops new cost data; existing cost history is kept, not deleted. |

### Add it to the Energy dashboard

Go to **Settings > Dashboards > Energy > Water consumption > Add water source** and pick **Water consumption (&lt;meter serial&gt;)**, the statistic whose id is `northumbrian_water:water_<meter serial>`. It is in litres.

When it then offers to track costs, pick **Use an entity tracking the total costs**, then select **Water cost (&lt;meter serial&gt;)** (`northumbrian_water:water_cost_<meter serial>`). Despite the option's wording this is a statistic, not an entity. The portal returns a cost alongside every hourly reading, so this is the supplier's own figure rather than a rate guessed at locally, and it stays correct when the tariff changes. If you pay by rateable value, skip cost tracking and turn off **Import water cost** (see [Options](#options)).

Pick the *statistics* above, not one of this integration's sensors. The consumption history is not an entity (see [What it creates](#what-it-creates)). The data goes straight into the statistics tables. The sensors are deliberately set up so the Energy dashboard does not offer them as a source.

## How it behaves

- **Readings arrive late.** The portal publishes smart meter reads a day or two after the fact, and occasionally backfills an hour it had previously reported as empty. The integration therefore refreshes every 6 hours and re-imports every day in a rolling window (10 days by default, adjustable from 2 to 60 under the integration's **Configure** button) that is not yet complete with actual reads, plus always the last 3 days, recomputing the running total each time. The first import, when Home Assistant holds no history for the meter, reaches back 30 days. It runs in the background and takes a few minutes, so right after setup the sensors show *unknown* until it finishes. After a restart or reload the sensors show their last values straight away, and the refresh that follows fetches only the days not yet settled. After longer downtime the integration fills the gap since the last stored reading (up to 90 days), and the running total carries on from where it stopped rather than resetting.

- **A failed refresh retries soon and backs off.** If the portal fails, the next attempt follows after 15 minutes, then 30 minutes, 1, 2 and 4 hours, then every 6 hours until one succeeds, which restores the 6 hour cycle. Meanwhile the sensors keep their last values for up to 24 hours after the last successful refresh, then show *unavailable*. The leak and high usage alerts show *unavailable* as soon as a refresh fails, so a stale *off* never reassures. The `history_import` sensor shows *Retrying* and the `next_attempt` time.

- **A locked account is left alone until the lock ends.** After too many failed sign-ins the portal locks the account for a while. The integration then does not ask for the password again (it is probably still right) and does not sign in until the lock ends, even across a restart, because every attempt during the lock can extend it. A repair says until when, and the sensors keep their last values meanwhile. If the portal wants you to sign in on its website first (CAPTCHA or security question), the repair says so and the integration tries again hourly, backing off.

- **Clock changes are handled.** The NWL portal reports the *end* of each hour as a naïve UK wall-clock time, so it is resolved to an instant before an hour is subtracted. Doing it the other way round breaks the spring change, where the first row of the day is stamped 02:00 because 00:00-01:00 GMT ends when the clock reads 02:00 BST. In March that gives a 23 hour day. In October the portal returns 24 rows for the 25 hour day, publishing nothing for one half of the repeated hour, so that day has a real one hour gap. Both shapes were taken from the live API and are covered by tests.

- **Costs are rounded to the penny per hour, so the total runs slightly low.** The portal rounds each hourly `MonetaryValue` to two decimals, so an hour using a litre or two reports `0.00` and its fraction of a penny is lost. When I calculated it on my account, the shortfall came to about £2 a year.
	- Note that this is the volumetric charge only, as shown on the usage graph. It excludes standing charges, so it is not a bill forecast.

- **Daily totals can differ from the website by up to one hour's usage.** The portal's daily graph buckets consumption by *UTC* day while its hourly data is stamped in UK local time, so during British Summer Time its own two views disagree by exactly the 00:00-01:00 local hour. In winter, they agree. This integration attributes each hour to the local day it falls in, which is what the Energy dashboard expects, so it follows the hourly data rather than reproducing the daily graph.

## What it creates

The config entry is titled `NWL meter <last 4 characters of the serial>`, so screenshots of the Integrations page show no account number. Entries created before this keep their old `Account Number …` title; rename them from the entry's menu if you like. One device per meter, named `NWL Water Meter (<serial>)`, carrying:

| Entity | Purpose |
| --- | --- |
| `sensor.*_last_full_day_usage` | Total for the most recent **complete** day, in litres. Attributes: `date` (the day it covers) and `estimated_hours` (hours the portal marked as not an actual read). |
| `sensor.*_last_full_day_cost` | Cost of the most recent complete day, in GBP. Same attributes. |
| `sensor.*_this_month_usage`, `sensor.*_this_month_cost` | This calendar month so far, in litres and GBP, as the portal totals it. |
| `sensor.*_last_month_usage`, `sensor.*_last_month_cost` | Last calendar month. Unknown if the portal has no data for it. |
| `sensor.*_this_year_usage`, `sensor.*_this_year_cost` | This calendar year so far. |
| `sensor.*_last_reading_time` | Timestamp of the most recent hour imported - how far the data actually reaches. Diagnostic, **disabled by default**. |
| `sensor.*_history_import` | *Importing*, *Complete*, *Retrying* or *Failed*, with progress (%), days fetched, an estimated finish time and, while retrying, the next attempt as attributes. Watch this after setup, when the first 30 day import takes a few minutes. Diagnostic. |
| `sensor.*_hours_in_last_import` | Hours written by the last refresh, with both statistic ids as attributes. Diagnostic, **disabled by default**. |
| `binary_sensor.*_leak_alert` | On while the portal reports a suspected leak. The same alert the NWL app sends. |
| `binary_sensor.*_high_usage_alert` | On while the portal reports unusually high consumption. |
| `sensor.*_account_balance` | Account balance in GBP. **Positive means in credit**, as the website shows it; negative means money owed. |
| `sensor.*_next_payment` / `sensor.*_next_payment_date` | Next Direct Debit or instalment amount and date. If you pay by instalments, `next_payment` also lists the plan's upcoming `instalments` (due date and amount) and their total, `plan_remaining`. |
| `sensor.*_last_payment` / `sensor.*_last_payment_date` | Amount and date of your most recent payment in the last ~13 months, with `payment_method` (e.g. Direct debit) as an attribute. |
| `sensor.*_last_bill` | Amount of the last bill, with its period start and end as attributes. |
| `sensor.*_next_bill_date` | When the next bill is due. |
| `sensor.*_meter_status` | Diagnostic: `commissioned`, `pending` or `none` (no smart status). The portal only publishes usage for a commissioned meter. |
| `sensor.*_billing_basis` | Diagnostic: `metered` or `unmetered` (billed on rateable value). |
| `sensor.*_occupiers` | Diagnostic: household size the account records. |
| `sensor.*_meter_reading` | Diagnostic: the meter's register in whole m³, as the smart-metering service last read it (about once a day, usually fresher than the hourly usage). Should match the dial. Not an Energy source. |
| `sensor.*_usage_per_person` | Litres per person per day: the household's average over the last 7 complete days, divided by `occupiers`. |
| `sensor.*_usage_band` | `low`, `average`, `above_average` or `high`: that household daily average against a table for its size. **Unofficial**, see below. |
| `binary_sensor.*_supply_incident_near_home` | On while NWL lists a water supply incident in progress near the property, as the notification on your account page does. Attribute `incidents`: each one's `name`, `started` and `planned`. |

The account sensors refresh with the usage, every 6 hours. If the portal's account details or payment history cannot be read, the affected sensors show unavailable; the usage import carries on regardless. If the meter is not commissioned, a repair issue explains why nothing is imported. If the account is closed, a repair issue asks you to remove the entry.

The usage band table comes from the nwl.co.uk site's own JavaScript (`averageUsage`), which the site no longer calls. It is not a published Northumbrian Water benchmark, so treat it as a rough guide; the sensor carries `unofficial: true` and the limits it used as attributes. Both household sensors skip missing or partial days. NWL records five or more occupiers as 5, so for larger households `usage_per_person` reads high.

The month and year sensors come from the portal's own monthly and yearly totals (the same figures as its usage graph), fetched each refresh, so they lag the meter by the same day or two as everything else. Their costs are the portal's sums of per-period rounded costs, so they can differ by a few pence from the cost statistic. If one of those calls fails, only its sensors go unknown; the statistics import is unaffected.

The supply incident sensor polls hourly, since incidents come and go within hours. It looks up the property's map reference from your account details, so it is unavailable until those have been read once, and stays unavailable if NWL holds no map reference for the property. A failed lookup never affects the usage import.

Example: get a phone notification when an incident starts near home.

```yaml
automation:
  - alias: "Water supply incident near home"
    triggers:
      - trigger: state
        entity_id: binary_sensor.nwl_water_meter_SERIAL_supply_incident_near_home
        from: "off"
        to: "on"
    actions:
      - action: notify.mobile_app_my_phone
        data:
          title: "Water supply incident"
          message: >
            {{ state_attr(trigger.entity_id, 'incidents')
               | map(attribute='name') | join(', ') }}
```

Replace `SERIAL` with your meter serial in lower case, or copy the entity id from the device page.

The two diagnostics are off unless you turn them on, from the entity's settings on the device page. They are worth enabling if the Energy dashboard ever looks wrong: `last_reading_time` shows whether the portal is still publishing, and `hours_in_last_import` shows whether the last refresh wrote anything. Note that `hours_in_last_import` counts the last refresh's *window*, not the whole history, so it reads around 700 after the first import (30 days) and around 50 to 100 on routine refreshes and after a restart (only the days not yet settled).

The alerts are worked out by Northumbrian Water from the meter's readings, so they lag the real event by however long the portal takes to publish, and are checked on every refresh (every 6 hours). If the portal cannot be asked, or the latest refresh failed, they show *unavailable* rather than *off*. The raw alert codes are in the `alert_codes` attribute.

The consumption history itself is not an entity. It lives in the statistics table under `northumbrian_water:water_<meter serial>`, which is what the Energy dashboard reads.

A day is complete when all its hours are in: 23 on the day the clocks go forward, 24 otherwise (the portal publishes only 24 rows for the 25 hour autumn day).

### Event

When a newer complete day is published, the integration fires `northumbrian_water_new_data` once, with `entry_id`, `day` (`YYYY-MM-DD`), `litres` and `cost`. It is not fired for the first complete day after setup, nor again for a day already announced before a restart; a day published while Home Assistant was down is announced once it is back. For example:

```yaml
automation:
  - alias: "Yesterday's water usage"
    triggers:
      - trigger: event
        event_type: northumbrian_water_new_data
    actions:
      - action: notify.notify
        data:
          message: >
            Water on {{ trigger.event.data.day }}:
            {{ trigger.event.data.litres }} L, £{{ trigger.event.data.cost }}
```

## Removal

1. Go to **Settings > Devices & services > Northumbrian Water**, open the entry's overflow menu (⋮) and choose **Delete**.
2. To remove the code too, uninstall it from HACS (or delete `config/custom_components/northumbrian_water`), then restart Home Assistant.

Deleting the entry stops imports and removes the device and sensors. The history already imported stays in the statistics tables, so remove the water source from the Energy dashboard if you no longer want it shown.

## Troubleshooting

Turn on debug logging:

```yaml
logger:
  default: warning
  logs:
    custom_components.northumbrian_water: debug
```

Then download diagnostics from the integration's overflow menu; identifiers are redacted.

- **"Sign-in was refused"** - check the credentials on the website first. If your password changes, Home Assistant prompts you to sign in again. The error includes the portal's refusal code.
- **"The portal has locked this account until HH:MM"** (dialog) or **Repairs: "Northumbrian Water account is locked"** - too many failed sign-ins. Wait until the time shown; the integration signs in again by itself then. Retrying earlier can extend the lock.
- **"Sign in once on nwl.co.uk"** - the portal wants a CAPTCHA or security answer that this integration cannot give. Sign in on the website once to unlock the account.
- **Changing the login** - to switch to another email address, open the integration's overflow menu (⋮) and choose **Reconfigure**. The new login must list the same meter. The entry, its device and its statistics are kept.
- **"This account has no smart meter"** (or closed / landlord) during setup - the portal shows no usage for that account, so there is nothing to import. See [Supported accounts](#supported-accounts).
- **No data in the Energy dashboard** - check `sensor.*_hours_in_last_import`. If it is 0, the portal has not published anything yet for the window.
- **Repairs: "No new water readings"** - the portal has published nothing for this meter for a week while sign-in still works. Check the usage page on nwl.co.uk; if it is empty there too, contact Northumbrian Water. Clears itself when readings return.
- **Repairs: "Water cost is in GBP"** - Home Assistant's currency is not GBP, so the Energy dashboard rejects the cost statistic. Set the currency to GBP, or leave cost out of the Energy dashboard.
- **Nothing at all for a new smart meter** - the portal takes a while to start publishing after installation. In my experience this can be months.

## Development

API notes, architecture and the test tools are documented separately in [the developer guide](docs/DEVELOPMENT.md).

## Unofficial

This is not affiliated with or endorsed by Northumbrian Water. It relies on undocumented endpoints that can change without warning.
