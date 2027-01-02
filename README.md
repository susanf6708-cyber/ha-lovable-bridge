# HA Lovable Bridge

A small Home Assistant app that exposes selected Home Assistant entity metadata and allowlisted sensor data to a trusted Lovable backend.

## Version

1.10.1

## Features in this version

- B2.1 adds opt-in light command endpoints with short-lived signed, single-use plans. Commands are limited to allowlisted Matter light entities and verified direct light-group members. The appserver must separately authorize the real admin role; bridge API/admin keys alone do not authorize a user.
- Light commands support on/off, brightness, color temperature and color where the entity capabilities allow it. Plans are revalidated at execution, replay protection is persistent under `/data`, and uncertain transport outcomes are never retried automatically.
- Light control is disabled in the appserver by default and requires explicit `HA_LIGHT_CONTROL_ENABLED=true`. Installing this bridge version alone does not activate dashboard controls.
- Matter switch control adds separate `switch.*` on/off endpoints. Only entities verified as Matter devices and explicitly approved for both reading and control in the stored allowlist can be controlled. Both switch endpoints require `X-API-Key` and `X-Admin-Key`; commands use the same short-lived signed, single-use plan store and replay protection as light control. No generic Home Assistant service proxy is exposed.
- Switch control is additionally gated by the Lovable appserver feature flag `HA_MATTER_SWITCH_CONTROL_ENABLED`, which is disabled by default. Installing this bridge version alone does not activate dashboard switch controls.
- Vacuum support adds `GET /api/vacuums` (read-only state, battery, fan speed and status for read-approved `vacuum.*` entities) and `start`/`pause`/`stop`/`return_to_base` command endpoints. Vacuums are not Matter devices, so instead of Matter identity every plan and execution revalidates that the entity exists in the registry, is not disabled, is approved for reading and control with the requested command, and reports a known vacuum state; `unavailable`/`unknown` fail closed. Both command endpoints require `X-API-Key` and `X-Admin-Key` and use the same short-lived signed, single-use plan store and replay protection as light control. No generic Home Assistant service proxy is exposed.
- Vacuum control should likewise be gated by a Lovable appserver feature flag (for example `HA_VACUUM_CONTROL_ENABLED`, disabled by default) before dashboard controls are activated. Installing this bridge version alone does not activate dashboard vacuum controls.
- Automation and scene read support adds `GET /api/automations` and `GET /api/scenes` (read-only state for read-approved `automation.*` and `scene.*` entities). Both require `X-API-Key`, return only allowlisted entities, and never call Home Assistant services: enabling, disabling or triggering automations and activating scenes are not implemented, and no generic Home Assistant service proxy is exposed.

- `GET /api/energy/consumption` returns read-approved SaveEye daily and month-to-date energy consumption from cumulative-energy statistics. Daily values use five-minute statistics; month-to-date values use hourly long-term statistics. If the sensor was added after the calendar period began, the response marks the value as partial and includes its coverage start. Read-only and requires `X-API-Key` plus allowlist approval.

- `GET /api/energy/history?days=1|7|30` returns Home Assistant Recorder statistics for the approved SaveEye total active-power sensor only. It returns five-minute averages for 1- and 7-day views and hourly averages for the 30-day view. Requires `X-API-Key` and read approval in the stored allowlist. It is read-only.

- `GET /api/security` returns read-approved Verisure alarm, lock, and binary-sensor states only. It is read-only and excludes entity data from other integrations.
- `GET /api/inventory/entities` returns entity inventory metadata from Home Assistant's entity, device, and area registries, combined with current entity IDs. It does not return live state values.
- `GET /api/allowlist` returns the stored read/control permissions list. Requires `X-API-Key`.
- `PUT /api/allowlist` stores a versioned allowlist after validating its SHA-256 hash and permitted commands. Requires both `X-API-Key` and `X-Admin-Key`.
- `GET /api/sensors` returns sensor and binary-sensor states only for entities approved for reading in the stored allowlist, including the readable Home Assistant area name resolved from the entity or its device assignment. Requires `X-API-Key`.
- `GET /api/entities` returns the current state of read-approved light and switch entities only, including area, last update, and brightness when available. It is read-only and does not call Home Assistant services.
- `GET /api/temperature` returns one configured temperature entity only when it is approved for reading in the allowlist. Requires `X-API-Key`.

B2.1 implements the opt-in Home Assistant light command endpoints described above. All other `control` permissions remain inert unless a specific endpoint implements them; this bridge does not expose a generic Home Assistant service proxy.

## Automations and scenes read support (1.8.0)

