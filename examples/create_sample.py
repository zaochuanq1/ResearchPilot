"""Create a synthetic paper for a local demonstration; contains no real research data."""

import argparse
from pathlib import Path

import pymupdf


def create_sample(path: Path, group: str, ph: str, removal: str) -> None:
    content = (
        "Synthetic teaching example: electrocoagulation\n\n"
        "Methods\n"
        f"Group {group}: aluminum electrode, pH {ph}, 30 min reaction time.\n"
        "The initial humic acid concentration was 20 mg/L.\n\n"
        "Results\n"
        f"Group {group} achieved {removal}% humic acid removal under the stated conditions.\n\n"
        "Limitations\n"
        "These values are fictional. No replicates are included."
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with pymupdf.open() as pdf:
        pdf.set_metadata({"title": f"Synthetic electrocoagulation example ({group})"})
        page = pdf.new_page()
        page.insert_text((58, 68), content, fontsize=11)
        pdf.save(path)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", default="data/demo", type=Path)
    options = parser.parse_args()
    create_sample(options.directory / "synthetic-A.pdf", "A", "6", "72")
    create_sample(options.directory / "synthetic-B.pdf", "B", "7", "81")
