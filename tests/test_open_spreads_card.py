"""The Open spreads card (renderOpen in wheel/static/spreads.js).

Renders real server payloads (creditspreads.guidance_payload through
Dashboard.build_credit_spreads) in headless Chromium with the real
stylesheet and app.js's own formatting helpers, and checks the card shows
what the server sent: one card per spread, the action, the quote status,
every triggered condition, every existing metric, and nothing that scrolls
sideways. Skipped when Playwright or its Chromium build isn't installed.
"""

from __future__ import annotations

import copy
import json
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests import test_creditspreads as tcs  # noqa: E402 - a module import, so its test classes aren't re-run here
from wheel import creditspreads as cs  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATIC = os.path.join(ROOT, "wheel", "static")

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - depends on the dev machine
    sync_playwright = None


def _read(name: str) -> str:
    with open(os.path.join(STATIC, name), encoding="utf-8") as handle:
        return handle.read()


def _js_function(source: str, name: str) -> str:
    """The full text of ``function name(...) {...}`` from app.js, brace-matched."""
    start = source.index(f"\nfunction {name}(") + 1
    # The body starts after the parameter list, which may hold `{}` defaults.
    depth, index = 0, source.index(") {", start) + 2
    while True:
        char = source[index]
        depth += char == "{"
        depth -= char == "}"
        index += 1
        if depth == 0:
            return source[start:index]


def _js_const(source: str, name: str) -> str:
    """``const name = ...;`` from app.js, up to the statement's closing ``;``."""
    match = re.search(rf"\nconst {re.escape(name)} = .*?;\n", source, re.S)
    return match.group(0)


def app_helpers() -> str:
    """The app.js helpers spreads.js calls, verbatim, so the test renders with
    the page's real formatting rather than stand-ins."""
    app = _read("app.js")
    parts = [_js_const(app, "$")]
    parts += [_js_function(app, name) for name in ("el", "clear", "money", "pct", "formula", "setFormula")]
    parts += [_js_const(app, name) for name in ("parseDay", "dayLabel", "longDate")]
    return "\n".join(parts)


def qqq_row(account_label=None):
    dashboard = tcs._stub_dashboard(tcs.QQQ_TRADE, {("QQQ", tcs.QQQ_EXPIRY): tcs.qqq_chain_snapshot()}, {})
    payload = dashboard.build_credit_spreads(cs.SpreadSettings(underlyings=()), today=tcs.QQQ_TODAY, now=tcs.QQQ_NOW)
    (row,) = payload["open_spreads"]
    if account_label:
        row["account_label"] = account_label
    return row, payload["settings"]


def winning_row():
    """SPY 500/495 at the profit target: unrealized P/L $60 (TestDashboardPayload's fixture)."""
    case = tcs.TestDashboardPayload()
    case.setUp()
    (row,) = case.payload["open_spreads"]
    return row


