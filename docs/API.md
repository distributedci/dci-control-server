
# DCI Server API documentation

## Endpoints

The resources of DCI can be accessed through our API in a Restful way. Unless otherwise documented, resources use JSON.

Each resource provides two endpoints, one for listing: `/<resources>/`, one for fetching a dedicated element: `/<resources>/<resource_id>/`.

On those endpoints we can use some parameters on the GET method to filter, search or complete results.

On the listing endpoint:

`/<resources>?sort=field1,-field2&limit=20&offset=0&where=field1:foo,field2:bar`

- **sort** parameter will allow the user to sort the listing output according to fields, the sorting is done by ascending results, if the field is prefixed with `-`, the sorting is done descending. The order also matter, it sorts the first field, when its done it sorts the second field with the resources which have the same first field values, and so on. In our example, it will sort ascending on field1 and on resources which have the same value for field1 will sort descending on field2.
- **limit** parameter is usually used with the offset one in order to paginate results. It will limit the number of resources retrivied, by default it is set to 20 entries, but you can augment that value. Be careful, the more you fetch the longer the http call can be.
- **offset** parameter is the second pagination parameter, this will indicate at which entry we want to start the listing in the order defined by default or with other parameters.
- **where** parameter is here to filter the resources according to a field value. In this example we will retrieve the resources which field1 is equal to foo and field2 equal to bar.

On the resource endpoint:

`/<resources>/<resource_id>`

### Concurrency control with ETag

The REST API support etag headers, each request result contains the HTTP header `ETag` which is a fingerprint of the requested resource.

When a user wants to update or delete a resource then the API requires the user to provide the HTTP header `If-match` with the corresponding `ETag` in order to prevent concurrency errors.

This mechanism ensure that the user has read the most up to date value of the resource before to update/delete it.

Example:

```ShellSession
$ http POST $URL/api/v1/componenttypes name=kikoolol
HTTP/1.0 201 CREATED
Content-Length: 217
Content-Type: application/json
Date: Fri, 13 Nov 2015 12:46:18 GMT
ETag: 8f5dc53c14b865d2c2f0ca6654a4a5c2
Server: Werkzeug/0.10.4 Python/2.7.6
```

Here is the etag `ETag: 8f5dc53c14b865d2c2f0ca6654a4a5c2`.

```ShellSession
$ http PUT $URL/api/v1/componenttypes/kikoolol name=kikoolol2
HTTP/1.0 412 PRECONDITION FAILED
Content-Length: 92
Content-Type: application/json
Date: Fri, 13 Nov 2015 12:47:33 GMT
Server: Werkzeug/0.10.4 Python/2.7.6
{
    "message": "'If-match' header must be provided",
    "payload": {},
    "status_code": 412
}
```

Here an update request must provide the `If-match` header.

```ShellSession
$ http PUT $URL/api/v1/componenttypes/kikoolol \
If-match:8f5dc53c14b865d2c2f0ca6654a4a5c2 name=kikoolol2
HTTP/1.0 204 NO CONTENT
Content-Length: 0
Content-Type: application/json
Date: Fri, 13 Nov 2015 12:48:45 GMT
ETag: 71c076a7ccda10632a40be60ba065511
Server: Eve/0.6 Werkzeug/0.10.4 Python/2.7.6
```

The update succeeded and the `ETag` has been updated.

### Complex where clauses

If you need more complex queries, you can use this format in the `query` parameter:

`/<resources>?sort=<field1>,-<field2>&limit=20&offset=0&query=and(eq(<field1>,foo),eq(<field2>,bar))`

Then the language is defined like that:

`eq(<field>,<value>)` to lookup resources with a `<field>` having the value `<value>`.

You can use the comparison functions `gt` (greater than), `ge` (greater or equal), `lt` (less than) or `le` (less or equal) using the same syntax as `eq`: `<op>(<field>,<value>)`.

`like(<field>,<value with percent>)` and `ilike(<field>,<value with percent>)` to lookup a field with a SQL glob like way.

`contains(<field>,<value1>,...)` and `not_contains(<field>,<value1>,...)` to lookup elements in an array. This is useful mainly for tags.

`and(<op1>(...),<op2>(...))`, `or(<op1>(...),<op2>(...))` and `not(<op>)` allow to build nested boolean queries.

`null(<field>)` to lookup resources with a `field` having a `NULL` value.

### Event stream

`GET /api/v1/events` is reserved for authenticated remotecis. It returns
`application/x-ndjson`, with one JSON object and one newline per message:

```jsonl
{"event":"heartbeat","timestamp":"2026-12-13T12:00:00+00:00","data":{}}
{"event":"dci.topic.RHEL-8.0.component.created","timestamp":"2026-12-13T12:00:01+00:00","data":{"component":{"id":"<component-id>","topic_id":"<topic-id>"}}}
{"event":"github.distributedci.example.pull_request","timestamp":"2026-12-13T12:00:02+00:00","data":{"github":{"event":"pull_request","delivery_id":"<delivery-id>","payload":{"action":"opened"}}}}
```

The component and GitHub payloads above are abbreviated. Component events contain
the complete representation returned at creation; GitHub events contain the full
webhook payload. Event names come from the RabbitMQ routing key. A heartbeat is
sent immediately and every 15 seconds, including during continuous traffic.
`Cache-Control: no-cache` and `X-Accel-Buffering: no` disable intermediary buffering.

