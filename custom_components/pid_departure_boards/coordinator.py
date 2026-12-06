"""DataUpdateCoordinator — jeden na nástupiště (config subentry)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
import logging

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .auth_tracker import AuthFailureTracker
from .const import (
    AUTH_FAILURE_GRACE_MINUTES,
    CONF_LIMIT,
    CONF_ROUTES,
    CONF_SCAN_INTERVAL,
    CONF_STOP_ID,
    DEFAULT_LIMIT,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    FETCH_LIMIT_FACTOR,
    MIN_FETCH_LIMIT,
    MINUTES_AFTER,
)
from .shapes_cache import ShapesCache
from .stops_cache import StopsCache
from .golemio_api import (
    GolemioAuthError,
    GolemioClient,
    GolemioError,
    GolemioNotFoundError,
    GolemioRateLimitError,
)
from .models import (
    Departure,
    Infotext,
    filter_departures,
    parse_departures,
    parse_infotexts,
    reference_trips,
)
from .vehicles import VehiclePositionsCache

_LOGGER = logging.getLogger(__name__)


@dataclass
class PlatformData:
    """Výsledek jedné aktualizace."""

    departures: list[Departure] = field(default_factory=list)
    infotexts: list[Infotext] = field(default_factory=list)
    # linka → (trip_id, cíl) nejbližšího odjezdu; základ pro trasu a směr vozidel
    route_trips: dict[str, tuple[str, str | None]] = field(default_factory=dict)


async def async_fetch_platform(
    client: GolemioClient,
    stop_id: str,
    routes: set[str],
    limit: int,
) -> PlatformData:
    """Stáhne odjezdy a infotexty jednoho nástupiště (sdíleno službou `get_departures`)."""
    raw = await client.async_get_departures(
        [stop_id],
        minutes_after=MINUTES_AFTER,
        limit=max(limit * FETCH_LIMIT_FACTOR, MIN_FETCH_LIMIT),
    )
    parsed = parse_departures(raw)
    departures = filter_departures(parsed, routes, limit)
    infotexts = parse_infotexts(raw, {stop_id}, dt_util.utcnow())
    # před ořezem na `limit`, aby linka nezmizela jen proto, že se nevešla mezi odjezdy
    return PlatformData(departures, infotexts, reference_trips(parsed, routes))


class PlatformCoordinator(DataUpdateCoordinator[PlatformData]):
    """Odjezdy z jednoho nástupiště."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        subentry: ConfigSubentry,
        client: GolemioClient,
        default_interval: int,
    ) -> None:
        interval = subentry.data.get(CONF_SCAN_INTERVAL) or default_interval
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {subentry.title}",
            update_interval=timedelta(seconds=interval or DEFAULT_SCAN_INTERVAL),
        )
        self._client = client
        self.subentry = subentry
        # API vrátilo 404 → nástupiště nejspíš PID zrušilo nebo přečíslovalo
        self.stop_missing = False

    @property
    def stop_id(self) -> str:
        return self.subentry.data[CONF_STOP_ID]

    @property
    def _issue_id(self) -> str:
        return f"stop_not_found_{self.subentry.subentry_id}"

    @property
    def _auth_tracker(self) -> AuthFailureTracker:
        """Sdílený pro všechny zastávky a pokusy o setup (`hass.data`), ne per coordinator."""
        domain_data = self.hass.data.setdefault(DOMAIN, {})
        if "auth_tracker" not in domain_data:
            domain_data["auth_tracker"] = AuthFailureTracker(
                timedelta(minutes=AUTH_FAILURE_GRACE_MINUTES), dt_util.utcnow
            )
        return domain_data["auth_tracker"]

    async def _async_update_data(self) -> PlatformData:
        data = self.subentry.data
        entry_id = self.config_entry.entry_id
        try:
            result = await async_fetch_platform(
                self._client,
                self.stop_id,
                set(data.get(CONF_ROUTES) or []),
                int(data.get(CONF_LIMIT, DEFAULT_LIMIT)),
            )
        except GolemioAuthError as err:
            # Golemio vrací 401 občas i na platný klíč → reauth až při trvalém 401
            if self._auth_tracker.failed(entry_id):
                raise ConfigEntryAuthFailed(str(err)) from err
            raise UpdateFailed(f"Authentication failed ({err}), retrying") from err
        except GolemioNotFoundError as err:
            self.stop_missing = True
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                self._issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key="stop_not_found",
                translation_placeholders={"name": self.subentry.title, "stop_id": self.stop_id},
            )
            raise UpdateFailed(
                f"Platform {self.subentry.title} ({self.stop_id}) not found ({err}); "
                "it may no longer exist in the PID data"
            ) from err
        except GolemioRateLimitError as err:
            raise UpdateFailed(f"Rate limit exceeded: {err}") from err
        except GolemioError as err:
            raise UpdateFailed(str(err)) from err
        self._auth_tracker.ok(entry_id)
        self.stop_missing = False
        ir.async_delete_issue(self.hass, DOMAIN, self._issue_id)
        return result


@dataclass
class PidRuntimeData:
    """Runtime data config entry (`entry.runtime_data`)."""

    client: GolemioClient
    stops_cache: StopsCache
    shapes_cache: ShapesCache
    vehicles_cache: VehiclePositionsCache
    coordinators: dict[str, PlatformCoordinator] = field(default_factory=dict)


type PidConfigEntry = ConfigEntry[PidRuntimeData]
