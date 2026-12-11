"""Exercise the installed renderer package on a generated presentation."""

from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image
from pptx import Presentation
from pptx.util import Inches

from pptx_forensics import extract_pptx, render_selected_slides


def main() -> None:
    with TemporaryDirectory(prefix="eva-render-smoke-") as directory:
        root = Path(directory)
        image = root / "sample.jpg"
        Image.new("RGB", (80, 60), "red").save(image)
        source = root / "sample.pptx"
        deck = Presentation()
        slide = deck.slides.add_slide(deck.slide_layouts[0])
        slide.shapes.title.text = "Renderer smoke test"
        slide.shapes.add_picture(str(image), Inches(2), Inches(3))
        deck.save(source)
        report = extract_pptx(source)
        records = render_selected_slides(
            report, source, root / "evidence", [1], rasterize=True, cache_dir=root / "cache",
        )
        assert records and records[0]["status"] == "verified", report.warnings
        path = root / "evidence" / "rendered" / "slide-01.png"
        assert path.is_file(), report.warnings
        with Image.open(path) as png:
            assert png.format == "PNG" and max(png.size) <= 1600
        print("Installed PPTX renderer produced a valid PNG.")


if __name__ == "__main__":
    main()
