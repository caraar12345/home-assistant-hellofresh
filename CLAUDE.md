# home-assistant-hellofresh

HACS custom component for Home Assistant. Polls the HelloFresh UK API via `pyhellofresh-uk` and exposes three sensor entities.

## Project layout

```
custom_components/hellofresh/
  manifest.json      # HA manifest — version, requirements (pyhellofresh-uk==x.y.z), iot_class
  const.py           # Domain + config entry key constants
  auth_token.py      # AuthToken <-> JSON dict for the config entry (ISO 8601 dates)
  config_flow.py     # UI config flow (email, password, optional FlareSolverr URL)
  coordinator.py     # DataUpdateCoordinator[HelloFreshData] — fetches both sensors' data
  sensor.py          # Three sensor entities
  strings.json       # Translation source (entity names, config flow labels/errors)
  translations/en.json  # English translations (must mirror strings.json — HA frontend uses this)
hacs.json            # HACS metadata
```

## Sensors

### `sensor.hellofresh_last_delivery`
- **State**: number of meals in the most recently delivered box
- **Unit**: `meals`
- **Attributes**: `week` (ISO week string), `meals` (list of `{name, headline, image_url, website_url, pdf_url, category}`)

### `sensor.hellofresh_next_delivery`
- **State**: `SensorDeviceClass.TIMESTAMP` — the **delivery datetime** of the next scheduled delivery
- **Attributes**: `week`, `status`, `cutoff_date`, `delivery_date`, `meals`

### `sensor.hellofresh_next_changeable_delivery`
- **State**: `SensorDeviceClass.TIMESTAMP` — the **cutoff datetime** (deadline to change the order)
- **Attributes**: `week`, `cutoff_date`, `delivery_date`, `meals` (currently selected meals)
- Returns `None` when all upcoming deliveries are past their cutoff

The two upcoming-delivery sensors are `None` while the entry has no `customer_plan_id` (the menu endpoint needs it), and all three are `None` while the account has no active subscription.

## Coordinator data model

```python
@dataclass
class HelloFreshData:
    last_delivery: WeeklyDelivery | None       # from get_last_delivery()
    next_delivery: UpcomingDelivery | None     # from get_upcoming_delivery()
    next_changeable: UpcomingDelivery | None   # from get_next_changeable_delivery() (or reuses next_delivery if cutoff not yet passed)
```

### Account IDs

On the first update after each setup/reload, and on any update while `subscription_id` or `customer_plan_id` is missing, the coordinator calls `get_customer_info()` and takes `active_subscription_id` (may be `None`: no active subscription) and the first `customerPlanIds` entry. Changes are written back to the entry, so entries created before v0.1.5 (empty `customer_plan_id`) heal themselves and a new subscription is picked up on reload.

### Authentication and token reuse

- Setup and reauth store the full `AuthToken` under `token` (`auth_token.token_to_dict`: dates as ISO 8601). The coordinator passes it to `client.set_token()` on start, so a restart doesn't log in again. Missing, partial or naive-dated token data is ignored (`token_from_dict` returns `None`) and the client logs in normally.
- After every update (success or failure) the coordinator compares `client.token` with the stored one and saves a new or rotated token with `async_update_entry`; it also drops the legacy `refresh_token` key written before 0.2.1. There is no update listener, so this never reloads the entry.
- `pyhellofresh-uk` >= 0.2.1 retries an API 401 once with a fresh login. If a data call still raises `AuthenticationError`, the coordinator calls `authenticate()` once: if that raises `AuthenticationError` (HTTP 401 on `/gw/login`, i.e. wrong email/password) it raises `ConfigEntryAuthFailed` and HA starts reauth (polling stops until it's done). Otherwise it retries the data calls once; an `AuthenticationError` then is `UpdateFailed`, not reauth, because the credentials just worked.
- Any other `HelloFreshError` (including `CloudflareBlockError`) or `aiohttp.ClientError` is `UpdateFailed`.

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

## Library dependency

The component requires `pyhellofresh-uk`. Version is pinned in `manifest.json` under `requirements`. When bumping the library version, update both `manifest.json` and reinstall in the HA devcontainer.

The component needs `pyhellofresh-uk` >= 0.2.1 for `HelloFreshClient.token`, the API 401 retry and `CustomerInfo.active_subscription_id: int | None`.

Entries created before v0.1.5 have an empty `customer_plan_id`; the coordinator fills it in on the first update (see Account IDs), so they no longer need re-creating.

## Translations

Both `strings.json` and `translations/en.json` must be kept in sync — HA loads `translations/en.json` at runtime for the frontend. `strings.json` is the source of truth for the backend/config flow.

## HACS

`hacs.json` sets `content_in_root: false` (component is under `custom_components/`). Minimum HA version: `2024.1.0`.
