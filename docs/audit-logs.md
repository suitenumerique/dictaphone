# Audit logs

The Django backend (web and Celery), the audio extractor worker, and the S3
gateway emit structured JSON audit events to standard output. Filter by
`service.name` and `event.action` to find the operation you want to investigate.

Web and mobile actions are audited at the backend when they make a request.
Browser or app actions on already-loaded data, such as copying to the
clipboard, are outside this audit trail. Upload policies and download
redirects record authorization. Evidence of bytes transferred directly to or
from object storage comes from the proxy or storage provider serving that
request.

## Reading an event

- **Outcome.** The tables use `lasuite.outcome` so that `denied` remains distinct
  from `failure`. The ECS field `event.outcome` records both as `failure`.
- **Request and diagnostics.** When available, the event includes
  `http.request.method`, `http.request.id`, `http.response.status_code`, and
  `url.path`. The path excludes the query string. Look for an outcome reason in
  `event.reason`, a safe error code or type in `error.message` or `error.type`,
  and operation-specific fields under `lasuite.details`. `event.duration`,
  when present, is elapsed nanoseconds. Request, management command, and admin
  events use automatic timing; background events report operation duration.
- **Account.** Filter on `user.target.id` for the account an event concerns.
  For file operations, this is the file creator. For `user.*` and
  `analytics.feature_flags.evaluate`, it is the account the operation concerns
  when the application can identify it. Its OIDC subject is in
  `lasuite.user_target.sub` when available. `user.target.email` contains the
  account's identity email when available and `AUDIT_LOG_PERSONAL_DATA=true`.
  Enable the setting in both the backend and the worker to include email in worker
  processing events. Events without a resolved file or with an ownerless file
  can omit these fields. `file.list` uses the account whose files were listed.
- **File and actor.** Events targeting a file carry its UUID in
  `entity.target.id` and available file metadata in `entity.target.raw`
  (`filename`, `size`, `mimetype`). Events targeting a storage object or job
  can carry the file UUID in `lasuite.details.file_id`. When the actor is a known
  account, its ID is in `user.id` and its OIDC subject is in `lasuite.actor.sub`.
- **Emitting process.** `service.name` identifies the service and
  `service.node.roles` lists the process roles. Each entry point supplies
  defaults. Set `AUDIT_LOG_SERVICE_NAME` or the comma-separated
  `AUDIT_LOG_SERVICE_NODE_ROLES` environment variable to override them.

## Django backend

By default, the Django web process, management commands, and Celery workers share
`service.name = dictaphone-backend` and the audit dataset
`dictaphone_backend.audit`. Each process includes its role in
`service.node.roles`, an array of keywords. Filter for `worker` in that field
and use `service.name = dictaphone-backend` to find backend Celery events
across instances.

| Emitting process | `service.node.roles` |
| --- | --- |
| Django web server | `["web"]` |
| Backend Celery worker | `["worker"]` |
| Django management command run through `manage.py` | `["management"]` |

The role identifies the process that wrote the log, including when a task runs
inline in the web process. `service.node.name` identifies the emitting hostname,
which is the pod name on Kubernetes.

Web requests carry `http.request.id`. Use the file ID in `entity.target.id`
and, when available, `lasuite.details.ai_job_id` to link background events such
as `file.ai_job.transcript.result.store` to the original web activity.

API paths below are relative to `/api/v1.0`. For actions audited by the Django
REST Framework mixin, HTTP `401`, `403`, and `429` produce `denied`. Other
`4xx` and `5xx` responses produce `failure`.
The mobile login credential checks override this mapping for specific `400`
responses. File and result actions include the status-derived reason when
available. They omit raw exception and response messages.

### Authentication