Component creations use `dci.topic.<topic-name>.component.created`. The topic
name is read before creation and kept unchanged, including its case, dots and
Unicode characters; the payload still contains the topic UUID as `topic_id`.
Publication happens after the component commit. If the routing key exceeds
255 UTF-8 bytes, the event is skipped with a warning while component creation
and worker notifications continue normally.

Use `curl -N` to disable curl's output buffering:

```sh
curl -N --aws-sigv4 "aws:amz:us-east-1:api" \
  --user "${DCI_CLIENT_ID}:${DCI_API_SECRET}" \
  "${DCI_CS_URL}/api/v1/events"
```

Each connection owns an independent, temporary RabbitMQ queue and receives its
own copy of matching messages. Active event permissions determine the bindings;
without them, only heartbeats are sent. Permissions are reloaded every 15 seconds.
Already routed messages remain deliverable after a permission is removed. The
client must reconnect if the stream closes. Events are neither stored for replay
nor deduplicated; publisher confirmations do not guarantee unique client delivery.

For production sizing, each open stream holds an HTTP connection, a RabbitMQ
connection, a channel and an exclusive queue, even without active permissions.
For N simultaneous streams, budget N additional broker connections and queues;
matching events are copied to every subscribed queue, increasing broker memory
and network usage. The API imposes no limit on streams per remoteci. Set
concurrent connection limits at the reverse proxy for the expected load, and
monitor open connections, queue counts and queued messages on RabbitMQ.

### Event permissions

Only admins and EPM can access `/api/v1/event_permissions`:

| Method | Path suffix | Body / response |
| --- | --- | --- |
| POST | collection | Require `remoteci_id`, `event`; optional `state`; return `201` |
| GET | collection | Return `event_permissions` and `_meta.count`, excluding archived rows |
| GET | `/<permission_id>` | Return `event_permission` |
| PUT | `/<permission_id>` | Accept only `event`; return `event_permission` |
| DELETE | `/<permission_id>` | Archive the permission; return `204` |

Resource responses include `id`, `remoteci_id`, `event`, `created_at`, `updated_at`
and `state`. The list supports the usual pagination, sorting and filters. These
resources use neither ETag nor If-Match. Missing or archived resources return
`404`; constraint conflicts return `409`.

`event` must contain 1–255 UTF-8 bytes and is kept unchanged. RabbitMQ topic
patterns use `*` for one dot-separated segment and `#` for zero or more segments.
Examples: `dci.topic.RHEL-8.0.component.*`, `dci.topic.#.component.created`,
`github.distributedci.example.#`. Only active permissions authorize delivery.
Granting a pattern authorizes all matching events; no additional component or
topic permission check is performed by the stream.

Dots within topic names are RabbitMQ separators. `dci.topic.*.component.created`
only covers topic names without dots; `dci.topic.#.component.created` covers all
topic names. Existing permissions using topic UUIDs or the old prefix must be
updated manually. A topic rename changes the routing key for future creations,
so name-specific permissions must also be updated. Permissions follow mutable,
reusable names rather than topic UUIDs: if another topic takes the same name,
existing permissions for that name authorize its matching events as well.
Coordinate name-specific permission updates with topic renames and name reuse.
Permission changes take effect within 15 seconds on open streams. The old routing
key is no longer published, and no SQL migration is needed for this routing change.

### GitHub webhooks

`POST /api/v1/github/webhooks` receives JSON without DCI authentication. Register
the repository or organization first, then configure GitHub with this URL,
`application/json`, and the same secret. Every delivery requires these headers:

- `X-GitHub-Event`: event type.
- `X-GitHub-Delivery`: delivery identifier.
- `X-Hub-Signature-256`: HMAC SHA-256 signature over the raw request body.
- `X-GitHub-Hook-Installation-Target-Type`: `repository` or `organization`.
- `X-GitHub-Hook-Installation-Target-ID`: positive BIGINT GitHub identifier.

The target type selects the registry. The target ID must match `repository.id`
or `organization.id` in the payload, but GitHub numeric IDs are not stored in the
registries. The active registration is found by `organization.login` for an
organization, or by the owner and repository names from `repository.full_name`
for a repository. Names must match the received case. Only that registration's
secret is checked; there is no fallback between registries. An organization
registration covers its webhooks for all its repositories, without registering
those repositories individually. Repository webhooks remain supported, including
personal repositories.

For organization webhooks containing a repository, the owner in
`repository.full_name` must exactly match `organization.login`, including case.
Names use the same validation as registry identity fields. Invalid names or
inconsistent metadata return `400` before looking up the registration or
publishing an event.
GitHub deliveries do not use ETags or If-Match.

All current event types, including `ping`, are supported; event names contain
lowercase letters, digits and underscores. With a repository, routing uses
`repository.full_name` (`owner/repository`) and produces
`github.<owner>.<repository>.<event>`, including for organization webhooks.
Without a repository, organization events use `organization.login` and produce
`github.<organization>.<event>`, for example `github.distributedci.ping`.
Routing keys must fit in 255 UTF-8 bytes. Names retain their received case and
dots. The GitHub action stays in the full payload. A stream permission such as
`github.distributedci.#` covers that organization's repository and organization
events; no permission is created automatically.

