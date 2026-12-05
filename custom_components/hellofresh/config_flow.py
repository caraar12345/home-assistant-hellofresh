"""Config flow for HelloFresh (UK)."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import aiohttp
import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_PASSWORD
from pyhellofresh import (
    AuthenticationError,
    AuthToken,
    CloudflareBlockError,
    CustomerInfo,
    HelloFreshClient,
    HelloFreshError,
)

from .auth_token import token_to_dict
from .const import (
    CONF_CUSTOMER_PLAN_ID,
    CONF_CUSTOMER_UUID,
    CONF_EMAIL,
    CONF_FLARESOLVERR_URL,
    CONF_LEGACY_REFRESH_TOKEN,
    CONF_SUBSCRIPTION_ID,
    CONF_TOKEN,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

STEP_USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_EMAIL): str,
        vol.Required(CONF_PASSWORD): str,
        vol.Optional(CONF_FLARESOLVERR_URL): str,
    }
)


async def _async_validate(
    user_input: Mapping[str, Any],
) -> tuple[AuthToken | None, CustomerInfo | None, dict[str, str]]:
    """Log in with the form values; return (token, info, errors)."""
    try:
        async with HelloFreshClient(
            user_input[CONF_EMAIL],
            user_input[CONF_PASSWORD],
            flaresolverr_url=user_input.get(CONF_FLARESOLVERR_URL) or None,
        ) as client:
            token = await client.authenticate()
            info = await client.get_customer_info()
    except AuthenticationError:
        return None, None, {"base": "invalid_auth"}
    except CloudflareBlockError as err:
        # The message says why (status, cf-ray, page title); no secrets in it.
        _LOGGER.warning("HelloFresh login was blocked: %s", err)
        return None, None, {"base": "cloudflare_blocked"}
    except (HelloFreshError, aiohttp.ClientError):
        _LOGGER.exception("Error connecting to HelloFresh")
        return None, None, {"base": "cannot_connect"}
    except Exception:
        _LOGGER.exception("Unexpected error during HelloFresh login")
        return None, None, {"base": "unknown"}
    return token, info, {}


def _account_data(token: AuthToken, info: CustomerInfo) -> dict[str, Any]:
    return {
        CONF_SUBSCRIPTION_ID: info.active_subscription_id,
        CONF_CUSTOMER_PLAN_ID: info.customer_plan_ids[0] if info.customer_plan_ids else "",
        CONF_TOKEN: token_to_dict(token),
    }


class HelloFreshConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for HelloFresh (UK)."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            token, info, errors = await _async_validate(user_input)
            if token is not None and info is not None:
                await self.async_set_unique_id(info.uuid)
                self._abort_if_unique_id_configured()

                return self.async_create_entry(
                    title=f"{info.first_name} {info.last_name}",
                    data={
                        CONF_EMAIL: user_input[CONF_EMAIL],
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                        CONF_FLARESOLVERR_URL: user_input.get(CONF_FLARESOLVERR_URL) or None,
                        CONF_CUSTOMER_UUID: info.uuid,
                        **_account_data(token, info),
                    },
                )

        return self.async_show_form(
            step_id="user",
            data_schema=STEP_USER_SCHEMA,
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        reauth_entry = self._get_reauth_entry()

        if user_input is not None:
            token, info, errors = await _async_validate(user_input)
            if token is not None and info is not None:
                await self.async_set_unique_id(info.uuid)
                self._abort_if_unique_id_mismatch()
                data = {
                    **reauth_entry.data,
                    CONF_EMAIL: user_input[CONF_EMAIL],
                    CONF_PASSWORD: user_input[CONF_PASSWORD],
                    CONF_FLARESOLVERR_URL: user_input.get(CONF_FLARESOLVERR_URL) or None,
                    **_account_data(token, info),
                }
                data.pop(CONF_LEGACY_REFRESH_TOKEN, None)
                return self.async_update_reload_and_abort(reauth_entry, data=data)

        # Pre-fill email and FlareSolverr URL (never the password), so
        # re-entering only the password keeps the FlareSolverr URL.
        suggested = user_input or {
            CONF_EMAIL: reauth_entry.data.get(CONF_EMAIL),
            CONF_FLARESOLVERR_URL: reauth_entry.data.get(CONF_FLARESOLVERR_URL),
        }
        suggested = {k: v for k, v in suggested.items() if k != CONF_PASSWORD and v}
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=self.add_suggested_values_to_schema(STEP_USER_SCHEMA, suggested),
            description_placeholders={"title": reauth_entry.title},
            errors=errors,
        )