| Action | When it is emitted | Success | Failure or denial |
| --- | --- | --- | --- |
| `user.login` | Django signals that a session login succeeded or authentication failed. | `success` with the signed-in account and authentication backend. | `denied` with reason `authentication_failed` when Django emits its failed-login signal. The event has no account identity. |
| `user.registration` | The OIDC backend creates a local account or rejects registration under the role policy. | `success` after the new account is committed. | `denied` with `permission_denied` when the role policy blocks registration. The response redirects the user (`302`). The event omits provider claims. |
| `user.logout` | Django signs out an authenticated account. | `success` with the signed-out account. | No failure event. Signing out without an active account emits no event. |
| `user.mobile_login` | `POST /oauth/token/` attempts to exchange a PKCE authorization code. | `success` (`200`) with the account receiving the tokens. | `failure` for malformed input (`400`, `validation_error`). An invalid or expired code, a mismatched verifier, or an invalid account produces `denied` (`400`, `authentication_failed`) with `failure_code` set to `invalid_or_expired_code`, `invalid_code_verifier`, or `invalid_code_user`. Throttling produces `denied` (`429`, `rate_limited`). |
| `user.token.refresh` | `POST /oauth/token/refresh/` attempts to refresh a token. | `success` (`200`) with the account identified from the issued access token, when available. | Client errors are `denied` without an account. Server errors produce `failure`. |
| `user.token.revoke` | `POST /oauth/token/revoke/` asks to blacklist a refresh token. | `success` (`200`) with the account named by the verified token when that account still exists. | An invalid or already-revoked token is `denied` (`401`). Malformed requests can produce `failure` (`400`). Rejections have no account identity. |

Mobile authentication events carry the authentication method in
`lasuite.auth.method` (`oidc` for the PKCE exchange and `jwt` for refresh and
revocation). Successful session and mobile authentication, token operations,
and registration events include the identified account as the user target.
Token values, authorization codes, and PKCE verifiers are excluded.

### Analytics

| Action | When it is emitted | Success | Failure or denial |
| --- | --- | --- | --- |
| `analytics.feature_flags.evaluate` | Dictaphone evaluates the configured flag catalog through PostHog for an authenticated account on a cache miss, or encounters an error during lookup. | PostHog supplied a value for every requested flag. The `flags` detail lists their keys. | `flag_values_unavailable` lists unresolved keys in `unavailable_flags`. `feature_flags_lookup_failed` records a cache or evaluation exception class in `error.type`. |

Both outcomes identify the evaluated account in `user.target.id` and
`lasuite.user_target.sub` when available. They include the user's email and
full name when `AUDIT_LOG_PERSONAL_DATA=true`. Flag values and provider
credentials are excluded.
A disabled flag is a successful evaluation. Cache hits, anonymous requests,
and static flag checks do not emit this event.

### Files

| Action | When it is emitted | Success | Failure or denial |
| --- | --- | --- | --- |
| `file.list` | `GET /files/` lists files. | `success` (`200`). The `files` detail contains the ID, filename, size, and MIME type of each file in the response page. | `denied` or `failure` follows the API response status. |
| `file.upload.authorize` | `POST /files/` requests a pending file and upload policy. | `success` (`201`) when the API issues an upload policy. The policy itself is excluded. | `denied` or `failure` follows the API response status. |
| `file.upload.inspect` | Upload finalization copies the stored object and inspects its size and MIME type. | `success` records the observed file metadata before upload restrictions are applied. | No failure event. Use `file.upload.finalize` to see whether finalization was accepted. |
| `file.upload.finalize` | `POST /files/{id}/upload-ended/` attempts to finalize the upload. | `success` (`200`) when the backend marks the file ready and starts the audio extraction workflow. | `denied` for authorization or quota rejection. `failure` for an invalid upload state, missing temporary upload, rejected file, or other error. Size and type rejections use `error.message` values `file_size_exceeded` and `file_type_not_allowed`. |
| `file.rename` | A file update changes the displayed title. | `success` with the old and new titles in `filename.from` and `filename.to` under `lasuite.details`. | No failure event. Updates that leave the title unchanged emit no rename event. |
| `file.soft_delete` | `DELETE /files/{id}/` requests that a file be moved to the trash. | `success` (`204`) when the backend moves the file to the trash. | `denied` or `failure` follows the API response status. |
| `file.hard_delete` | `DELETE /files/{id}/hard-delete/` requests permanent deletion. | `success` (`204`) when the backend marks the file for permanent deletion and queues storage cleanup. Use `file.purge` with the same file ID to verify completion. | `denied` or `failure` follows the API response status. |
| `file.restore` | `POST /files/{id}/restore/` requests that a file be taken out of the trash. | `success` (`200`) when the backend restores the file. | `denied` or `failure` follows the API response status. |
| `file.retention.pending` | A retention command moves a file into a pending cleanup state. | `success` after the transition commits. Details include the new `state` and the retention `policy`. | A transition error appears in the `management.command` outcome. |
| `file.purge.schedule` | A retention command attempts to queue deletion for a file, including retries for files already marked for deletion. | `success` when the queue accepts the task. The event includes elapsed enqueue time. The message names the file and says whether the task covers original data or the whole file. Details include `scope`, the command `run_id`, and the `policy` when the command applied one. | `failure` identifies the same file, records the exception class in `error.type`, and includes elapsed enqueue time. |
| `storage.object.delete` | A cleanup path attempts to delete a tracked storage object. Both outcomes include elapsed deletion time and `object_id`, `object_kind`, and `object_path` in `lasuite.details`. The path is `<bucket>/<key>`, including any key prefixes. | `success` after committing cleanup of the object, including when it is already absent from storage. | `failure` for storage errors, with the exception class in `error.type`. |
| `file.purge` | The backend permanently removes the file record after all tracked storage objects are cleaned up. | `success` after the transaction commits, with elapsed database cleanup time. | Use the per-object events to identify failures that prevent completion. |
| `file.media.authorize` | The media proxy calls `GET /files/media-auth/` to authorize playback or download, including byte-range requests. | `success` (`200` for the authorization subrequest) with the original media path and original `GET` or `HEAD` when supplied. | `denied` or `failure` follows the authorization response status. These events use the authorization endpoint path. |

