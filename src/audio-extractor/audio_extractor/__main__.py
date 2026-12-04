"""Command line entry point for the audio worker supervisor."""

import argparse
import logging

from audio_extractor.auditing import configure_audit_logging
from audio_extractor.sentry import init_sentry
from audio_extractor.settings import Settings
from audio_extractor.worker import run


def main() -> None:
    """Start the supervisor and recycle after the configured worker lifetime."""
    parser = argparse.ArgumentParser(description="Pull and process audio tasks")
    parser.parse_args()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    configure_audit_logging()
    settings = Settings()
    init_sentry(settings)
    run(settings)


if __name__ == "__main__":
    main()
