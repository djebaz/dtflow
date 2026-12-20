"""Check or regenerate the compiled LoRA Picker row without importing the GUI."""

from argparse import ArgumentParser
from difflib import unified_diff
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
SOURCE = Path("src/dtflow/ui/forms/lora_selection_row.ui")
GENERATED = Path("src/dtflow/ui/_lora_selection_row_form.py")
REGENERATE = "uv run --locked python tools/ci/qt_form_codegen.py --write"
HEADER = (
    "# ruff: noqa\n"
    "# fmt: off\n"
    "# Regenerate from the canonical Designer source at the repository root:\n"
    f"# {REGENERATE}\n"
)


def main() -> int:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="Update the generated module in the checkout.")
    args = parser.parse_args()
    with TemporaryDirectory() as temporary:
        output = Path(temporary) / GENERATED.name
        subprocess.run(
            ["pyside6-uic", "--no-autoconnection", str(SOURCE), "-o", str(output)],
            cwd=ROOT,
            check=True,
            timeout=30,
        )
        expected = HEADER + "\n" + output.read_text(encoding="utf-8").rstrip("\n") + "\n"

    target = ROOT / GENERATED
    if args.write:
        target.write_text(expected, encoding="utf-8", newline="\n")
        return 0
    actual = target.read_text(encoding="utf-8") if target.is_file() else ""
    if actual == expected:
        print(f"{GENERATED} is up to date.")
        return 0

    sys.stderr.writelines(
        unified_diff(
            actual.splitlines(keepends=True), expected.splitlines(keepends=True), str(GENERATED), "regenerated"
        )
    )
    print(f"Regenerate from the repository root: {REGENERATE}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
