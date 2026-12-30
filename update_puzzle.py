"""Update puzzle.json from NYT Bee or, if needed, SB Solver. Python 3.10+, no dependencies."""
import argparse
import datetime as dt
from html.parser import HTMLParser
from http.client import HTTPException
import json
from pathlib import Path
import re
import sys
import urllib.error
import urllib.request
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

NYT = "https://nytbee.com/"
SB = "https://www.sbsolver.com/answers/"
DEST = Path(__file__).with_name("puzzle.json")
NY = ZoneInfo("America/New_York")
MAX_BYTES = 3_000_000


def download(source):
    host = urlsplit(source).hostname.removeprefix("www.")
    req = urllib.request.Request(source, headers={
        "User-Agent": "NowYouBeeMe/1.0 (+https://caspar-df.github.io/now-you-bee-me/)",
        "Accept": "text/html",
        "Cache-Control": "no-cache",
    })
    with urllib.request.urlopen(req, timeout=25) as response:
        url = urlsplit(response.geturl())
        if url.scheme != "https" or url.hostname not in {host, "www." + host}:
            raise ValueError("Unexpected redirect from the source")
        if response.headers.get_content_type() != "text/html" or response.headers.get("cf-mitigated") == "challenge":
            raise ValueError("The source did not return an answer page")
        data = response.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ValueError("Unexpectedly large response")
        return data.decode(response.headers.get_content_charset() or "utf-8", errors="replace")


class NYTPage(HTMLParser):
    """Only read headings and the official list. Skip definition links and other lists."""

    def __init__(self):
        super().__init__()
        self.headings, self.words = [], []
        self.heading = self.item = None
        self.depth = 0
        self.in_link = False

    def handle_starttag(self, tag, attrs):
        if tag in {"h2", "h3"}:
            self.heading = []
        if tag == "div" and (self.depth or dict(attrs).get("id") == "main-answer-list"):
            self.depth += 1
        if self.depth and tag == "li":
            self.item = []
        if tag == "a":
            self.in_link = True

    def handle_endtag(self, tag):
        if tag in {"h2", "h3"} and self.heading is not None:
            self.headings.append(" ".join("".join(self.heading).split()))
            self.heading = None
        if tag == "a":
            self.in_link = False
        if self.depth and tag == "div":
            self.depth -= 1
        if self.depth and tag == "li" and self.item is not None:
            self.words.append("".join(self.item).strip().upper())
            self.item = None

    def handle_data(self, data):
        if self.heading is not None:
            self.heading.append(data)
        if self.item is not None and not self.in_link:
            self.item.append(data)


def points(word):
    return 1 if len(word) == 4 else len(word) + (7 if len(set(word)) == 7 else 0)


def verify(p):
    centre, others, words = p["centre"], p["letters"], p["words"]
    if not (isinstance(centre,str) and re.fullmatch("[A-Z]",centre) and
            isinstance(others,str) and re.fullmatch("[A-Z]{6}",others) and len(set(centre+others)) == 7):
        raise ValueError("Expected seven distinct letters")
    if not isinstance(words,list) or not 1 <= len(words) <= 500:
        raise ValueError("Missing or invalid word list")
    if not all(isinstance(w,str) and re.fullmatch("[A-Z]{4,20}",w) and
               centre in w and set(w) <= set(centre+others) for w in words):
        raise ValueError("An answer is invalid for this puzzle")
    if len(set(words)) != len(words) or not any(len(set(w)) == 7 for w in words):
        raise ValueError("Duplicate words or no pangram")
    if dt.date.fromisoformat(p["date"]).isoformat() != p["date"]:
        raise ValueError("Invalid date")
    if type(p["genius"]) is not int or not 0 < p["genius"] <= sum(map(points, words)):
        raise ValueError("Invalid Genius score")
    return p


def parse_nyt(html, today):
    page = NYTPage()
    page.feed(html)
    page.close()
    dates = [h for h in page.headings if re.fullmatch(r"[A-Za-z]+, [A-Za-z]+ \d{1,2}, \d{4}", h)]
    if len(dates) != 1 or dt.datetime.strptime(dates[0], "%A, %B %d, %Y").date() != today:
        raise ValueError(f"NYT Bee did not show the expected date {today}")

    def stat(name):
        for heading in page.headings:
            match = re.fullmatch(name + r"\s*:\s*([0-9]+)", heading, re.I)
            if match:
                return int(match[1])
        raise ValueError("Missing " + name + ". NYT Bee may have changed its layout")

    return build_puzzle(today, page.words, stat("Number of Answers"), stat("Maximum Puzzle Score"),
                        stat("Number of Pangrams?"), stat("Points Needed for Genius"))


