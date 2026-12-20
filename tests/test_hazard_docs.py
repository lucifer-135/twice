"""The pages about each kind of bug, which scripts/gen_hazard_docs.py writes."""

import re
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parent.parent
SPECS = ROOT / "bench" / "specs.yaml"


@pytest.fixture
def gen(monkeypatch):
    monkeypatch.syspath_prepend(ROOT / "scripts")
    import gen_hazard_docs

    yield gen_hazard_docs
    del sys.modules["gen_hazard_docs"]


def test_one_page_per_tw_id(gen, tmp_path):
    pages = gen.gen_hazard_docs(SPECS, tmp_path / "docs", tmp_path / "report")

    cases = yaml.safe_load(SPECS.read_text("utf-8"))["cases"]
    ids = {case["expected_tw"] for case in cases if "expected_tw" in case}
    ids |= {"TW10", "TW11"}
    for folder, suffix in (("docs", ".md"), ("report", ".html")):
        assert {page.stem for page in (tmp_path / folder).glob(f"TW*{suffix}")} == ids
    assert set(pages) == {page for page in tmp_path.rglob("*") if page.is_file()}


def test_page_shows_the_bug_and_the_handler_without_it(gen, tmp_path):
    gen.gen_hazard_docs(SPECS, tmp_path, tmp_path)

    handlers = ROOT / "bench" / "handlers"
    page = (tmp_path / "TW01.md").read_text("utf-8")
    assert (handlers / "tw01_blanket_dispatch.py").read_text("utf-8") in page
    assert (handlers / "tw01_blanket_dispatch_fixed.py").read_text("utf-8") in page


def test_source_is_text_and_not_markup_on_the_web_page(gen):
    hazard = gen.Hazard("Title", "What.", "Fix.", bug="if a < b: # <script>")

    page = gen.as_html("TW01", hazard)

    assert "<script>" not in page
    assert "a &lt; b" in page


def test_report_and_pages_use_the_same_ids(gen):
    script = (ROOT / "src/twice/report/static/app.js").read_text("utf-8")
    block = re.search(r"const HAZARDS = \{(.*?)\};", script, re.DOTALL)[1]

    assert re.findall(r"^  (\w+):", block, re.MULTILINE) == list(gen.HAZARDS)


def test_pages_in_the_repository_are_up_to_date(gen, tmp_path):
    gen.gen_hazard_docs(SPECS, tmp_path / "docs", tmp_path / "report")

    committed = ROOT / "docs" / "hazards"
    for page in (tmp_path / "docs").iterdir():
        assert (committed / page.name).read_text("utf-8") == page.read_text("utf-8")