`GET /api/automations` returns read-approved `automation.*` entities only, as `{"count": n, "automations": [...]}`. Each automation carries `entity_id`, `state` (`on` or `off`; an automation reporting any other state is left out rather than guessed at), `friendly_name`, `last_triggered` (timestamp or `null`), `mode` when Home Assistant reports a known run mode (`single`, `restart`, `queued` or `parallel`), `area_id`/`area_name` resolved from the entity or its device assignment, and `last_changed`/`last_updated`. `GET /api/scenes` returns read-approved `scene.*` entities only, as `{"count": n, "scenes": [...]}`, each with `entity_id`, `friendly_name`, `last_activated` (the scene's last-activation timestamp, or `null` when it has never been activated or the value cannot be parsed), `area_id`/`area_name`, and `last_changed`/`last_updated`. No other Home Assistant attributes are returned.

Both endpoints are read-only, require `X-API-Key` (no admin key), and do not call Home Assistant services. When no automation or scene is approved for reading, the endpoint returns a count of 0 without contacting Home Assistant. To use them, approve the entities in the stored allowlist with `read: true`, `control: false` and `commands: []`. Automation and scene control is not implemented in this version.

## Vacuum support (1.7.0)

`GET /api/vacuums` returns read-approved `vacuum.*` states only, including battery level, fan speed, status, area and last update where available. It is read-only, requires `X-API-Key`, and does not call Home Assistant services.

`POST /api/vacuums/{entity_id}/command-plan` and `POST /api/vacuums/{entity_id}/commands` provide `start`, `pause`, `stop` and `return_to_base` control for one `vacuum.*` entity. Both require API and admin keys, and every plan and execution revalidates the registry entry (present and not disabled), the current vacuum state (one of `cleaning`, `docked`, `paused`, `returning`, `error`, `idle`), allowlist permissions, and the requested command. Plans expire after the B2.1 TTL and are single-use; an uncertain transport outcome is reported as `uncertain` and never retried automatically. To use it, approve the vacuum in the stored allowlist with `read: true`, `control: true` and the permitted commands, for example `vacuum.hall_ove` with `["pause", "return_to_base", "start", "stop"]`.

## Matter diagnostics and switch control (1.6.0)

`GET /api/diagnostics/matter/{entity_id}` returns read-only Matter identity diagnostics. It requires `X-API-Key`, Cloudflare Access, and `read: true` for the entity in the stored allowlist; otherwise it returns 404. No admin key is required.

- `scope` is `light_control_rule` for `light.*` entities, using the same identity rule as light control, or `identity_only` for other readable entities. `identity_only` is never a control decision.
- `connection.type` is `direct` for a Matter node device without a parent bridge, `bridged` when `via_device_id` resolves unambiguously to the expected Matter node device, or `unknown` with a `reason` when the connection cannot be established safely.
- The endpoint rule is strict: a bridged device suffix in `unique_id` must exactly match the entity endpoint. A mismatch fails verification; there is no exception for composite devices.
- The endpoint reads only Home Assistant's entity and device registries. It does not call Home Assistant services, create plans, signing keys or nonce records, write under `/data`, change the allowlist, or grant control permission.
- `POST /api/switches/{entity_id}/command-plan` and `POST /api/switches/{entity_id}/commands` provide Matter-only on/off control for one `switch.*` entity. Both require API and admin keys, and every plan and execution revalidates the entity's Matter identity, current state, allowlist permissions, and requested command. Plans expire after the B2.1 TTL and are single-use.


## Matsal media player control (1.10.0)

`POST /api/media_players/{entity_id}/command-plan` and `POST /api/media_players/{entity_id}/commands` provide only `media_play`, `media_pause`, `volume_set` (integer `volume_pct`, 0–100), and `volume_mute` (boolean `is_muted`) for the exact entity `media_player.unnamed_room_unnamed_room_2`. Both routes require API and admin keys. Every plan and execution reads Home Assistant's raw state and requires `group_members` to be exactly `["media_player.unnamed_room_unnamed_room_2"]`; missing, malformed, or grouped membership is denied. No group targets, generic service proxy, toggle, stop, or automatic retry are provided. Media plans use separate signing key, HMAC domain and replay database. The Lovable app must additionally gate this with `HA_MEDIA_CONTROL_ENABLED`, off by default. This bridge route alone does not activate dashboard controls.

1.10.1: the device check accepts the model names `Era 100` and `Era 100 SL` (Home Assistant reports the Matsal speaker as `Era 100 SL`); manufacturer `Sonos`, platform `sonos` and the exact entity are still required, and any other model is denied.

## Configuration

Configure these options in the app's Configuration tab:

- `api_key`: shared API key required by all endpoints.
- `admin_key`: separate secret required to update the allowlist and to authorize command endpoints.
- `temperature_entity_id`: optional entity ID for the `/api/temperature` endpoint, for example `sensor.living_room_temperature`. Leave blank to disable that endpoint.

Do not put real API keys, passwords, tokens, or private URLs in this repository. Enter secrets only in Home Assistant and the trusted server-side Lovable secrets store.

## Security notes

- Put this app behind an authenticated private tunnel or equivalent access control. Do not expose it directly to the public internet.
- Keep `api_key` and `admin_key` separate and strong.
- Only approve entities that the Lovable application actually needs.
- The bridge stores the allowlist in `/data/allowlist.json` using an atomic file replacement and fails closed if the file is invalid.

## Installation

Add this repository URL in Home Assistant under **Settings → Apps → Install app → menu → Repositories**:

`https://github.com/susanf6708-cyber/ha-lovable-bridge`

Then select **HA Lovable Bridge**, install it, configure the secrets, and start it.

## Important

This is a user-maintained integration. Test it in your own Home Assistant environment before relying on it for important automations or access decisions.
