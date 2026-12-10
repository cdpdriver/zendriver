import asyncio
import re

import pytest

import zendriver as zd
from tests.sample_data import sample_file


async def get_search_tab(browser: zd.Browser) -> zd.Tab:
    tab = await browser.get(sample_file("search.html"))
    await tab.wait_for_ready_state("complete")
    return tab


def get_ids(elements: list[zd.Element]) -> list[str | None]:
    return [element.get("id") for element in elements]


async def test_find_by_name_returns_first_element_in_document_order(
    browser: zd.Browser,
) -> None:
    tab = await get_search_tab(browser)

    item = await tab.find("li")

    assert item.text == "Apples"


async def test_find_all_by_name(browser: zd.Browser) -> None:
    tab = await get_search_tab(browser)

    assert [item.text for item in await tab.find_all("li")] == [
        "Apples",
        "Bananas",
        "Carrots",
    ]
    assert get_ids(await tab.find_all(["h1", "input"])) == ["title", "query"]
    assert get_ids(await tab.find_all(re.compile("^h[1-6]$"))) == ["title"]
    assert get_ids(await tab.find_all("BUTTON", shadow=False)) == ["login", "signup"]


async def test_find_all_by_function(browser: zd.Browser) -> None:
    tab = await get_search_tab(browser)

    items = await tab.find_all(lambda element: element.get("data-count") is not None)

    assert [item.text for item in items] == ["Apples"]


async def test_find_all_by_class_matches_any_class(browser: zd.Browser) -> None:
    tab = await get_search_tab(browser)

    assert [item.text for item in await tab.find_all(class_="fruit")] == [
        "Apples",
        "Bananas",
    ]
    assert [item.text for item in await tab.find_all(class_="fruit yellow")] == [
        "Bananas"
    ]
    assert get_ids(await tab.find_all(class_=re.compile("^prim"))) == ["login"]


async def test_find_all_by_attributes(browser: zd.Browser) -> None:
    tab = await get_search_tab(browser)

    assert get_ids(await tab.find_all("a", href=True)) == ["docs"]
    assert get_ids(await tab.find_all("a", href=False)) == ["anchor"]
    assert get_ids(await tab.find_all(attrs={"data-count": "42"})) == [None]
    assert get_ids(await tab.find_all("input", {"name": "q"})) == ["query"]
    assert get_ids(
        await tab.find_all(id=lambda value: value is not None and "sign" in value)
    ) == ["signup"]


async def test_find_by_string_returns_element_containing_text(
    browser: zd.Browser,
) -> None:
    tab = await get_search_tab(browser)

    item = await tab.find(string="Apples")
    span = await tab.find(string="Log in")

    assert item.tag == "li"
    assert span.tag == "span"
    assert span.parent is not None and span.parent.get("id") == "login"


async def test_find_all_by_string_matches_exactly_and_skips_script_text(
    browser: zd.Browser,
) -> None:
    tab = await get_search_tab(browser)

    assert await tab.find_all(string="Appl", timeout=0) == []
    assert [item.tag for item in await tab.find_all(string=re.compile("Apples"))] == [
        "li"
    ]
    assert get_ids(await tab.find_all(string=re.compile("^Hello"))) == ["greeting"]


async def test_find_by_name_and_string_matches_only_content_of_element(
    browser: zd.Browser,
) -> None:
    tab = await get_search_tab(browser)

    assert (await tab.find("button", string="Log in")).get("id") == "login"
    assert await tab.find_all("p", string=re.compile("Hello"), timeout=0) == []
    assert get_ids(await tab.find_all("script", string=re.compile("Apples"))) == [None]


async def test_find_by_css(browser: zd.Browser) -> None:
    tab = await get_search_tab(browser)

    assert [item.text for item in await tab.find_all(css="li.fruit")] == [
        "Apples",
        "Bananas",
    ]
    assert (await tab.find(css="li", string="Carrots")).get("class_") == "vegetable"


