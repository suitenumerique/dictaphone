# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0),
and this project adheres to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- ✨(backend) add structured audit logs
- ✨(backend/audio-extractor) audit audio job processing
- ✨(audio-extractor) audit S3 gateway transfers
- ✨(backend) add pluggable analytics and user feature flags
- ✨(backend) add a per-user rollout for the participant-count prompt
- ✨(backend) add a command to clear cached analytics feature flags
- ✨(backend) configure direct transcription request fields

### Fixed

- 🔒(audio-extractor) pin django to the backend’s patched version

### Upgrade notes

- Move custom `TRANSCRIPTION_SERVICE_ASR_MODEL` and
  `TRANSCRIPTION_SERVICE_RESPONSE_FORMAT` values to the `model` and
  `response_format` keys in the `TRANSCRIPTION_SERVICE_PAYLOAD` JSON object.
  Setting the object replaces the default payload, so include both keys.
