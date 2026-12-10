from __future__ import annotations

import asyncio
import base64
import datetime
import logging
import pathlib
import re
import secrets
import typing
import urllib.parse
import warnings
import webbrowser
from collections.abc import Mapping
from typing import (
    TYPE_CHECKING,
    Any,
    List,
    Literal,
    Optional,
    Tuple,
    Union,
    cast,
    overload,
)

from deprecated import deprecated

from .intercept import BaseFetchInterception
from .. import cdp
from . import element, search, util
from ._types import JsonValue
from .config import PathLike
from .connection import Connection, ProtocolException
from .expect import DownloadExpectation, RequestExpectation, ResponseExpectation
from ..cdp.fetch import RequestStage
from ..cdp.network import ResourceType
from ..cdp.runtime import DeepSerializedValue


if TYPE_CHECKING:
    from .browser import Browser
    from .element import Element

logger = logging.getLogger(__name__)

_DOM_INVALIDATION_EVENTS = (
    cdp.dom.AttributeModified,
    cdp.dom.AttributeRemoved,
    cdp.dom.CharacterDataModified,
    cdp.dom.ChildNodeCountUpdated,
    cdp.dom.ChildNodeInserted,
    cdp.dom.ChildNodeRemoved,
    cdp.dom.DistributedNodesUpdated,
    cdp.dom.DocumentUpdated,
    cdp.dom.InlineStyleInvalidated,
    cdp.dom.PseudoElementAdded,
    cdp.dom.PseudoElementRemoved,
    cdp.dom.SetChildNodes,
    cdp.dom.ShadowRootPopped,
    cdp.dom.ShadowRootPushed,
)

LEGACY_TEXT_SCOPE = search.SearchScope(shadow=True, frames=True)
LINKED_SOURCES_SELECTOR = "a,link,img,script,meta"


def _get_text_criteria(text: str, tag_hint: str | None = None) -> search.SearchCriteria:
    return search.SearchCriteria(
        name=tag_hint, contains_text=text.strip(), include_non_rendered_text=True
    )


def _get_best_match(text: str, items: List[Element]) -> Element:
    return min(items, key=lambda item: abs(len(text.strip()) - len(item.text_all)))


def _get_frames_argument(frames: bool, include_frames: bool | None) -> bool:
    if include_frames is None:
        return frames
    warnings.warn(
        "the include_frames argument is deprecated, use frames instead",
        DeprecationWarning,
        stacklevel=3,
    )
    return include_frames


#: how long :meth:`Tab.close` waits for the target to be gone, in seconds
CLOSE_TIMEOUT = 10

MOUSE_BUTTON_FLAGS = {
    "none": 0,
    "left": 1,
    "right": 2,
    "middle": 4,
    "back": 8,
    "forward": 16,
}
MOUSE_PRESSED_FORCE = 0.5