async def test_find_by_xpath(browser: zd.Browser) -> None:
    tab = await get_search_tab(browser)

    vegetables = await tab.find_all(xpath="//li[@class='vegetable']")
    text_parents = await tab.find_all(xpath="//text()[contains(., 'Banana')]")

    assert [item.text for item in vegetables] == ["Carrots"]
    assert [item.tag for item in text_parents] == ["li"]


async def test_find_searches_open_closed_and_nested_shadow_roots(
    browser: zd.Browser,
) -> None:
    tab = await get_search_tab(browser)

    shadowed = await tab.find_all(class_="shadowed")
    selected = await tab.select_all(".shadowed")

    assert get_ids(shadowed) == ["open-paragraph", "nested-span", "closed-button"]
    assert get_ids(selected) == get_ids(shadowed)
    assert (await tab.find(string="Nested shadow text")).get("id") == "nested-span"
    assert await tab.find_all(class_="shadowed", shadow=False, timeout=0) == []
    assert await tab.select_all(".shadowed", timeout=0, shadow=False) == []


async def test_find_skips_user_agent_shadow_roots(browser: zd.Browser) -> None:
    tab = await get_search_tab(browser)

    assert await tab.find_all(string="Search here", timeout=0) == []


async def test_click_element_in_closed_shadow_root(browser: zd.Browser) -> None:
    tab = await get_search_tab(browser)
    await tab.evaluate("window.clicked = false")
    await tab.evaluate(
        "document.addEventListener('click', () => { window.clicked = true })"
    )

    button = await tab.find("button", string="Closed shadow button")
    await button.click()

    assert await tab.evaluate("window.clicked") is True


async def test_find_searches_iframes_only_with_frames(browser: zd.Browser) -> None:
    tab = await get_search_tab(browser)

    assert await tab.find_all(class_="framed", timeout=0) == []

    framed = await tab.find_all(class_="framed", frames=True)
    paragraph = await tab.find(xpath="//p[@class='framed']", frames=True)

    assert get_ids(framed) == ["framed-paragraph", "frame-shadow-span"]
    assert paragraph.get("id") == "framed-paragraph"
    assert paragraph.parent is not None and paragraph.parent.tag == "body"


async def test_element_find_searches_descendants(browser: zd.Browser) -> None:
    tab = await get_search_tab(browser)
    fruits = await tab.find("ul")

    items = await fruits.find_all("li", class_="fruit")
    item = await fruits.select("li:last-child")

    assert [element.text for element in items] == ["Apples", "Bananas"]
    assert item.text == "Carrots"
    assert await fruits.find_all("ul", timeout=0) == []


async def test_element_find_searches_shadow_root_of_host(browser: zd.Browser) -> None:
    tab = await get_search_tab(browser)
    host = await tab.find(id="open-host")

    span = await host.find("span")

    assert span.get("id") == "nested-span"
    assert await host.find_all("span", shadow=False, timeout=0) == []


async def test_element_find_searches_document_of_iframe(browser: zd.Browser) -> None:
    tab = await get_search_tab(browser)
    iframe = await tab.find("iframe")

    paragraph = await iframe.find("p")

    assert paragraph.get("id") == "framed-paragraph"


async def test_find_all_limit(browser: zd.Browser) -> None:
    tab = await get_search_tab(browser)

    assert [item.text for item in await tab.find_all("li", limit=2)] == [
        "Apples",
        "Bananas",
    ]


async def test_find_waits_for_element_to_appear(browser: zd.Browser) -> None:
    tab = await get_search_tab(browser)
    await tab.evaluate(
        """
        setTimeout(() => {
            const item = document.createElement("li");
            item.id = "late";
            item.textContent = "Dates";
            document.getElementById("fruits").appendChild(item);
        }, 500)
        """
    )

    item = await tab.find(string="Dates", timeout=5)

    assert item.get("id") == "late"


async def test_find_raises_when_nothing_matches(browser: zd.Browser) -> None:
    tab = await get_search_tab(browser)

    with pytest.raises(zd.ElementNotFoundError):
        await tab.find("table", timeout=0.2)
    with pytest.raises(asyncio.TimeoutError):
        await tab.select("table", timeout=0)
    with pytest.raises(zd.ElementNotFoundError, match="use string="):
        await tab.find("Log in", timeout=0)
    assert await tab.find_all("table", timeout=0.2) == []


