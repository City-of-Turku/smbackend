# Maintenance history

Django app for importing, processing and serving maintenance data.

## Street maintenance history
### Importer
Name:
import_street_maintenance_history 

Providers:
* YIT
* KUNTEC
* INFRAROAD
* DESTIA

Parameters:
* --providers, list of providers to import, e.g., --provider yit kuntec 
* --history-size, the number of days to import (default is 4 and max is 31)
* --fetch-size (only available for infraroad and destia), the number of works to import per unit(default is 10000).

### Examples:
To import DESTIA street maintenance history with history size 2:
```
./manage.py import_street_maintenance_history --providers destia --history-size 2
```
To import KUNTEC and INFRAROAD street maintenance history:
```
./manage.py import_street_maintenance_history --providers kuntec infraroad
```
Note, only the MaintenanceWorks and MaintenanceUnits for the given provider from the latest import are stored and the rest are deleted. The GeometryHistory is generated only if more than one MaintenanceWork is created.

### Periodically importing
To periodically import data use Celery, for more information [see](https://github.com/City-of-Turku/smbackend/wiki/Celery-Tasks#street-maintenance-history-street_maintenancetasksimport_street_maintenance_history).


## Deleting street maintenance history for a provider
It is possible to delete street maintenance history for a provider.
e.g., to delete all street maintenance history for provider 'destia':
```
./manage.py delete_street_maintenance_history destia
```

## Ski trails
To periodically import ski trails maintenance history use Celery, for more information [see](https://github.com/City-of-Turku/smbackend/wiki/Celery-Tasks#unit-maintenance).

### Ski trails
Before importing the ski trails maintenance history the ski trails must be imported. To import type:
```
./manage.py import_ski_trails
```

### Ski trails maintenance history
To import the maintenance history, type:
```
./manage.py import_ski_trails_maintenance_history
```

## Ice tracks maintenance history
To import the maintenance history, type:
```
./manage.py import_ice_tracks_maintenance_history
```

### Condition values
`UnitMaintenance.condition` is mapped from the `conditioned` field of the feed
(both ski trails and ice tracks):

| `conditioned` | condition |
|---------------|-----------|
| `0` / `false` | `UNUSABLE` |
| `1` / `true`  | `USABLE` |
| `2`           | `FAIRLY_USABLE` |
| `null` / other | `UNDEFINED` |

The backend exposes only the enum value; human readable texts are rendered by the frontend.

## Maintenance data feed (Paikannuspalvelu)
The importers fetch GeoJSON `FeatureCollection`s from
`SKI_TRAILS_MAINTENANCE_HISTORY_URL` / `ICE_TRACKS_MAINTENANCE_HISTORY_URL`.

Requests to `paikannuspalvelu.fi` identify the client as required by the provider:
`User-Agent: Palvelukartta (<base url>)` and `Referer: <base url>/`, where the base URL is
`SERVICEMAP_BASE_URL` (defaults to `https://localpalvelukartta-api.turku.fi` if not set;
`template.bicep` sets it to `apiUrl` for test and prod). Values: local
`https://localpalvelukartta-api.turku.fi`, test `https://testipalvelukartta-api.turku.fi`,
prod `https://palvelukartta-api.turku.fi`.

The user-entered `condition_note` carries a trailing `<attention>N</attention>` marker. The
importers strip it from the stored `condition_note` and store the code as the integer
`condition_attention` in the unit description JSON (omitted when 0/empty). The backend
does not translate it; the UI does, by code. Unknown or out-of-range codes are logged
and ignored.

| Code | Ski trails | Ice tracks |
|---|---|---|
| 0 | none | none |
| 1 | vähäluminen (little snow) | hiekkaa jäällä (sand on ice) |
| 2 | jäinen (icy) | vettä jäällä (water on ice) |
| 3 | hiekkaa ladulla (sand on trail) | - |

Ski trail `conditioned`: 0 = UNUSABLE (closed, dangerous), 1 = USABLE (open, good),
2 = FAIRLY_USABLE (open, fair). Ice track `conditioned`: 0 = UNUSABLE, 1 = USABLE.

Ski trail feature properties: `location_id` (geometry id), `name`
(`"fi|sv|en"`, the `|` separated multilingual name), `date`, `days_ago`
(30 = API cap, no known maintenance date), `conditioned` (0/1/2/null),
`length`, `lights`, `condition_note`.

Ice track feature properties: `id` (geometry id), `name` (`"fi|sv|en"`),
`description`, `conditioned` (0/1/2/null or boolean), `conditioned_at`
(`YYYY-MM-DD HH:MM:SS`, Europe/Helsinki), `condition_note`, `address`, `zip`.
Geometry is a `Point` in WGS84 `[lon, lat]`.

## Notification (ping) endpoint
Instead of (or in addition to) periodic polling, the data provider can notify
us when new data is available. The notification triggers the same Celery
import task that polling uses.

`POST /maintenance/trigger_import/`

Headers: `Authorization: Token <key>`, `Content-Type: application/json`

Suggested request body:
```json
{"target": "SKI_TRAIL"}
```
`target` is `SKI_TRAIL` or `ICE_TRACK`.

Responses:
* `202` `{"target": "SKI_TRAIL", "status": "queued"}` import enqueued
* `202` `{"target": "SKI_TRAIL", "status": "already_queued"}` a ping for the same target was received within the last 30 seconds, no new import enqueued
* `400` unknown or missing target
* `401` missing/invalid token
* `403` user lacks the `maintenance.push_maintenance_data` permission
* `429` throttled (30 requests/minute)

The enqueued task is named "Triggered sports facilities import: <target>" in the
Celery task result admin (set via the `periodic_task_name` option of `apply_async`, which django_celery_results reads from the message properties).

Import tasks return a JSON summary of the import (created, updated, deleted and linked
counts) that is stored as the task result. If the data provider API does not respond
successfully (non-2xx status, network error, invalid JSON) or the response has no
`features` list, the task fails (and admins are notified). An empty `features` list
is not an error: nothing is imported and existing data is kept.

To add a new target, add its task to `TARGET_IMPORT_TASKS` in `maintenance/api/views.py`
and the choice to `TriggerImportSerializer`.

### Creating the service user
1. In Django admin create a user (e.g. `paikannuspalvelu`) with an unusable password and no staff/superuser rights.
2. Under the user's *User permissions* add `maintenance | unit maintenance | Can trigger sports facility maintenance data imports` (`maintenance.push_maintenance_data`).
3. In admin under *Auth Token > Tokens* add a token for the user and give the key to the provider.

This endpoint uses DRF `TokenAuthentication` (`rest_framework.authtoken`), not the
project default `PluralityTokenAuthentication`, and the permission grants nothing else.

### Caching
The `unit_maintenance` and `unit_maintenance_geometry` list endpoints are cached
for 15 minutes (`cache_page`). The `unit_maintenance` cache is invalidated per target
(`SKI_TRAIL` / `ICE_TRACK`) by the ski and ice import tasks, but only when the imported
data (condition, maintained_at, geometry links, unit name/description/address) actually
changed; a re-import that only updates `last_imported_time` keeps the cache. This is done
by versioning the cache key prefix (see `maintenance/cache.py`), so stale entries just
expire. Requests without a `target` filter are invalidated when either target changes.
The task result contains `cache_invalidated`. `unit_maintenance_geometry` is not
invalidated and can lag by up to 15 minutes.
