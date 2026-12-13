"""
Descriptions of the calls to the individual API endpoints: Where a request goes to, what it contains,
and which part of the response is the result. These are shared by the sync and the async client,
which only differ in how they send the requests.
"""
import json
from typing import BinaryIO, Callable, List, NamedTuple, Optional, Union


class ApiCall(NamedTuple):
    path: str
    # Request body that is sent as JSON
    payload: Optional[dict] = None
    # Raw request body, as an alternative to the payload
    data: Union[bytes, BinaryIO, None] = None
    # Reduces the parsed response to the part of it that is the result of the call
    extract: Callable[[dict], object] = lambda response: response
    method: str = "post"

    def request_args(self) -> dict:
        return {"data": self.data} if self.data is not None else {"json": self.payload}

    def result(self, content: bytes):
        return self.extract(json.loads(content) if content else {})


def _nothing(response: dict) -> None:
    return None


def _as_list(uuids: Union[str, List[str]]) -> List[str]:
    # If we're passed a single UUID, wrap it in a list like the API expects
    return uuids if isinstance(uuids, list) else [uuids]


def store_query(categories: str, stores: str, types: str) -> ApiCall:
    payload = {"categoryFilter": categories, "storeFilter": stores, "typeFilter": types}
    return ApiCall("/store/query", payload, extract=lambda r: r.get("found", []))


def store_info(uuids: Union[str, List[str]]) -> ApiCall:
    return ApiCall("/store/info", {"stores": _as_list(uuids)}, extract=lambda r: r.get("infos", []))


def store_add(name: str, conn_data: dict, validate: bool, category: Optional[str]) -> ApiCall:
    payload = {"name": name, "data": conn_data, "validate": validate}
    if category:
        payload["category"] = category
    return ApiCall("/store/add", payload, extract=lambda r: r["store"])


def store_remove(uuids: Union[str, List[str]]) -> ApiCall:
    return ApiCall("/store/remove", {"stores": _as_list(uuids)}, extract=_nothing)


def store_refresh(store: str) -> ApiCall:
    return ApiCall("/store/refresh", {"store": store}, extract=_nothing)


def category_add(name: str, parent: str) -> ApiCall:
    return ApiCall("/category/add", {"name": name, "parent": parent}, extract=lambda r: r["category"])


def category_query(category_filter: str) -> ApiCall:
    return ApiCall("/category/query", {"filter": category_filter}, extract=lambda r: r.get("found", []))


def category_info(uuids: Union[str, List[str]]) -> ApiCall:
    return ApiCall("/category/info", {"categories": _as_list(uuids)}, extract=lambda r: r.get("infos", []))


def category_remove(uuids: Union[str, List[str]], remove_children_categories: bool, remove_contents: bool) -> ApiCall:
    payload = {
        "categories": _as_list(uuids),
        "removeChildrenCategories": remove_children_categories,
        "removeContents": remove_contents,
    }
    return ApiCall("/category/remove", payload, extract=_nothing)


def daemon_version() -> ApiCall:
    return ApiCall("/daemon/version", method="get")


def shell_start(conn_uuid: str) -> ApiCall:
    return ApiCall("/shell/start", {"store": conn_uuid})


def shell_stop(conn_uuid: str) -> ApiCall:
    return ApiCall("/shell/stop", {"store": conn_uuid}, extract=_nothing)


def shell_exec(conn_uuid: str, command: str) -> ApiCall:
    return ApiCall("/shell/exec", {"store": conn_uuid, "command": command})


def fs_blob(blob_data: Union[bytes, str, BinaryIO]) -> ApiCall:
    if isinstance(blob_data, str):
        blob_data = blob_data.encode("utf-8")
    return ApiCall("/fs/blob", data=blob_data, extract=lambda r: r["blob"])


def fs_write(store: str, blob: str, path: str) -> ApiCall:
    return ApiCall("/fs/write", {"store": store, "blob": blob, "path": path}, extract=_nothing)


def fs_script(store: str, blob: str) -> ApiCall:
    return ApiCall("/fs/script", {"store": store, "blob": blob}, extract=lambda r: r["path"])


def fs_read(store: str, path: str) -> ApiCall:
    # The response is the content of the file and not JSON, so there is nothing to extract from it
    return ApiCall("/fs/read", {"store": store, "path": path})


def action(action_data: dict, confirm: bool) -> ApiCall:
    return ApiCall("/action", {"action": action_data, "confirm": confirm}, extract=_nothing)


def secret_encrypt(secret: str, principals: Optional[List[str]] = None) -> ApiCall:
    payload = {"value": secret}
    if principals is not None:
        payload["principals"] = principals
    return ApiCall("/secret/encrypt", payload, extract=lambda r: r["encrypted"])


def secret_decrypt(encrypted: dict) -> ApiCall:
    return ApiCall("/secret/decrypt", {"encrypted": encrypted}, extract=lambda r: r["decrypted"])