Success returns `204` after RabbitMQ confirms publication, with a confirmation
timeout of five seconds. SQL errors, broker errors, rejections and confirmation
timeouts return `503`. Invalid signatures or unknown/inactive/archived targets
return `401`, malformed metadata or missing/invalid target headers return `400`,
and non-JSON content returns `415`. Repeated deliveries are published again;
their GitHub delivery ID is forwarded, with no deduplication or replay.

Only admins and EPM can manage the two registries:

| Registry | Base path | Identity fields | Resource / list envelopes |
| --- | --- | --- | --- |
| Repositories | `/api/v1/github/webhooks/repositories` | `organization_name`, `name` | `github_repository` / `github_repositories` |
| Organizations | `/api/v1/github/webhooks/organizations` | `name` | `github_organization` / `github_organizations` |

Both registries expose the same operations:

| Method | Path suffix | Body / response |
| --- | --- | --- |
| POST | collection | Require identity fields and nonempty `secret`; optional `state`; return `201` and `ETag` |
| GET | collection | Return the list envelope and `_meta.count` |
| GET | `/<id>` | Return the resource envelope and `ETag` |
| PUT | `/<id>` | Require `If-Match`; accept only `secret` and `state`; return the resource and new `ETag` |
| DELETE | `/<id>` | Require `If-Match`; archive the resource; return `204` |

The default state is `active`; `inactive` and `archived` are also supported.
Organization `name` is unique among non-archived organizations. The pair
`(organization_name, name)` is unique among non-archived repositories (`409` on
constraint conflict). Repository `name` is the short repository name, and
`organization_name` is its owner, including for personal repositories. Names
contain 1–255 characters and remain unchanged, including case, dots and Unicode.
Names cannot contain `/` or the NUL character. Secrets must be nonempty and
cannot contain NUL; `/` is allowed in secrets. Names and secrets must be
UTF-8 encodable: isolated Unicode surrogate code points are rejected, while
valid Unicode, including accented text and emoji, remains accepted.
Invalid values return `400` before any write, with a generic error that does
not reveal submitted values.
PUT only modifies `secret` and `state`; identity fields are immutable. Missing or
archived resources return `404`. Lists exclude archived rows and support
pagination, sorting and public-field filters. Secrets never appear in responses
and cannot be used in `sort`, `where`, or `query`.
Invalid filter conversions, including malformed UUIDs in `where` or `query`,
return a generic `400` without repeating submitted values.

Resource JSON includes `etag`, matching the `ETag` header on POST, individual GET
and PUT. PUT and DELETE return `412` without `If-Match`, or `409` for a stale
version. Changes to the secret or state, including archival, renew the ETag.
Concurrent writes using the same ETag cannot both succeed. An empty PUT checks
the supplied version and leaves the resource unchanged. The server manages ETags;
clients cannot set them in JSON.

After a GitHub repository rename or transfer, repository-target deliveries return
`401` until a matching active registration exists under the new owner and short
name. An organization rename similarly requires a registration under its new
login. Identity fields cannot be changed with PUT. To recover:

1. POST a replacement registration for each changed identity with
   `"state": "inactive"`, using the secret currently configured on the
   corresponding GitHub webhook.
2. Install permissions for the new event names. Open streams refresh every
   15 seconds; confirm that the new bindings are present in RabbitMQ, or
   reconnect the affected clients after saving the permissions so their queues
   load the new bindings at opening.
3. Once the affected streams have the new bindings, activate the replacement
   with PUT `{"state":"active"}` and `If-Match` using its current ETag.
4. GET each old registration to obtain its current ETag, then DELETE it with
   `If-Match` to archive it.
5. Manually redeliver failed webhook deliveries from GitHub.

Do not activate a replacement before the streams are ready: a webhook can
receive `204` after broker confirmation even when no stream is bound to its key.

For a repository rename within an organization covered by an organization
webhook, keep the organization registration. If that registration stays active,
install and confirm the new repository-specific bindings before performing the
rename. An organization rename requires updating its registration and any
repository registrations using that owner name. Names are not synchronized
automatically, and the API provides neither automatic replay nor deduplication
of redeliveries.

For example, using an admin or EPM account, register an organization and read the
resource UUID and ETag from the response (`-i` includes HTTP headers):

```sh
curl -i --user "${DCI_LOGIN}:${DCI_PASSWORD}" \
  -H 'Content-Type: application/json' \
  --data '{"name":"distributedci","secret":"caller-provided-secret"}' \
  "${DCI_CS_URL}/api/v1/github/webhooks/organizations"
```

For a repository, POST
`{"organization_name":"distributedci","name":"example","secret":"caller-provided-secret"}`
to `/api/v1/github/webhooks/repositories` instead. The following examples work for
either registry by changing `GITHUB_REGISTRY`:

