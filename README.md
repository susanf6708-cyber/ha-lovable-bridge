# HA Lovable Bridge – B2.1, granskningsversion 1.5.0

Ingen installation eller driftsättning har genomförts. Utgångspunkt: GitHub main 1.4.2, commit c0d7d215de0d80ac474ad31f79ed8f50b77b77ef.

## Innehåll
- `ha_lovable_bridge/bridge.py`: befintliga funktioner oförändrade; nya kommandorättigheter och registrering av B2.1.
- `ha_lovable_bridge/light_control.py`: strikt validering, signerade 30-sekundersplaner, SQLite-engångsregister och individuella HA-mål.
- `ha_lovable_bridge/config.yaml`: version 1.5.0.
- `ha_lovable_bridge/Dockerfile`: kopierar även den nya modulen; inga nya runtime-paket.
- `tests/test_light_control.py` och `original_bridge.py`: isolerade säkerhets- och regressionstester mot originalet.

## Säkerhetskontrakt
Båda nya endpoints kräver X-API-Key och X-Admin-Key via befintligt Cloudflare Access. Bryggans adminnyckel autentiserar bara appservern. Appservern kontrollerar separat användarens verkliga adminroll med has_role.

POST `/api/lights/{entity_id}/command-plan` tar ett enda kommando: turn_on, turn_off, brightness + brightness_pct (0–100), color_temp + color_temp_kelvin, eller color + exakt ett av rgb_color/hs_color/xy_color/rgbw_color/rgbww_color. Extra fält avvisas.

### HTTP-metod för command-plan
Båda lamp-endpoints använder **POST**. Det finns ingen GET-route för `command-plan`, och ett GET-anrop ger `405 Method Not Allowed`.

| Endpoint | Metod | Gör |
|---|---|---|
| `/api/lights/{entity_id}/command-plan` | POST | Validerar och signerar en plan. Utför inget lampkommando. |
| `/api/lights/{entity_id}/commands` | POST | Verifierar planen igen, förbrukar nonce och skickar tjänsteanrop till HA. |

Autentisering för båda: `X-API-Key`, `X-Admin-Key` och Cloudflare Service Token (`CF-Access-Client-Id`, `CF-Access-Client-Secret`). Appservern kontrollerar dessutom användarens adminroll och spärren `HA_LIGHT_CONTROL_ENABLED`.

Exempel (endast plan, inget kommando utförs):

```http
POST /api/lights/light.kontor_dubbelkisel_30w/command-plan
Content-Type: application/json
X-API-Key: <API-nyckel>
X-Admin-Key: <adminnyckel>
CF-Access-Client-Id: <client id>
CF-Access-Client-Secret: <client secret>

{"command": "turn_on"}
```

Andra giltiga body-format: `{"command":"brightness","brightness_pct":60}`, `{"command":"color_temp","color_temp_kelvin":3000}`, `{"command":"color","rgb_color":[255,0,0]}`. Fälten ligger direkt i body, och okända fält ger valideringsfel.

**Tillstånd:** `command-plan` läser HA:s register och tillstånd men skriver aldrig till HA och kan inte styra någon lampa. Planens nonce skapas slumpmässigt och bäddas bara in i den signerade planen. Den registreras som förbrukad först vid `commands`. Det **första** plananropet efter installation kan dock skapa `/data/light-plan-signing.key` och initiera `/data/light-plan-nonces.sqlite3` med nyckelns fingeravtryck. Det är en engångsinitiering, inte en förbrukning.

Svaret innehåller `plan` och `plan_token`. Signaturen binder schema_version, nonce, target_entity_id, leaf_entity_ids, command, parameters, per_target, issued_at, expires_at, allowlist_version och allowlist_hash.

POST `/api/lights/{entity_id}/commands` tar endast `{ "plan_token": "..." }`. Svaret anger `status: dispatched|uncertain`, completed_targets och total_targets. `dispatched` betyder tjänsteanrop skickat, inte verifierad fysisk status. Inga HA-state eller hemligheter returneras.

`/data/light-plan-signing.key` innehåller en lokalt genererad 64-byte signeringsnyckel med rättigheter 0600. `/data/light-plan-nonces.sqlite3` lagrar förbrukade nonce beständigt. Vid exekvering får saknade lager aldrig återskapas. Nonce förbrukas före första HA-skrivningen och förblir förbrukat vid fel/omstart. För att återställa förlorat nonce-lager måste en ny signeringsnyckel initieras, vilket ogiltigförklarar samtliga tidigare planer. Nyckel och nonce-filer ska aldrig delas, committas eller ingå i en nedladdning.

## Grupp- och integrationsgräns
Endast fullständigt verifierade vanliga light-grupper med direkta individuella mål accepteras. Undergrupper, tomma/ofullständiga listor och ej godkända medlemmar nekas. HA får aldrig grupp-ID:t som styrmål.

