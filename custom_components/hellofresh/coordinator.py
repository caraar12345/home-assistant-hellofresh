"""DataUpdateCoordinator for HelloFresh (UK)."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ServiceValidationError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from pyhellofresh import AuthenticationError, HelloFreshClient, HelloFreshError
from pyhellofresh.models import Recipe, UpcomingDelivery, WeeklyDelivery

from .auth_token import token_from_dict, token_to_dict
from .const import (
    CONF_CUSTOMER_PLAN_ID,
    CONF_EMAIL,
    CONF_FLARESOLVERR_URL,
    CONF_LEGACY_REFRESH_TOKEN,
    CONF_SUBSCRIPTION_ID,
    CONF_TOKEN,
    DOMAIN,
    UPDATE_INTERVAL_HOURS,
)

_LOGGER = logging.getLogger(__name__)


type HelloFreshConfigEntry = ConfigEntry[HelloFreshCoordinator]


@dataclass
class HelloFreshData:
    """Combined data fetched from HelloFresh."""

    last_delivery: WeeklyDelivery | None
    next_delivery: UpcomingDelivery | None
    next_changeable: UpcomingDelivery | None
    # Full recipes for the meals above, by Meal.id. A recipe that couldn't be
    # fetched is missing; the sensors then show the meal without its details.
    recipes: dict[str, Recipe] = field(default_factory=dict)


class HelloFreshCoordinator(DataUpdateCoordinator[HelloFreshData]):
    """Coordinator that fetches HelloFresh meal data."""

    config_entry: HelloFreshConfigEntry

    def __init__(self, hass: HomeAssistant, entry: HelloFreshConfigEntry) -> None:
        # Passing config_entry also makes HA call async_shutdown when the entry
        # unloads or its setup fails (e.g. ConfigEntryNotReady).
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(hours=UPDATE_INTERVAL_HOURS),
        )
        self._client = HelloFreshClient(
            email=entry.data[CONF_EMAIL],
            password=entry.data[CONF_PASSWORD],
            flaresolverr_url=entry.data.get(CONF_FLARESOLVERR_URL),
        )
        # Reuse the token from the last run so a restart doesn't log in again.
        if (token := token_from_dict(entry.data.get(CONF_TOKEN))) is not None:
            self._client.set_token(token)
        self._subscription_id: int | None = entry.data.get(CONF_SUBSCRIPTION_ID)
        self._customer_plan_id: str = entry.data.get(CONF_CUSTOMER_PLAN_ID) or ""
        # Re-read the account IDs once per setup, so a new subscription or plan
        # (or an entry created without a plan ID) is picked up on reload.
        self._account_checked = False
        # Recipes rarely change, so each is fetched once and kept while one of
        # the sensors' boxes still contains it.
        self._recipes: dict[str, Recipe] = {}
        self._recipe_failures: set[str] = set()

    async def async_shutdown(self) -> None:
        """Stop scheduled refreshes and close the underlying HTTP session."""
        await super().async_shutdown()
        await self._client.close()

    async def _async_update_data(self) -> HelloFreshData:
        try:
            try:
                data = await self._fetch()
            except AuthenticationError:
                # pyhellofresh already retries a rejected API call with a fresh
                # login; one more full login here tells a wrong password
                # (reauth) apart from an API that keeps refusing a valid one.
                _LOGGER.debug("HelloFresh rejected the token, logging in again")
                try:
                    await self._client.authenticate()
                except AuthenticationError as err:
                    raise ConfigEntryAuthFailed(
                        "HelloFresh credentials are no longer valid"
                    ) from err
                data = await self._fetch()
            data.recipes = await self._async_fetch_recipes(data)
            return data
        except AuthenticationError as err:
            raise UpdateFailed(
                f"HelloFresh rejected a fresh login token: {err}"
            ) from err
        except HelloFreshError as err:
            raise UpdateFailed(f"HelloFresh API error: {err}") from err
        except aiohttp.ClientError as err:
            raise UpdateFailed(f"Network error communicating with HelloFresh: {err}") from err
        finally:
            # Save a token the client obtained or rotated, even if a later call failed.
            self._async_save_entry_data()

    async def _fetch(self) -> HelloFreshData:
        if (
            not self._account_checked
            or self._subscription_id is None
            or not self._customer_plan_id
        ):
            await self._async_refresh_account_ids()

        if self._subscription_id is None:
            # No active subscription (e.g. cancelled): nothing to show.
            return HelloFreshData(None, None, None)

        last_delivery = await self._client.get_last_delivery(self._subscription_id)

        if not self._customer_plan_id:
            # The menu endpoint needs a plan ID; don't send an empty one.
            return HelloFreshData(last_delivery, None, None)

        next_delivery = await self._client.get_upcoming_delivery(
            self._subscription_id, self._customer_plan_id
        )

        # Avoid a duplicate menu fetch: if next_delivery hasn't passed its
        # cutoff yet, it is itself the next changeable delivery.
        next_changeable: UpcomingDelivery | None = None
        if next_delivery is not None:
            cutoff = next_delivery.cutoff_date
            if cutoff.tzinfo is None:
                cutoff = cutoff.replace(tzinfo=UTC)
            if datetime.now(tz=UTC) < cutoff:
                next_changeable = next_delivery
            else:
                next_changeable = await self._client.get_next_changeable_delivery(
                    self._subscription_id, self._customer_plan_id
                )

        return HelloFreshData(last_delivery, next_delivery, next_changeable)

    async def _async_fetch_recipes(self, data: HelloFreshData) -> dict[str, Recipe]:
        """Return the recipes for every meal in ``data``, fetching only new ones.

        A failed fetch is logged and retried on the next update; it never fails
        the update, so the delivery sensors keep working without recipe details.
        """
        meal_ids = list(
            dict.fromkeys(
                meal.id
                for delivery in (data.last_delivery, data.next_delivery, data.next_changeable)
                if delivery is not None
                for meal in delivery.meals
                if meal.id
            )
        )
        # Forget recipes no box contains any more.
        self._recipes = {i: r for i, r in self._recipes.items() if i in meal_ids}
        missing = [i for i in meal_ids if i not in self._recipes]
        if missing:
            # get_recipe caps concurrency itself; fetch one by one so a single
            # broken recipe doesn't lose the others (get_recipes is all or nothing).
            results = await asyncio.gather(
                *(self._client.get_recipe(i) for i in missing), return_exceptions=True
            )
            for recipe_id, result in zip(missing, results, strict=True):
                if isinstance(result, Recipe):
                    self._recipes[recipe_id] = result
                    self._recipe_failures.discard(recipe_id)
                # TimeoutError: aiohttp's total timeout isn't a ClientError.
                elif isinstance(result, (HelloFreshError, aiohttp.ClientError, TimeoutError)):
                    # Warn once per recipe; an hourly repeat would only be noise.
                    log = _LOGGER.debug if recipe_id in self._recipe_failures else _LOGGER.warning
                    log(
                        "Could not fetch HelloFresh recipe %s; its meal is shown "
                        "without recipe details until a later update succeeds: %s",
                        recipe_id,
                        result,
                    )
                    self._recipe_failures.add(recipe_id)
                elif isinstance(result, BaseException):
                    raise result
        return dict(self._recipes)

    async def async_get_recipe(self, recipe_id: str) -> Recipe:
        """Return one recipe, from the cache if a sensor's box contains it."""
        if (recipe := self._recipes.get(recipe_id)) is not None:
            return recipe
        try:
            return await self._client.get_recipe(recipe_id)
        finally:
            self._async_save_entry_data()

    async def async_get_recipes_for_week(self, when: Any) -> list[Recipe]:
        """Return the recipes in the box for ``when`` (see pyhellofresh)."""
        if self._subscription_id is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="no_subscription"
            )
        try:
            return await self._client.get_recipes_for_week(
                when,
                # None makes the library look the IDs up itself.
                subscription_id=self._subscription_id,
                customer_plan_id=self._customer_plan_id or None,
            )
        finally:
            self._async_save_entry_data()

    async def _async_refresh_account_ids(self) -> None:
        info = await self._client.get_customer_info()
        self._account_checked = True
        if info.active_subscription_id is None and self._subscription_id is not None:
            _LOGGER.warning(
                "The HelloFresh account has no active subscription; sensors will be empty"
            )
        self._subscription_id = info.active_subscription_id
        self._customer_plan_id = info.customer_plan_ids[0] if info.customer_plan_ids else ""

    @callback
    def _async_save_entry_data(self) -> None:
        """Write the current token and account IDs to the entry if they changed."""
        data: dict[str, Any] = dict(self.config_entry.data)
        data.pop(CONF_LEGACY_REFRESH_TOKEN, None)
        if (token := self._client.token) is not None:
            data[CONF_TOKEN] = token_to_dict(token)
        data[CONF_SUBSCRIPTION_ID] = self._subscription_id
        data[CONF_CUSTOMER_PLAN_ID] = self._customer_plan_id
        if data != self.config_entry.data:
            self.hass.config_entries.async_update_entry(self.config_entry, data=data)