#### Example of a rejected upload

In the local upload rejection test, `file.upload.inspect` succeeded and
recorded that the 8-byte `my_file.txt` was `text/plain`. The MIME type was
outside the configured allowlist, so the same `upload-ended` request returned
HTTP `400` and emitted the `file.upload.finalize` failure below.

```json
{
  "@timestamp": "2026-12-03T17:38:53.978+00:00",
  "ecs": {
    "version": "9.5.0"
  },
  "data_stream": {
    "type": "logs",
    "dataset": "dictaphone_backend.audit",
    "namespace": "default"
  },
  "service": {
    "name": "dictaphone-backend",
    "environment": "test",
    "version": "0.18.9",
    "node": {
      "name": "6db6d283af98",
      "roles": [
        "web"
      ]
    }
  },
  "event": {
    "kind": "event",
    "id": "96822616-8802-48f7-ab1c-6c97c74aff6b",
    "action": "file.upload.finalize",
    "category": [
      "api"
    ],
    "type": [
      "info"
    ],
    "outcome": "failure",
    "reason": "validation_error",
    "dataset": "dictaphone_backend.audit"
  },
  "client": {
    "ip": "127.0.0.1"
  },
  "source": {
    "ip": "127.0.0.1"
  },
  "http": {
    "request": {
      "id": "6275899c-ce94-4b1e-9297-92d095f894d0",
      "method": "POST"
    },
    "response": {
      "status_code": 400
    }
  },
  "url": {
    "path": "/api/v1.0/files/800aef5b-5e3e-4073-8ec5-5786343bd45e/upload-ended/"
  },
  "user": {
    "id": "870f402d-e411-4028-9248-72a367776498",
    "domain": "example.net",
    "target": {
      "id": "870f402d-e411-4028-9248-72a367776498",
      "domain": "example.net"
    }
  },
  "organization": {
    "id": "example.net"
  },
  "entity": {
    "target": {
      "id": "800aef5b-5e3e-4073-8ec5-5786343bd45e",
      "sub_type": "file",
      "raw": {
        "filename": "my_file.txt",
        "size": 8,
        "mimetype": "text/plain"
      }
    }
  },
  "lasuite": {
    "actor": {
      "type": "user",
      "sub": "user0"
    },
    "user_target": {
      "sub": "user0"
    },
    "auth": {
      "method": "session"
    },
    "outcome": "failure"
  },
  "error": {
    "message": "file_type_not_allowed"
  },
  "log": {
    "level": "warning",
    "logger": "audit"
  }
}
```

### Transcription, summaries, and Docs access