HA har ingen generell flagga som bevisar att en integrationsentitet är en individuell lampa. För den här första versionen finns positiv verifiering för **Matter-lampor** med entity-registry-identitet och en länkad Matter-enhet i device registry. Detta täcker hemmets nuvarande tre godkända lampentiteter, som enligt appens inventering använder Matter. Ogenomskinliga integrationsegna grupper (t.ex. Hue-rum) och andra ännu ej verifierbara integrationer nekas, även som gruppmedlemmar. Ytterligare individuella integrationer kräver en separat verifierad identitetsregel; inte ett generellt undantag.

Vid utförandet läses entity/device registry och tillstånd igen. Allowlistens lås används genom slutkontroll, nonce-förbrukning och HA-skrivningar, så en samtidig policyersättning inte kan gå förbi kontrollen. Färgomvandling till lampans stödda format ingår i signerad per_target-data och jämförs på nytt.

## Appens driftsättningsspärr
Appserverns `HA_LIGHT_CONTROL_ENABLED` måste uttryckligen vara `true` innan verklig styrning tillåts. Den är avstängd som standard och har inte aktiverats här. Spärren stoppar direktanrop också för administratörer. Driftsättning, aktivering och verkliga funktionstester väntar på användarens godkännande.

Vid timeout i endera kommunikationsledet läser appen status men upprepar aldrig ett kommando eller skapar automatiskt en ny plan. Demoreserv räknas inte som verifierad status.

## Isolerade tester
Kör i en separat Pythonmiljö med fastapi, pydantic, httpx och websockets:

```sh
python -m unittest discover -s tests -v
```

Samtliga HA-skrivningar i testerna är injicerade testdubblar. Tester gör ingen riktig nätverksstyrning. original_bridge.py är en testreferens och ska inte kopieras in i add-onens runtime-mapp.

## Verifierade resultat
- 69 Python-tester passerar, inklusive Matter-identitetskoppling (unique_id ↔ enhet och endpoint), endpointkontroller, återanvändning, samtidighet, omstart, registerförlust, nyckelförlust/byte, planmanipulation, gruppförändringar, kapabiliteter och befintliga endpoints.
- 84 apptester passerar i 11 filer; samtliga tidigare 44 tester ingår.
- Plattformens senaste byggkontroll: build OK.
- Startsida och rumsvy kontrollerade i webbläsare vid 1280×1800 och 390×1800 utan verkliga kommandon.
- Samma LightCard testat isolerat med ersatt hook: dimring, Kelvin, färg, släckning, gruppantal och osäkert resultat. Inga serverstyranrop gjordes.
- Dockerimage och fysisk Home Assistant-styrning har inte testats eller installerats.

## Godkänd versionshantering
Användaren godkände commit och push av B2.1 den 11 december 2026, men inte installation, driftsättning, aktivering eller verklig lampstyrning.

B2.1-koden och granskningspaketet finns redan i apprepositoryts commits `4bf5d6a` (implementation) och `7955ca9` (Matter-identitetsverifiering). Lovables Git-synk hanterar överföringen till det anslutna repositoryt; detta innebär inte publicering av appen eller installation av bryggan.

Inför godkännandets dokumentationscommit kördes testerna om: 84/84 apptester, 69/69 isolerade Python-tester och appens typkontroll passerade. Inga verkliga lampanrop gjordes.

Paketet ligger under `bridge-b21/` i apprepositoryt. Överföring till det separata bryggrepositoryts motsvarande källsökvägar är inte verifierad här. Installation, driftsättning, aktivering och fysiska funktionstester kräver ett separat godkännande.


## Matter-diagnostik (1.5.1, utökad i 1.5.2)
`GET /api/diagnostics/matter/{entity_id}` är helt skrivskyddad. Kräver `X-API-Key` och Cloudflare Access, ingen adminnyckel. Entiteten måste ha `read: true` i allowlisten, annars 404. Läser endast entity registry och device registry; skriver inget under `/data`, skapar inga planer och anropar inga HA-tjänster. Identitetsvärden loggas aldrig.

- 1.5.1: endast `light.*`.
- 1.5.2: alla entiteter med läsrätt, t.ex. `switch.*` och `sensor.*`. Styrkoden (`light_control.py`) är oförändrad.

Fält i svaret:
- `scope`: `light_control_rule` för lampor (samma beslut som styrvägen) eller `identity_only` för övriga (aldrig ett styrbeslut).
- `unique_id`, `identifiers`: visas endast för Matter-entiteter.
- `parsed`: `matter_device_id`, `endpoint`, `key`, `fabric_id`, `node_id`, `node_id_decimal`, `device_suffix`; `null` om `unique_id` inte kan tolkas strikt.
- `connection.type`: `direct` (nodens egen enhet, ingen `via_device_id`), `bridged` (bryggat suffix lika med endpoint och `via_device_id` pekar entydigt på samma nods Matter-enhet; `parent_device` redovisas) eller `unknown` med `reason`. Allt som inte kan fastställas är `unknown`.
- `linked_entities`: övriga entiteter på samma enhet.
- `checks` och `verified`: `verified` är sant endast när alla kontroller är godkända. En avvikelse mellan bryggad endpoint och entitetens endpoint ger alltid `verified: false`.

Övriga Matter-entiteter tolkas med samma format som lampor, men med valfri entitetsnyckel och endpoint 0 tillåten. Lampor använder fortfarande den strikta lampparsern.