@unittest.skipIf(sync_playwright is None, "Playwright is not installed")
class OpenSpreadsCardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls._playwright = sync_playwright().start()
            cls._browser = cls._playwright.chromium.launch()
        except Exception as error:  # pragma: no cover - missing browser build
            if getattr(cls, "_playwright", None):
                cls._playwright.stop()
            raise unittest.SkipTest(f"Chromium is not available: {error}")
        cls.page = cls._browser.new_page(viewport={"width": 1280, "height": 900})
        cls.page.set_content(
            "<!doctype html><html><head><meta charset='utf-8'></head>"
            "<body><main style='padding: 16px'><section class='card'><div id='spreads-open'></div></section></main>"
            "<div id='tooltip'></div></body></html>"
        )
        cls.page.add_style_tag(content=_read("styles.css"))
        cls.page.add_script_tag(content=app_helpers())
        cls.page.add_script_tag(content=_read("spreads.js"))
        cls.qqq, cls.settings = qqq_row()
        cls.win = winning_row()

    @classmethod
    def tearDownClass(cls):
        cls._browser.close()
        cls._playwright.stop()

    def render(self, rows, settings=None, width=1280):
        self.page.set_viewport_size({"width": width, "height": 900})
        self.page.evaluate(
            "([rows, settings]) => renderOpenSpreads({open_spreads: rows, settings})",
            [json.loads(json.dumps(rows)), settings or self.settings],
        )

    def cards(self):
        return self.page.locator("#spreads-open .open-spread-card")

    def text(self, selector, index=0):
        return self.cards().nth(index).locator(selector).first.inner_text()

    # -- layout

    def test_multiple_spreads_render_as_separate_cards_in_server_order(self):
        self.render([self.win, self.qqq])
        self.assertEqual(self.cards().count(), 2)
        self.assertIn("SPY 500/495 put", self.text(".spread-title", 0))
        self.assertIn("QQQ 660/655 put", self.text(".spread-title", 1))

    def test_empty_state(self):
        self.render([])
        self.assertEqual(self.cards().count(), 0)
        self.assertIn("No open credit spreads", self.page.inner_text("#spreads-open"))

    def test_no_sideways_scroll_on_desktop_or_a_phone(self):
        for width in (1280, 375):
            self.render([self.win, self.qqq], width=width)
            for index in range(2):
                card = self.cards().nth(index)
            overflow = self.page.evaluate(
                """() => [...document.querySelectorAll('#spreads-open .open-spread-card')]
                    .map((card) => card.scrollWidth - card.clientWidth)"""
            )
            self.assertTrue(all(extra <= 1 for extra in overflow), f"{width}px: {overflow}")

    # -- primary metrics and status

    def test_positive_pl_is_green_and_negative_red(self):
        losing = copy.deepcopy(self.win)
        losing["unrealized_pl"] = -40.0
        self.render([self.win, losing])
        colours = self.page.evaluate(
            """() => {
                const probe = document.createElement('span');
                document.body.appendChild(probe);
                const css = (cls) => { probe.className = cls; return getComputedStyle(probe).color; };
                const pl = [...document.querySelectorAll('.spread-metric.is-pl strong')];
                return {values: pl.map((n) => [n.textContent, n.className, getComputedStyle(n).color]),
                        pos: css('pos'), neg: css('neg')};
            }"""
        )
        (win_text, win_class, win_colour), (loss_text, loss_class, loss_colour) = colours["values"]
        self.assertEqual((win_text, win_class), ("$60.00", "pos"))
        self.assertEqual(win_colour, colours["pos"])
        self.assertEqual((loss_text, loss_class), ("-$40.00", "neg"))
        self.assertEqual(loss_colour, colours["neg"])

    def test_primary_metrics_are_pl_close_now_and_max_loss(self):
        self.render([self.win])
        labels = self.cards().first.locator(".spread-primary-metrics .spread-metric-label").all_inner_texts()
        self.assertEqual(labels, ["Unrealized P/L", "Close now", "Max loss"])
        self.assertEqual(self.text(".spread-primary-metrics .spread-metric:nth-child(2) strong"), "$0.40")

    def test_badge_shows_the_servers_action(self):
        self.render([self.win, self.qqq])
        self.assertEqual(self.text(".spread-status", 0), "CLOSE: PROFIT TARGET REACHED")
        self.assertEqual(self.text(".spread-status", 1), "LOSS THRESHOLD REACHED: REVIEW TO CLOSE")

    def test_unreliable_quote_shows_no_pl_figure_and_every_condition(self):
        self.render([self.qqq])
        card = self.cards().first
        self.assertEqual(self.text(".spread-metric.is-pl strong"), "Unverified")
        self.assertEqual(self.text(".spread-quote-status"), "Quote unreliable")
        self.assertIn("$6.44", self.text(".spread-primary-metrics .spread-metric:nth-child(2) strong"))
        self.assertEqual(self.text(".spread-primary-metrics .spread-metric:nth-child(3) strong"), "$1,230.00")
        items = card.locator(".spread-warnings li").all_inner_texts()
        self.assertEqual(len(items), 5)
        joined = " ".join(items)
        for phrase in ("Loss trigger reached", "Time exit date Nov 9, 2026 has passed", "crossed the short strike",
                       "Short delta", "above the spread width"):
            self.assertIn(phrase, joined)
        # Severity is in words, never colour alone.
        self.assertTrue(all(re.match(r"(ALERT|CHECK|NOTE|RULE MET)", item) for item in items), items)
        # The exit plan still shows, from the payload.
        self.assertEqual(card.locator(".spread-exit-plan strong").all_inner_texts(), ["$0.45", "$1.80", "Nov 9"])

    def test_missing_quote_reads_unavailable(self):
        row = copy.deepcopy(self.win)
        row.update(unrealized_pl=None, unrealized_pl_valid=False, quote_status="missing",
                   quote_warning="No quote listed for one or both legs.", closing_debit_now=None, pct_of_max_profit=None)
        self.render([row])
        self.assertEqual(self.text(".spread-metric.is-pl strong"), "Unavailable")
        self.assertEqual(self.text(".spread-quote-status"), "No quote")

    # -- collapsible sections and existing metrics

    def test_position_details_and_trades_are_always_shown(self):
        self.render([self.qqq])
        card = self.cards().first
        self.assertEqual(card.locator("details").count(), 0)
        for selector in (".spread-details-grid", ".spread-trades-table"):
            self.assertTrue(card.locator(selector).is_visible())
        self.assertEqual(card.locator(".spread-details > .spread-section-title").inner_text(), "Position details")
        self.assertEqual(card.locator(".spread-trades > .spread-section-title").inner_text(), "Trades (2 fills)")

    def test_max_loss_is_red_and_max_profit_green(self):
        self.render([self.qqq])
        colours = self.page.evaluate(
            """() => {
                const probe = (cls) => { const n = document.createElement('span'); n.className = cls;
                    document.body.appendChild(n); const c = getComputedStyle(n).color; n.remove(); return c; };
                const metric = [...document.querySelectorAll('.spread-primary-metrics .spread-metric')]
                    .find((m) => m.querySelector('.spread-metric-label').textContent === 'Max loss');
                return { loss: getComputedStyle(metric.querySelector('strong')).color,
                         profit: getComputedStyle(metric.querySelector('.spread-metric-sub .pos')).color,
                         label: getComputedStyle(metric.querySelector('.spread-metric-sub')).color,
                         neg: probe('neg'), pos: probe('pos') };
            }"""
        )
        self.assertEqual(colours["loss"], colours["neg"])
        self.assertEqual(colours["profit"], colours["pos"])
        self.assertNotEqual(colours["label"], colours["pos"])

    def test_every_existing_metric_is_still_on_the_card(self):
        self.render([self.qqq])
        card = self.cards().first
        text = card.inner_text()
        details = dict(zip(card.locator(".spread-details-grid dt").all_inner_texts(),
                           card.locator(".spread-details-grid dd").all_inner_texts()))
        self.assertEqual(details["Original credit"], "$0.90")
        self.assertEqual(details["Net collected"], "$265.96")
        self.assertEqual(details["Breakeven"], "$659.10")
        self.assertEqual(details["Stock price"], "$608.45")
        self.assertTrue(details["Distance to short strike"].startswith("Past short by"))
        self.assertEqual(details["Spread width"], "$5.00")
        self.assertEqual(details["Contracts open"], "3")
        self.assertIn("8 DTE", details["Expires"])
        for label in ("Short delta", "Opened", "Midpoint close (estimate)", "Short 660 bid / ask", "Long 655 bid / ask", "Quote time"):
            self.assertIn(label, details)
        for phrase in ("Max profit $270.00", "Profit target", "Loss trigger", "Time exit", self.qqq["reason"],
                       "Sold to open", "Bought to open", "$2,511.95", "-$2,245.99"):
            self.assertIn(phrase, text)

    def test_tooltips_are_still_attached(self):
        self.render([self.qqq])
        card = self.cards().first
        titles = card.evaluate("(card) => [...card.querySelectorAll('[title]')].map((n) => n.title)")
        for tip in (self.qqq["trades_tip"], self.qqq["tip"], self.qqq["breakeven_tip"], self.qqq["net_collected_tip"]):
            self.assertIn(tip, titles)
        self.assertTrue(any("Max loss = (width - credit)" in t for t in titles))

    def test_combined_view_names_the_account(self):
        ira, _ = qqq_row("IRA")
        roth = copy.deepcopy(self.win)
        roth["account_label"] = "Roth"
        self.render([roth, ira])
        self.assertIn("Roth", self.text(".spread-identity", 0))
        self.assertIn("IRA", self.text(".spread-identity", 1))
        self.assertIn("Account", self.cards().nth(1).locator(".spread-trades th").all_text_contents())

    def test_missing_optional_values_do_not_break_rendering(self):
        row = copy.deepcopy(self.win)
        for key in ("spot", "short_delta", "distance_to_short_pct", "quote", "short_quote", "long_quote",
                    "closing_debit_now", "closing_debit_mid", "unrealized_pl", "pct_of_max_profit", "quote_warning"):
            row[key] = None
        row.update(unrealized_pl_valid=False, quote_status="missing", conditions=[], trades=[])
        self.render([row], settings={})
        card = self.cards().first
        self.assertEqual(self.cards().count(), 1)
        self.assertEqual(card.locator(".spread-warnings").count(), 0)
        self.assertEqual(card.locator(".spread-trades > .spread-section-title").inner_text(), "Trades (0 fills)")
        self.assertIn("—", card.locator(".spread-details-grid").text_content())

    def test_displayed_text_has_no_minus_glyph_or_double_dash(self):
        self.render([self.win, self.qqq])
        text = self.page.inner_text("#spreads-open")
        self.assertNotIn("−", text)
        self.assertNotIn("--", text)


if __name__ == "__main__":
    unittest.main()