```sh
GITHUB_REGISTRY=organizations
GITHUB_REGISTRATION_ID='<resource UUID from POST>'
GITHUB_ETAG='<etag from POST or GET>'

curl -i --user "${DCI_LOGIN}:${DCI_PASSWORD}" \
  "${DCI_CS_URL}/api/v1/github/webhooks/${GITHUB_REGISTRY}/${GITHUB_REGISTRATION_ID}"

curl -i -X PUT --user "${DCI_LOGIN}:${DCI_PASSWORD}" \
  -H 'Content-Type: application/json' -H "If-Match: ${GITHUB_ETAG}" \
  --data '{"secret":"rotated-secret"}' \
  "${DCI_CS_URL}/api/v1/github/webhooks/${GITHUB_REGISTRY}/${GITHUB_REGISTRATION_ID}"

# Use the renewed ETag returned by PUT for the next write.
GITHUB_ETAG='<new etag from PUT>'
curl -i -X DELETE --user "${DCI_LOGIN}:${DCI_PASSWORD}" \
  -H "If-Match: ${GITHUB_ETAG}" \
  "${DCI_CS_URL}/api/v1/github/webhooks/${GITHUB_REGISTRY}/${GITHUB_REGISTRATION_ID}"
```

Before upgrading, pause traffic to the legacy GitHub registry endpoints,
including registry writes, and pause webhook deliveries. Only then verify that
`github_repositories` is physically empty, including archived rows. Keep legacy
traffic paused throughout the migration and until the updated API is serving
the GitHub endpoints, so the old API cannot write or query the changed schema.

Apply migration `c4e8f1a29d60` before deploying this API. It creates the organization
registry and replaces repository numeric IDs with `organization_name`, `name`
and an ETag. The repository registry must be empty for this migration, as confirmed
for this rollout; there is no automatic conversion from GitHub IDs to names.
New UUIDs use `utils.gen_uuid()` and new ETags use `utils.gen_etag()`.
Update repository POST clients to send the names, PUT/DELETE clients to send
If-Match, and webhook senders or proxies to preserve the two target headers.
The downgrade also requires an empty repository registry, restores its numeric
ID column and removes the organization registry and repository ETag column.
Both directions refuse populated repository registries before changing their data.

Before a downgrade, stop registry writes and webhook deliveries and take secure
backups of both registries, including secrets and archived rows. The emptiness
check includes archived repositories: DELETE through the API only archives
entries and does not satisfy this requirement. Even with an empty repository
registry, the downgrade drops the organization table and all its registrations
and secrets. Arrange any physical repository cleanup and later restoration as
explicit operator actions, or restore a database backup compatible with the
older API. Neither direction automatically converts repository identities.

### Vulnerability scans

Vulnerability scans are scoped by a certification identifier. Let `C` be
`/api/v1/certifications/<certification_id>/scans/vulnerabilities`. A certification
can have multiple scans, including scans owned by different teams. Scan IDs,
team IDs, and results IDs are UUIDs; the certification ID is not a foreign key.
After URL decoding, the certification ID must contain 1 to 32 ASCII letters
(`A-Z`, `a-z`), digits (`0-9`), hyphens (`-`), or underscores (`_`). Allowed
characters may be URL-encoded. A slash,
including `%2F`, does not match the route and returns `404`; other disallowed
characters, including a decoded percent (`%25`), and IDs longer than 32
characters return `400` after authentication. Existing IDs that do not meet
these rules are also rejected by routes containing a certification ID.

| Method and route | Behavior |
| --- | --- |
| `POST C` | Create a scan; returns `201` and `{"vulnerability_scan": {...}}`. |
| `GET /api/v1/certifications/scans/vulnerabilities` | List accessible active scans across all certifications; returns `{"vulnerability_scans": [...], "_meta": {"count": ...}}`. |
| `GET C` | List accessible active scans for the certification; returns `{"vulnerability_scans": [...], "_meta": {"count": ...}}`. |
| `GET C/<scan_id>` | Return active scan metadata as `{"vulnerability_scan": {...}}`. |
| `GET C/<scan_id>/results/csv` | Return the original CSV bytes as `text/csv`. |
| `GET C/<scan_id>/results/json` | Return converted results as `application/json`. |
| `DELETE C/<scan_id>` | Archive the scan and return `204`; no `If-Match` header is required. |
| `GET /api/v1/certifications/scans/vulnerabilities/purge` | List archived scans and their count; EPM or super-admin only. |
| `POST /api/v1/certifications/scans/vulnerabilities/purge` | Purge archived scans; returns `204` on success or `500` on failure; EPM or super-admin only. |

The certification ID must match the scan for metadata, results, and archival.
Archived and inactive scans are not available through ordinary read or delete
routes. Team members and read-only identities may read a scan's metadata and
results. Read-only identities may read scans from any team. Archiving requires
membership in the scan's team; non-members receive `401`. Read-only identities
may archive scans in their own teams, even with a single team. Membership is
determined by `Identity`, which treats EPM and super-admin identities as members
of every team. Effective membership accounts for `X-Dci-Team-Id`.
Both ordinary listings share the same visibility rules: EPM, super-admins,
and read-only identities can list active scans from all teams;
other identities see only their effective teams' scans. The global listing
covers all certifications; `GET C` restricts the results to one certification.
Listing archived scans for purge and purging them cover all teams and are
reserved for EPM and super-admins.
The purge endpoint has no team filter.
Metadata contains `id`, `team_id`, `certification_id`, `name`, `state`,
`created_at`, `updated_at`, and `results_id`.

