"""A soffice stand-in for the document-format fixtures.

Legacy fixture extensions carry the original modern Office files. Converting them back
exercises Fleetwatch's format routing and extraction. The formula fixture uses one known
formula and gets a workbook holding the resulting values.
"""
import argparse
import shutil
from pathlib import Path


LEGACY = {"doc": "docx", "odp": "pptx", "ppt": "pptx", "ods": "xlsx", "xls": "xlsx"}


def convert(argv):
    parser = argparse.ArgumentParser()
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--norestore", action="store_true")
    parser.add_argument("-env:UserInstallation")
    parser.add_argument("--convert-to", required=True)
    parser.add_argument("--outdir", type=Path, required=True)
    parser.add_argument("source", type=Path)
    args = parser.parse_args(argv)
    src = args.source
    old = src.suffix.removeprefix(".")
    new = args.convert_to.split(":", 1)[0]
    dest = args.outdir / src.with_suffix("." + new).name
    if LEGACY.get(old) == new or LEGACY.get(new) == old:
        shutil.copyfile(src, dest)
    elif old == new == "xlsx":
        from openpyxl import load_workbook

        workbook = load_workbook(src)
        try:
            for sheet in workbook:
                for base, doubled in sheet.iter_rows(min_row=2):
                    if doubled.value != f"={base.coordinate}*2":
                        parser.error("unexpected formula in the recalculation fixture")
                    doubled.value = base.value * 2
            workbook.save(dest)
        finally:
            workbook.close()
    else:
        parser.error(f"unsupported fixture conversion from {old} to {new}")
