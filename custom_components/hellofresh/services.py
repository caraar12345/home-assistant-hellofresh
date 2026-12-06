"""Response-only actions for HelloFresh (UK): full recipe details."""

from __future__ import annotations

import re
from datetime import date
from functools import partial
from typing import Any

import aiohttp
import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util
from pyhellofresh import HelloFreshError, Recipe, Utensil

from .const import DOMAIN
from .coordinator import HelloFreshCoordinator

SERVICE_GET_RECIPE = "get_recipe"
SERVICE_GET_RECIPES_FOR_WEEK = "get_recipes_for_week"

# Not in homeassistant.const until after 2024.11.
ATTR_CONFIG_ENTRY_ID = "config_entry_id"
ATTR_RECIPE_ID = "recipe_id"
ATTR_SERVINGS = "servings"
ATTR_WEEK = "week"

_WEEK_KEYWORDS = ("last", "latest", "next", "upcoming")
_ISO_WEEK_RE = re.compile(r"^\d{4}-[Ww]\d{2}$")

_SERVINGS = vol.All(vol.Coerce(int), vol.Range(min=1))

GET_RECIPE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Required(ATTR_RECIPE_ID): vol.All(cv.string, vol.Length(min=1)),
        vol.Optional(ATTR_SERVINGS): _SERVINGS,
    }
)

GET_RECIPES_FOR_WEEK_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Required(ATTR_WEEK): vol.All(cv.string, vol.Length(min=1)),
        vol.Optional(ATTR_SERVINGS): _SERVINGS,
    }
)


def async_setup_services(hass: HomeAssistant) -> None:
    """Register the integration's actions (once, from async_setup)."""
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_RECIPE,
        partial(_async_get_recipe, hass),
        schema=GET_RECIPE_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_RECIPES_FOR_WEEK,
        partial(_async_get_recipes_for_week, hass),
        schema=GET_RECIPES_FOR_WEEK_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )


async def _async_get_recipe(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    coordinator = _get_coordinator(hass, call)
    recipe_id: str = call.data[ATTR_RECIPE_ID]
    try:
        recipe = await coordinator.async_get_recipe(recipe_id)
    except (HelloFreshError, aiohttp.ClientError, TimeoutError) as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="api_error",
            translation_placeholders={"error": str(err)},
        ) from err
    return recipe_to_dict(recipe, call.data.get(ATTR_SERVINGS))


async def _async_get_recipes_for_week(
    hass: HomeAssistant, call: ServiceCall
) -> ServiceResponse:
    coordinator = _get_coordinator(hass, call)
    when = _parse_week(call.data[ATTR_WEEK])
    try:
        recipes = await coordinator.async_get_recipes_for_week(when)
    except ValueError as err:
        # No plan ID for a week not yet delivered, or no active subscription.
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="week_unavailable",
            translation_placeholders={"error": str(err)},
        ) from err
    except (HelloFreshError, aiohttp.ClientError, TimeoutError) as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="api_error",
            translation_placeholders={"error": str(err)},
        ) from err
    servings = call.data.get(ATTR_SERVINGS)
    return {"recipes": [recipe_to_dict(r, servings) for r in recipes]}


def _get_coordinator(hass: HomeAssistant, call: ServiceCall) -> HelloFreshCoordinator:
    """The coordinator of the entry the call names, or the only loaded one."""
    if entry_id := call.data.get(ATTR_CONFIG_ENTRY_ID):
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != DOMAIN:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="entry_not_found",
                translation_placeholders={"entry_id": entry_id},
            )
        if entry.state is not ConfigEntryState.LOADED:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="entry_not_loaded",
                translation_placeholders={"title": entry.title},
            )
        return entry.runtime_data

    loaded = [
        e
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.state is ConfigEntryState.LOADED
    ]
    if not loaded:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_entries")
    if len(loaded) > 1:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="multiple_entries"
        )
    return loaded[0].runtime_data


def _parse_week(value: str) -> str | date:
    """Turn the action's ``week`` text into what pyhellofresh accepts."""
    text = value.strip()
    if text.lower() in _WEEK_KEYWORDS:
        return text.lower()
    if _ISO_WEEK_RE.match(text):
        return text.upper()
    if (day := dt_util.parse_date(text)) is not None:
        return day
    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="invalid_week",
        translation_placeholders={"week": value},
    )


def recipe_to_dict(recipe: Recipe, servings: int | None = None) -> dict[str, Any]:
    """A JSON-safe view of a recipe for an action response.

    With ``servings``, each ingredient has ``amount`` and ``unit`` for that
    many people (both None if the recipe has no quantities for that count);
    without it, ``amounts`` maps every available serving count (as a string)
    to ``{amount, unit}``.
    """
    allergen_names = {a.id: a.name for a in recipe.allergens}
    # ingredient id -> serving count -> (amount, unit)
    amounts: dict[str, dict[int, tuple[float | None, str | None]]] = {}
    for count, lines in recipe.yields.items():
        for line in lines:
            amounts.setdefault(line.ingredient.id, {})[count] = (line.amount, line.unit)

    ingredients: list[dict[str, Any]] = []
    for ingredient in recipe.ingredients:
        item: dict[str, Any] = {
            "id": ingredient.id,
            "name": ingredient.name,
            "shipped": ingredient.shipped,
            "allergens": [
                allergen_names[a] for a in ingredient.allergens if a in allergen_names
            ],
            "image_url": ingredient.image_url,
        }
        by_count = amounts.get(ingredient.id, {})
        if servings is not None:
            item["amount"], item["unit"] = by_count.get(servings, (None, None))
        else:
            item["amounts"] = {
                str(count): {"amount": amount, "unit": unit}
                for count, (amount, unit) in sorted(by_count.items())
            }
        ingredients.append(item)

    data: dict[str, Any] = {
        "id": recipe.id,
        "name": recipe.name,
        "headline": recipe.headline,
        "description": recipe.description,
        "image_url": recipe.image_url,
        "website_url": recipe.website_url,
        "card_url": recipe.card_url,
        "prep_time_minutes": recipe.prep_time_minutes,
        "total_time_minutes": recipe.total_time_minutes,
        "difficulty": recipe.difficulty,
        "average_rating": recipe.average_rating,
        "ratings_count": recipe.ratings_count,
        "available_servings": recipe.available_servings,
    }
    if servings is not None:
        data["servings"] = servings
    data.update(
        {
            "allergens": [a.name for a in recipe.allergens if not a.traces_of],
            "may_contain": [a.name for a in recipe.allergens if a.traces_of],
            "ingredients": ingredients,
            "nutrition": [
                {"name": n.name, "amount": n.amount, "unit": n.unit} for n in recipe.nutrition
            ],
            "steps": [
                {
                    "index": step.index,
                    "instructions": step.instructions_markdown,
                    "image_urls": step.image_urls,
                    "utensils": [_utensil(u) for u in step.utensils],
                }
                for step in recipe.steps
            ],
            "utensils": [_utensil(u) for u in recipe.utensils],
            "tags": [t.name for t in recipe.tags],
            "cuisines": [c.name for c in recipe.cuisines],
        }
    )
    return data


def _utensil(utensil: Utensil) -> dict[str, str]:
    """``type`` is HelloFresh's stable slug (e.g. ``large-frying-pan``)."""
    return {"name": utensil.name, "type": utensil.type}
