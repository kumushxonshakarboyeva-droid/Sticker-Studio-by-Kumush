import os
import subprocess
import tempfile
from pathlib import Path

from PIL import Image
from rembg import new_session, remove


VIDEO_LIMIT_BYTES = 256 * 1024


def run_ffmpeg(command):
    result = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True
    )

    if result.returncode != 0:
        raise RuntimeError(result.stderr[-1500:])


def remove_video_background(src, dst):
    """
    Videodan kadrlarni ajratadi, AI orqali fonni olib tashlaydi
    va shaffof WEBM video yaratadi.
    """

    session = new_session("u2netp")

    with tempfile.TemporaryDirectory() as temp:
        frames_dir = Path(temp) / "frames"
        frames_dir.mkdir()

        # Videodan 3 soniyagacha, 15 FPS kadr ajratish
        run_ffmpeg([
            "ffmpeg", "-y",
            "-i", str(src),
            "-t", "3",
            "-vf",
            "fps=15,scale=720:720:force_original_aspect_ratio=decrease",
            str(frames_dir / "%06d.png")
        ])

        frames = sorted(frames_dir.glob("*.png"))

        if not frames:
            raise RuntimeError("Videodan kadr ajratilmadi")

        # Har bir kadr fonini AI bilan olib tashlash
        for frame_path in frames:
            with Image.open(frame_path) as image:
                result = remove(
                    image.convert("RGBA"),
                    session=session
                )

                result.save(frame_path, format="PNG")

        # Shaffof WEBM yaratish
        for bitrate in ("450K", "300K", "200K", "120K", "70K"):
            run_ffmpeg([
                "ffmpeg", "-y",
                "-framerate", "15",
                "-i", str(frames_dir / "%06d.png"),
                "-t", "3",
                "-vf",
                "scale=512:512:force_original_aspect_ratio=decrease,"
                "pad=512:512:(ow-iw)/2:(oh-ih)/2:color=black@0,"
                "format=yuva420p",
                "-c:v", "libvpx-vp9",
                "-pix_fmt", "yuva420p",
                "-b:v", bitrate,
                "-an",
                "-auto-alt-ref", "0",
                str(dst)
            ])

            if os.path.getsize(dst) <= VIDEO_LIMIT_BYTES:
                return

        raise RuntimeError("AI stiker hajmi 256 KB dan oshdi")