| Action | When it is emitted | Success | Failure or denial |
| --- | --- | --- | --- |
| `file.ai_job.transcript.retry` | `POST /ai-jobs/{id}/retry/` requests a new transcript job. | `success` (`201`) when the API returns the new job. Use `ai_service.transcript.submit` for the outcome of submission to the processing service. | `denied` or `failure` follows the API response status. Validation can reject, for example, a pending job, audio that has yet to pass validation, an invalid participant count, or a retry of a successful job with neither a language nor a participant count change. |
| `file.ai_job.transcript.read` | `GET /ai-jobs/{id}/transcript/` requests the stored transcript. | `success` (`200`) when the API serves the result. The event excludes the stored transcript, including its schema version and request metadata. | `denied` or `failure` follows the API response status. |
| `file.ai_job.summary.read` | `GET /ai-jobs/{id}/summary/` requests the stored summary. | `success` (`200`) when the API serves the result. The content is excluded. | `denied` or `failure` follows the API response status. |
| `file.ai_job.docs_integration.open` | `POST /ai-jobs/{id}/open-in-docs/` requests the linked document URL for a transcript or summary. | `success` (`200`) when Dictaphone returns the link. | `denied` or `failure` follows the API response status. |
| `file.ai_job.transcript.docs_integration.create.request` | `POST /ai-jobs/{id}/create-in-docs/` requests a Docs document for a transcript. | `success` (`201`) when the API returns the document link. The request and task events share `http.request.id` when the task runs within the request. | `denied` or `failure` follows the API response status, including refusals before the task runs. |

When the API resolves a job, these events carry its ID in
`lasuite.details.ai_job_id` and the associated file in `entity.target`.
The Docs link event also carries `lasuite.details.job_type`. When a retry
creates a job, its event records the original job in `ai_job_id`, the new job
in `new_ai_job_id`, the previous and new languages in `language.from` and
`language.to`, and the boolean `language_changed`, all under `lasuite.details`. When the request
explicitly supplies a participant count, the event also records
`participant_count.from` and `participant_count.to`. A null count selects
automatic speaker detection for the new job.

### Webhooks, result storage, and outbound services

| Action | When it is emitted | Success | Failure or denial |
| --- | --- | --- | --- |
| `ai_service.transcript.submit`, `ai_service.summary.submit` | The backend attempts to submit a transcript or summary job to the processing service. | `success` when the service returns a job ID. `event.duration` records submission time. Details include `summary_job_id` and `job_type` (`transcript` or `summary`). | `failure` when the send or response handling fails, or when the response lacks a usable job ID; the event includes submission time. Transcription checks that stop the task before submission emit no event. |
| `experimental.file.ai_job.transcript.direct.admit` | Admission rejects a transcript selected for direct processing. | — | `denied` with `ai_job_id` and an audio, duration, or quota error code. |
| `experimental.file.ai_job.transcript.direct.enqueue` | The backend attempts to enqueue direct transcription. | `success` when the broker accepts the message and the route commits, with `ai_job_id` and `task_id`. | `failure` with `broker_error` if publishing fails. |
| `experimental.ai_service.transcription_service.transcribe` | The direct worker sends validated audio to the transcription service. The event includes `ai_job_id`, request ID, and elapsed time. | `success` when the service returns a valid transcript. | `failure` with a safe error code and HTTP status when available. |
| `experimental.file.ai_job.transcript.direct.process` | The direct worker reaches a final outcome for the direct route. Both outcomes include `ai_job_id` and `task_id`. | `success` when the direct result and job state commit. | `failure` with a safe code in `error.message` when a definitive failure or retry exhaustion commits a switch to fallback. The overall transcript job is still pending. |
| `experimental.file.ai_job.transcript.direct.fallback` | The direct task's Celery failure signal switches a pending job to the standard route after a definitive failure or retry exhaustion. | `success` when the route change commits, with `ai_job_id`, `task_id`, and the direct error code. | — |
| `experimental.file.ai_job.transcript.direct.fallback.enqueue` | The failure signal or a redelivered direct task dispatches the fallback to the backend queue. | `success` when the broker accepts the message, with `ai_job_id` and the originating `task_id`. | `failure` with `broker_error`. The worker requeues the original delivery to resume dispatch. |
| `webhook.ai_service.process` | `POST /ai-jobs/webhook/` rejects, processes, or acknowledges a delivery. Events for acknowledged deliveries are emitted after commit. | `success` for a processed success payload. The backend queues result handling. | `denied` for access refusals. `failure` for invalid payloads, processing errors, and processed failure payloads, including `no_audio_in_file` with HTTP `200`. `unknown` when the delivery is ignored because the job is missing or already terminal. |
| `file.ai_job.transcript.result.store`, `file.ai_job.summary.result.store` | A backend task stores a validated result from a webhook or the direct transcription worker. | `success` when the saved result and job state commit, with elapsed processing time. | `failure` when fetching or validation raises an error, or after the publication transaction rolls back following an error such as a failed result write or job save. The event carries the exception class and elapsed processing time, and may be followed by a retry. |
| `file.ai_job.transcript.docs_integration.create` | The shared backend task attempts to create a Docs document from a transcript. The task runs for automatic creation and for accepted `POST /ai-jobs/{id}/create-in-docs/` requests. | `success` with `docs_id` after saving the link. `event.duration` records the Docs operation time. | `failure` with a `failure_code` such as `push_failed`, `response_unreadable`, or `remote_outcome_unknown`, and the Docs operation time. A read timeout can leave the remote outcome unknown. See `file.ai_job.transcript.docs_integration.create.request` for pre-task refusals. |