Only a RemoteCI can create a scan, which is owned by that RemoteCI's team. Send
the raw CSV in the request body with `Content-Type: text/csv` and a non-empty
`DCI-NAME` header. Sign the original body and request path using the existing
RemoteCI HMAC mechanism. The CSV must be UTF-8 (a UTF-8 BOM is accepted) and at
most `MAX_CSV_SIZE` bytes. Set the `MAX_CSV_SIZE_MB` environment variable to
configure this limit in MiB; the default is **5 MiB** (5,242,880 bytes). The
effective setting is capped by the application-wide `MAX_CONTENT_LENGTH_MB`, and
the upload size is checked before authentication.
The CSV must contain exactly these nine headers, in any order:

```
snyk_id,cve_id,package,package_version,rh_severity,rh_cvss,container,container_tag,advisory
```

Each result is converted to a JSON object with string values, including empty
strings. Missing, extra, and duplicate headers are reported in the error
payload as `missing_headers`, `unexpected_headers`, and `duplicate_headers`.
Invalid UTF-8, malformed CSV, and rows with the wrong number of fields return
`400`; an unsupported content type returns `415`; a body over the limit returns
`413`. Validation completes before any objects are stored.

Both listings support `sort`, `limit`, `offset`, `where`, `query`, `created_after`,
and `updated_after` as described above. `limit` and `offset` must be supplied
together; the default limit is 20 and the maximum is 200. If both `where` and
`query` are supplied, `where` takes precedence. `_meta.count` is the filtered,
accessible total before pagination. Scans with equal sort values are ordered by
ascending ID before pagination.

The logical S3 container is `certification` (bucket name `certification` by
default, configurable with `STORE_CERTIFICATION_CONTAINER`). Results are stored
without a leading slash under
`certifications/{certification_id}/scans/vulnerabilities/{scan_id}/results/{results_id}/csv`
and the corresponding `/json` key. When an upload fails before SQL commit, the
transaction is rolled back and attempted objects are cleaned up. If the commit
outcome is uncertain, objects are retained and their paths are logged. Any
cleanup failures are logged as well.

Purging locks and processes one archived scan at a time, deleting both objects
before its SQL row. If storage deletion fails, the row is retained and the purge
continues with the other scans. A failed rollback or SQL operation stops the
purge immediately. A `500` response includes `payload.failed_scan_ids` with the
IDs of failed scans, including the current scan on an SQL failure when known.
An SQL commit error may leave the commit outcome uncertain, even for an ID in
that list; retrying is safe if an object or row has already been removed. Scans
archived concurrently behind the purge cursor may wait until the next request.

