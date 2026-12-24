
import os
import re
import math
import shutil
import subprocess
from pathlib import Path


# ==========================================
# Configuration
# ==========================================

MAX_MB = int(os.environ.get("MAX_SIZE_MB", "200"))
PART_MB = int(os.environ.get("PART_SIZE_MB", "90"))
NAME = os.environ.get("OUTPUT_NAME", "video")
RESOLUTION = int(os.environ.get("RESOLUTION", "720"))
FPS = int(os.environ.get("FPS", "30"))
PRESET = os.environ.get("PRESET", "veryfast")

MAX_ATTEMPTS = 6
MAX_SPLIT_ATTEMPTS = 12
SAFETY_MARGIN = 0.90


# ==========================================
# Validate configuration
# ==========================================

if MAX_MB <= 0:
    raise ValueError("Maximum size must be positive")

if not 1 <= PART_MB <= 90:
    raise ValueError("Part size must be between 1 and 90 MB")

if not re.fullmatch(r"[a-zA-Z0-9_-]+", NAME):
    raise ValueError(
        "Output name must contain only letters, "
        "numbers, underscores or hyphens"
    )

if RESOLUTION not in (0, 360, 480, 720, 1080, 1440, 2160):
    raise ValueError("Invalid resolution")

if FPS not in (0, 15, 24, 25, 30, 50, 60):
    raise ValueError("Invalid FPS")

if PRESET not in (
    "ultrafast",
    "superfast",
    "veryfast",
    "faster",
    "fast",
    "medium",
    "slow"
):
    raise ValueError("Invalid encoding preset")


# ==========================================
# Paths and size limits
# ==========================================

MAX_BYTES = MAX_MB * 1_000_000
PART_BYTES = PART_MB * 1_000_000

work = Path(os.environ["RUNNER_TEMP"]) / "video-work"

source = work / "source.mp4"
compressed = work / "compressed.mp4"
segments = work / "segments"

output = Path.cwd() / "videos" / NAME


# ==========================================
# Helper functions
# ==========================================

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


def has_audio(path):
    result = subprocess.check_output([
        "ffprobe",
        "-v", "error",
        "-select_streams", "a:0",
        "-show_entries", "stream=index",
        "-of", "csv=p=0",
        str(path)
    ])

    return bool(result.strip())


def format_size(size):
    return f"{size / 1_000_000:.2f} MB"


# ==========================================
# Read source video information
# ==========================================

if not source.is_file():
    raise FileNotFoundError("Downloaded video not found")

duration = get_duration(source)
original_size = source.stat().st_size
audio_exists = has_audio(source)

print("\n==========================================")
print("VIDEO INFORMATION")
print("==========================================")
print(f"Duration: {duration:.2f} seconds")
print(f"Original size: {format_size(original_size)}")
print(f"Maximum total size: {MAX_MB} MB")
print(f"Maximum part size: {PART_MB} MB")
print(f"Resolution: {RESOLUTION or 'Original'}")
print(f"FPS: {FPS or 'Original'}")
print(f"Preset: {PRESET}")
print(f"Audio: {'Yes' if audio_exists else 'No'}")
print("Encoding mode: Single pass")


# ==========================================
# Calculate target bitrate
# ==========================================

# Reserve 10% for encoding variance and
# container overhead.

total_bitrate = int(
    MAX_BYTES * 8 * SAFETY_MARGIN / duration
)

if audio_exists:
    audio_bitrate = min(96_000, total_bitrate // 5)
else:
    audio_bitrate = 0

video_bitrate = total_bitrate - audio_bitrate

print(f"Target video bitrate: {video_bitrate / 1000:.0f} kbps")
print(f"Target audio bitrate: {audio_bitrate / 1000:.0f} kbps")


# ==========================================
# Single-pass video compression
# ==========================================

def compress(bitrate):

    if bitrate < 10_000:
        raise RuntimeError(
            "Target size is too small for this video"
        )

    filters = []

    # Preserve aspect ratio and avoid upscaling.
    if RESOLUTION > 0:
        filters.append(
            f"scale=-2:trunc(min(ih\\,{RESOLUTION})/2)*2"
        )
    else:
        filters.append(
            "scale=trunc(iw/2)*2:trunc(ih/2)*2"
        )

    # FPS = 0 preserves the original frame rate.
    if FPS > 0:
        filters.append(f"fps={FPS}")

    command = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-stats_period", "10",

        "-i", source,

        "-map", "0:v:0",
        "-map", "0:a:0?",

        "-vf", ",".join(filters),

        "-c:v", "libx264",
        "-preset", PRESET,
        "-pix_fmt", "yuv420p",

        "-b:v", str(bitrate),
        "-maxrate", str(int(bitrate * 1.5)),
        "-bufsize", str(bitrate * 2),

        # Add keyframes every 2 seconds to make
        # segmentation more accurate.
        "-force_key_frames", "expr:gte(t,n_forced*2)"
    ]

    if audio_exists:
        command.extend([
            "-c:a", "aac",
            "-b:a", str(audio_bitrate)
        ])
    else:
        command.append("-an")

    command.extend([
        "-movflags", "+faststart",
        compressed
    ])

    run(*command)


