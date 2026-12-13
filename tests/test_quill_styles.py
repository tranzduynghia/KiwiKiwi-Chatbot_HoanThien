"""Browser checks for the local Quill styles.

Run with Playwright and its Chromium browser installed. Set
QUILL_BROWSER_EXECUTABLE to use an existing Chromium installation.
"""

import os
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


def test_quill_controls_follow_dashboard_theme():
    playwright = pytest.importorskip("playwright.sync_api")

    with playwright.sync_playwright() as runtime:
        executable = os.getenv("QUILL_BROWSER_EXECUTABLE")
        if not executable and not Path(runtime.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium is unavailable")

        browser = runtime.chromium.launch(executable_path=executable)
        try:
            page = browser.new_page(reduced_motion="reduce")
            page.set_content('<div class="ox-legal-quill"><div id="editor"></div></div>')
            page.add_style_tag(path=ROOT / "static/vendor/quill/quill.snow.css")
            page.add_style_tag(path=ROOT / "static/css/dashboard.css")
            page.add_script_tag(path=ROOT / "static/vendor/quill/quill.js")
            page.evaluate(
                """() => {
                    new Quill("#editor", {
                        theme: "snow",
                        modules: { toolbar: [["bold"], [{ header: [1, 2, 3, false] }]] },
                    });
                }"""
            )
            page.locator(".ql-header .ql-picker-label").click()
            # Quill clears active formatting when the editor loses its selection.
            page.locator(".ql-bold").evaluate("(button) => button.classList.add('ql-active')")

            palettes = set()
            for theme in ("normal", "dark", "light"):
                palette = page.evaluate(
                    """(theme) => {
                        document.documentElement.dataset.theme = theme;
                        const style = (selector) => getComputedStyle(document.querySelector(selector));
                        const variables = getComputedStyle(document.documentElement);
                        const rgb = (name) => {
                            const swatch = document.createElement("span");
                            swatch.style.color = variables.getPropertyValue(name);
                            document.body.append(swatch);
                            const color = getComputedStyle(swatch).color;
                            swatch.remove();
                            return color;
                        };
                        const checks = [
                            [".ql-toolbar", "backgroundColor", "--bg-elevated"],
                            [".ql-container", "borderBottomColor", "--border-strong"],
                            [".ql-editor", "color", "--text-primary"],
                            [".ql-bold .ql-stroke", "stroke", "--accent-hover"],
                            [".ql-picker-label", "color", "--accent-hover"],
                            [".ql-picker-options", "backgroundColor", "--bg-surface"],
                            [".ql-picker-options", "borderColor", "--border-strong"],
                        ];
                        return {
                            checks: checks.map(([selector, property, token]) => [
                                `${selector} ${property}`, style(selector)[property], rgb(token),
                            ]),
                            expanded: style(".ql-picker-options").display,
                        };
                    }""",
                    theme,
                )
                assert palette["expanded"] == "block"
                for control, actual, expected in palette["checks"]:
                    assert actual == expected, f"{theme} {control}"
                palettes.add(tuple(actual for _, actual, _ in palette["checks"]))

            assert len(palettes) == 3
        finally:
            browser.close()
