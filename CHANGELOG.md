# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0),
and this project adheres to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

See [changelog.d/](changelog.d/) for unreleased changes.

<!-- towncrier release notes start -->

## [0.20.2] - 2026-12-22

### Changed

- ✨(backend) use shared account fields in authentication and feature flag logs
- ✨(backend/audio-extractor) log the file owner on file audit events
- 📝(backend) include the full object path in storage deletion audit events

### Fixed

- 🐛(backend) prevent file purge failures when restore races with deletion

## [0.20.1] - 2026-12-18

### Changed

- ⬆️(frontend) upgrade La Suite UI components to 2.1.0
- 🔥(frontend) remove legacy browser recording storage
- 🔧(frontend) restore npm peer dependency checks locally and in Docker

### Fixed

- 🐛(frontend) fit the language button highlight to its label
- 🐛(frontend) keep the recording header steady while scrolling

### Upgrade notes

- ⚠️(frontend) export legacy browser drafts before upgrading

  Users need to opload or download any local IndexedDB recording drafts
  from the recordings list using the previous release. After upgrading,
  the web app can only recover local drafts stored in OPFS.
  It has been a couple of weeks since the release that introduced
  this change, so it should be fine.

## [0.20.0] - 2026-12-17

The big news: this release introduces a new experimental direct
transcription mode, so that deploying the Summary micro service
is not required anymore.
This mode is experimental and anything related to it can have breaking
changes in the future; until it's considered stable.

As we get closer to a v1.0.0 release, we are also introducing a proper
changelog.

### Added

- ✨(backend) accept and expose participant counts for transcription
  as speaker hints. Roll out the prompt per user and allow the count to be
  corrected when retrying a transcript.
- ✨(backend) add an opt-in experimental direct transcription route
  with retries and fallback to the standard service. Send speaker and duration
  hints, support configurable request fields and prompts by user or email
  domain, and save request settings with the transcript. Track audio length,
  retries, and outcomes in analytics, and audit the processing outcome.
- ✨(backend) add pluggable analytics and per-user feature flags
  with a command to clear cached flag evaluations and backend hostnames on
  PostHog events.
- ✨(chart) deploy dedicated direct transcription workers in chart 0.9.0
  with per-instance service settings and an optional development mock. Deploy
  the workers before enabling the experimental rollout.
- ✨(dev) add a direct transcription mock for Compose and Tilt
  that uses recording hints to generate timed speaker turns and words, and logs
  the received prompt for local debugging.
- ✨(frontend) let users choose a participant count when saving a recording
  or retrying a transcript, and preserve the choice for upload recovery.
- ✨(frontend) show direct transcription settings on recordings
  so users can inspect the model, language, prompt, and speaker count.
- ✨(mobile) let users choose a participant count when saving a recording
  or retrying a transcript in mobile v1.9.0.

### Changed

- ⬆️(audio-extractor) pin Django to 5.2.20 and update FFmpeg to 9.1-r1
- ⬆️(ci) update the Python, uv, and Node.js setup actions
- ⬆️(frontend) update Vite to 8.4.4
- 📝(dev) clarify when to add or update Python type hints
- 🔧(dev) enable the participant-count prompt in Tilt

### Fixed

- ✅(backend) stabilize the email search test with a fixed requester address
- 🐛(backend) retry Docs creation only when safe to replay
  and skip queued requests for deleted transcripts.
- 🐛(backend) retry standard transcription submissions on transient failures
  with a configurable list of retryable HTTP statuses.
- 🐛(backend) retry transient transcript and summary download failures
- 🐛(backend) submit summaries in a separate task and retry temporary
  storage failures without rerunning transcription. A queue handoff failure
  can still leave the summary pending.
- 🐛(frontend) keep uploading when transcription settings cannot be saved
  and warn that the options may be unavailable during recovery.
- 🔒(backend) redact sensitive upstream HTTP diagnostics in Sentry
- 🔒(frontend) require patched zlib in both frontend images