For authenticated callbacks, `webhook.ai_service.process` records `bearer` in
`lasuite.auth.method` for both prefixed and bare keys. The event
identifies the file creator when the job is known.
The `callback_status` field records the reported status. An ignored delivery
still returns HTTP `200` and records `disposition=ignored` with
`ignore_reason=job_not_found` or `ignore_reason=job_already_terminal`. For a
terminal job, `job_status` records its current state. Submission, callback,
and result storage events can be joined using `ai_job_id` or the remote ID
`summary_job_id`, when available. The remote ID is recorded when it contains
only ASCII letters, digits, periods, underscores, and hyphens and fits the
stored ID's 255-character limit. Outbound calls use the file creator as the
actor and identify the destination in `service.target.name` (`summary` or
`docs`). AI submissions, result downloads, and Docs creation send
`X-Request-ID` and record that value in `http.request.id`. An inline call
reuses the current Django request ID. A background call generates its own ID.
Storing an empty transcript without a download has no transfer request ID.

### Django admin

Password sign-in records `lasuite.auth.method = password` on `user.login`.
Subsequent admin actions and logout record `session`, which is how Django
authenticates those requests.

Use `user.id` to identify the administrator and `entity.target.id` to find
the affected record when available.
Failed admin writes record the qualified exception class in `error.type`.
Bulk action summaries such as `admin.file.action` identify the administrator
and selected count. Per-file events emitted by the action or its background
jobs carry the owner when available.

| Action | When it is emitted | Success | Failure or denial |
| --- | --- | --- | --- |
| `admin.<model>.create`, `.update`, `.delete` | An admin creates, changes, or deletes a user, file, access bypass email, or transcription usage record. Inline saves through these admins are also covered. | `success` after the write commits. Form events can include changed field names. | Deletion exceptions produce `failure` with the exception class. An invalid form that makes no change emits no write event. |
| `admin.transcription_prompt.create`, `.update`, `.delete` | An admin creates, edits, designates, clears, or deletes a direct transcription prompt. Deleting a prompt also removes its assignments. | `success` after commit, with the prompt ID and changed field names for form writes. | Database write and deletion exceptions produce `failure` with the exception class. |
| `admin.transcription_prompt_assignment.create`, `.update`, `.delete` | An admin creates, replaces, edits, or removes a prompt assignment. Adding a prompt for an existing target produces an update event. | `success` after commit, with the assignment ID and changed field names for form writes. | Replacing an assignment through the add form without change permission produces `denied`. Database write and deletion exceptions produce `failure` with the exception class. |
| `admin.file.delete` | An admin confirms a single-file deletion, a bulk deletion, or removal of a file from a user’s inline form. | One `success` per file after the deletion request commits, with the admin ID and file ID. Use `file.purge` with the same file ID to verify storage cleanup. | An exception during a direct or bulk file deletion produces `failure` for the affected file. |
| `admin.<model>.action` | An admin invokes a bulk action on an audited model. | `success` when the action finishes and its writes commit. Details include `admin_action` and the selection `count`. Individual rows may be skipped by the action. | An exception propagated by the action produces `failure` with the exception class. |
| `admin.user.merge` | An admin confirms an account merge, or a request is refused for insufficient merge permissions. | `success` after the merge commits, with the source and destination account IDs. | `denied` for insufficient permissions. A missing account or integrity error during the merge produces `failure`. |

### Management commands