A team purge cascades to its scan rows without deleting their stored results.
To clean up only one team's results, first suspend new uploads from its
RemoteCIs and let their in-flight HTTP requests finish. This is an operator
action; archiving the team does not cancel already authenticated requests.
Keep uploads suspended until cleanup and the team purge are complete. Before
purging the team, export an inventory of all its scans, regardless of state,
from PostgreSQL before the cascade removes that metadata (replace `<team-id>`
with the team's UUID):

```sql
SELECT id, state, certification_id, results_id,
       format('certifications/%s/scans/vulnerabilities/%s/results/%s/csv',
              certification_id, id, results_id) AS csv_key,
       format('certifications/%s/scans/vulnerabilities/%s/results/%s/json',
              certification_id, id, results_id) AS json_key
FROM vulnerability_scans
WHERE team_id = '<team-id>';
```

Save this inventory before purging the team. After the team purge, confirm that
its transaction committed and, from a fresh SQL transaction, verify that no scan
rows remain for the team:

```sql
SELECT count(*) FROM vulnerability_scans WHERE team_id = '<team-id>';
```

The count must be zero before deleting any inventoried objects. If the purge
fails or its outcome is uncertain, keep the objects until their scan rows are
confirmed deleted. Then use the saved inventory to remove only that team's S3
objects. After cleanup, run
`aws s3api head-object --bucket <certification-bucket> --key <inventoried-key>`
for each CSV and JSON key: each must report `404`; an access error does not
confirm deletion. A certification can contain scans from several teams, so
never delete its entire prefix to clean up a single team's results. Filesystem
storage is used only for tests, whose temporary directory is removed afterward.

In a versioned S3 bucket, deleting an object creates a delete marker and retains
its earlier versions. A successful purge and its `204` response therefore do
not guarantee permanent erasure of the CSV and JSON results. Earlier versions
must be removed separately, for example by an S3 lifecycle policy or explicit
version deletion.

### Component Type

object attributes:

- id
- created_at
- updated_at
- name

listing url: `/api/v1/componenttypes`

- `GET`: get all the components type
  - response: 200 {'componenttypes': \[{componenttype1}, {componenttype2}\]}
- `POST`: create a component type element
  - data: {'name': ...}
  - response: 201 {'componenttype': {componenttype}}

resource url: `/api/v1/componenttypes/<componenttype_id>`

- `GET`: retrieve the dedicated component type
  - response: 200 {'componenttype': {componenttype}}
- `PUT`: update the given component type
  - data: {'name': ...}
  - response: 204 {'componenttype': {componentype}}
- `DELETE`: remove the given component type
  - response: 204

### Component

object attributes

- id
- created_at
- updated_at
- released_at
- name
- componenttype

listing url: `/api/v1/components`

- `GET`: get all the components
  - response: 200 {'components': \[{component1}, {component2}\]}
- `POST`: create a component element
  - data: {'name': ..., 'componenttype': ...}
  - response: 201 {'component': {component}}

resource url: `/api/v1/components/<component_id>`

- `GET`: retrieve the dedicated component
  - response: 200 {'component': {component}}
- `PUT`: update the given component
  - data: {'name': ..., 'componenttype': ...}
  - response: 201 {'component': {component}}
- `DELETE`: remove the given component
  - response: 204


## Check if the request is authenticated


Check if the request is authenticated. Returns 200 = success, or 401 = failure.


***Endpoint:***

```bash
Method: GET
Type: 
URL: https://api.distributed-ci.io/api/v1/identity
```



***Responses:***


Status: Check if the request is authenticated | Code: 200




```json
{
    "identity": {
        "email": null,
        "etag": null,
        "fullname": null,
        "id": "6cee7286-5d99-4a96-9949-200977f4be07",
        "name": null,
        "teams": {
            "713ecb86-0157-4445-ad90-c7aa7d0306a0": {
                "team_name": "Red Hat"
            }
        },
        "timezone": null
    }
}
```



## Get all topics


Get all topics


***Endpoint:***

```bash
Method: GET
Type: 
URL: https://api.distributed-ci.io/api/v1/topics
```



## Get a topic id by topic name


Get topic id by topic name:

	GET /api/v1/topics?where=name:<topic_name>
    response.data.topic
    {
      id: <topic_id>
    }
    
`id: <topic_id>` in response body should be saved for later use in requests: Get components for a topic and Create a new job


***Endpoint:***

```bash
Method: GET
Type: 
URL: https://api.distributed-ci.io/api/v1/topics
```



***Query params:***

| Key | Value | Description |
| --- | ------|-------------|
| where | name:RHEL-8.2 |  |



***Responses:***


Status: Get a topic id by topic name | Code: 200


```json
{
    "_meta": {
        "count": 1
    },
    "topics": [
        {
            "component_types": [
                "Compose",
                "hwcert"
            ],
            "created_at": "2019-10-10T06:14:55.269457",
            "data": {},
            "etag": "6d279adf27286020ef95eec7349f317c",
            "export_control": false,
            "id": "c4171062-e2b4-4b60-9a5f-3e2fb32b4f68",
            "name": "RHEL-8.2",
            "next_topic_id": null,
            "product_id": "b3d8d6f3-8223-4553-bf08-9b2cecb869f2",
            "state": "active",
            "updated_at": "2019-10-10T06:15:07.565374"
        }
    ]
}
```



## Get components for a topic


GET /api/v1/topics/\<topic_id\>/components <br>

where topic_id is obtained from Get topic id by name request.

	response.data.components
    [
        {
            id: <component_id_1>
        },
        {
            id: <component_id_2>
        },
    ]


***Endpoint:***

```bash
Method: GET
Type: 
URL: https://api.distributed-ci.io/api/v1/topics/c4171062-e2b4-4b60-9a5f-3e2fb32b4f68/components
```



***Responses:***


Status: Get components for a topic | Code: 200



```json
{
    "_meta": {
        "count": 21
    },
    "components": [
        {
            "canonical_project_name": "RHEL-8.2.0-20191029.n.0",
            "created_at": "2019-10-29T05:45:00.790012",
            "data": {},
            "etag": "729416351fa3e5ee5d72bfa0a336d55d",
            "id": "4e7a2754-9871-41ad-9444-665219fd0745",
            "message": null,
            "name": "RHEL-8.2.0-20191029.n.0",
            "state": "active",
            "title": null,
            "topic_id": "c4171062-e2b4-4b60-9a5f-3e2fb32b4f68",
            "type": "Compose",
            "updated_at": "2019-10-29T07:08:46.539578",
            "url": "http://download-node-02.eng.bos.redhat.com/rhel-8/nightly/RHEL-8/RHEL-8.2.0-20191029.n.0"
        },
        {
            "canonical_project_name": "hwcert-1572272875",
            "created_at": "2019-10-28T14:45:00.572710",
            "data": {
                "path": "/packages/devel/RHEL8",
                "repo_name": "rhcert-dev-el8",
                "version": "hwcert-server.khw2.lab.eng.bos.redhat.com"
            },
            "etag": "d1992b9538ad3d01288b6ecd7f91928c",
            "id": "8c8f22fd-611a-4284-9cde-057c8d2599b7",
            "message": null,
            "name": "hwcert-1572272875",
            "state": "active",
            "title": null,
            "topic_id": "c4171062-e2b4-4b60-9a5f-3e2fb32b4f68",
            "type": "hwcert",
            "updated_at": "2019-10-28T14:45:44.252868",
            "url": "http://hwcert-server.khw2.lab.eng.bos.redhat.com/packages/devel/RHEL8"
        },
        {
            "canonical_project_name": "RHEL-8.2.0-20191028.n.0",
            "created_at": "2019-10-28T05:45:00.063471",
            "data": {},
            "etag": "04276278c6a6def258010a4e950c92d4",
            "id": "a3587df1-83f0-418c-8a97-094df763006d",
            "message": null,
            "name": "RHEL-8.2.0-20191028.n.0",
            "state": "active",
            "title": null,
            "topic_id": "c4171062-e2b4-4b60-9a5f-3e2fb32b4f68",
            "type": "Compose",
            "updated_at": "2019-10-28T07:06:18.939543",
            "url": "http://download-node-02.eng.bos.redhat.com/rhel-8/nightly/RHEL-8/RHEL-8.2.0-20191028.n.0"
        },
        {
            "canonical_project_name": "RHEL-8.2.0-20191027.n.0",
            "created_at": "2019-10-27T05:44:59.913636",
            "data": {},
            "etag": "9a66c947bfc5ac88329688b92cd7a186",
            "id": "9242b2c6-4c6b-4547-8688-ed8a77330cc0",
            "message": null,
            "name": "RHEL-8.2.0-20191027.n.0",
            "state": "active",
            "title": null,
            "topic_id": "c4171062-e2b4-4b60-9a5f-3e2fb32b4f68",
            "type": "Compose",
            "updated_at": "2019-10-27T07:13:04.559639",
            "url": "http://download-node-02.eng.bos.redhat.com/rhel-8/nightly/RHEL-8/RHEL-8.2.0-20191027.n.0"
        },
        {
            "canonical_project_name": "RHEL-8.2.0-20191026.n.0",
            "created_at": "2019-10-26T05:44:59.542342",
            "data": {},
            "etag": "9b3e12c39a027dec726d9be90e4b0fda",
            "id": "530c727c-22f0-486a-98a8-868b21c42d13",
            "message": null,
            "name": "RHEL-8.2.0-20191026.n.0",
            "state": "inactive",
            "title": null,
            "topic_id": "c4171062-e2b4-4b60-9a5f-3e2fb32b4f68",
            "type": "Compose",
            "updated_at": "2019-10-29T07:08:48.150986",
            "url": "http://download-node-02.eng.bos.redhat.com/rhel-8/nightly/RHEL-8/RHEL-8.2.0-20191026.n.0"
        },
        {
            "canonical_project_name": "RHEL-8.2.0-20191025.n.0",
            "created_at": "2019-10-25T05:45:00.658373",
            "data": {},
            "etag": "87cb1dd32f4e56ded9d1bd93813e0fc4",
            "id": "c5f4993c-aefe-40bc-a628-d51febccb773",
            "message": null,
            "name": "RHEL-8.2.0-20191025.n.0",
            "state": "inactive",
            "title": null,
            "topic_id": "c4171062-e2b4-4b60-9a5f-3e2fb32b4f68",
            "type": "Compose",
            "updated_at": "2019-10-28T07:06:20.549124",
            "url": "http://download-node-02.eng.bos.redhat.com/rhel-8/nightly/RHEL-8/RHEL-8.2.0-20191025.n.0"
        }
    ]
}
```



## Get all jobs


Get all jobs


***Endpoint:***

```bash
Method: GET
Type: 
URL: https://api.distributed-ci.io/api/v1/jobs
```



## Create a new job


Create a new job:

	POST /api/v1/jobs/
    {
        components: [component_id],
        topic_id: topic_id
    }
    response.data.job
    {
        id: <job_id>
    }
    
Current implementation also allows
	
	POST /api/v1/jobs/schedule
    {
        topic_id: topic_id
    }
and will automatically associate the latest components of each component type that compose this topic, ie. latest Compose and latest hwcert for RHEL-8.2.


***Endpoint:***

```bash
Method: POST
Type: RAW
URL: https://api.distributed-ci.io/api/v1/jobs
```


***Headers:***

| Key | Value | Description |
| --- | ------|-------------|
| Content-Type | application/json |  |



***Body:***

```js        
{
 "components": ["d4bcd2e2-98df-4962-b224-8d50eedaba1b"],
 "topic_id": "c4171062-e2b4-4b60-9a5f-3e2fb32b4f68"
}
```



***Responses:***


Status: Create a new job | Code: 201




```js
{
    "job": {
        "client_version": null,
        "comment": null,
        "created_at": "2019-10-28T00:11:35.988480",
        "duration": 0,
        "etag": "325a2aba9b3ef362dc2e5e93671d76d5",
        "id": "bf878d0c-3119-4194-913b-1da1cf3a19fa",
        "previous_job_id": null,
        "product_id": "b3d8d6f3-8223-4553-bf08-9b2cecb869f2",
        "remoteci_id": "6cee7286-5d99-4a96-9949-200977f4be07",
        "state": "active",
        "status": "new",
        "team_id": "713ecb86-0157-4445-ad90-c7aa7d0306a0",
        "topic_id": "c4171062-e2b4-4b60-9a5f-3e2fb32b4f68",
        "topic_id_secondary": null,
        "update_previous_job_id": null,
        "updated_at": "2019-10-28T00:11:35.988480",
        "user_agent": "PostmanRuntime/7.18.0"
    }
}
```



## Change a job state to pre-run


A job can have different states: ['new', 'pre-run', 'running', 'post-run', 'success', 'failure', 'killed', 'error']. <br>
When a job is created its state is 'new'. 
At the end of a partner remote CI run job_state should be changed to success or failure for the created job.


***Endpoint:***

```bash
Method: POST
Type: RAW
URL: https://api.distributed-ci.io/api/v1/jobstates
```


***Headers:***

| Key | Value | Description |
| --- | ------|-------------|
| Content-Type | application/json |  |



***Body:***

```json
{
 "job_id": "bf878d0c-3119-4194-913b-1da1cf3a19fa",
 "status": "pre-run"
}
```



***Responses:***


Status: Change  a job state to pre-run | Code: 201




```js
{
    "jobstate": {
        "comment": null,
        "created_at": "2019-10-28T00:12:38.505403",
        "id": "011522e8-da95-49a1-a357-c9696f9c7519",
        "job_id": "bf878d0c-3119-4194-913b-1da1cf3a19fa",
        "status": "pre-run"
    }
}
```



## Change a job state to running



***Endpoint:***

```bash
Method: POST
Type: RAW
URL: https://api.distributed-ci.io/api/v1/jobstates
```


***Headers:***

| Key | Value | Description |
| --- | ------|-------------|
| Content-Type | application/json |  |



***Body:***

```json
{
 "job_id": "bf878d0c-3119-4194-913b-1da1cf3a19fa",
 "status": "running"
}
```



***Responses:***


Status: Change  a job state to running | Code: 201



```json
{
    "jobstate": {
        "comment": null,
        "created_at": "2019-10-24T15:41:46.341813",
        "id": "c078619b-8712-4e68-b5ab-54e90c03295c",
        "job_id": "9943ce77-4012-4ab3-a91a-c3387acc777c",
        "status": "running"
    }
}
```



## Change a job state to success


When a job is created it has a state 'new'. A job can have different states: ['new', 'pre-run', 'running', 'post-run', 'success', 'failure', 'killed', 'error']. At the end of a partner remote CI run job_state should be changed to success or failure for the created job.
    POST /api/v1/jobstates
 Request body:
   {
        'job_id': <job_id>, 
        'status': 'success'
    }


***Endpoint:***

```bash
Method: POST
Type: RAW
URL: https://api.distributed-ci.io/api/v1/jobstates
```


***Headers:***

| Key | Value | Description |
| --- | ------|-------------|
| Content-Type | application/json |  |



***Body:***

```json
{
 "job_id": "bf878d0c-3119-4194-913b-1da1cf3a19fa",
 "status": "success"
}
```



***Responses:***


Status: Change  a job state to success | Code: 201



```json
{
    "jobstate": {
        "comment": null,
        "created_at": "2019-10-24T15:42:50.932397",
        "id": "1135f979-35ed-4921-b310-e18076782dae",
        "job_id": "9943ce77-4012-4ab3-a91a-c3387acc777c",
        "status": "success"
    }
}
```



## Change a job state to failure


A job can have different states: ['new', 'pre-run', 'running', 'post-run', 'success', 'failure', 'killed', 'error']. <br>
When a job is created its state is 'new'. 
At the end of a partner remote CI run job_state should be changed to success or failure for the created job.

	POST /api/v1/jobstates
	Request body:
	{
        'job_id': <job_id>, 
        'status': 'failure'
	}


***Endpoint:***

```bash
Method: POST
Type: RAW
URL: https://api.distributed-ci.io/api/v1/jobstates
```


***Headers:***

| Key | Value | Description |
| --- | ------|-------------|
| Content-Type | application/json |  |



***Body:***

```json
{
 "job_id": "bf878d0c-3119-4194-913b-1da1cf3a19fa",
 "status": "failure"
}
```



***Responses:***


Status: Change  a job state to failure | Code: 201


```json
{
    "jobstate": {
        "comment": null,
        "created_at": "2019-10-24T15:43:36.102530",
        "id": "c3cb7013-4e2e-409a-99c4-d9d793adff9a",
        "job_id": "9943ce77-4012-4ab3-a91a-c3387acc777c",
        "status": "failure"
    }
}
```



## Upload test results


Upload test results:

	POST /api/v1/files
    headers = {
        'DCI-JOB-ID': <job_id>,
        'DCI-NAME': <file_name>,
        'DCI-MIME': 'application/junit',
    }
    data = <file_content>
    response.data.file
    {
        id: <file_id>
    }


***Endpoint:***

```bash
Method: POST
Type: RAW
URL: https://api.distributed-ci.io/api/v1/files
```


***Headers:***

| Key | Value | Description |
| --- | ------|-------------|
| DCI-NAME | test-result.log |  |
| DCI-MIME | application/junit |  |
| DCI-JOB-ID | bf878d0c-3119-4194-913b-1da1cf3a19fa |  |



***Body:***

```json
{
 "job_id": "bf878d0c-3119-4194-913b-1da1cf3a19fa",
 "status": "failure"
}
```



***Responses:***


Status: Upload test results | Code: 201



```json
{
    "file": {
        "created_at": "2019-10-29T15:34:48.962810",
        "etag": "0a7200c0e3223ffcb78ace010e5ea10e",
        "id": "deba6adf-aba1-4db3-800a-aa491bde7394",
        "job_id": "bf878d0c-3119-4194-913b-1da1cf3a19fa",
        "jobstate_id": null,
        "md5": null,
        "mime": "application/junit",
        "name": "test-result.log",
        "size": "75",
        "state": "active",
        "team_id": "713ecb86-0157-4445-ad90-c7aa7d0306a0",
        "updated_at": "2019-10-29T15:34:48.962824"
    }
}
```
