from __future__ import annotations

import asyncio
import logging
import re
import typing
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field

from .. import cdp
from . import element
from .connection import ProtocolException

if typing.TYPE_CHECKING:
    from .element import Element
    from .tab import Tab

logger = logging.getLogger(__name__)

NameFilter = typing.Union[
    str, re.Pattern[str], bool, Iterable[str], Callable[["Element"], bool], None
]
AttributeFilter = typing.Union[
    str, re.Pattern[str], bool, Iterable[str], Callable[[typing.Optional[str]], bool]
]
StringFilter = typing.Union[
    str, re.Pattern[str], bool, Iterable[str], Callable[[str], bool], None
]

POLL_INTERVAL = 0.25

ELEMENT_NODE = 1
TEXT_NODE = 3
DOCUMENT_FRAGMENT_NODE = 11
FRAME_OWNER_NAMES = frozenset({"IFRAME", "FRAME"})
NON_RENDERED_TEXT_PARENTS = frozenset({"script", "style", "noscript", "template"})
XPATH_OBJECT_GROUP = "zendriver-xpath"
XPATH_FUNCTION = """
function (expression) {
    const document = this.ownerDocument || this;
    const result = document.evaluate(
        expression, this, null, XPathResult.ORDERED_NODE_SNAPSHOT_TYPE, null
    );
    const nodes = [];
    for (let i = 0; i < result.snapshotLength; i++) {
        nodes.push(result.snapshotItem(i));
    }
    return nodes;
}
"""
TAG_NAME_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9-]*$")
REMOVED_PARAMETERS = {
    "text": "use string= to match an element's text",
    "best_match": "use string= with an exact string or a regular expression instead",
    "return_enclosing_element": "string= always returns the element containing the text",
    "include_frames": "use frames= instead",
}


class ElementNotFoundError(asyncio.TimeoutError):
    """raised when no element matches a search before its timeout."""


@dataclass(frozen=True)
class SearchCriteria:
    name: NameFilter = None
    attrs: Mapping[str, AttributeFilter] = field(default_factory=dict)
    string: StringFilter = None
    css: str | None = None
    xpath: str | None = None
    contains_text: str | None = None
    include_non_rendered_text: bool = False

    @property
    def matches_text_nodes(self) -> bool:
        return self.contains_text is None and (
            self.string is not None
            and self.name is None
            and not self.attrs
            and self.css is None
            and self.xpath is None
        )

    def describe(self) -> str:
        parts = []
        for key in ("name", "string", "css", "xpath", "contains_text"):
            value = getattr(self, key)
            if value is not None:
                parts.append(f"{key}={value!r}")
        parts.extend(f"{key}={value!r}" for key, value in self.attrs.items())
        return ", ".join(parts) or "any element"


@dataclass(frozen=True)
class SearchScope:
    shadow: bool = True
    frames: bool = False
    remote_frames: bool = False


@dataclass
class _Traversal:
    order: dict[int, int] = field(default_factory=dict)
    elements: list[cdp.dom.Node] = field(default_factory=list)
    text_nodes: list[tuple[cdp.dom.Node, cdp.dom.Node]] = field(default_factory=list)
    enclosing_elements: dict[int, cdp.dom.Node] = field(default_factory=dict)
    query_roots: list[cdp.dom.Node] = field(default_factory=list)
    remote_frame_owners: list[cdp.dom.Node] = field(default_factory=list)


@dataclass
class _SearchContext:
    tab: Tab
    criteria: SearchCriteria
    scope: SearchScope
    frames_by_id: dict[str, Tab] | None = None

    async def get_frame(self, frame_id: str) -> Tab | None:
        if self.frames_by_id is None:
            self.frames_by_id = {
                str(frame.target_id): frame for frame in await self.tab.get_frames()
            }
        return self.frames_by_id.get(frame_id)


def build_criteria(
    name: NameFilter,
    attrs: Mapping[str, AttributeFilter] | None,
    string: StringFilter,
    css: str | None,
    xpath: str | None,
    attr_filters: Mapping[str, AttributeFilter],
) -> SearchCriteria:
    for key, hint in REMOVED_PARAMETERS.items():
        if key in attr_filters:
            raise TypeError(f"the {key} argument was removed in zendriver 1.0: {hint}")
    if attrs is not None and not isinstance(attrs, Mapping):
        raise TypeError(
            "attrs must be a mapping of attribute names to filters. the first argument "
            "of find() and find_all() is a tag name since zendriver 1.0, use string= "
            "to search by text"
        )
    if css is not None and xpath is not None:
        raise ValueError("css and xpath cannot be used together")
    merged_attrs = dict(attrs or {})
    for key, value in attr_filters.items():
        merged_attrs["class" if key == "class_" else key] = value
    return SearchCriteria(
        name=name, attrs=merged_attrs, string=string, css=css, xpath=xpath
    )


