# home-assistant-hellofresh

HACS custom component for Home Assistant. Polls the HelloFresh UK API via `pyhellofresh-uk`, exposes three sensor entities and two response-only actions for full recipe details.

## Project layout

```
custom_components/hellofresh/
  manifest.json      # HA manifest — version, requirements (pyhellofresh-uk==x.y.z), iot_class
  const.py           # Domain + config entry key constants
  auth_token.py      # AuthToken <-> JSON dict for the config entry (ISO 8601 dates)
  __init__.py        # async_setup registers the actions; entry setup/unload; coordinator lives in entry.runtime_data
  config_flow.py     # UI config flow (email, password, optional FlareSolverr URL) + reauth
  coordinator.py     # DataUpdateCoordinator[HelloFreshData] — fetches all sensors' data; HelloFreshConfigEntry type
  sensor.py          # Three sensor entities
  services.py        # Response-only actions get_recipe / get_recipes_for_week; recipe_to_dict
  services.yaml      # Action fields and selectors (names/descriptions are in strings.json)
  strings.json       # Translation source (entity names, config flow labels/errors)
  translations/en.json  # English translations (must mirror strings.json — HA frontend uses this)
hacs.json            # HACS metadata
.github/workflows/release.yml  # Auto-release on push to main when the manifest version is new
.github/workflows/bump-library.yml  # Pins each new pyhellofresh-uk release and pushes the bump to main
```

## Sensors

### `sensor.hellofresh_last_delivery`
- **State**: number of meals in the most recently delivered box
- **Unit**: `meals`
- **Attributes**: `week` (ISO week string), `meals` (list of meal dicts, see below)

### `sensor.hellofresh_next_delivery`
- **State**: `SensorDeviceClass.TIMESTAMP` — the **delivery datetime** of the next scheduled delivery
- **Attributes**: `week`, `status`, `cutoff_date`, `delivery_date`, `meals`

### `sensor.hellofresh_next_changeable_delivery`
- **State**: `SensorDeviceClass.TIMESTAMP` — the **cutoff datetime** (deadline to change the order)
- **Attributes**: `week`, `cutoff_date`, `delivery_date`, `meals` (currently selected meals)
- Returns `None` when all upcoming deliveries are past their cutoff

### Meal attributes

Every sensor's `meals` entries are `{id, name, headline, image_url, website_url, pdf_url, category, prep_time_minutes, total_time_minutes, calories, difficulty, allergens, may_contain, utensils}`. `id` is the recipe ID for `hellofresh.get_recipe`. `calories` (the `Energy (kcal)` nutrient), `difficulty`, `allergens`, `may_contain` (allergens with `traces_of`) and `utensils` (names) come from the full recipe and are `None` while it couldn't be fetched; the two times then fall back to the meal's own `prep_time`/`total_time`. Keep these small: attributes go to the recorder, and the full recipe belongs in the actions.

The two upcoming-delivery sensors are `None` while the entry has no `customer_plan_id` (the menu endpoint needs it), and all three are `None` while the account has no active subscription.

## Coordinator data model

```python
@dataclass
class HelloFreshData:
    last_delivery: WeeklyDelivery | None       # from get_last_delivery()
    next_delivery: UpcomingDelivery | None     # from get_upcoming_delivery()
    next_changeable: UpcomingDelivery | None   # from get_next_changeable_delivery() (or reuses next_delivery if cutoff not yet passed)
    recipes: dict[str, Recipe]                 # full recipes for the meals above, by Meal.id
```

### Recipe cache