Every application command listed below emits one `management.command` event
with actor type `system`. Filter on `lasuite.details.command` and use
`lasuite.details.run_id` to correlate events from the same execution.
`lasuite.details.dry_run` identifies previews. The event excludes raw command
arguments, bucket names, storage keys, passwords, and exception messages.
Command summaries with a failure record the qualified exception class in
`error.type`.

| Action | Success | Failure |
| --- | --- | --- |
| `management.command` | The command returned normally, including an empty run or a preview. The event includes elapsed command time. The counts describe the work the command performed or previewed. | An exception or an interrupt reached the command runner. The event includes `error.type`, elapsed command time, and any progress recorded before the failure. A failed run can still leave completed changes. Command-line parsing errors that prevent execution emit no event. |
| `storage.object.migrate` | A live migration moved the tracked object to its destination. Both outcomes identify the storage object in the target ID and the associated file in `lasuite.details.file_id`. | A migration attempt raised an exception. The event includes `error.type`. Aligned, deferred, and skipped objects appear in the run counts. |
| `storage.object.reconcile` | A live reconciliation updated a pending record. Details include `file_id` and the resulting `state` (`available` or `deleted`). A `deleted` result means the object was already absent. The event includes elapsed reconciliation time. | A reconciliation attempt raised a storage error. The event includes the storage object ID, `error.type`, and elapsed reconciliation time. Concurrently changed rows appear in the skipped count. |
| `storage.object.delete` | S3 deletion completed or the key was already absent, and the cleanup state committed. Both outcomes include `object_id`, `object_kind`, `object_path` (`<bucket>/<key>`), and the owning file ID. | S3 deletion raised a storage error. The event includes `error.type`. Objects skipped by retention or lease checks emit no deletion event. |
| `storage.object.delete.schedule` | `cleanup_storage_objects --failed-jobs` recorded cleanup intent for a selected failed-job artifact. The event carries the object and file IDs. | Errors appear in the command outcome. |
| `ai.job.expire` | `cleanup_storage_objects --pending-ai-hours` committed a transition of a stale pending job to failed. The event carries the job and file IDs. | Errors appear in the command outcome. Jobs that became ineligible emit no expiry event. |
| `file.pending.cleanup` | `clean_pending_files` marked a stale pending file for permanent deletion and its cleanup routine returned. Storage cleanup may be deferred. | Marking the file or running its cleanup routine raised an exception. The event includes the file ID and `error.type`. |
| `transcription.usage.purge` | `purge_transcription_usage` committed deletion of a usage record. The event records only the record ID alongside the command context. | Errors appear in the command outcome. |
| `user.superuser.change` | `createsuperuser` committed account creation, promotion, or password reset. The event records `account_change` and the associated account in the shared user target fields. | Errors appear in the command outcome. |
| `user.demo.create` | `create_demo` committed creation of a demo account. The event records the associated account in the shared user target fields. | Errors appear in the command outcome. |

Dry runs emit the command summary alone. Live retention runs can also emit
`file.retention.pending` and `file.purge.schedule`. Per-object `storage.object.delete` and final
`file.purge` events carry the command and run ID, including when a Celery
task resumes deferred cleanup. A later `cleanup_storage_objects` run that
retries a deletion records its own run ID. Use the file and object IDs to
follow cleanup across runs.

| Command | Run details |
| --- | --- |
| `auto_hard_delete_files`, `delete_original_files_data` | `marked_pending` and `queued` file counts. |
| `purge_deleted_files` | `marked_for_purge` and `queued` file counts. Queued work includes retries for files already marked for purge. |
| `clean_pending_files` | `age_hours` and the number of stale files `processed` by the cleanup routine. |
| `cleanup_storage_objects` | `processed`, `deleted`, and `failed` object counts. When requested, also `failed_pending_ai_jobs` and `queued_failed_job_objects`. Preview counts use the `would_` prefix. |
| `migrate_storage_objects` | `objects` counts for aligned, migrated, deferred, failed, and skipped objects. During a preview, `migrated` is the number of candidates that would move. |
| `reconcile_pending_storage_objects` | `objects` counts for available, deleted, failed, and skipped records. |
| `purge_transcription_usage` | `retention_days` and the number of usage records `deleted`. |
| `clear_analytics_cache` | On success, `matched` counts Redis scan matches for the configured PostHog feature flag cache namespace. Keys can expire before deletion. A cache without pattern deletion support or a Redis error produces a failed command outcome. |
| `createsuperuser` | `account_change` reports `created`, `promoted`, or `password_reset`. The saved account ID is in `user.target.id`. |
| `create_demo` | `users_created` after demo data creation completes. |

