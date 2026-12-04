# Audit logs

The Django backend (web and Celery) emits structured JSON audit events to standard output. Filter by
`service.name` and `event.action` to find the operation you want to investigate.

Web and mobile actions are audited at the backend when they make a request.
Browser or app actions on already-loaded data, such as copying to the
clipboard, are outside this audit trail.

## Reading an event

- **Outcome.** The tables use `lasuite.outcome` so that `denied` remains distinct
  from `failure`. The ECS field `event.outcome` records both as `failure`.
- **Request and diagnostics.** When available, the event includes
  `http.request.method`, `http.request.id`, `http.response.status_code`, and
  `url.path`. The path excludes the query string. Look for an outcome reason in
  `event.reason`, a safe error code or type in `error.message` or `error.type`,
  and operation-specific fields under `lasuite.details`. `event.duration`,
  when present, is elapsed nanoseconds. Request events use automatic timing.
- **Actor.** When an account is known, look for `user.id`
  and the OIDC subject in `lasuite.actor.sub`. Set
  `AUDIT_LOG_PERSONAL_DATA=true` to include account email and full name where
  available.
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

Web requests carry `http.request.id`.

API paths below are relative to `/api/v1.0`. For actions audited by the Django
REST Framework mixin, HTTP `401`, `403`, and `429` produce `denied`. Other
`4xx` and `5xx` responses produce `failure`.
The mobile login credential checks override this mapping for specific `400`
responses.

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
revocation).
Token values, authorization codes, and PKCE verifiers are excluded.

Password sign-in records `lasuite.auth.method = password` on `user.login`.
Admin logout records `session`.
