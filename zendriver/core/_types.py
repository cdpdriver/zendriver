from typing import TYPE_CHECKING, Any, Dict, List, TypeAlias, Union

if TYPE_CHECKING:
    # runtime introspection cannot resolve a recursive alias without TypeAliasType
    JsonValue: TypeAlias = Union[
        str, int, float, bool, None, List["JsonValue"], Dict[str, "JsonValue"]
    ]
else:
    JsonValue = Union[str, int, float, bool, None, List[Any], Dict[str, Any]]
