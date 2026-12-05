"""Build the tutorial videos, captions and the PDF guide from web/src/content/tutorials/*.json.

    TENALI_TUTORIAL_MUSIC="C:/path/to/veena.mp3" python tools/tutorial/build.py [overview] [detailed]

Steps: narrate each step (edge-tts, cached), draw a frame per step (instructions on the left,
the captured app screen on the right), encode the video with quiet background music that dips
under the voice, write captions and chapters, then save the step timings back into the JSON so
the Help page and the home page can jump to any step. The detailed guide also gets a PDF.
Run capture.py first so .cache/screens has the app screenshots.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import edge_tts
import imageio_ffmpeg
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from capture import screen_file

ROOT = Path(__file__).resolve().parents[2]
CONTENT = ROOT / "web" / "src" / "content" / "tutorials"
PUBLIC = ROOT / "web" / "public"
CACHE = Path(__file__).resolve().parent / ".cache"
FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()

VOICE = "en-IN-NeerjaExpressiveNeural"
RATE = 44100
W, H = 1920, 1080
PANEL = 620
NAVY, GOLD, LIGHT, WHITE, SOFT = (23, 56, 95), (217, 164, 65), (238, 242, 247), (255, 255, 255), (200, 214, 232)
LEAD_IN, TAIL = 0.6, 1.5          # silence before and after the voice in each step
MIN_STEP = {"overview": 7, "detailed": 9}
MUSIC_RMS_DB, DUCK, RELEASE, FADE_IN, FADE_OUT = -31.0, 0.35, 0.35, 3.0, 5.0
VOICE_PEAK = 0.65
FONTS = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"


def font(size: int, bold: bool = False):
    for name in (("segoeuib.ttf", "arialbd.ttf") if bold else ("segoeui.ttf", "arial.ttf")):
        if (FONTS / name).exists():
            return ImageFont.truetype(str(FONTS / name), size)
    return ImageFont.load_default(size)


def run(*args: str) -> None:
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


def decode(path: Path, channels: int = 1) -> np.ndarray:
    raw = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-i", str(path), "-f", "f32le",
                          "-ac", str(channels), "-ar", str(RATE), "-"], check=True, capture_output=True).stdout
    audio = np.frombuffer(raw, dtype=np.float32)
    return audio.reshape(-1, channels) if channels > 1 else audio


async def speak(text: str, path: Path) -> None:
    await edge_tts.Communicate(text, VOICE, rate="+0%").save(str(path))


def narration(text: str) -> np.ndarray:
    path = CACHE / "voice" / (hashlib.sha256(f"{VOICE}|{text}".encode()).hexdigest()[:20] + ".mp3")
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        asyncio.run(speak(text, path))
    voice = decode(path)
    peak = float(np.abs(voice).max()) or 1.0
    return voice * (VOICE_PEAK / peak)


def wrap(draw: ImageDraw.ImageDraw, text: str, face, width: int) -> list[str]:
    lines: list[str] = []
    for paragraph in text.split("\n"):
        words, line = paragraph.split(), ""
        for word in words:
            trial = f"{line} {word}".strip()
            if draw.textlength(trial, font=face) <= width:
                line = trial
            else:
                lines.append(line)
                line = word
        lines.append(line)
    return lines


def text_block(draw, xy, text, face, width, fill, gap=10, bullet=None) -> int:
    x, y = xy
    indent = 34 if bullet is not None else 0
    for index, line in enumerate(wrap(draw, text, face, width - indent)):
        if index == 0 and bullet is not None:
            draw.text((x, y), bullet, font=face, fill=GOLD)
        draw.text((x + indent, y), line, font=face, fill=fill)
        y += face.size + gap
    return y


def slide_frame(guide: dict, chapter: dict, step: dict) -> Image.Image:
    image = Image.new("RGB", (W, H), NAVY)
    draw = ImageDraw.Draw(image)
    logo = PUBLIC / "tenali-logo.png"
    if logo.exists():
        mark = Image.open(logo).convert("RGBA")
        mark.thumbnail((220, 110))
        image.paste(mark, (160, 120), mark)
    draw.text((160, 270), guide["title"].upper(), font=font(30, True), fill=GOLD)
    y = text_block(draw, (160, 330), step["title"], font(84, True), W - 320, WHITE, gap=16)
    y += 30
    for point in step.get("points") or step.get("explain", []):
        y = text_block(draw, (160, y), point, font(44), W - 320, SOFT, gap=12, bullet="•") + 18
    draw.rectangle((0, H - 12, W, H), fill=GOLD)
    return image


def screen_frame(guide: dict, chapter: dict, step: dict, number: int) -> Image.Image:
    image = Image.new("RGB", (W, H), LIGHT)
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, PANEL, H), fill=NAVY)
    x, width = 56, PANEL - 100
    draw.text((x, 64), chapter["title"].upper(), font=font(24, True), fill=GOLD)
    y = text_block(draw, (x, 110), step["title"], font(50, True), width, WHITE, gap=10) + 16
    if step.get("menu"):
        label = step["menu"].replace(" > ", "  ›  ")
        face = font(26, True)
        box = draw.textbbox((x + 18, y + 10), label, font=face)
        draw.rounded_rectangle((x, y, min(box[2] + 18, PANEL - 40), box[3] + 14), radius=22, fill=(36, 77, 125))
        draw.text((x + 18, y + 10), label, font=face, fill=WHITE)
        y = box[3] + 44
    lines = step.get("how") or step.get("explain", [])
    numbered = bool(step.get("how"))
    for index, line in enumerate(lines):
        if y > H - 150:
            break
        y = text_block(draw, (x, y), line, font(30), width, SOFT, gap=9,
                       bullet=f"{index + 1}." if numbered else "•") + 16
    draw.text((x, H - 70), f"Step {number}", font=font(22, True), fill=(140, 165, 196))
    shot = Image.open(screen_file(step["screen"])).convert("RGB")
    area_w, area_h = W - PANEL - 100, H - 120
    shot.thumbnail((area_w, area_h), Image.LANCZOS)
    left = PANEL + (W - PANEL - shot.width) // 2
    top = (H - shot.height) // 2
    draw.rounded_rectangle((left - 2, top - 2, left + shot.width + 1, top + shot.height + 1), radius=6, fill=(190, 201, 216))
    image.paste(shot, (left, top))
    return image


def stamp(seconds: float) -> str:
    whole = int(seconds)
    return f"{whole // 3600:02d}:{whole // 60 % 60:02d}:{whole % 60:02d}.{int(round((seconds - whole) * 1000)) % 1000:03d}"


def caption_cues(text: str, start: float, length: float) -> list[tuple[float, float, str]]:
    sentences = [part for part in re.split(r"(?<=[.!?])\s+", text.strip()) if part]
    chunks: list[str] = []
    for sentence in sentences:
        chunks.extend(textwrap.wrap(sentence, 84) if len(sentence) > 120 else [sentence])
    total = sum(len(chunk) for chunk in chunks) or 1
    cues, at = [], start
    for chunk in chunks:
        span = length * len(chunk) / total
        cues.append((at, at + span, chunk))
        at += span
    return cues


def music_bed(length: int, voiced: list[tuple[float, float]]) -> np.ndarray | None:
    source = os.environ.get("TENALI_TUTORIAL_MUSIC")
    if not source:
        print("TENALI_TUTORIAL_MUSIC is not set; building without background music.")
        return None
    music = decode(Path(source), channels=2)
    music = np.tile(music, (math.ceil(length / len(music)), 1))[:length]
    rms = float(np.sqrt(np.mean(music ** 2))) or 1.0
    music *= (10 ** (MUSIC_RMS_DB / 20)) / rms
    gain = np.ones(length, dtype=np.float32)
    ramp = int(RELEASE * RATE)
    for begin, end in voiced:
        a, b = max(0, int(begin * RATE) - ramp), min(length, int(end * RATE) + ramp)
        gain[a:b] = np.minimum(gain[a:b], DUCK)
    kernel = np.ones(ramp, dtype=np.float32) / ramp
    gain = np.convolve(gain, kernel, mode="same")
    fade_in, fade_out = int(FADE_IN * RATE), int(FADE_OUT * RATE)
    gain[:fade_in] *= np.linspace(0, 1, fade_in)
    gain[-fade_out:] *= np.linspace(1, 0, fade_out)
    return music * gain[:, None]


def build(name: str) -> None:
    path = CONTENT / f"{name}.json"
    guide = json.loads(path.read_text(encoding="utf-8"))
    work = CACHE / "build" / name
    (work / "frames").mkdir(parents=True, exist_ok=True)
    steps = [(chapter, step) for chapter in guide["chapters"] for step in chapter["steps"]]
    missing = [step["screen"] for _, step in steps if step.get("screen") and not screen_file(step["screen"]).exists()]
    if missing:
        sys.exit(f"Run capture.py first; missing screens: {', '.join(sorted(set(missing)))}")

    clock, voices, voiced, concat, cues, frames = 0.0, [], [], [], [], {}
    for number, (chapter, step) in enumerate(steps, start=1):
        voice = narration(step["narration"])
        talk = len(voice) / RATE
        length = float(max(MIN_STEP[name], math.ceil(LEAD_IN + talk + TAIL)))
        step["start"], step["end"] = round(clock, 2), round(clock + length, 2)
        if step is chapter["steps"][0]:
            chapter["start"] = step["start"]
        voices.append((clock + LEAD_IN, voice))
        voiced.append((clock + LEAD_IN, clock + LEAD_IN + talk))
        cues.extend(caption_cues(step["narration"], clock + LEAD_IN, talk))
        frame = slide_frame(guide, chapter, step) if not step.get("screen") else screen_frame(guide, chapter, step, number)
        frame_path = work / "frames" / f"{number:03d}.png"
        frame.save(frame_path)
        frames[step["id"]] = frame_path
        concat.append(f"file '{frame_path.as_posix()}'\nduration {length}")
        clock += length
    guide["duration"] = round(clock, 2)
    concat.append(f"file '{(work / 'frames' / f'{len(steps):03d}.png').as_posix()}'")
    (work / "frames.txt").write_text("\n".join(concat) + "\n", encoding="utf-8")

    total = int(math.ceil(clock * RATE))
    speech = np.zeros(total, dtype=np.float32)
    for begin, voice in voices:
        at = int(begin * RATE)
        speech[at:at + len(voice)] += voice[: total - at]
    mix = np.repeat(speech[:, None], 2, axis=1)
    music = music_bed(total, voiced)
    if music is not None:
        mix += music
        talking = np.zeros(total, dtype=bool)
        for begin, end in voiced:
            talking[int(begin * RATE):int(end * RATE)] = True
        voice_db = 20 * math.log10(float(np.sqrt(np.mean(speech[talking] ** 2))))
        bed_db = 20 * math.log10(float(np.sqrt(np.mean(music[talking] ** 2))) or 1e-9)
        print(f"{name}: voice {voice_db:.1f} dB, music under voice {bed_db:.1f} dB, separation {voice_db - bed_db:.1f} dB")
        if voice_db - bed_db < 18:
            sys.exit("Music is too loud under the voice; lower MUSIC_RMS_DB.")
    peak = float(np.abs(mix).max())
    if peak > 0.9:
        mix *= 0.9 / peak
    wav = work / "audio.f32"
    mix.astype(np.float32).tofile(wav)

    target = PUBLIC / guide["video"].lstrip("/")
    target.parent.mkdir(parents=True, exist_ok=True)
    run("-f", "concat", "-safe", "0", "-i", str(work / "frames.txt"),
        "-f", "f32le", "-ar", str(RATE), "-ac", "2", "-i", str(wav),
        "-vf", "fps=12,format=yuv420p", "-c:v", "libx264", "-preset", "medium", "-crf", "22", "-tune", "stillimage",
        "-c:a", "aac", "-b:a", "128k", "-t", f"{clock:.3f}", "-movflags", "+faststart", str(target))

    poster_step = next((step for _, step in steps if step.get("screen")), steps[0][1])
    Image.open(frames[poster_step["id"]]).convert("RGB").resize((1280, 720), Image.LANCZOS).save(
        PUBLIC / guide["poster"].lstrip("/"), quality=85)
    vtt = ["WEBVTT", ""] + [f"{stamp(a)} --> {stamp(b)}\n{text}\n" for a, b, text in cues]
    (PUBLIC / guide["captions"].lstrip("/")).write_text("\n".join(vtt), encoding="utf-8")
    chapters = ["WEBVTT", ""]
    for index, chapter in enumerate(guide["chapters"]):
        end = guide["chapters"][index + 1]["start"] if index + 1 < len(guide["chapters"]) else guide["duration"]
        chapters.append(f"{stamp(chapter['start'])} --> {stamp(end)}\n{chapter['title']}\n")
    (PUBLIC / guide["chaptersTrack"].lstrip("/")).write_text("\n".join(chapters), encoding="utf-8")
    newline = "\r\n" if b"\r\n" in path.read_bytes() else "\n"
    path.write_bytes((json.dumps(guide, indent=2, ensure_ascii=False) + "\n").replace("\n", newline).encode("utf-8"))
    if guide.get("pdf"):
        from pdf_guide import write_pdf
        write_pdf(guide, PUBLIC / guide["pdf"].lstrip("/"))
    print(f"{name}: {len(steps)} steps, {guide['duration'] / 60:.1f} minutes -> {target}")


if __name__ == "__main__":
    for guide_name in sys.argv[1:] or ["overview", "detailed"]:
        build(guide_name)
