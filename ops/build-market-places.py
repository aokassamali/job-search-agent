"""Rebuild the offline metro lookup from the three Census downloads linked in DESIGN.md."""
import argparse
from collections import defaultdict
import csv
from pathlib import Path
import re
from unicodedata import combining, normalize
from xml.etree import ElementTree as ET
from zipfile import ZipFile


CBSAS = {
    "12060": "atlanta", "12420": "austin", "14460": "boston", "14500": "boulder",
    "16980": "chicago", "17820": "colorado_springs", "19100": "dallas", "19740": "denver",
    "20500": "raleigh", "22660": "fort_collins", "26420": "houston", "33460": "twin_cities",
    "35620": "nyc", "39580": "raleigh", "41740": "san_diego", "42660": "seattle",
    "45940": "central_nj", "47900": "dc",
}


def name_key(name):
    name = re.sub(r" (?:consolidated government \(balance\)|metropolitan government \(balance\)|"
                  r"unified government \(balance\)|urban county|municipality|CDP|city|town|village|borough|township)"
                  r"(?: \(balance\))?$", "", name, flags=re.I)
    plain = "".join(c for c in normalize("NFKD", name.casefold()) if not combining(c))
    return " ".join(re.findall(r"[^\W_]+", plain))


def metro_counties(workbook):
    counties = defaultdict(set)
    ns = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with ZipFile(workbook) as archive:
        strings = ["".join(t.itertext()) for t in ET.fromstring(archive.read("xl/sharedStrings.xml"))]
        sheet = ET.fromstring(archive.read("xl/worksheets/sheet1.xml"))
        for row in sheet.findall(".//x:sheetData/x:row", ns):
            values = {}
            for cell in row.findall("x:c", ns):
                key = cell.get("r").rstrip("0123456789")
                value = cell.findtext("x:v", namespaces=ns)
                if value is not None:
                    values[key] = strings[int(value)] if cell.get("t") == "s" else value
            code, state, county = (values.get(k) for k in ("A", "J", "K"))
            if code in CBSAS:
                counties[state, county].add(CBSAS[code])
            if code == "37980" and state == "34":   # Philadelphia metro, New Jersey side
                counties[state, county].add("south_jersey")
    for county in ("001", "013", "041", "055", "075", "081", "085", "095", "097"):
        counties["06", county].add("sf_bay")
    for county in ("013", "059", "107", "153", "510", "600", "610", "683", "685"):
        counties["51", county].add("nova")
    counties["06", "037"].add("los_angeles")
    counties["06", "059"].add("orange_county")
    # Middlesex and Somerset are in the larger NYC metro and are also Central NJ targets.
    for county in ("021", "023", "035"):
        counties["34", county].add("central_nj")
    return counties


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("workbook", "places", "subdivisions", "output"):
        parser.add_argument(arg, type=Path)
    args = parser.parse_args()
    counties = metro_counties(args.workbook)
    all_states, membership = defaultdict(set), defaultdict(set)
    for path, field in ((args.places, "PLACENAME"), (args.subdivisions, "COUSUBNAME")):
        with path.open(encoding="latin1", newline="") as file:
            for row in csv.DictReader(file, delimiter="|"):
                # Town and township names cover places such as Lexington, MA and Edison, NJ.
                if field == "COUSUBNAME" and not row[field].endswith((" town", " township")):
                    continue
                state = row["STATE"]
                markets = counties.get((row["STATEFP"], row["COUNTYFP"]), set())
                for name in (name_key(row[field]), name_key(row["COUNTYNAME"])):
                    all_states[name].add(state)
                    if markets:
                        membership[name, state].update(markets)
    with args.output.open("w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file, lineterminator="\n")
        writer.writerow(("place", "state", "markets", "unique_us"))
        for (name, state), markets in sorted(membership.items()):
            writer.writerow((name, state, " ".join(sorted(markets)), int(len(all_states[name]) == 1)))


if __name__ == "__main__":
    main()
