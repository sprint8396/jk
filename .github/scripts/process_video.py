
import os
import re
import math
import shutil
import subprocess
from pathlib import Path


def run(*args):
    subprocess.run(
        [str(arg) for arg in args],
        check=True
    )


def get_duration(path):
    result = subprocess.check_output([
        "ffprobe",
        "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(path)
    ])
    duration = float(result)

    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("Invalid video duration")

    return duration


# Configuration
MAX_MB = int(os.environ.get("MAX_SIZE_MB", "200"))
PART_MB = int(os.environ.get("PART_SIZE_MB", "90"))
NAME = os.environ.get("OUTPUT_NAME", "video")

if MAX_MB <= 0:
    raise ValueError("Maximum size must be positive")

if not 1 <= PART_MB <= 90:
    raise ValueError("Part size must be between 1 and 90 MB")

if not re.fullmatch(r"[a-zA-Z0-9_-]+", NAME):
    raise ValueError("Invalid output name")

MAX_BYTES = MAX_MB * 1_000_000
PART_BYTES = PART_MB * 1_000_000

work = Path(os.environ["RUNNER_TEMP"]) / "video-work"
source = work / "source.mp4"
compressed = work / "compressed.mp4"
passlog = work / "ffmpeg-pass"
segments = work / "segments"

output = Path.cwd() / "videos" / NAME

duration = get_duration(source)

print(f"Duration: {duration:.2f} seconds")
print(f"Original size: {source.stat().st_size / 1e6:.2f} MB")
print(f"Target size: {MAX_MB} MB")
print(f"Maximum part size: {PART_MB} MB")


# Calculate the bitrate budget.
# Reserve 5% for container overhead and encoding variance.
total_bitrate = int(MAX_BYTES * 8 * 0.95 / duration)

audio_bitrate = min(96_000, total_bitrate // 5)
video_bitrate = total_bitrate - audio_bitrate


def compress(bitrate):
    if bitrate < 10_000:
        raise RuntimeError("Target size is too small for this video")

    common = [
        "ffmpeg", "-y",
        "-i", source,
        "-map", "0:v:0",
        "-c:v", "libx264",
        "-preset", "medium",
        "-pix_fmt", "yuv420p",
        "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
        "-b:v", str(bitrate),
        "-force_key_frames", "expr:gte(t,n_forced*2)",
        "-passlogfile", passlog
    ]

    # First pass: analyze the video
    run(
        *common,
        "-pass", "1",
        "-an",
        "-f", "null",
        "/dev/null"
    )

    # Second pass: encode the video
    run(
        *common,
        "-pass", "2",
        "-map", "0:a:0?",
        "-c:a", "aac",
        "-b:a", str(audio_bitrate),
        "-movflags", "+faststart",
        compressed
    )


def split_video(segment_time):
    if segments.exists():
        shutil.rmtree(segments)

    segments.mkdir()

    run(
        "ffmpeg", "-y",
        "-i", compressed,
        "-map", "0:v:0",
        "-map", "0:a:0?",
        "-c", "copy",
        "-f", "segment",
        "-segment_time", str(segment_time),
        "-reset_timestamps", "1",
        "-segment_format", "mp4",
        "-segment_format_options", "movflags=+faststart",
        segments / f"{NAME}_part_%03d.mp4"
    )

    return sorted(segments.glob("*.mp4"))


# Compress, verify, and retry when necessary.
for attempt in range(6):
    print(f"\nCompression attempt {attempt + 1}")
    print(f"Video bitrate: {video_bitrate / 1000:.0f} kbps")

    compress(video_bitrate)

    size = compressed.stat().st_size
    print(f"Compressed size: {size / 1e6:.2f} MB")

    if size > MAX_BYTES:
        video_bitrate = int(
            video_bitrate * MAX_BYTES / size * 0.93
        )
        continue

    if size <= PART_BYTES:
        if segments.exists():
            shutil.rmtree(segments)

        segments.mkdir()
        shutil.copy2(compressed, segments / f"{NAME}.mp4")
        parts = sorted(segments.glob("*.mp4"))

    else:
        # Estimate segment duration using actual encoded size.
        segment_time = (
            get_duration(compressed)
            * PART_BYTES / size
            * 0.90
        )

        # Stream-copy segmentation avoids further quality loss.
        # Verify actual sizes because bitrate is not constant.
        for split_attempt in range(12):
            parts = split_video(segment_time)

            if not parts:
                raise RuntimeError("No segments were generated")

            largest = max(p.stat().st_size for p in parts)

            if largest <= PART_BYTES:
                break

            print(
                f"Largest part: {largest / 1e6:.2f} MB. "
                "Reducing segment duration..."
            )

            segment_time *= min(
                0.85,
                PART_BYTES / largest * 0.90
            )

        else:
            raise RuntimeError(
                "Could not split video within the size limit"
            )

    total_size = sum(p.stat().st_size for p in parts)

    # Segmentation adds some container overhead.
    if total_size > MAX_BYTES:
        video_bitrate = int(
            video_bitrate * MAX_BYTES / total_size * 0.93
        )
        continue

    break

else:
    raise RuntimeError("Could not achieve the target video size")


# Final validation before committing anything.
assert parts
assert all(p.stat().st_size <= PART_BYTES for p in parts)
assert sum(p.stat().st_size for p in parts) <= MAX_BYTES

# Replace previous output only after successful processing.
if output.exists():
    shutil.rmtree(output)

output.mkdir(parents=True)

print("\nFinal output:")

for part in parts:
    destination = output / part.name
    shutil.copy2(part, destination)

    print(
        f"{destination.name}: "
        f"{destination.stat().st_size / 1e6:.2f} MB"
    )

print(f"\nTotal size: {total_size / 1e6:.2f} MB")
print(f"Number of files: {len(parts)}")