async def find_elements(
    tab: Tab,
    criteria: SearchCriteria,
    scope: SearchScope,
    root: Element | None = None,
    limit: int | None = None,
) -> list[Element]:
    """
    search once for the elements matching the criteria, in document order.

    :param tab: the tab to search
    :param criteria: what to match
    :param scope: which shadow roots and frames to include
    :param root: when given, only the descendants of this element are searched
    :param limit: the maximum number of elements to return
    """
    search_tab = root.tab if root is not None else tab
    context = _SearchContext(search_tab, criteria, scope)
    results = await _search_tab(context, search_tab, root)
    results.sort(key=lambda result: result[0])
    elements = [item for _, item in results]
    return elements[:limit] if limit is not None else elements


async def wait_for_elements(
    tab: Tab,
    criteria: SearchCriteria,
    scope: SearchScope,
    timeout: float,
    root: Element | None = None,
    limit: int | None = None,
) -> list[Element]:
    """
    search for the elements matching the criteria until at least one is found, or the
    timeout expires, in which case an empty list is returned.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        items = await find_elements(tab, criteria, scope, root, limit)
        remaining = deadline - loop.time()
        if items or remaining <= 0:
            return items
        await asyncio.sleep(min(POLL_INTERVAL, remaining))


async def wait_for_element(
    tab: Tab,
    criteria: SearchCriteria,
    scope: SearchScope,
    timeout: float,
    root: Element | None = None,
) -> Element:
    """
    search for the first element matching the criteria until it is found.

    :raises ElementNotFoundError: when no element matches before the timeout
    """
    items = await wait_for_elements(tab, criteria, scope, timeout, root, limit=1)
    if items:
        return items[0]
    message = f"Timeout ({timeout}s) waiting for element matching {criteria.describe()}"
    if isinstance(criteria.name, str) and not TAG_NAME_PATTERN.match(criteria.name):
        message += (
            ". note: the first argument of find() is a tag name since zendriver 1.0, "
            "use string= to search by text"
        )
    raise ElementNotFoundError(message)


async def _search_tab(
    context: _SearchContext, tab: Tab, root: Element | None
) -> list[tuple[tuple[int, ...], Element]]:
    for attempt in range(2):
        try:
            return await _search_document(context, tab, root, refresh=attempt > 0)
        except ProtocolException as e:
            if attempt > 0 or not _is_stale_node_error(e):
                raise
            logger.debug("document changed during search, retrying", exc_info=True)
    return []


async def _search_document(
    context: _SearchContext, tab: Tab, root: Element | None, refresh: bool
) -> list[tuple[tuple[int, ...], Element]]:
    doc = await tab._get_dom_document(refresh=refresh)
    root_node: cdp.dom.Node | None = doc
    if root is not None:
        root_node = tab._lookup_backend_node(root.backend_node_id)
        if root_node is None and not refresh:
            doc = await tab._get_dom_document(refresh=True)
            root_node = tab._lookup_backend_node(root.backend_node_id)
    if root_node is None:
        return []

    criteria = context.criteria
    traversal = _traverse(root_node, context.scope)
    nodes = await _get_candidates(tab, criteria, traversal)

    results: list[tuple[tuple[int, ...], Element]] = []
    seen: set[int] = set()
    for node in nodes:
        if node.node_id in seen or node.node_id not in traversal.order:
            continue
        seen.add(node.node_id)
        if _matches_element(criteria, node, tab, doc):
            item = element.create(node, tab, doc)
            results.append(((traversal.order[node.node_id],), item))

    for owner in traversal.remote_frame_owners:
        frame = await context.get_frame(str(owner.frame_id))
        if frame is None:
            continue
        try:
            frame_results = await _search_tab(context, frame, None)
        except ProtocolException:
            logger.debug("could not search frame %s", frame, exc_info=True)
            continue
        position = traversal.order[owner.node_id]
        results.extend(((position, *key), item) for key, item in frame_results)
    return results


def _traverse(root: cdp.dom.Node, scope: SearchScope) -> _Traversal:
    traversal = _Traversal()
    traversal.query_roots.append(root)
    stack: list[tuple[cdp.dom.Node, cdp.dom.Node | None, bool]] = [(root, None, True)]
    while stack:
        node, enclosing, is_root = stack.pop()
        traversal.order[node.node_id] = len(traversal.order)
        if node.node_type == TEXT_NODE:
            if enclosing is not None:
                traversal.text_nodes.append((node, enclosing))
                traversal.enclosing_elements[node.node_id] = enclosing
            continue
        if node.node_type == ELEMENT_NODE:
            if not is_root:
                traversal.elements.append(node)
            enclosing = node

        nested: list[tuple[cdp.dom.Node, cdp.dom.Node | None, bool]] = []
        if scope.shadow:
            for shadow_root in node.shadow_roots or []:
                if shadow_root.shadow_root_type == cdp.dom.ShadowRootType.USER_AGENT:
                    continue
                traversal.query_roots.append(shadow_root)
                nested.append((shadow_root, enclosing, False))
        nested.extend((child, enclosing, False) for child in node.children or [])
        if node.content_document is not None:
            if scope.frames or is_root:
                traversal.query_roots.append(node.content_document)
                nested.append((node.content_document, None, False))
        elif (
            node.node_name in FRAME_OWNER_NAMES
            and node.frame_id is not None
            and (scope.remote_frames or is_root)
        ):
            traversal.remote_frame_owners.append(node)
        stack.extend(reversed(nested))
    return traversal


async def _get_candidates(
    tab: Tab, criteria: SearchCriteria, traversal: _Traversal
) -> list[cdp.dom.Node]:
    if criteria.css is not None:
        return _get_nodes(tab, await _query_css(tab, traversal, criteria.css))
    if criteria.xpath is not None:
        nodes = _get_nodes(tab, await _query_xpath(tab, traversal, criteria.xpath))
        return [
            traversal.enclosing_elements.get(node.node_id, node)
            if node.node_type == TEXT_NODE
            else node
            for node in nodes
        ]
    if criteria.contains_text is not None:
        return _get_nodes_containing_text(criteria, traversal)
    if criteria.matches_text_nodes:
        return [
            enclosing
            for node, enclosing in traversal.text_nodes
            if _is_searchable_text(criteria, enclosing)
            and _matches_string(criteria.string, node.node_value.strip())
        ]
    return traversal.elements


def _get_nodes(tab: Tab, node_ids: list[cdp.dom.NodeId]) -> list[cdp.dom.Node]:
    nodes = [tab._lookup_node(node_id) for node_id in node_ids]
    return [node for node in nodes if node is not None]


def _get_nodes_containing_text(
    criteria: SearchCriteria, traversal: _Traversal
) -> list[cdp.dom.Node]:
    text = (criteria.contains_text or "").lower()
    matches: list[cdp.dom.Node] = [
        enclosing
        for node, enclosing in traversal.text_nodes
        if _is_searchable_text(criteria, enclosing) and text in node.node_value.lower()
    ]
    matches.extend(
        node
        for node in traversal.elements
        if any(text in value.lower() for value in _get_attributes(node).values())
    )
    matches.sort(key=lambda node: traversal.order[node.node_id])
    return matches


async def _query_css(
    tab: Tab, traversal: _Traversal, selector: str
) -> list[cdp.dom.NodeId]:
    results = await asyncio.gather(
        *(
            tab.send(cdp.dom.query_selector_all(root.node_id, selector))
            for root in traversal.query_roots
        )
    )
    return [node_id for node_ids in results for node_id in node_ids]


async def _query_xpath(
    tab: Tab, traversal: _Traversal, expression: str
) -> list[cdp.dom.NodeId]:
    node_ids: list[cdp.dom.NodeId] = []
    try:
        for root in traversal.query_roots:
            if root.node_type == DOCUMENT_FRAGMENT_NODE:
                continue
            remote_root = await tab.send(
                cdp.dom.resolve_node(
                    node_id=root.node_id, object_group=XPATH_OBJECT_GROUP
                )
            )
            if remote_root.object_id is None:
                continue
            remote_nodes, exception = await tab.send(
                cdp.runtime.call_function_on(
                    XPATH_FUNCTION,
                    object_id=remote_root.object_id,
                    arguments=[cdp.runtime.CallArgument(value=expression)],
                    object_group=XPATH_OBJECT_GROUP,
                )
            )
            if exception is not None:
                raise ValueError(
                    f"invalid xpath {expression!r}: {_describe_exception(exception)}"
                )
            if remote_nodes.object_id is None:
                continue
            properties, *_ = await tab.send(
                cdp.runtime.get_properties(remote_nodes.object_id, own_properties=True)
            )
            for prop in properties:
                if not prop.name.isdigit() or prop.value is None:
                    continue
                if prop.value.object_id is not None:
                    node_ids.append(
                        await tab.send(cdp.dom.request_node(prop.value.object_id))
                    )
    finally:
        await tab.send(cdp.runtime.release_object_group(XPATH_OBJECT_GROUP))
    return node_ids


def _describe_exception(exception: cdp.runtime.ExceptionDetails) -> str:
    if exception.exception is not None and exception.exception.description:
        return exception.exception.description.splitlines()[0]
    return exception.text


def _is_stale_node_error(error: ProtocolException) -> bool:
    return error.message is not None and "could not find node" in error.message.lower()


def _is_searchable_text(criteria: SearchCriteria, enclosing: cdp.dom.Node) -> bool:
    return (
        criteria.include_non_rendered_text
        or enclosing.node_name.lower() not in NON_RENDERED_TEXT_PARENTS
    )


def _matches_element(
    criteria: SearchCriteria, node: cdp.dom.Node, tab: Tab, doc: cdp.dom.Node
) -> bool:
    if node.node_type != ELEMENT_NODE:
        return False
    if not _matches_name(criteria.name, node, tab, doc):
        return False
    attributes = _get_attributes(node)
    for name, attribute_filter in criteria.attrs.items():
        if not _matches_attribute(attribute_filter, name, attributes.get(name)):
            return False
    if criteria.string is not None and not criteria.matches_text_nodes:
        string = get_string(node)
        if string is None or not _matches_string(criteria.string, string.strip()):
            return False
    return True


def _matches_name(
    name_filter: NameFilter, node: cdp.dom.Node, tab: Tab, doc: cdp.dom.Node
) -> bool:
    if name_filter is None or name_filter is True:
        return True
    if name_filter is False:
        return False
    tag = node.node_name.lower()
    if isinstance(name_filter, str):
        return tag == name_filter.lower()
    if isinstance(name_filter, re.Pattern):
        return name_filter.search(tag) is not None
    if callable(name_filter):
        return bool(name_filter(element.create(node, tab, doc)))
    return tag in {name.lower() for name in name_filter}


def _matches_attribute(
    attribute_filter: AttributeFilter, name: str, value: str | None
) -> bool:
    if callable(attribute_filter):
        return bool(attribute_filter(value))
    if attribute_filter is True:
        return value is not None
    if attribute_filter is False:
        return value is None
    if value is None:
        return False
    if name == "class":
        return any(
            _matches_value(attribute_filter, candidate)
            for candidate in (value, *value.split())
        )
    return _matches_value(attribute_filter, value)


def _matches_string(string_filter: StringFilter, value: str) -> bool:
    if string_filter is None or string_filter is True:
        return True
    if string_filter is False:
        return False
    if callable(string_filter):
        return bool(string_filter(value))
    return _matches_value(string_filter, value)


def _matches_value(
    value_filter: str | re.Pattern[str] | Iterable[str] | typing.Any, value: str
) -> bool:
    if isinstance(value_filter, str):
        return value == value_filter
    if isinstance(value_filter, re.Pattern):
        return value_filter.search(value) is not None
    return value in set(value_filter)


def _get_attributes(node: cdp.dom.Node) -> dict[str, str]:
    attributes = node.attributes or []
    return dict(zip(attributes[::2], attributes[1::2]))


def get_string(node: cdp.dom.Node) -> str | None:
    """
    get the text of a node the way beautifulsoup's ``Tag.string`` does: the value of its
    only child when that is a text node, or the string of its only child element.
    """
    while True:
        children = node.children or []
        if len(children) != 1:
            return None
        child = children[0]
        if child.node_type == TEXT_NODE:
            return child.node_value
        if child.node_type != ELEMENT_NODE:
            return None
        node = child
