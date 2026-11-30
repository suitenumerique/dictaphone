"""Audio conversion and output validation."""

import json
import math
from pathlib import Path

from audio_extractor.utils import ProcessingError, _run, _run_pipeline


def _convert(
    source: Path,
    destination: Path,
    timeout: float,
    *,
    output_sample_rate: int = 16000,
    output_bitrate: str = "64k",
) -> float:
    """Convert the first audio stream using configured output parameters."""
    ffmpeg = [
        "ffmpeg",  # Media converter.
        "-nostdin",  # Never wait for interactive input.
        "-hide_banner",  # Keep logs focused on actionable errors.
        "-loglevel",  # Limit FFmpeg output volume.
        "error",  # Report errors only; stderr is captured on failure.
    ]
    pcm = [
        "-f",  # Use the same raw PCM format at both ends of the pipe.
        "f32le",
        "-ar",  # Set the sample rate.
        str(output_sample_rate),  # Use the configured sample rate.
        "-ac",  # Downmix all channels to mono.
        "1",  # Use a single audio channel.
    ]
    decode = [
        *ffmpeg,
        "-fflags",
        "+discardcorrupt+genpts",  # Discard corrupt packets & generate missing PTS.
        "-err_detect",  # Ignore errors if possible.
        "ignore_err",
        "-i",  # Specify the downloaded source file.
        str(source),  # Source media path.
        "-map",  # Select the first audio stream explicitly.
        "0:a:0",  # Ignore video and additional audio streams.
        *pcm,
        "-c:a",
        "pcm_f32le",
        "pipe:1",
    ]
    # The raw PCM pipe carries only audio samples, removing metadata and chapters.
    # Rebuild timestamps from decoded audio samples to prevent non-monotonic
    # timestamps in the OGG muxer. The encoder uses integer sample timestamps
    # without rounding, even when format changes cause the decoder to rebuild filters.
    encode = [
        *ffmpeg,
        *pcm,
        "-i",
        "pipe:0",
        "-c:a",  # Select the audio encoder.
        "libopus",  # Encode to the OGG Opus format.
        "-b:a",  # Set the target audio bitrate.
        output_bitrate,  # Use the configured bitrate.
        "-vbr",  # Enable variable bitrate encoding.
        "on",  # Let Opus allocate bits where they are most useful.
        "-application",  # Tune Opus for the intended workload.
        "audio",  # Use the full-quality audio application mode.
        "-f",  # Force a stable output container.
        "ogg",  # Use the configured output format.
        "-y",  # Replace a temporary output if it already exists.
        str(destination),  # Output media path.
    ]
    _run_pipeline(decode, encode, timeout)
    if not destination.is_file() or destination.stat().st_size == 0:
        raise ProcessingError("FFmpeg produced no audio output")
    metadata = _run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=codec_type,codec_name,channels,sample_rate:format=duration",
            "-of",
            "json",
            str(destination),
        ],
        timeout,
        capture_output=True,
    )
    try:
        data = json.loads(metadata)
        stream = data["streams"][0]
        duration = float(data["format"]["duration"])
        valid = (
            stream.get("codec_type") == "audio"
            and stream.get("codec_name") == "opus"
            and int(stream["channels"]) == 1
            and int(stream["sample_rate"]) in {8000, 12000, 16000, 24000, 48000}
            and math.isfinite(duration)
            and duration > 0
        )
    except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ProcessingError("FFmpeg output has invalid audio metadata") from exc
    if not valid:
        raise ProcessingError("FFmpeg output is not a valid audio stream")
    return duration