After the deliveries, `_async_fetch_recipes()` fetches the recipe of every meal in the three boxes that isn't cached yet, one `get_recipe()` each (gathered with `return_exceptions`, so one broken recipe doesn't lose the others; the library caps concurrency at 4). Recipes no box contains any more are dropped. A failed recipe (`HelloFreshError`, `aiohttp.ClientError`, or `TimeoutError`, which aiohttp raises for its total timeout and isn't a `ClientError`) never fails the update: it is logged at WARNING the first time and DEBUG on later retries, and retried on every update until it succeeds.

### Account IDs

On the first update after each setup/reload, and on any update while `subscription_id` or `customer_plan_id` is missing, the coordinator calls `get_customer_info()` and takes `active_subscription_id` (may be `None`: no active subscription) and the first `customerPlanIds` entry. Changes are written back to the entry, so entries created before v0.1.5 (empty `customer_plan_id`) heal themselves and a new subscription is picked up on reload.

### Authentication and token reuse

- Setup and reauth store the full `AuthToken` under `token` (`auth_token.token_to_dict`: dates as ISO 8601). The coordinator passes it to `client.set_token()` on start, so a restart doesn't log in again. Missing, partial or naive-dated token data is ignored (`token_from_dict` returns `None`) and the client logs in normally.
- After every update (success or failure) the coordinator compares `client.token` with the stored one and saves a new or rotated token with `async_update_entry`; it also drops the legacy `refresh_token` key written before 0.2.1. There is no update listener, so this never reloads the entry.
- `pyhellofresh-uk` >= 0.2.1 retries an API 401 once with a fresh login. If a data call still raises `AuthenticationError`, the coordinator calls `authenticate()` once: if that raises `AuthenticationError` (HTTP 401 on `/gw/login`, i.e. wrong email/password) it raises `ConfigEntryAuthFailed` and HA starts reauth (polling stops until it's done). Otherwise it retries the data calls once; an `AuthenticationError` then is `UpdateFailed`, not reauth, because the credentials just worked.
- Any other `HelloFreshError` (including `CloudflareBlockError`) or `aiohttp.ClientError` is `UpdateFailed`.

## Setup, unload and config flow

- `async_setup_entry` builds the coordinator, runs the first refresh and stores it in `entry.runtime_data` (`HelloFreshConfigEntry = ConfigEntry[HelloFreshCoordinator]`); there is no `hass.data[DOMAIN]`.
- The coordinator is created with `config_entry=entry`, so HA registers its `async_shutdown` on the entry: it runs on unload and also when setup fails (`ConfigEntryNotReady`, `ConfigEntryAuthFailed`), which closes the client's aiohttp session. Don't add a second `entry.async_on_unload(coordinator.async_shutdown)`. The override must keep calling `super().async_shutdown()` (cancels the scheduled refresh, debouncer and stop listener).
- User and reauth steps share `_async_validate()` (login + `get_customer_info()`). A `CloudflareBlockError` is logged at WARNING with its message (status, cf-ray, page title; no secrets).
- Reauth (`reauth_confirm`) pre-fills email and FlareSolverr URL from the entry (never the password), aborts with `unique_id_mismatch` for a different account, and on success rewrites the entry with the new credentials, account IDs and token (`async_update_reload_and_abort(data=...)`, legacy `refresh_token` removed) and reloads it.

## Actions

Both are `SupportsResponse.ONLY`, registered in `async_setup` (with `CONFIG_SCHEMA = cv.config_entry_only_config_schema`), so they exist even with no entry loaded. `config_entry_id` is optional while exactly one entry is loaded; `ATTR_CONFIG_ENTRY_ID` is defined in `services.py` because `homeassistant.const` doesn't have it in 2024.11, and handlers get `hass` via `functools.partial` because `ServiceCall.hass` is newer than 2024.11.

- `hellofresh.get_recipe` (`recipe_id`, optional `servings`): one recipe, served from the coordinator's cache when a sensor's box contains it.
- `hellofresh.get_recipes_for_week` (`week`, optional `servings`): returns `{"recipes": [...]}`. `week` is `last`/`latest`/`next`/`upcoming` (any case), `YYYY-Www` (any case `w`) or a date `YYYY-MM-DD` in the *cooking* week. It passes the coordinator's subscription and plan IDs to the library so it doesn't fetch customer info again; with no active subscription it raises `no_subscription`.

`recipe_to_dict()` builds the response: `{id, name, headline, description, image_url, website_url, card_url, prep_time_minutes, total_time_minutes, difficulty, average_rating, ratings_count, available_servings, [servings], allergens, may_contain, ingredients, nutrition, steps, utensils, tags, cuisines}`. `description` and step `instructions` are the library's safe Markdown. Utensils, at recipe level and per step, are `{name, type}` (`type` is HelloFresh's stable slug, e.g. `large-frying-pan`). Each ingredient is `{id, name, shipped, allergens (names), image_url}` plus `amount`/`unit` for `servings` (both `None` if the recipe has no quantities for that count) or, without `servings`, `amounts: {"2": {amount, unit}, ...}`.

Errors are translated (`exceptions` in `strings.json`): bad input, a missing/unloaded entry and the library's `ValueError`s (no plan ID for an upcoming week) are `ServiceValidationError`; `HelloFreshError`/`aiohttp.ClientError`/`TimeoutError` are `HomeAssistantError` (`api_error`). The coordinator saves a rotated token after each action call.

## Config entry data keys

Defined in `const.py`:

| Key | Description |
|-----|-------------|
| `email` | HelloFresh account email |
| `password` | Account password (stored in HA secrets) |
| `flaresolverr_url` | Optional FlareSolverr instance URL |
| `subscription_id` | Active subscription ID (int, or `None` with no active subscription); refreshed by the coordinator |
| `customer_plan_id` | First entry from `customerPlanIds` (`""` if none) — needed for menu API; refreshed by the coordinator |
| `customer_uuid` | UUID used as device identifier and unique_id prefix |
| `token` | Full `AuthToken` dict (`access_token`, `refresh_token`, `token_type`, `expires_at`, `refresh_expires_at`, `customer_id`), reused on restart and updated when rotated |

## Checks

There is no test suite in this repo. Before committing, at least run:

```bash
python3 -m py_compile custom_components/hellofresh/*.py
cmp custom_components/hellofresh/strings.json custom_components/hellofresh/translations/en.json
```

For behaviour changes, test against the minimum HA version (2024.11.0) with `pytest-homeassistant-custom-component` and a fake `HelloFreshClient` patched into `custom_components.hellofresh.coordinator` and `.config_flow`.

## Library dependency

The component requires `pyhellofresh-uk`. Version is pinned in `manifest.json` under `requirements`. When bumping the library version, update both `manifest.json` and reinstall in the HA devcontainer.

The component needs `pyhellofresh-uk` >= 0.2.1 for `HelloFreshClient.token`, the API 401 retry and `CustomerInfo.active_subscription_id: int | None`.

Entries created before v0.1.5 have an empty `customer_plan_id`; the coordinator fills it in on the first update (see Account IDs), so they no longer need re-creating.

## Translations

Both `strings.json` and `translations/en.json` must be kept identical — HA loads `translations/en.json` at runtime for the frontend. `strings.json` is the source of truth; after editing it, `cp strings.json translations/en.json`. Every action, action field and translated exception (`services`, `exceptions`) needs a string too. Every flow abort reason and step needs a string (`already_configured`, `reauth_successful`, `unique_id_mismatch`; steps `user`, `reauth_confirm`). Custom integrations can't use `[%key:...%]` references, so write the text out.

## HACS

`hacs.json` sets `content_in_root: false` (component is under `custom_components/`). Minimum HA version: `2024.11.0`, the first release with the reauth helpers used (`_get_reauth_entry`, `_abort_if_unique_id_mismatch`, `async_update_reload_and_abort(data_updates=...)`) and requiring Python 3.12, which `pyhellofresh-uk` needs.

## Releasing

`main` has a ruleset: changes land only through pull requests (no direct pushes, force pushes or deletion). Only deploy keys bypass it, and the only deploy key is `BUMP_DEPLOY_KEY`, used by `bump-library.yml`.

Bump `version` in `manifest.json` in a PR and merge it. `.github/workflows/release.yml` runs on every push to `main` and checks whether tag `v<version>` exists. If not, it checks that `translations/en.json` matches `strings.json` and that the pinned `pyhellofresh-uk` version is on PyPI (release the library first), then creates the tag and a GitHub release, which HACS installs from. Pushes that don't change the version stop after the check. `workflow_dispatch` reruns it by hand. Don't create tags or releases by hand.

Release notes: if the only change since the previous tag is the `version` and `requirements` lines of `manifest.json`, the notes say so and copy the release notes of every `pyhellofresh-uk` release in between. Otherwise Claude Haiku 5.5 writes them (`claude -p --model claude-haiku-5-5 --tools ""`, Claude Code pinned in the workflow) from the commits, diffstat and `custom_components/`+`hacs.json` diff, authenticating with the `CLAUDE_OAUTH_TOKEN` secret (a `claude setup-token` token). If Claude fails, the notes fall back to the commit list.

### Library bumps

`bump-library.yml` runs when the library's release workflow sends a `pyhellofresh-uk-released` repository_dispatch (with the version), daily at 06:17 UTC as a fallback, or by hand (optional version). If the version is newer than the pin, it waits for PyPI to serve it, updates the pin, bumps the integration's patch version (unless `main` already carries an untagged version) and pushes to `main` with the deploy key. Deploy-key pushes trigger workflows (`GITHUB_TOKEN` pushes don't), so `release.yml` then releases it.