# ==========================================
# Split video without re-encoding
# ==========================================

def split_video(segment_time):

    if segments.exists():
        shutil.rmtree(segments)

    segments.mkdir(parents=True)

    run(
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-stats_period", "10",

        "-i", compressed,

        "-map", "0:v:0",
        "-map", "0:a:0?",

        # Stream copy: no additional quality loss.
        "-c", "copy",

        "-f", "segment",
        "-segment_time", str(segment_time),
        "-reset_timestamps", "1",
        "-segment_format", "mp4",
        "-segment_format_options", "movflags=+faststart",

        segments / f"{NAME}_part_%03d.mp4"
    )

    return sorted(segments.glob("*.mp4"))


# ==========================================
# Compress, split and verify
# ==========================================

for attempt in range(MAX_ATTEMPTS):

    print("\n==========================================")
    print(f"COMPRESSION ATTEMPT {attempt + 1}")
    print("==========================================")
    print(f"Video bitrate: {video_bitrate / 1000:.0f} kbps")

    compress(video_bitrate)

    size = compressed.stat().st_size

    print(f"\nCompressed size: {format_size(size)}")

    # Retry compression if the total size is too large.
    if size > MAX_BYTES:

        print("Compressed video exceeds maximum size.")
        print("Reducing bitrate and retrying...")

        video_bitrate = int(
            video_bitrate * MAX_BYTES / size * 0.90
        )

        continue

    # No segmentation needed if the video already
    # fits within the maximum part size.
    if size <= PART_BYTES:

        if segments.exists():
            shutil.rmtree(segments)

        segments.mkdir(parents=True)

        shutil.copy2(
            compressed,
            segments / f"{NAME}.mp4"
        )

        parts = sorted(segments.glob("*.mp4"))

    else:

        # Estimate segment duration from the actual
        # compressed file size.
        segment_time = (
            get_duration(compressed)
            * PART_BYTES
            / size
            * 0.90
        )

        print("\n==========================================")
        print("SEGMENTATION")
        print("==========================================")

        for split_attempt in range(MAX_SPLIT_ATTEMPTS):

            print(
                f"\nSplit attempt {split_attempt + 1}: "
                f"{segment_time:.2f} seconds per part"
            )

            parts = split_video(segment_time)

            if not parts:
                raise RuntimeError(
                    "No segments were generated"
                )

            largest = max(
                p.stat().st_size for p in parts
            )

            print(f"Number of parts: {len(parts)}")
            print(f"Largest part: {format_size(largest)}")

            # All parts are within the limit.
            if largest <= PART_BYTES:
                break

            print("A part exceeds the size limit.")
            print("Reducing segment duration...")

            segment_time *= min(
                0.85,
                PART_BYTES / largest * 0.90
            )

        else:
            raise RuntimeError(
                "Could not split video within the size limit"
            )

    # Verify the combined size of all segments.
    total_size = sum(
        p.stat().st_size for p in parts
    )

    # Segmentation may add container overhead.
    if total_size > MAX_BYTES:

        print("Combined segments exceed maximum size.")
        print("Reducing bitrate and retrying...")

        video_bitrate = int(
            video_bitrate * MAX_BYTES / total_size * 0.90
        )

        continue

    # Compression and segmentation successful.
    break

else:
    raise RuntimeError(
        "Could not achieve the target video size "
        f"after {MAX_ATTEMPTS} attempts"
    )


# ==========================================
# Final validation
# ==========================================

if not parts:
    raise RuntimeError("No output files generated")

for part in parts:

    if part.stat().st_size > PART_BYTES:
        raise RuntimeError(
            f"{part.name} exceeds maximum part size"
        )

    if part.stat().st_size == 0:
        raise RuntimeError(
            f"{part.name} is empty"
        )

    run(
        "ffprobe",
        "-v", "error",
        part
    )

total_size = sum(
    p.stat().st_size for p in parts
)

if total_size > MAX_BYTES:
    raise RuntimeError(
        "Final output exceeds maximum total size"
    )


# ==========================================
# Copy verified files into the repository
# ==========================================

# Replace previous output only after successful
# compression and validation.

if output.is_symlink() or output.is_file():
    output.unlink()
elif output.exists():
    shutil.rmtree(output)

output.mkdir(parents=True)

print("\n==========================================")
print("FINAL OUTPUT")
print("==========================================")

for part in parts:

    destination = output / part.name

    shutil.copy2(part, destination)

    print(
        f"{destination.name}: "
        f"{format_size(destination.stat().st_size)}"
    )


# ==========================================
# Summary
# ==========================================

reduction = (
    1 - total_size / original_size
) * 100

print("\n==========================================")
print("COMPLETED SUCCESSFULLY")
print("==========================================")
print(f"Original size: {format_size(original_size)}")
print(f"Final size: {format_size(total_size)}")
print(f"Size reduction: {reduction:.2f}%")
print(f"Number of files: {len(parts)}")
print(f"Output directory: {output}")
print(f"All parts are at most {PART_MB} MB")
print(f"Combined size is at most {MAX_MB} MB")
print("Ready to commit and push.")