### Audio worker API

| Action | When it is emitted | Success | Failure or denial |
| --- | --- | --- | --- |
| `file.audio_job.claim` | The backend issues a job to a worker or rejects its request. Idle polls emit no event. | `success` (`200`) with the file target, `audio_job_id`, and worker `mode`. | `denied` or `failure` follows the API response status. |
| `file.audio_job.complete` | A worker reports the result of an attempt. Events include the file target when the job is resolved. | `success` (`200`) when the backend accepts the report. The reported job outcome is stored separately as `reported_status`. | `denied` or `failure` follows the API response status. Examples include an invalid worker token, an expired or stale lease (`409`), and a file no longer eligible for processing (`410`). |

These events exclude signed URLs and worker-supplied error text. Match them to
worker processing events using `lasuite.details.audio_job_id`.

## Audio extractor worker

The default `service.name` is `dictaphone-audio-extractor` and
`service.node.roles` defaults to `["worker"]` in the supervisor and its attempts.

| Action | When it is emitted | Success | Failure |
| --- | --- | --- | --- |
| `file.transcode` | The worker processes an audio transcoding job. | `success` after downloading the source, converting it, and uploading the audio output. The event includes elapsed processing time. | `failure` at stage `download`, `convert`, `upload`, or `supervisor`, with elapsed processing time. |
| `file.validate` | The worker processes an audio validation job. | `success` after downloading the audio and passing validation. The event includes elapsed processing time. | `failure` at stage `download`, `validate`, or `supervisor`, with elapsed processing time. |

Both events carry `lasuite.details.audio_job_id` and the source path. When the
backend supplies the file and creator, the worker records the same owner fields
as the backend. A failure carries
`event.reason = internal_error` and the stage in `lasuite.details.stage`.
`error.message` contains an exception class or `timeout`. The supervisor
also uses `worker_crash` when the child exits without completing before the
processing deadline. The worker emits its processing event before posting
completion to the backend. A rejected completion report can therefore follow
a `success` processing event.

The worker allocates a separate request ID for each source download and result
upload. A retried download keeps the same ID. The processing event records the
download ID in `http.request.id` and the upload ID, when present, in
`lasuite.details.upload_request_id`. When routed through the gateway, each
transfer sends its ID in `X-Request-ID`.

## S3 gateway

The default `service.name` is `dictaphone-s3-gateway` and
`service.node.roles` defaults to `["gateway"]`.

| Action | When it is emitted | Success | Failure |
| --- | --- | --- | --- |
| `s3.proxy` | The gateway finishes handling a request to `/proxy`. This includes rejected requests. Health probes emit no audit event. | `success` when the status is below `400` and `transfer_reason` is `complete`, with elapsed transfer time. | `failure` for an HTTP status of `400` or above or a transfer reason other than `complete`, with elapsed transfer time. Examples include a blocked target, a concurrency limit, an upstream error, a cancelled request, or an interrupted stream. |

Use `lasuite.details.transfer_reason` to distinguish failures such as
`target_not_allowed`, `upstream_error`, and `transfer_failed`. A stream that
breaks after headers were sent can have outcome `failure` with HTTP `200`.
The event records the method (`GET`, `PUT`, or `OTHER`), gateway HTTP status,
duration in milliseconds, upstream authority when known, and error type when
available. It records `/proxy` as the path. After target validation, it includes
`lasuite.details.target_url` with the target scheme, authority, and path; the
query string is always omitted. The field is absent when the target is missing,
malformed, or rejected by the allowlist. `lasuite.details.bytes_transferred`
counts payload bytes streamed through the gateway: upload bytes read from the
request or download bytes written to the response. It includes partial
transfers; requests rejected before streaming report zero.
The gateway records the worker's `X-Request-ID` in `http.request.id` and
generates a UUID for requests with a missing, repeated, or invalid ID. The
correlation header stays between the worker and gateway.
The gateway handles storage URLs without account context. Join its transfer
events to the worker audit event using the download or upload request ID above
to find the file owner. This join requires the worker to emit the request ID.
A supervisor timeout or crash event can lack the IDs allocated by the child.
