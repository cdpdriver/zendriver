import zendriver as zd

from tests.sample_data import sample_file
from zendriver import JsonValue, KeyEvents, KeyModifiers, KeyPressEvent, SpecialKeys


async def test_visible_events(browser: zd.Browser) -> None:
    """Test keyboard events with contenteditable div."""
    # Open the page
    main_page = await browser.get(sample_file("simple_editor.html"))

    text_part = await main_page.find('//*[@id="editor"]')

    await text_part.mouse_click("left")
    for _ in range(50):
        if await main_page.evaluate("document.activeElement.id") == "editor":
            break
        await main_page.sleep(0.1)
    await text_part.send_keys("Hello, world!")

    payloads = KeyEvents.from_mixed_input(
        [
            " This is another sentence",
            SpecialKeys.ENTER,
            ("a", KeyModifiers.Ctrl),
            ("c", KeyModifiers.Ctrl),
            SpecialKeys.ARROW_UP,
            ("v", KeyModifiers.Ctrl),
            " This is pasted text. 👍",
        ]
    )

    await text_part.send_keys(payloads)
    check_part = await main_page.find('//*[@id="editor"]')
    assert len(check_part.children) == 4, "Expected 4 children after operations"

    expected_output = [
        "Hello, world! This is another sentence",
        "<div>&nbsp;This is pasted text. 👍</div>",
        "Hello, world! This is another sentence",
        "<div><br></div>",
    ]

    for expected, actual_text in zip(expected_output, check_part.children):
        actual_html = await actual_text.get_html()
        assert actual_html == expected, f"Expected '{expected}', got '{actual_html}'"


async def test_escape_key_popup(browser: zd.Browser) -> None:
    """Test escape key functionality to close a popup."""
    main_page = await browser.get(sample_file("special_key_detector.html"))
    # the page registers its listeners in a script at the end of the body
    await main_page.wait_for_ready_state("complete")

    status_check = await main_page.find('//*[@id="status"]')
    assert (
        status_check.text == "Ready - Click button to open popUp"
    ), "There is something wrong with the page"

    button = await main_page.find('//*[@id="mainpageButton"]')
    await button.mouse_click("left")

    await status_check
    assert (
        status_check.text == "popUp is OPEN - Press Escape to close"
    ), "Popup did not open correctly"

    pop_up = await main_page.find('//*[@id="mainpage"]/div')
    await pop_up.send_keys(SpecialKeys.ESCAPE)

    await status_check
    assert (
        status_check.text == "popUp is CLOSED - Click button to open again"
    ), "Popup did not close correctly"


async def open_key_events_page(browser: zd.Browser) -> zd.Tab:
    tab = await browser.get(sample_file("key_events.html"))
    # the page registers its listeners in a script at the end of the body
    await tab.wait_for_ready_state("complete")
    return tab


async def get_key_events(tab: zd.Tab, event_type: str) -> JsonValue:
    return await tab.evaluate(
        f"window.keyEvents.filter((e) => e.type === '{event_type}' && e.key !== 'Shift').map((e) => e.key)"
    )


async def test_send_keys_fires_key_listeners(browser: zd.Browser) -> None:
    tab = await open_key_events_page(browser)
    input_element = await tab.select("#input")

    await input_element.send_keys("aB1 !")

    assert await tab.evaluate("document.getElementById('input').value") == "aB1 !"
    assert await tab.evaluate("window.inputEventCount") == 5
    assert await get_key_events(tab, "keydown") == ["a", "B", "1", " ", "!"]
    assert (
        await tab.evaluate(
            "window.keyEvents.filter((e) => e.type === 'keyup' && e.key !== 'Shift').length"
        )
        == 5
    )
    assert (
        await tab.evaluate("window.keyEvents.find((e) => e.key === ' ').code")
        == "Space"
    )


async def test_send_keys_newline_presses_enter(browser: zd.Browser) -> None:
    tab = await open_key_events_page(browser)
    textarea = await tab.select("#textarea")

    await textarea.send_keys("a\nb\r\nc")

    assert await tab.evaluate("document.getElementById('textarea').value") == "a\nb\nc"
    assert await tab.evaluate("window.inputEventCount") == 5
    assert await get_key_events(tab, "keydown") == ["a", "Enter", "b", "Enter", "c"]
    assert await get_key_events(tab, "keyup") == ["a", "Enter", "b", "Enter", "c"]


async def test_send_keys_enter_in_input(browser: zd.Browser) -> None:
    tab = await open_key_events_page(browser)
    input_element = await tab.select("#input")

    await input_element.send_keys("\n")

    assert await tab.evaluate("document.getElementById('input').value") == ""
    assert await tab.evaluate(
        "window.keyEvents.map((e) => `${e.type}:${e.key}:${e.code}`)"
    ) == ["keydown:Enter:Enter", "keyup:Enter:Enter"]


async def test_send_keys_non_ascii(browser: zd.Browser) -> None:
    tab = await open_key_events_page(browser)
    input_element = await tab.select("#input")
    text = "héllo 日本 ²👍"

    await input_element.send_keys(text)

    assert await tab.evaluate("document.getElementById('input').value") == text
    assert await tab.evaluate("window.inputEventCount") == len(text)
    assert await get_key_events(tab, "keydown") == ["h", "l", "l", "o", " ", " "]


async def test_send_keys_multi_code_point_graphemes(browser: zd.Browser) -> None:
    tab = await open_key_events_page(browser)
    textarea = await tab.select("#textarea")
    text = "👍🏽 🇺🇸 👨‍👩‍👧‍👦 🏳️‍🌈 é"

    await textarea.send_keys(text)

    assert await tab.evaluate("document.getElementById('textarea').value") == text


def test_from_text_splits_long_graphemes_into_char_events() -> None:
    family = "👨‍👩‍👧"

    payloads = KeyEvents.from_text(family, KeyPressEvent.DOWN_AND_UP)

    assert [p["type_"] for p in payloads] == ["char"] * len(payloads)
    assert [p["text"] for p in payloads] == ["👨‍", "👩‍", "👧"]


def test_from_text_carriage_return_newline_is_one_enter() -> None:
    payloads = KeyEvents.from_text("\r\n", KeyPressEvent.DOWN_AND_UP)

    assert [(p["type_"], p["code"]) for p in payloads] == [
        ("keyDown", "Enter"),
        ("keyUp", "Enter"),
    ]
