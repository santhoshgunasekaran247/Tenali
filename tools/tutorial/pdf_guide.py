"""Write the printable step-by-step guide (PDF) from a tutorial JSON file and the captured screens."""
from __future__ import annotations

import os
from pathlib import Path

from fpdf import FPDF
from PIL import Image

from capture import screen_file

FONTS = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
NAVY, GOLD, GREY = (23, 56, 95), (176, 124, 30), (85, 95, 110)


def small_jpeg(path: Path) -> Path:
    """Keep the PDF small enough to download on a phone."""
    target = path.with_suffix(".pdf.jpg")
    if not target.exists() or target.stat().st_mtime < path.stat().st_mtime:
        image = Image.open(path).convert("RGB")
        image.thumbnail((1440, 900), Image.LANCZOS)
        image.save(target, quality=78, optimize=True)
    return target


def clock(seconds: float) -> str:
    whole = int(round(seconds))
    return f"{whole // 60}:{whole % 60:02d}"


class Guide(FPDF):
    def __init__(self, title: str):
        super().__init__(format="A4")
        self.guide_title = title
        self.set_margins(18, 18, 18)
        self.set_auto_page_break(True, 20)
        for style, name in (("", "segoeui.ttf"), ("B", "segoeuib.ttf"), ("I", "segoeuii.ttf")):
            self.add_font("Body", style, str(FONTS / name))

    def header(self):
        if self.page_no() == 1:
            return
        self.set_font("Body", "", 8)
        self.set_text_color(*GREY)
        self.cell(0, 6, self.guide_title, align="L")
        self.ln(8)

    def footer(self):
        if self.page_no() == 1:
            return
        self.set_y(-14)
        self.set_font("Body", "", 8)
        self.set_text_color(*GREY)
        self.cell(0, 6, f"Page {self.page_no()}", align="C")

    def paragraph(self, text: str, size: float = 10.5, style: str = "", color=(30, 35, 45), indent: float = 0):
        self.set_font("Body", style, size)
        self.set_text_color(*color)
        self.set_x(self.l_margin + indent)
        self.multi_cell(self.epw - indent, size * 0.55, text)
        self.ln(1.5)


def write_pdf(guide: dict, target: Path) -> None:
    pdf = Guide(guide["title"])
    pdf.add_page()
    logo = target.parents[1] / "tenali-logo.png"
    if logo.exists():
        pdf.image(str(logo), x=pdf.l_margin, y=30, h=22)
    pdf.set_y(70)
    pdf.paragraph(guide["title"], 28, "B", NAVY)
    pdf.paragraph(guide["summary"], 13, "", GREY)
    pdf.ln(6)
    pdf.paragraph("How to use this guide", 13, "B", NAVY)
    pdf.paragraph("Each part below matches a chapter of the guide video in Help & Guides. Read what the step is for, "
                  "then follow the numbered instructions in the app. The time shows where the step starts in the video, "
                  "so you can watch it as well. Pictures use a sample shop with made-up data.")
    pdf.ln(4)
    pdf.paragraph("Contents", 13, "B", NAVY)
    for number, chapter in enumerate(guide["chapters"], start=1):
        pdf.paragraph(f"{number}.  {chapter['title']}  ({clock(chapter['start'])} in the video) - {chapter['summary']}",
                      10.5, "", (30, 35, 45), indent=4)

    count = 0
    for number, chapter in enumerate(guide["chapters"], start=1):
        pdf.add_page()
        pdf.paragraph(f"PART {number}", 9, "B", GOLD)
        pdf.paragraph(chapter["title"], 20, "B", NAVY)
        pdf.paragraph(chapter["summary"], 11.5, "", GREY)
        pdf.ln(2)
        for step in chapter["steps"]:
            count += 1
            if pdf.get_y() > pdf.h - 90:
                pdf.add_page()
            pdf.set_draw_color(220, 226, 234)
            pdf.line(pdf.l_margin, pdf.get_y(), pdf.w - pdf.r_margin, pdf.get_y())
            pdf.ln(3)
            pdf.paragraph(f"Step {count}. {step['title']}", 14, "B", NAVY)
            where = f"Where: {step['menu']}   " if step.get("menu") else ""
            pdf.paragraph(f"{where}Video: {clock(step['start'])}", 9, "", GREY)
            for text in step.get("explain", []):
                pdf.paragraph(text)
            for point in step.get("points") or []:
                pdf.paragraph(f"•  {point}", indent=4)
            if step.get("how"):
                pdf.paragraph("What to do", 10.5, "B", NAVY)
                for index, text in enumerate(step["how"], start=1):
                    pdf.paragraph(f"{index}.  {text}", indent=4)
            if step.get("screen") and screen_file(step["screen"]).exists():
                width = pdf.epw * 0.82
                height = width * 900 / 1440
                if pdf.get_y() + height > pdf.h - 20:
                    pdf.add_page()
                pdf.image(str(small_jpeg(screen_file(step["screen"]))), x=pdf.l_margin + (pdf.epw - width) / 2, w=width)
            pdf.ln(5)
    target.parent.mkdir(parents=True, exist_ok=True)
    pdf.output(str(target))