async def test_find_rejects_removed_arguments(browser: zd.Browser) -> None:
    tab = await get_search_tab(browser)

    with pytest.raises(TypeError, match="string="):
        await tab.find(text="Apples")
    with pytest.raises(TypeError, match="frames="):
        await tab.find_all(include_frames=True)
    with pytest.raises(TypeError, match="attrs must be a mapping"):
        await tab.find("Apples", True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        await tab.find(css="li", xpath="//li")


async def test_find_raises_on_invalid_xpath(browser: zd.Browser) -> None:
    tab = await get_search_tab(browser)

    with pytest.raises(ValueError, match="invalid xpath"):
        await tab.find(xpath="//li[[", timeout=0)


async def test_element_update_keeps_cached_document(browser: zd.Browser) -> None:
    tab = await get_search_tab(browser)
    item = await tab.find("li")
    document = tab._dom_doc

    await item.update()
    sibling = await tab.find("li", class_="yellow")

    assert document is not None
    assert tab._dom_doc is document
    assert sibling.text == "Bananas"


async def test_select_include_frames_is_deprecated(browser: zd.Browser) -> None:
    tab = await get_search_tab(browser)

    with pytest.deprecated_call():
        paragraph = await tab.select(".framed", include_frames=True)

    assert paragraph.get("id") == "framed-paragraph"


async def test_deprecated_css_methods(browser: zd.Browser) -> None:
    tab = await get_search_tab(browser)

    with pytest.deprecated_call():
        items = await tab.query_selector_all("li")
    with pytest.deprecated_call():
        missing = await tab.query_selector("table")
    with pytest.deprecated_call():
        hidden = await tab.query_selector("#closed-button")
    with pytest.deprecated_call():
        framed = await tab.query_selector_all(".framed", _include_frames=True)
    fruits = await tab.find("ul")
    with pytest.deprecated_call():
        children = await fruits.query_selector_all("li")
    with pytest.deprecated_call():
        child = await fruits.query_selector(".vegetable")

    assert len(items) == 3
    assert missing is None
    assert hidden is None
    assert get_ids(framed) == ["framed-paragraph"]
    assert len(children) == 3
    assert child is not None and child.text == "Carrots"


async def test_deprecated_text_methods(browser: zd.Browser) -> None:
    tab = await get_search_tab(browser)

    with pytest.deprecated_call():
        log_in = await tab.find_elements_by_text("log in")
    with pytest.deprecated_call():
        apples = await tab.find_elements_by_text("apples", tag_hint="li")
    with pytest.deprecated_call():
        best = await tab.find_element_by_text("apples", best_match=True)
    with pytest.deprecated_call():
        framed = await tab.find_element_by_text("frame text", best_match=True)

    assert [element.tag for element in log_in] == ["span", "input"]
    assert [element.text for element in apples] == ["Apples"]
    assert best is not None and best.tag == "li"
    assert framed is not None and framed.get("id") == "framed-paragraph"


async def test_deprecated_xpath(browser: zd.Browser) -> None:
    tab = await get_search_tab(browser)

    with pytest.deprecated_call():
        items = await tab.xpath("//li")
    with pytest.deprecated_call():
        missing = await tab.xpath("//table", timeout=0.2)

    assert len(items) == 3
    assert missing == []


async def test_deprecated_wait_for_and_call(browser: zd.Browser) -> None:
    tab = await get_search_tab(browser)

    with pytest.deprecated_call():
        by_selector = await tab.wait_for(selector="#signup")
    with pytest.deprecated_call():
        by_text = await tab.wait_for(text="bananas")
    with pytest.deprecated_call():
        called_with_text = await tab(text="Sign up")
    with pytest.deprecated_call():
        called_with_selector = await tab(selector="#signup")

    assert by_selector.get("id") == "signup"
    assert by_text.text == "Bananas"
    assert called_with_text.get("id") == "signup"
    assert called_with_selector.get("id") == "signup"
