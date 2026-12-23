"""Control Center layout: status and results first, controls grouped and foldable, CPR scrolls."""
import re
from pathlib import Path

HTML = (Path(__file__).resolve().parents[1] / "dashboard" / "templates" / "index.html").read_text()
CSS = (Path(__file__).resolve().parents[1] / "dashboard" / "static" / "css" / "style.css").read_text()


def cc():
    a = HTML.index('<div id="tab-command-center"')
    return HTML[a:HTML.index('<div id="tab-terminal"')]


def test_results_come_before_the_controls():
    body = cc()
    pos = {k: body.index(f'id="{k}"') for k in ("bc-card", "kr-hero", "cc-controls-h",
                                                  "tm-card", "pfl-card", "cpr-card", "pa-card", "ar-card")}
    assert pos["bc-card"] < pos["kr-hero"] < pos["cc-controls-h"] < pos["tm-card"] < pos["pfl-card"] < pos["ar-card"]
    assert 'class="cc-kpis"' in body and body.index('class="cc-kpis"') < pos["cc-controls-h"]


def test_every_element_id_is_unique():
    ids = [i for i in re.findall(r'id="([^"$]+)"', HTML)]
    dup = {i for i in ids if ids.count(i) > 1}
    assert not dup, dup


def test_long_cards_fold_and_cpr_scrolls():
    body = cc()
    assert 'data-fold="closed" class="cc-card tm-card pfl-card" id="pfl-card"' in body
    for k in ("cpr-card", "pa-card", "ov-card"):
        assert re.search(rf'data-fold="open"[^>]*id="{k}"', body), k
    assert "function ccFolds()" in HTML and "cc-fold:" in HTML
    assert 'class="scr-wrap cpr-scroll" id="cpr-levels-wrap"' in body
    assert ".cpr-scroll { max-height: 340px; overflow: auto;" in CSS
    assert '<details id="cpr-score" class="cc-sub-fold" hidden>' in body
    assert '<details class="pa-speech cc-sub-fold" id="pa-speech">' in body