class Tab(Connection):
    """
    :ref:`tab` is the controlling mechanism/connection to a 'target',
    for most of us 'target' can be read as 'tab'. however it could also
    be an iframe, serviceworker or background script for example,
    although there isn't much to control for those.

    if you open a new window by using :py:meth:`browser.get(..., new_window=True)`
    your url will open a new window. this window is a 'tab'.
    When you browse to another page, the tab will be the same (it is an browser view).

    So it's important to keep some reference to tab objects, in case you're
    done interacting with elements and want to operate on the page level again.

    Custom CDP commands
    ---------------------------
    Tab object provide many useful and often-used methods. It is also
    possible to utilize the included cdp classes to to something totally custom.

    the cdp package is a set of so-called "domains" with each having methods, events and types.
    to send a cdp method, for example :py:obj:`cdp.page.navigate`, you'll have to check
    whether the method accepts any parameters and whether they are required or not.

    you can use

    ```python
    await tab.send(cdp.page.navigate(url='https://yoururlhere'))
    ```

    so tab.send() accepts a generator object, which is created by calling a cdp method.
    this way you can build very detailed and customized commands.
    (note: finding correct command combo's can be a time consuming task, luckily i added a whole bunch
    of useful methods, preferably having the same api's or lookalikes, as in selenium)


    some useful, often needed and simply required methods
    ===================================================================


    :py:meth:`~find`  |  find(name, attrs, string=..., css=..., xpath=..., **attr_filters)
    ----------------------------------------------------------------------------------------
    find and returns the first element matching the given filters, in the style of
    beautifulsoup. for example ``find("button", class_="primary", string="Log in")``.
    shadow roots are searched too, and iframes when ``frames=True``.
    when no match is found, it will retry for <timeout> seconds (default: 10), so
    this is also suitable to use as wait condition.


    :py:meth:`~find_all` | find_all(name, attrs, string=..., css=..., xpath=..., **attr_filters)
    ---------------------------------------------------------------------------------------------
    find and returns all elements matching the given filters, in document order.
    when no match is found, it will retry for <timeout> seconds (default: 10), and then
    return an empty list.


    :py:meth:`~select` | select(selector)
    ----------------------------------------
    find and returns a single element by css selector match.
    when no match is found, it will retry for <timeout> seconds (default: 10), so
    this is also suitable to use as wait condition.


    :py:meth:`~select_all` | select_all(selector)
    ------------------------------------------------
    find and returns all elements by css selector match.
    when no match is found, it will retry for <timeout> seconds (default: 10), and then
    return an empty list.


    await :py:obj:`Tab`
    ---------------------------
    calling `await tab` will do a lot of stuff under the hood, and ensures all references
    are up to date. also it allows for the script to "breathe", as it is oftentime faster than your browser or
    webpage. So whenever you get stuck and things crashes or element could not be found, you should probably let
    it "breathe"  by calling `await page`  and/or `await page.sleep()`

    also, it's ensuring :py:obj:`~url` will be updated to the most recent one, which is quite important in some
    other methods.

    Using other and custom CDP commands
    ======================================================
    using the included cdp module, you can easily craft commands, which will always return an generator object.
    this generator object can be easily sent to the :py:meth:`~send`  method.

    :py:meth:`~send`
    ---------------------------
    this is probably THE most important method, although you won't ever call it, unless you want to
    go really custom. the send method accepts a :py:obj:`cdp` command. Each of which can be found in the
    cdp section.

    when you import * from this package, cdp will be in your namespace, and contains all domains/actions/events
    you can act upon.
    """

    browser: Browser | None
    # document tree cache; class defaults so instances built without __init__ still work
    _dom_doc: cdp.dom.Node | None = None
    _dom_index: dict[int, cdp.dom.Node] | None = None

    def __init__(
        self,
        websocket_url: str,
        target: cdp.target.TargetInfo,
        browser: Browser | None = None,
        **kwargs: dict[str, typing.Any],
    ):
        super().__init__(websocket_url, target, browser, **kwargs)
        self.browser = browser
        self._dom = None
        self._dom_doc: cdp.dom.Node | None = None
        self._dom_index: dict[int, cdp.dom.Node] | None = None
        self._dom_backend_index: dict[int, cdp.dom.Node] | None = None
        self._window_id = None
        self._mouse_position: tuple[float, float] = (0.0, 0.0)
        self._mouse_buttons = 0
        for event_type in _DOM_INVALIDATION_EVENTS:
            self._internal_handlers[event_type].append(self._on_dom_event)

    async def _get_dom_document(self, refresh: bool = False) -> cdp.dom.Node:
        """
        return the document tree for the current document.

        DOM.getDocument(-1, True) serializes the complete node tree, which is the most
        expensive part of a css query. the tree is therefore cached until the document is
        replaced (navigation, reload, history traversal, DOM.disable), a DOM mutation
        event arrives, or a node id is not found in it, in which case it is fetched again.
        """
        if refresh or self._dom_doc is None:
            self._dom_doc = await self.send(cdp.dom.get_document(-1, True))
            self._dom_index = util.build_node_index(self._dom_doc)
            self._dom_backend_index = None
        return self._dom_doc

    async def _on_dom_event(self, _event: Any) -> None:
        self._invalidate_dom_document()

    def _invalidate_dom_document(self) -> None:
        """drop the cached document tree and node index."""
        self._dom_doc = None
        self._dom_index = None
        self._dom_backend_index = None

    def _lookup_node(self, node_id: int) -> cdp.dom.Node | None:
        """look up a node by id in the cached document tree."""
        index = self._dom_index
        if index is None:
            return None
        return index.get(node_id)

    def _lookup_backend_node(self, backend_node_id: int) -> cdp.dom.Node | None:
        """look up a node by backend node id in the cached document tree."""
        if self._dom_doc is None:
            return None
        if self._dom_backend_index is None:
            self._dom_backend_index = {
                node.backend_node_id: node for node in (self._dom_index or {}).values()
            }
        return self._dom_backend_index.get(backend_node_id)

    @property
    def inspector_url(self) -> str:
        """
        get the inspector url. this url can be used in another browser to show you the devtools interface for
        current tab. useful for debugging (and headless)
        :return:
        :rtype:
        """
        if not self.browser:
            raise ValueError(
                "this tab has no browser attribute, so you can't use inspector_url"
            )

        return f"http://{self.browser.config.host}:{self.browser.config.port}/devtools/inspector.html?ws={self.websocket_url[5:]}"

    def inspector_open(self) -> None:
        webbrowser.open(self.inspector_url, new=2)

    async def disable_dom_agent(self) -> None:
        # The DOM.disable can throw an exception if not enabled,
        # but if it's already disabled, that's not a "real" error.

        # DOM agent hasn't been enabled
        # command:DOM.disable
        # params:[] [code: -32000]

        # If not ignored, an exception is thrown, and masks other problems
        # (e.g., Could not find node with given id)

        self._invalidate_dom_document()
        try:
            await self.send(cdp.dom.disable())
        except ProtocolException:
            logger.debug("Ignoring DOM.disable exception", exc_info=True)
            pass

    async def open_external_inspector(self) -> None:
        """
        opens the system's browser containing the devtools inspector page
        for this tab. could be handy, especially to debug in headless mode.
        """
        import webbrowser

        webbrowser.open(self.inspector_url)

    async def get_frames(self) -> List[Tab]:
        """
        get the out-of-process iframes (for example cross-origin iframes) inside this tab,
        including nested ones.

        each frame is returned as a :py:obj:`Tab`, so it can be used like any other tab
        (``select``, ``find``, ``evaluate``, ...).

        iframes rendered in the same process as their parent are not returned, since
        their elements are already reachable from the parent tab, for example using
        ``select_all(selector, frames=True)``.
        """
        if not self.browser:
            raise RuntimeError("Browser not yet started. use await browser.start()")

        await self.browser.update_targets()
        frame_tree = await self.send(cdp.page.get_frame_tree())
        frame_ids = {tree.frame.id_ for tree in util.flatten_frame_tree(frame_tree)}

        frames: List[Tab] = []
        for target in self.browser.targets:
            if (
                isinstance(target, Tab)
                and target.type_ == "iframe"
                and target.target is not None
                and target.target.parent_frame_id in frame_ids
            ):
                frames.append(target)
                try:
                    frames.extend(await target.get_frames())
                except ProtocolException:
                    logger.debug("could not get frames of %s", target, exc_info=True)
        return list({frame.target_id: frame for frame in frames}.values())

    async def find(
        self,
        name: search.NameFilter = None,
        attrs: Mapping[str, search.AttributeFilter] | None = None,
        *,
        string: search.StringFilter = None,
        css: str | None = None,
        xpath: str | None = None,
        timeout: float = 10,
        frames: bool = False,
        shadow: bool = True,
        **attr_filters: search.AttributeFilter,
    ) -> Element:
        """
        find the first element matching all of the given filters, in the style of
        beautifulsoup's ``find()``. waits up to ``timeout`` seconds for it to appear.

        .. code-block:: python

            await tab.find("button", class_="primary", string="Log in")
            await tab.find("a", href=re.compile(r"^/account"))
            await tab.find(string=re.compile("welcome", re.I))
            await tab.find(attrs={"data-testid": "submit"})
            await tab.find(css="form > input[type=email]")
            await tab.find(xpath="//li[@aria-label='Apples (42)']")
            await tab.find(lambda element: element.get("role") == "dialog")

        ``name``, ``string`` and attribute filters accept a string (exact match), a
        compiled regular expression (searched), a list of strings (any of them),
        ``True`` (present), ``False`` (absent) or a function returning a bool.

        changed in 1.0: the first argument is a tag name. use ``string=`` to search by
        text.

        :param name: tag name, or a function which receives each :py:obj:`Element`.
        :param attrs: attribute filters, by attribute name. useful for attributes whose
            names are not valid python identifiers, or collide with the arguments here.
        :param string: text filter, compared to the element's text with surrounding
            whitespace removed. on its own, it matches each text node of the page and
            returns the element containing it, leaving out script and style contents.
            together with other filters, it matches elements whose only content is the
            text, like beautifulsoup's ``Tag.string``.
        :param css: css selector the element must match.
        :param xpath: xpath expression the element must match. it is evaluated from each
            document searched, including iframes when ``frames`` is True, but not from
            shadow roots, which xpath does not support.
        :param timeout: how long to wait for a matching element, in seconds. 0 searches
            once.
        :param frames: whether to also search iframes, including out-of-process iframes
            (see :py:meth:`get_frames`).
        :param shadow: whether to also search open and closed shadow roots.
        :param attr_filters: attribute filters, by attribute name. use ``class_`` for
            the class attribute, which matches any one of the element's classes.
        :raises ElementNotFoundError: when no element matches before the timeout.
        """
        criteria = search.build_criteria(name, attrs, string, css, xpath, attr_filters)
        scope = search.SearchScope(shadow=shadow, frames=frames, remote_frames=frames)
        return await search.wait_for_element(self, criteria, scope, timeout)

    async def find_all(
        self,
        name: search.NameFilter = None,
        attrs: Mapping[str, search.AttributeFilter] | None = None,
        *,
        string: search.StringFilter = None,
        css: str | None = None,
        xpath: str | None = None,
        limit: int | None = None,
        timeout: float = 10,
        frames: bool = False,
        shadow: bool = True,
        **attr_filters: search.AttributeFilter,
    ) -> List[Element]:
        """
        find all elements matching all of the given filters, in document order, in the
        style of beautifulsoup's ``find_all()``. waits up to ``timeout`` seconds for at
        least one to appear, and returns an empty list if none does.

        takes the same filters as :py:meth:`find`.

        changed in 1.0: the first argument is a tag name, use ``string=`` to search by
        text, and an empty list is returned instead of raising when nothing is found.

        :param limit: the maximum number of elements to return.
        """
        criteria = search.build_criteria(name, attrs, string, css, xpath, attr_filters)
        scope = search.SearchScope(shadow=shadow, frames=frames, remote_frames=frames)
        return await search.wait_for_elements(
            self, criteria, scope, timeout, limit=limit
        )

    async def select(
        self,
        selector: str,
        timeout: Union[int, float] = 10,
        include_frames: bool | None = None,
        *,
        frames: bool = False,
        shadow: bool = True,
    ) -> Element:
        """
        find the first element matching a css selector, waiting up to ``timeout``
        seconds for it to appear. shorthand for ``find(css=selector)``.

        :param selector: css selector, eg a[href], button[class*=close], a > img[src]
        :param timeout: how long to wait for a matching element, in seconds.
        :param include_frames: deprecated, use ``frames``.
        :param frames: whether to also search iframes, including out-of-process iframes
            (see :py:meth:`get_frames`).
        :param shadow: whether to also search open and closed shadow roots.
        :raises ElementNotFoundError: when no element matches before the timeout.
        """
        frames = _get_frames_argument(frames, include_frames)
        criteria = search.SearchCriteria(css=selector.strip())
        scope = search.SearchScope(shadow=shadow, frames=frames, remote_frames=frames)
        return await search.wait_for_element(self, criteria, scope, timeout)

    async def select_all(
        self,
        selector: str,
        timeout: Union[int, float] = 10,
        include_frames: bool | None = None,
        *,
        frames: bool = False,
        shadow: bool = True,
    ) -> List[Element]:
        """
        find all elements matching a css selector, waiting up to ``timeout`` seconds for
        at least one to appear. shorthand for ``find_all(css=selector)``.

        changed in 1.0: an empty list is returned instead of raising when nothing is
        found.

        :param selector: css selector, eg a[href], button[class*=close], a > img[src]
        :param timeout: how long to wait for a matching element, in seconds.
        :param include_frames: deprecated, use ``frames``.
        :param frames: whether to also search iframes, including out-of-process iframes
            (see :py:meth:`get_frames`).
        :param shadow: whether to also search open and closed shadow roots.
        """
        frames = _get_frames_argument(frames, include_frames)
        criteria = search.SearchCriteria(css=selector.strip())
        scope = search.SearchScope(shadow=shadow, frames=frames, remote_frames=frames)
        return await search.wait_for_elements(self, criteria, scope, timeout)

    @deprecated(version="1.0.0", reason="Use find_all(xpath=...) instead")
    async def xpath(self, xpath: str, timeout: float = 2.5) -> List[Element]:
        """
        find elements by xpath string, waiting up to ``timeout`` seconds for at least
        one to appear. returns an empty list when none does.

        :param xpath: xpath expression
        :param timeout: how long to wait for a matching element, in seconds.
        """
        return await search.wait_for_elements(
            self,
            search.SearchCriteria(xpath=xpath),
            search.SearchScope(shadow=False, frames=True),
            timeout,
        )

    async def get(
        self, url: str = "about:blank", new_tab: bool = False, new_window: bool = False
    ) -> Tab:
        """top level get. utilizes the first tab to retrieve given url.

        convenience function known from selenium.
        this function handles waits/sleeps and detects when DOM events fired, so it's the safest
        way of navigating.

        :param url: the url to navigate to
        :param new_tab: open new tab
        :param new_window:  open new window
        :return: Page
        """
        if not self.browser:
            raise AttributeError(
                "this page/tab has no browser attribute, so you can't use get()"
            )
        if new_window and not new_tab:
            new_tab = True

        if new_tab:
            return await self.browser.get(url, new_tab, new_window)
        else:
            await self.send(cdp.page.navigate(url))
            self._invalidate_dom_document()
            await self.wait()
            return self

    @deprecated(version="1.0.0", reason="Use find_all(css=..., timeout=0) instead")
    async def query_selector_all(
        self,
        selector: str,
        _node: cdp.dom.Node | Element | None = None,
        _include_frames: bool = False,
    ) -> List[Element]:
        """
        equivalent of javascripts document.querySelectorAll.

        :param selector: css selector.
        """
        return await search.find_elements(
            self,
            search.SearchCriteria(css=selector.strip()),
            search.SearchScope(shadow=False, frames=_include_frames),
            self._get_search_root(_node),
        )

    @deprecated(version="1.0.0", reason="Use find(css=..., timeout=0) instead")
    async def query_selector(
        self,
        selector: str,
        _node: Optional[Union[cdp.dom.Node, Element]] = None,
    ) -> Element | None:
        """
        find single element based on css selector string, or None.

        :param selector: css selector(s)
        """
        items = await search.find_elements(
            self,
            search.SearchCriteria(css=selector.strip()),
            search.SearchScope(shadow=False),
            self._get_search_root(_node),
            limit=1,
        )
        return items[0] if items else None

    def _get_search_root(self, node: cdp.dom.Node | Element | None) -> Element | None:
        if isinstance(node, cdp.dom.Node):
            return element.create(node, self)
        return node

    @deprecated(version="1.0.0", reason="Use find_all(string=...) instead")
    async def find_elements_by_text(
        self,
        text: str,
        tag_hint: Optional[str] = None,
    ) -> list[Element]:
        """
        returns the elements containing the given text, ignoring case. elements with an
        attribute value containing the text are returned too, and so are scripts.

        :param text: text to search for.
        :param tag_hint: when provided, only elements with this tag are returned.
        """
        return await search.find_elements(
            self, _get_text_criteria(text, tag_hint), LEGACY_TEXT_SCOPE
        )

    @deprecated(version="1.0.0", reason="Use find(string=..., timeout=0) instead")
    async def find_element_by_text(
        self,
        text: str,
        best_match: Optional[bool] = False,
        return_enclosing_element: Optional[bool] = True,
    ) -> Element | None:
        """
        returns the first element containing the given text, or the best match.

        :param text: text to search for.
        :param best_match: return the element whose text length is closest to the text
            searched for, instead of the first one.
        :param return_enclosing_element: ignored.
        """
        items = await search.find_elements(
            self, _get_text_criteria(text), LEGACY_TEXT_SCOPE
        )
        if not items:
            return None
        if best_match:
            return _get_best_match(text, items)
        return items[0]

    async def back(self) -> None:
        """
        history back
        """
        await self.send(cdp.runtime.evaluate("window.history.back()"))
        self._invalidate_dom_document()

    async def forward(self) -> None:
        """
        history forward
        """
        await self.send(cdp.runtime.evaluate("window.history.forward()"))
        self._invalidate_dom_document()

    async def reload(
        self,
        ignore_cache: Optional[bool] = True,
        script_to_evaluate_on_load: Optional[str] = None,
    ) -> None:
        """
        Reloads the page

        :param ignore_cache: when set to True (default), it ignores cache, and re-downloads the items
        :param script_to_evaluate_on_load: script to run on load. I actually haven't experimented with this one, so no guarantees.
        :return:
        :rtype:
        """
        await self.send(
            cdp.page.reload(
                ignore_cache=ignore_cache,
                script_to_evaluate_on_load=script_to_evaluate_on_load,
            ),
        )
        self._invalidate_dom_document()

    async def evaluate(
        self, expression: str, await_promise: bool = False, return_by_value: bool = True
    ) -> JsonValue:
        ser: cdp.runtime.SerializationOptions | None = None
        if not return_by_value:
            ser = cdp.runtime.SerializationOptions(
                serialization="deep",
                max_depth=10,
                additional_parameters={"maxNodeDepth": 10, "includeShadowTree": "all"},
            )

        remote_object, errors = await self.send(
            cdp.runtime.evaluate(
                expression=expression,
                user_gesture=True,
                await_promise=await_promise,
                return_by_value=return_by_value,
                allow_unsafe_eval_blocked_by_csp=True,
                serialization_options=ser,
            )
        )
        if errors:
            raise ProtocolException(errors)

        if return_by_value:
            return cast(JsonValue, remote_object.value)
        # deep_serialized_value is guaranteed to be present when
        # serialization_options.serialization="deep"
        return cast(
            JsonValue,
            cast(DeepSerializedValue, remote_object.deep_serialized_value).value,
        )

    @overload
    async def js_dumps(
        self, obj_name: str, return_by_value: Literal[True] = ...
    ) -> JsonValue: ...

    @overload
    async def js_dumps(
        self, obj_name: str, return_by_value: Literal[False] | None
    ) -> typing.Tuple[
        cdp.runtime.RemoteObject, cdp.runtime.ExceptionDetails | None
    ]: ...

    @overload
    async def js_dumps(
        self, obj_name: str, return_by_value: Optional[bool] = ...
    ) -> (
        JsonValue
        | typing.Tuple[cdp.runtime.RemoteObject, cdp.runtime.ExceptionDetails | None]
    ): ...

    async def js_dumps(
        self, obj_name: str, return_by_value: Optional[bool] = True
    ) -> (
        JsonValue
        | typing.Tuple[cdp.runtime.RemoteObject, cdp.runtime.ExceptionDetails | None]
    ):
        """
        dump given js object with its properties and values as a dict

        note: complex objects might not be serializable, therefore this method is not a "source of thruth"

        :param obj_name: the js object to dump
        :param return_by_value: if you want an tuple of cdp objects (returnvalue, errors), set this to False

        example
        ------

        x = await self.js_dumps('window')
        print(x)
            '...{
            'pageYOffset': 0,
            'visualViewport': {},
            'screenX': 10,
            'screenY': 10,
            'outerWidth': 1050,
            'outerHeight': 832,
            'devicePixelRatio': 1,
            'screenLeft': 10,
            'screenTop': 10,
            'styleMedia': {},
            'onsearch': None,
            'isSecureContext': True,
            'trustedTypes': {},
            'performance': {'timeOrigin': 1707823094767.9,
            'timing': {'connectStart': 0,
            'navigationStart': 1707823094768,
            ]...
            '
        """
        js_code_a = (
            """
                           function ___dump(obj, _d = 0) {
                               let _typesA = ['object', 'function'];
                               let _typesB = ['number', 'string', 'boolean'];
                               if (_d == 2) {
                                   console.log('maxdepth reached for ', obj);
                                   return
                               }
                               let tmp = {}
                               for (let k in obj) {
                                   if (obj[k] == window) continue;
                                   let v;
                                   try {
                                       if (obj[k] === null || obj[k] === undefined || obj[k] === NaN) {
                                           console.log('obj[k] is null or undefined or Nan', k, '=>', obj[k])
                                           tmp[k] = obj[k];
                                           continue
                                       }
                                   } catch (e) {
                                       tmp[k] = null;
                                       continue
                                   }


                                   if (_typesB.includes(typeof obj[k])) {
                                       tmp[k] = obj[k]
                                       continue
                                   }

                                   try {
                                       if (typeof obj[k] === 'function') {
                                           tmp[k] = obj[k].toString()
                                           continue
                                       }


                                       if (typeof obj[k] === 'object') {
                                           tmp[k] = ___dump(obj[k], _d + 1);
                                           continue
                                       }


                                   } catch (e) {}

                                   try {
                                       tmp[k] = JSON.stringify(obj[k])
                                       continue
                                   } catch (e) {

                                   }
                                   try {
                                       tmp[k] = obj[k].toString();
                                       continue
                                   } catch (e) {}
                               }
                               return tmp
                           }

                           function ___dumpY(obj) {
                               var objKeys = (obj) => {
                                   var [target, result] = [obj, []];
                                   while (target !== null) {
                                       result = result.concat(Object.getOwnPropertyNames(target));
                                       target = Object.getPrototypeOf(target);
                                   }
                                   return result;
                               }
                               return Object.fromEntries(
                                   objKeys(obj).map(_ => [_, ___dump(obj[_])]))

                           }
                           ___dumpY( %s )
                   """
            % obj_name
        )
        js_code_b = (
            """
            ((obj, visited = new WeakSet()) => {
                 if (visited.has(obj)) {
                     return {}
                 }
                 visited.add(obj)
                 var result = {}, _tmp;
                 for (var i in obj) {
                         try {
                             if (i === 'enabledPlugin' || typeof obj[i] === 'function') {
                                 continue;
                             } else if (typeof obj[i] === 'object') {
                                 _tmp = recurse(obj[i], visited);
                                 if (Object.keys(_tmp).length) {
                                     result[i] = _tmp;
                                 }
                             } else {
                                 result[i] = obj[i];
                             }
                         } catch (error) {
                             // console.error('Error:', error);
                         }
                     }
                return result;
            })(%s)
        """
            % obj_name
        )

        # we're purposely not calling self.evaluate here to prevent infinite loop on certain expressions
        remote_object, exception_details = await self.send(
            cdp.runtime.evaluate(
                js_code_a,
                await_promise=True,
                return_by_value=return_by_value,
                allow_unsafe_eval_blocked_by_csp=True,
            )
        )
        if exception_details:
            # try second variant

            remote_object, exception_details = await self.send(
                cdp.runtime.evaluate(
                    js_code_b,
                    await_promise=True,
                    return_by_value=return_by_value,
                    allow_unsafe_eval_blocked_by_csp=True,
                )
            )

        if exception_details:
            raise ProtocolException(exception_details)
        if return_by_value:
            return cast(JsonValue, remote_object.value)
        else:
            # TODO Why not remote_object.deep_serialized_value.value?
            return remote_object, exception_details

    async def _wait_until_target_closed(self, target_id: cdp.target.TargetID) -> None:
        """Wait until the browser no longer lists the given target."""
        if not self.browser or not self.browser.connection:
            return
        while True:
            targets = await self.browser.connection.send(cdp.target.get_targets())
            if all(target.target_id != target_id for target in targets):
                return
            await asyncio.sleep(0.05)

    async def close(self) -> None:
        """
        close the current target (ie: tab,window,page)
        :return:
        :rtype:
        :raises asyncio.TimeoutError:
        :raises RuntimeError:
        """

        if not self.browser or not self.browser.connection:
            raise RuntimeError("Browser not yet started. use await browser.start()")

        target_id = self.target.target_id if self.target else None
        if target_id is None:
            raise RuntimeError("Tab has no target to close")

        future = asyncio.get_running_loop().create_future()
        event_type = cdp.target.TargetDestroyed

        async def close_handler(event: cdp.target.TargetDestroyed) -> None:
            if future.done():
                return

            if event.target_id == target_id:
                future.set_result(event)

        # Target.targetDestroyed is only sent while target autodiscovery is enabled,
        # so without it the target list is polled instead of waiting for an event
        # that never arrives
        autodiscover = bool(
            self.browser.config and self.browser.config.autodiscover_targets
        )
        if autodiscover:
            self.browser.connection.add_handler(event_type, close_handler)
        try:
            # sent through the browser session, since this tab's own session
            # may be detached before chrome responds to the command
            await self.browser.connection.send(
                cdp.target.close_target(target_id=target_id)
            )
            if autodiscover:
                await asyncio.wait_for(future, CLOSE_TIMEOUT)
            else:
                await asyncio.wait_for(
                    self._wait_until_target_closed(target_id), CLOSE_TIMEOUT
                )
                # Target.targetDestroyed is what normally drops the tab from the
                # browser's target list, so refresh it here instead
                await self.browser.update_targets()
        finally:
            if autodiscover:
                self.browser.connection.remove_handlers(event_type, close_handler)

    async def get_window(self) -> Tuple[cdp.browser.WindowID, cdp.browser.Bounds]:
        """
        get the window Bounds
        :return:
        :rtype:
        """
        window_id, bounds = await self.send(
            cdp.browser.get_window_for_target(self.target_id)
        )
        return window_id, bounds

    async def get_content(self) -> str:
        """
        gets the current page source content (html)
        :return:
        :rtype:
        """
        doc: cdp.dom.Node = await self.send(cdp.dom.get_document(-1, True))
        return await self.send(
            cdp.dom.get_outer_html(backend_node_id=doc.backend_node_id)
        )

    async def maximize(self) -> None:
        """
        maximize page/tab/window
        """
        return await self.set_window_state(state="maximize")

    async def minimize(self) -> None:
        """
        minimize page/tab/window
        """
        return await self.set_window_state(state="minimize")

    async def fullscreen(self) -> None:
        """
        fullscreen page/tab/window
        """
        return await self.set_window_state(state="fullscreen")

    async def medimize(self) -> None:
        return await self.set_window_state(state="normal")

    async def set_window_size(
        self, left: int = 0, top: int = 0, width: int = 1280, height: int = 1024
    ) -> None:
        """
        set window size and position

        :param left: pixels from the left of the screen to the window top-left corner
        :param top: pixels from the top of the screen to the window top-left corner
        :param width: width of the window in pixels
        :param height: height of the window in pixels
        :return:
        :rtype:
        """
        return await self.set_window_state(left, top, width, height)

    async def activate(self) -> None:
        """
        active this target (ie: tab,window,page)
        """
        if self.target is None:
            raise ValueError("target is none")
        await self.send(cdp.target.activate_target(self.target.target_id))

    async def bring_to_front(self) -> None:
        """
        alias to self.activate
        """
        await self.activate()

    async def set_window_state(
        self,
        left: int = 0,
        top: int = 0,
        width: int = 1280,
        height: int = 720,
        state: str = "normal",
    ) -> None:
        """
        sets the window size or state.

        for state you can provide the full name like minimized, maximized, normal, fullscreen, or
        something which leads to either of those, like min, mini, mi,  max, ma, maxi, full, fu, no, nor
        in case state is set other than "normal", the left, top, width, and height are ignored.

        :param left: desired offset from left, in pixels
        :param top: desired offset from the top, in pixels
        :param width: desired width in pixels
        :param height: desired height in pixels
        :param state:
            can be one of the following strings:
                - normal
                - fullscreen
                - maximized
                - minimized
        """
        available_states = ["minimized", "maximized", "fullscreen", "normal"]
        window_id: cdp.browser.WindowID
        bounds: cdp.browser.Bounds
        (window_id, bounds) = await self.get_window()

        for state_name in available_states:
            if all(x in state_name for x in state.lower()):
                break
        else:
            raise NameError(
                "could not determine any of %s from input '%s'"
                % (",".join(available_states), state)
            )
        window_state = getattr(
            cdp.browser.WindowState, state_name.upper(), cdp.browser.WindowState.NORMAL
        )
        if window_state == cdp.browser.WindowState.NORMAL:
            bounds = cdp.browser.Bounds(left, top, width, height, window_state)
        else:
            # min, max, full can only be used when current state == NORMAL
            # therefore we first switch to NORMAL
            await self.set_window_state(state="normal")
            bounds = cdp.browser.Bounds(window_state=window_state)

        await self.send(cdp.browser.set_window_bounds(window_id, bounds=bounds))

    async def scroll_down(self, amount: int = 25, speed: int = 800) -> None:
        """
        scrolls down maybe

        :param amount: number in percentage. 25 is a quarter of page, 50 half, and 1000 is 10x the page
        :param speed: number swipe speed in pixels per second (default: 800).
        :return:
        :rtype:
        """
        window_id: cdp.browser.WindowID
        bounds: cdp.browser.Bounds
        (window_id, bounds) = await self.get_window()
        height = bounds.height if bounds.height else 0

        await self.send(
            cdp.input_.synthesize_scroll_gesture(
                x=0,
                y=0,
                y_distance=-(height * (amount / 100)),
                y_overscroll=0,
                x_overscroll=0,
                prevent_fling=True,
                repeat_delay_ms=0,
                speed=speed,
            )
        )
        await asyncio.sleep(height * (amount / 100) / speed)

    async def scroll_up(self, amount: int = 25, speed: int = 800) -> None:
        """
        scrolls up maybe

        :param amount: number in percentage. 25 is a quarter of page, 50 half, and 1000 is 10x the page
        :param speed: number swipe speed in pixels per second (default: 800).
        :return:
        :rtype:
        """
        window_id: cdp.browser.WindowID
        bounds: cdp.browser.Bounds
        (window_id, bounds) = await self.get_window()
        height = bounds.height if bounds.height else 0

        await self.send(
            cdp.input_.synthesize_scroll_gesture(
                x=0,
                y=0,
                y_distance=(height * (amount / 100)),
                x_overscroll=0,
                prevent_fling=True,
                repeat_delay_ms=0,
                speed=speed,
            )
        )
        await asyncio.sleep(height * (amount / 100) / speed)

    async def is_scrolled_to_bottom(self) -> bool:
        """
        returns True if the page is scrolled to the bottom.
        useful when scrolling through paginated pages of different lengths.
        """
        return bool(
            await self.evaluate(
                "Math.ceil(window.scrollY + window.innerHeight)"
                " >= document.documentElement.scrollHeight"
            )
        )

    async def bypass_insecure_connection_warning(self) -> None:
        """
        proceeds past Chrome's warning page for sites with an invalid certificate
        """
        body = await self.select("body")
        await body.send_keys("thisisunsafe")

    @deprecated(version="1.0.0", reason="Use find(css=...) or find(string=...) instead")
    async def wait_for(
        self,
        selector: str | None = None,
        text: str | None = None,
        timeout: int | float = 10,
    ) -> Element:
        """
        wait for an element matching a css selector, or containing a text, to appear.

        :param selector: css selector
        :param text: text
        :param timeout: how long to wait, in seconds.
        :raises ElementNotFoundError: when no element matches before the timeout.
        """
        return await self._wait_for(selector, text, timeout)

    async def _wait_for(
        self, selector: str | None, text: str | None, timeout: float
    ) -> Element:
        if selector:
            return await search.wait_for_element(
                self,
                search.SearchCriteria(css=selector.strip()),
                search.SearchScope(shadow=False),
                timeout,
            )
        if text:
            return await search.wait_for_element(
                self, _get_text_criteria(text), LEGACY_TEXT_SCOPE, timeout
            )
        raise ValueError("either selector or text must be given")

    async def wait_for_ready_state(
        self,
        until: Literal["loading", "interactive", "complete"] = "interactive",
        timeout: int = 10,
    ) -> bool:
        """
        Waits for the page to reach a certain ready state.
        :param until: The ready state to wait for. Can be one of "loading", "interactive", or "complete".
        :param timeout: The maximum number of seconds to wait.
        :raises asyncio.TimeoutError: If the timeout is reached before the ready state is reached.
        :return: True if the ready state is reached.
        :rtype: bool
        """

        async def _poll() -> bool:
            while True:
                ready_state = await self.evaluate("document.readyState")
                if ready_state == until:
                    return True
                await asyncio.sleep(0.1)

        # the timeout has to cover the evaluate() call too, otherwise a
        # CDP response that never arrives (e.g. page blocked by a dialog)
        # hangs here forever
        try:
            return await asyncio.wait_for(_poll(), timeout)
        except asyncio.TimeoutError:
            raise asyncio.TimeoutError(
                "time ran out while waiting for load page until %s" % until
            ) from None

    def expect_request(
        self, url_pattern: Union[str, re.Pattern[str]]
    ) -> RequestExpectation:
        """
        Creates a request expectation for a specific URL pattern.
        :param url_pattern: The URL pattern to match requests.
        :return: A RequestExpectation instance.
        :rtype: RequestExpectation
        """
        return RequestExpectation(self, url_pattern)

    def expect_response(
        self, url_pattern: Union[str, re.Pattern[str]]
    ) -> ResponseExpectation:
        """
        Creates a response expectation for a specific URL pattern.
        :param url_pattern: The URL pattern to match responses.
        :return: A ResponseExpectation instance.
        :rtype: ResponseExpectation
        """
        return ResponseExpectation(self, url_pattern)

    def expect_download(self) -> DownloadExpectation:
        """
        Creates a download expectation for next download.
        :return: A DownloadExpectation instance.
        :rtype: DownloadExpectation
        """
        return DownloadExpectation(self)

    def intercept(
        self,
        url_pattern: str,
        request_stage: RequestStage,
        resource_type: ResourceType,
    ) -> BaseFetchInterception:
        """
        Sets up interception for network requests matching a URL pattern, request stage, and resource type.

        :param url_pattern: URL string or regex pattern to match requests.
        :param request_stage: Stage of the request to intercept (e.g., request, response).
        :param resource_type: Type of resource (e.g., Document, Script, Image).
        :return: A BaseFetchInterception instance for further configuration or awaiting intercepted requests.
        :rtype: BaseFetchInterception

        Use this to block, modify, or inspect network traffic for specific resources during browser automation.
        """
        return BaseFetchInterception(self, url_pattern, request_stage, resource_type)

    async def download_file(
        self, url: str, filename: Optional[PathLike] = None
    ) -> None:
        """
        downloads file by given url.

        :param url: url of the file
        :param filename: the name for the file. if not specified the name is composed from the url file name
        """
        if not self._download_behavior:
            directory_path = pathlib.Path.cwd() / "downloads"
            directory_path.mkdir(exist_ok=True)
            await self.set_download_path(directory_path)

            warnings.warn(
                f"no download path set, so creating and using a default of"
                f"{directory_path}"
            )
        if not filename:
            filename = url.rsplit("/")[-1]
            filename = filename.split("?")[0]

        code = """
         (elem) => {
            async function _downloadFile(
              imageSrc,
              nameOfDownload,
            ) {
              const response = await fetch(imageSrc);
              const blobImage = await response.blob();
              const href = URL.createObjectURL(blobImage);

              const anchorElement = document.createElement('a');
              anchorElement.href = href;
              anchorElement.download = nameOfDownload;

              document.body.appendChild(anchorElement);
              anchorElement.click();

              setTimeout(() => {
                document.body.removeChild(anchorElement);
                window.URL.revokeObjectURL(href);
                }, 500);
            }
            _downloadFile('%s', '%s')
            }
            """ % (
            url,
            filename,
        )

        body = await self.select("body")
        await body.update()
        await self.send(
            cdp.runtime.call_function_on(
                code,
                object_id=body.object_id,
                arguments=[cdp.runtime.CallArgument(object_id=body.object_id)],
            )
        )

    async def save_snapshot(self, filename: str = "snapshot.mhtml") -> None:
        """
        Saves a snapshot of the page.
        :param filename: The save path; defaults to "snapshot.mhtml"
        """
        await self.sleep()  # update the target's url
        path = pathlib.Path(filename)
        path.parent.mkdir(parents=True, exist_ok=True)
        data = await self.send(cdp.page.capture_snapshot())
        if not data:
            raise ProtocolException(
                "Could not take snapshot. Most possible cause is the page has not finished loading yet."
            )

        with open(filename, "w") as file:
            file.write(data)

    async def screenshot_b64(
        self,
        format: str = "jpeg",
        full_page: bool = False,
    ) -> str:
        """
        Takes a screenshot of the page and return the result as a base64 encoded string.
        This is not the same as :py:obj:`Element.screenshot_b64`, which takes a screenshot of a single element only

        :param format: jpeg or png (defaults to jpeg)
        :param full_page: when False (default) it captures the current viewport. when True, it captures the entire page
        :return: screenshot data as base64 encoded
        :rtype: str
        """
        if self.target is None:
            raise ValueError("target is none")

        await self.sleep()  # update the target's url

        if format.lower() in ["jpg", "jpeg"]:
            format = "jpeg"
        elif format.lower() in ["png"]:
            format = "png"

        data = await self.send(
            cdp.page.capture_screenshot(
                format_=format, capture_beyond_viewport=full_page
            )
        )
        if not data:
            raise ProtocolException(
                "could not take screenshot. most possible cause is the page has not finished loading yet."
            )

        return data

    async def save_screenshot(
        self,
        filename: Optional[PathLike] = "auto",
        format: str = "jpeg",
        full_page: bool = False,
    ) -> str:
        """
        Saves a screenshot of the page.
        This is not the same as :py:obj:`Element.save_screenshot`, which saves a screenshot of a single element only

        :param filename: uses this as the save path
        :param format: jpeg or png (defaults to jpeg)
        :param full_page: when False (default) it captures the current viewport. when True, it captures the entire page
        :return: the path/filename of saved screenshot
        :rtype: str
        """
        if format.lower() in ["jpg", "jpeg"]:
            ext = ".jpg"

        elif format.lower() in ["png"]:
            ext = ".png"

        if not filename or filename == "auto":
            assert self.target is not None
            parsed = urllib.parse.urlparse(self.target.url)
            parts = parsed.path.split("/")
            last_part = parts[-1]
            last_part = last_part.rsplit("?", 1)[0]
            dt_str = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            candidate = f"{parsed.hostname}__{last_part}_{dt_str}"
            path = pathlib.Path(candidate + ext)  # noqa
        else:
            path = pathlib.Path(filename)
        path.parent.mkdir(parents=True, exist_ok=True)

        data = await self.screenshot_b64(format=format, full_page=full_page)

        data_bytes = base64.b64decode(data)
        if not path:
            raise RuntimeError("invalid filename or path: '%s'" % filename)
        path.write_bytes(data_bytes)
        return str(path)

    async def print_to_pdf(self, filename: PathLike, **kwargs: Any) -> pathlib.Path:
        """
        Prints the current page to a PDF file and saves it to the specified path.

        :param filename: The path where the PDF will be saved.
        :param kwargs: Additional options for printing to be passed to :py:obj:`cdp.page.print_to_pdf`.
        :return: The path to the saved PDF file.
        :rtype: pathlib.Path
        """
        filename = pathlib.Path(filename)
        if filename.is_dir():
            raise ValueError(
                f"filename {filename} must be a file path, not a directory"
            )

        data, _ = await self.send(cdp.page.print_to_pdf(**kwargs))

        data_bytes = base64.b64decode(data)
        filename.write_bytes(data_bytes)
        return filename

    async def set_download_path(self, path: PathLike) -> None:
        """
        sets the download path and allows downloads
        this is required for any download function to work (well not entirely, since when unset we set a default folder)

        :param path:
        :return:
        :rtype:
        """
        path = pathlib.Path(path)
        path.mkdir(parents=True, exist_ok=True)
        await self.send(
            cdp.browser.set_download_behavior(
                behavior="allow", download_path=str(path.resolve())
            )
        )
        self._download_behavior = ["allow", str(path.resolve())]

    async def get_all_linked_sources(self) -> List[Element]:
        """
        get all elements of tag: link, a, img, scripts meta, video, audio

        :return:
        """
        return await search.find_elements(
            self,
            search.SearchCriteria(css=LINKED_SOURCES_SELECTOR),
            search.SearchScope(shadow=False),
        )

    async def get_all_urls(self, absolute: bool = True) -> List[str]:
        """
        convenience function, which returns all links (a,link,img,script,meta)

        :param absolute: try to build all the links in absolute form instead of "as is", often relative
        :return: list of urls
        """

        import urllib.parse

        res: list[str] = []
        for asset in await self.get_all_linked_sources():
            if not absolute:
                res_to_add = asset.src or asset.href
                if res_to_add:
                    res.append(res_to_add)
            else:
                for k, v in asset.attrs.items():
                    if k in ("src", "href"):
                        if "#" in v:
                            continue
                        if not any([_ in v for _ in ("http", "//", "/")]):
                            continue
                        abs_url = urllib.parse.urljoin(
                            "/".join(self.url.rsplit("/")[:3] if self.url else []), v
                        )
                        if not abs_url.startswith(("http", "//", "ws")):
                            continue
                        res.append(abs_url)
        return res

    async def verify_cf(
        self,
        click_delay: float = 5,
        timeout: float = 15,
        challenge_selector: Optional[str] = None,
        flash_corners: bool = False,
    ) -> None:
        """
        Finds and solves the Cloudflare checkbox challenge.

        The total time for finding and clicking is governed by `timeout`.

        Args:
            click_delay: The delay in seconds between clicks.
            timeout: The total time in seconds to wait for the challenge and solve it.
            challenge_selector: An optional CSS selector for the challenge input element.
            flash_corners: If True, flash the corners of the challenge element.

        Raises:
            TimeoutError: If the checkbox is not found or solved within the timeout.
        """
        from .cloudflare import verify_cf

        await verify_cf(self, click_delay, timeout, challenge_selector, flash_corners)

    async def _dispatch_mouse_event(
        self,
        type_: str,
        x: float,
        y: float,
        button: str = "none",
        modifiers: typing.Optional[int] = 0,
        click_count: typing.Optional[int] = None,
    ) -> None:
        await self.send(
            cdp.input_.dispatch_mouse_event(
                type_,
                x=x,
                y=y,
                modifiers=modifiers,
                button=cdp.input_.MouseButton(button),
                buttons=self._mouse_buttons,
                click_count=click_count,
                force=MOUSE_PRESSED_FORCE if self._mouse_buttons else 0,
            )
        )
        self._mouse_position = (x, y)

    async def mouse_move(
        self, x: float, y: float, steps: int = 10, flash: bool = False
    ) -> None:
        """moves the mouse from its last known position to x,y, without releasing
        any held buttons

        :param x:
        :param y:
        :param steps: move in <steps> points, this could make it look more "natural"
        :param flash: show a red dot at the visited points
        """
        steps = 1 if (not steps or steps < 1) else steps
        start_x, start_y = self._mouse_position
        for i in range(1, steps + 1):
            point_x = start_x + (x - start_x) * i / steps
            point_y = start_y + (y - start_y) * i / steps
            if flash:
                await self.flash_point(point_x, point_y)
            await self._dispatch_mouse_event("mouseMoved", point_x, point_y)
            await asyncio.sleep(0)

    async def mouse_down(
        self,
        x: float,
        y: float,
        button: str = "left",
        modifiers: typing.Optional[int] = 0,
        click_count: int = 1,
    ) -> None:
        """presses and holds a mouse button at position x,y. release it with
        :py:meth:`mouse_up`

        :param x:
        :param y:
        :param button: str (default = "left")
        :param modifiers: *(Optional)* Bit field representing pressed modifier keys.
                Alt=1, Ctrl=2, Meta/Command=4, Shift=8 (default: 0).
        :param click_count: number of times the button was clicked (default 1)
        """
        self._mouse_buttons |= MOUSE_BUTTON_FLAGS[button]
        await self._dispatch_mouse_event(
            "mousePressed", x, y, button, modifiers, click_count
        )

    async def mouse_up(
        self,
        x: float,
        y: float,
        button: str = "left",
        modifiers: typing.Optional[int] = 0,
        click_count: int = 1,
    ) -> None:
        """releases a mouse button at position x,y

        :param x:
        :param y:
        :param button: str (default = "left")
        :param modifiers: *(Optional)* Bit field representing pressed modifier keys.
                Alt=1, Ctrl=2, Meta/Command=4, Shift=8 (default: 0).
        :param click_count: number of times the button was clicked (default 1)
        """
        self._mouse_buttons &= ~MOUSE_BUTTON_FLAGS[button]
        await self._dispatch_mouse_event(
            "mouseReleased", x, y, button, modifiers, click_count
        )

    async def mouse_click(
        self,
        x: float,
        y: float,
        button: str = "left",
        buttons: typing.Optional[int] = None,
        modifiers: typing.Optional[int] = 0,
        _until_event: typing.Optional[type] = None,
        flash: typing.Optional[bool] = False,
    ) -> None:
        """native click on position x,y
        :param y:
        :param x:
        :param button: str (default = "left")
        :param buttons: deprecated, the pressed buttons are derived from ``button``
        :param modifiers: *(Optional)* Bit field representing pressed modifier keys.
                Alt=1, Ctrl=2, Meta/Command=4, Shift=8 (default: 0).
        :param _until_event: internal. event to wait for before returning
        :return:
        """
        if buttons is not None:
            warnings.warn(
                "the buttons argument of mouse_click() is deprecated and ignored, "
                "the pressed buttons are derived from button",
                DeprecationWarning,
                stacklevel=2,
            )
        await self.mouse_down(x, y, button, modifiers)
        await self.mouse_up(x, y, button, modifiers)
        if flash:
            await self.flash_point(x, y)

    async def mouse_drag(
        self,
        source_point: tuple[float, float],
        dest_point: tuple[float, float],
        relative: bool = False,
        steps: int = 1,
    ) -> None:
        """drags the mouse from one point to another while holding the left button.
        to drag an element, use :py:meth:`element.Element.mouse_drag` instead

        :param source_point: coordinates (x,y) to press the button at
        :param dest_point: coordinates (x,y) to release the button at
        :param relative: when True, treats dest_point as relative to source_point.
               for example (-100, 200) will move left 100px and down 200px
        :param steps: move in <steps> points, this could make it look more "natural" (default 1),
               but also a lot slower.
               for very smooth action use 50-100
        """
        if relative:
            dest_point = (
                source_point[0] + dest_point[0],
                source_point[1] + dest_point[1],
            )
        await self.mouse_down(*source_point)
        await self.mouse_move(*dest_point, steps=steps)
        await self.mouse_up(*dest_point)

    async def flash_point(
        self, x: float, y: float, duration: float = 0.5, size: int = 10
    ) -> None:
        style = (
            "position:fixed;z-index:99999999;padding:0;margin:0;"
            "left:{:.1f}px; top: {:.1f}px;"
            "opacity:1;"
            "width:{:d}px;height:{:d}px;border-radius:50%;background:red;"
            "animation:show-pointer-ani {:.2f}s ease 1;"
        ).format(x - 8, y - 8, size, size, duration)
        script = (
            """
                var css = document.styleSheets[0];
                for( let css of [...document.styleSheets]) {{
                    try {{
                        css.insertRule(`
                        @keyframes show-pointer-ani {{
                              0% {{ opacity: 1; transform: scale(1, 1);}}
                              50% {{ transform: scale(3, 3);}}
                              100% {{ transform: scale(1, 1); opacity: 0;}}
                        }}`,css.cssRules.length);
                        break;
                    }} catch (e) {{
                        console.log(e)
                    }}
                }};
                var _d = document.createElement('div');
                _d.style = `{0:s}`;
                _d.id = `{1:s}`;
                document.body.insertAdjacentElement('afterBegin', _d);

                setTimeout( () => document.getElementById('{1:s}').remove(), {2:d});

            """.format(style, secrets.token_hex(8), int(duration * 1000))
            .replace("  ", "")
            .replace("\n", "")
        )
        await self.send(
            cdp.runtime.evaluate(
                script,
                await_promise=True,
                user_gesture=True,
            )
        )

    async def get_local_storage(self) -> dict[str, str]:
        """
        get local storage items as dict of strings (careful!, proper deserialization needs to be done if needed)

        :return:
        :rtype:
        """
        if self.target is None or not self.target.url:
            await self.wait()

        # there must be a better way...
        origin = "/".join(self.url.split("/", 3)[:-1] if self.url else [])

        items = await self.send(
            cdp.dom_storage.get_dom_storage_items(
                cdp.dom_storage.StorageId(is_local_storage=True, security_origin=origin)
            )
        )
        retval: dict[str, str] = {}
        for item in items:
            retval[item[0]] = item[1]
        return retval

    async def set_local_storage(self, items: dict[str, str]) -> None:
        """
        set local storage.
        dict items must be strings. simple types will be converted to strings automatically.

        :param items: dict containing {key:str, value:str}
        :return:
        :rtype:
        """
        if self.target is None or not self.target.url:
            await self.wait()
        # there must be a better way...
        origin = "/".join(self.url.split("/", 3)[:-1] if self.url else [])

        await asyncio.gather(
            *[
                self.send(
                    cdp.dom_storage.set_dom_storage_item(
                        storage_id=cdp.dom_storage.StorageId(
                            is_local_storage=True, security_origin=origin
                        ),
                        key=str(key),
                        value=str(val),
                    )
                )
                for key, val in items.items()
            ]
        )

    async def set_user_agent(
        self,
        user_agent: str | None = None,
        accept_language: str | None = None,
        platform: str | None = None,
    ) -> None:
        """
        Set the user agent, accept language, and platform.

        These correspond to:
            - navigator.userAgent
            - navigator.language
            - navigator.platform

        Note: In most cases, you should instead pass the user_agent option to zendriver.start().
        This ensures that the user agent is set before the browser starts and correctly applies to
        all pages and requests.

        :param user_agent: user agent string
        :param accept_language: accept language string
        :param platform: platform string
        :return:
        :rtype:
        """
        if not user_agent:
            existing_ua = await self.evaluate("navigator.userAgent")
            if not isinstance(existing_ua, str) or not existing_ua:
                raise ValueError(
                    "Could not read existing user agent from navigator object"
                )
            user_agent = existing_ua

        await self.send(
            cdp.network.set_user_agent_override(
                user_agent=user_agent,
                accept_language=accept_language,
                platform=platform,
            )
        )

    @deprecated(version="1.0.0", reason="Use find(css=...) or find(string=...) instead")
    async def __call__(
        self,
        text: str | None = None,
        selector: str | None = None,
        timeout: int | float = 10,
    ) -> Element:
        """
        wait for an element matching a css selector, or containing a text, to appear.

        :param text: text
        :param selector: css selector
        :param timeout: how long to wait, in seconds.
        :raises ElementNotFoundError: when no element matches before the timeout.
        """
        return await self._wait_for(selector, text, timeout)

    def __eq__(self, other: Any) -> bool:
        if not isinstance(other, Tab):
            return False

        return other.target == self.target

    def __repr__(self) -> str:
        extra = ""
        if self.target is not None and self.target.url:
            extra = f"[url: {self.target.url}]"
        s = f"<{type(self).__name__} [{self.target_id}] [{self.type_}] {extra}>"
        return s
