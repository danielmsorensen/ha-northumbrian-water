"""The Northumbrian Water integration."""

from __future__ import annotations

import logging
from dataclasses import dataclass

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .api import (
    MeterInfo,
    NorthumbrianWaterClient,
    NWLApiError,
    NWLAuthError,
    NWLSessionError,
)
from .const import (
    CONF_ACCOUNT_ID,
    CONF_ADDRESS,
    CONF_COST_STATISTIC,
    CONF_LOOKBACK_DAYS,
    CONF_METER_SERIAL,
    CONF_PERSON_ID,
    CONF_PREMISE_ID,
    DEFAULT_COST_STATISTIC,
    DEFAULT_LOOKBACK_DAYS,
    DOMAIN,
)
from .coordinator import (
    ISSUE_KINDS,
    NorthumbrianWaterCoordinator,
    NorthumbrianWaterIncidentCoordinator,
    issue_id_for,
    state_store,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR, Platform.SENSOR]


@dataclass(slots=True)
class NorthumbrianWaterData:
    """Runtime data stored on the config entry."""

    client: NorthumbrianWaterClient
    coordinator: NorthumbrianWaterCoordinator
    incidents: NorthumbrianWaterIncidentCoordinator


type NorthumbrianWaterConfigEntry = ConfigEntry[NorthumbrianWaterData]


async def async_setup_entry(
    hass: HomeAssistant, entry: NorthumbrianWaterConfigEntry
) -> bool:
    """Set up Northumbrian Water from a config entry."""
    # A dedicated session keeps the portal's session cookies isolated from the
    # rest of Home Assistant's HTTP traffic. The cookie jar is passed explicitly
    # because the portal's usage endpoints authenticate against the server-side
    # session, so silently dropping cookies would break them.
    session = async_create_clientsession(hass, cookie_jar=aiohttp.CookieJar())
    client = NorthumbrianWaterClient(
        session,
        entry.data[CONF_EMAIL],
        entry.data[CONF_PASSWORD],
    )

    meter = MeterInfo(
        account_id=entry.data[CONF_ACCOUNT_ID],
        premise_id=entry.data[CONF_PREMISE_ID],
        person_id=entry.data[CONF_PERSON_ID],
        meter_serial=entry.data[CONF_METER_SERIAL],
        address=entry.data.get(CONF_ADDRESS),
    )

    # What the last run had imported, so the entities show it straight away
    # and the first refresh fetches only the days not yet settled.
    store = state_store(hass, entry.entry_id)
    saved = await store.async_load()

    coordinator = NorthumbrianWaterCoordinator(
        hass,
        entry,
        client,
        meter,
        entry.options.get(CONF_LOOKBACK_DAYS, DEFAULT_LOOKBACK_DAYS),
        store=store,
        saved=saved,
        write_cost=entry.options.get(CONF_COST_STATISTIC, DEFAULT_COST_STATISTIC),
    )

    try:
        # Logs in and selects this meter's account in the portal session, which
        # the usage endpoints need before they will return anything. While
        # the portal has the account locked it neither logs in nor fails: the
        # first refresh after the lock does it.
        await coordinator.async_bind_account()
    except NWLSessionError as err:
        # Checked first: it subclasses NWLAuthError but means the portal
        # dropped the session, which a retry fixes and a new password does not.
        raise ConfigEntryNotReady(str(err)) from err
    except NWLAuthError as err:
        raise ConfigEntryAuthFailed(str(err)) from err
    except NWLApiError as err:
        raise ConfigEntryNotReady(str(err)) from err

    # No refresh here: it needs the location, saved or from the background
    # import below. A failure only leaves the incident sensor unavailable until
    # the next poll.
    incidents = NorthumbrianWaterIncidentCoordinator(hass, entry, client, coordinator)
    entry.async_on_unload(
        coordinator.async_add_listener(incidents.async_readings_updated)
    )

    entry.runtime_data = NorthumbrianWaterData(
        client=client, coordinator=coordinator, incidents=incidents
    )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # With a saved location, polls now rather than after the import.
    incidents.async_readings_updated()

    # The login above has proven the credentials and the account. The history
    # import is one portal call per day, minutes for the 30 day first window,
    # so it runs in the background: the setup dialog closes and Home Assistant
    # finishes starting without waiting for it. The entities show the saved
    # state meanwhile, or stay unknown on a first install, and an auth failure
    # still starts reauth via the coordinator.
    entry.async_create_background_task(
        hass, coordinator.async_refresh(), f"{DOMAIN} history import"
    )
    # No update listener: the options flow subclasses OptionsFlowWithReload,
    # so Home Assistant reloads this entry itself when the options change.
    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: NorthumbrianWaterConfigEntry
) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(
    hass: HomeAssistant, entry: NorthumbrianWaterConfigEntry
) -> None:
    """Drop the entry's repair issues and saved state, which would outlive it."""
    for kind in ISSUE_KINDS:
        ir.async_delete_issue(
            hass, DOMAIN, issue_id_for(kind, entry.data[CONF_METER_SERIAL])
        )
    await state_store(hass, entry.entry_id).async_remove()