class SBPage(HTMLParser):
    """Use only the dated puzzle and its solution table, excluding related puzzles and hints."""

    def __init__(self):
        super().__init__()
        self.dates, self.text, self.words = [], [], []
        self.date_text = self.word_text = None
        self.in_answers = False
        self.skip = False

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.skip = True
        attrs = dict(attrs)
        classes = (attrs.get("class") or "").split()
        if tag == "span" and "bee-date" in classes:
            self.date_text = []
        if tag == "table" and "bee-set" in classes:
            self.in_answers = True
        if self.in_answers and tag == "a":
            href = attrs.get("href") or ""
            if re.fullmatch(r"/h/[a-zA-Z]+/?", urlsplit(href).path):
                self.word_text = []

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.skip = False
        if tag == "span" and self.date_text is not None:
            label = " ".join("".join(self.date_text).split())
            match = re.fullmatch(r"Spelling Bee for ([A-Za-z]+ \d{1,2}, \d{4})", label, re.I)
            if match:
                self.dates.append(dt.datetime.strptime(match[1], "%B %d, %Y").date())
            self.date_text = None
        if tag == "a" and self.word_text is not None:
            self.words.append("".join(self.word_text).strip().upper())
            self.word_text = None
        if tag == "table":
            self.in_answers = False

    def handle_data(self, data):
        if self.skip:
            return
        self.text.append(data)
        if self.date_text is not None:
            self.date_text.append(data)
        if self.word_text is not None:
            # The centre letter is wrapped in a span within each answer.
            self.word_text.append(data)


def parse_sb(html, today):
    page = SBPage()
    page.feed(html)
    page.close()
    if page.dates != [today]:
        raise ValueError(f"Expected SB Solver's puzzle for {today}, got {page.dates}")
    text = " ".join(" ".join(page.text).split())
    totals = re.search(r"\bwords:\s*(\d+)\s+score:\s*(\d+)\s*pts?\.?\s+pangrams?:\s*(\d+)\b", text, re.I)
    if not totals:
        raise ValueError("Missing SB Solver answer totals")
    count, score, pangrams = map(int, totals.groups())
    # SB Solver gives the maximum score. Genius is 70% rounded to the nearest point.
    return build_puzzle(today, page.words, count, score, pangrams, (7 * score + 5) // 10)


def build_puzzle(today, answers, count, score, pangrams, genius):
    words = sorted(answers)
    if not 4 <= len(words) <= 500 or len(words) != count:
        raise ValueError("Missing or incomplete official answers")
    if sum(map(points, words)) != score:
        raise ValueError("Score does not match the official answer list")
    if sum(len(set(w)) == 7 for w in words) != pangrams:
        raise ValueError("Pangram count does not match")
    common = set.intersection(*(set(w) for w in words))
    if len(common) != 1:
        raise ValueError("Unable to identify a unique centre letter")
    return verify({
        "date": today.isoformat(),
        "centre": next(iter(common)),
        "letters": "".join(sorted(set("".join(words)) - common)),
        "words": words,
        "genius": genius,
    })


def update(path=DEST, get_page=download, today=None):
    today = today or dt.datetime.now(NY).date()
    current = verify(json.loads(path.read_text(encoding="utf-8"))) if path.exists() else None
    if current and current["date"] > today.isoformat():
        raise ValueError("Refusing to overwrite a newer puzzle")

    for name, url, parse in (("NYT Bee", NYT, parse_nyt), ("SB Solver", SB, parse_sb)):
        try:
            puzzle = parse(get_page(url), today)
            if (current and current["date"] != puzzle["date"]
                    and set(current["words"]) == set(puzzle["words"])):
                raise ValueError("Page still lists the previous puzzle's answers")
        except (ValueError, LookupError, TypeError, OSError, HTTPException) as exc:
            print(f"{name} unavailable: {exc}", flush=True)
            continue
        print(f"Verified {name} puzzle for {today} ({len(puzzle['words'])} words).")
        if puzzle == current:
            print("Today's puzzle is already up to date.")
            return
        temp = path.with_suffix(".json.tmp")
        temp.write_text(json.dumps(puzzle, indent=2) + "\n", encoding="utf-8")
        temp.replace(path)
        print(f"Saved {puzzle['date']} from {name}.")
        return

    if current and current["date"] == today.isoformat():
        print("Both sources unavailable. Today's verified puzzle is already saved.")
        return
    raise ValueError(f"Neither source supplied a complete puzzle for {today}")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--check", action="store_true", help="Validate the existing file offline")
    args = cli.parse_args()
    try:
        if args.check:
            verify(json.loads(DEST.read_text(encoding="utf-8")))
            print("Puzzle file verified.")
        else:
            update()
    except (ValueError, KeyError, TypeError, OSError, urllib.error.URLError) as exc:
        print(f"Puzzle update failed: {exc}. Existing puzzle kept.", file=sys.stderr)
        sys.exit(1)
