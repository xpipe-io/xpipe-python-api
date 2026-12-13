import asyncio
import json
import os
from contextlib import suppress
from pathlib import Path
from typing import BinaryIO, Callable, List, Optional, Union
from sys import platform

import aiohttp
import requests
from aiohttp import ClientResponseError
from packaging.version import InvalidVersion, Version

from . import _api
from ._api import ApiCall
from .exceptions import AuthFailedException, NoTokenFoundException, UnsupportedVersionException, error_code_map


def _error_message(status_code: int, url, body: str) -> str:
    reason = error_code_map.get(status_code, "Unknown Code")
    message = f"{status_code} {reason} for url: {url}"
    # Attempt to enrich the message with the parsed reason
    with suppress(Exception):
        parsed = json.loads(body)
        if status_code == 400:
            message = f'Client Error for {url}: {parsed["message"]}'
        elif status_code == 500:
            message = f'Server Error for {url}: {parsed["error"]["message"]}'
        elif status_code in (401, 403):
            message = f'{message} Daemon response: {parsed["message"]}'
    return message


def _body_rewinder(body) -> Callable[[], bool]:
    """
    Returns a callable that prepares a request body for being sent a second time.
    The callable returns False if that is not possible, i.e. if the body can only be sent once.
    """
    if body is None or isinstance(body, (bytes, bytearray, str, dict, list, tuple)):
        return lambda: True
    with suppress(Exception):
        position = body.tell()

        def rewind() -> bool:
            with suppress(Exception):
                body.seek(position)
                return True
            return False

        return rewind
    return lambda: False


class Client:
    """
    Client for the XPipe API.

    If raise_errors is disabled, a request that the daemon answers with an error does not raise an exception.
    The methods of the client return None for such a request instead.

    The timeout is the amount of seconds to wait for the daemon to accept a connection and to send data.
    By default, there is no timeout.
    """

    token: str
    auth_type: str
    base_url: str
    raise_errors: bool
    timeout: Optional[float]
    session: Optional[str] = None
    min_version: Version = Version("24.0")
    _auth_file: Optional[Path] = None

    def __init__(
        self,
        token: Optional[str] = None,
        base_url: Optional[str] = None,
        ptb: bool = False,
        raise_errors: bool = True,
        timeout: Optional[float] = None,
    ):
        auth_type = "apiKey"
        # Try getting the auth from the local filesystem if none is provided
        if not token:
            try:
                auth_type = "local"
                auth_file = self._local_auth_file(ptb)
                token = auth_file.read_text().strip()
                self._auth_file = auth_file
            except PermissionError:
                raise NoTokenFoundException("Bad permissions on xpipe_auth: is the daemon running as another user?")
            except Exception as e:
                raise NoTokenFoundException(f"No auth provided and couldn't load xpipe_auth: {e!r}. Is the XPipe daemon running?")

        try:
            # Just like the daemon does it, a custom port is used as it is, also for the PTB
            port = int(os.environ["XPIPE_BEACON_PORT"])
        except (KeyError, ValueError):
            port = 21722 if ptb else 21721

        if not base_url:
            base_url = f"http://127.0.0.1:{port}"

        self.token = token
        self.auth_type = auth_type
        self.base_url = base_url.rstrip("/")
        self.raise_errors = raise_errors
        self.timeout = timeout

    @staticmethod
    def _local_auth_file(ptb: bool) -> Path:
        auth_dir = "xpipe-ptb" if ptb else "xpipe"
        if platform == "linux":
            # On Linux, the daemon always uses /tmp, regardless of any env vars, with a separate directory per user.
            # The user is determined in the same way as the daemon does it.
            user = os.environ.get("USER")
            if user is None:
                user = "user"
                with suppress(Exception):
                    import pwd

                    user = pwd.getpwuid(os.getuid()).pw_name
            # Domain users (e.g. DOMAIN\user) contain a backslash, which the daemon replaces as well
            user = user.replace("\\", "_")
            return Path("/tmp") / f"{auth_dir}-{user}" / "beacon-auth"
        # Look for Windows or Mac env vars for tmpdir, fall back to /tmp if they don't exist
        return Path(os.getenv("TEMP") or os.getenv("TMPDIR") or "/tmp") / auth_dir / "beacon-auth"

    def _handshake_data(self) -> dict:
        if self.auth_type == "apiKey":
            auth = {"type": self.auth_type, "key": self.token}
        else:
            # The daemon generates a new local auth secret on every start, so always use the current one
            if self._auth_file:
                with suppress(OSError):
                    self.token = self._auth_file.read_text().strip()
            auth = {"type": self.auth_type, "authFileContent": self.token}
        return {"auth": auth, "client": {"type": "api", "name": "python_xpipe_api"}}

    def _check_version(self, version_info: dict):
        version = version_info.get("version")
        if version == "dev":
            return
        # The plain version can have a suffix that can't be parsed, e.g. 25.0-11-SNAPSHOT, so prefer the canonical one
        parsed = None
        for candidate in (version_info.get("canonicalVersion"), version):
            with suppress(InvalidVersion, TypeError):
                parsed = Version(candidate)
                break
        if parsed is None or parsed < self.min_version:
            raise UnsupportedVersionException(
                f"xpipe_api requires XPipe of at least {self.min_version}, but the daemon has version {version}"
            )

    @staticmethod
    def _raise_for_status(resp: requests.Response):
        if resp.status_code >= 400:
            raise requests.HTTPError(_error_message(resp.status_code, resp.url, resp.text), response=resp)

    def renew_session(self):
        result = requests.post(f"{self.base_url}/handshake", json=self._handshake_data(), timeout=self.timeout)
        response = result.json()
        session = response.get("sessionToken", None)
        if not session:
            raise AuthFailedException(json.dumps(response))
        # Only start to use the new session once it is clear that the daemon is supported
        headers = {"Authorization": f"Bearer {session}"}
        version_response = requests.get(f"{self.base_url}/daemon/version", headers=headers, timeout=self.timeout)
        self._raise_for_status(version_response)
        self._check_version(version_response.json())
        self.session = session

    def _request(self, method: str, *args, **kwargs) -> requests.Response:
        if not self.session:
            self.renew_session()
        send = getattr(requests, method)
        body = kwargs["data"] if "data" in kwargs else (args[1] if method == "post" and len(args) > 1 else None)
        rewind = _body_rewinder(body)
        kwargs.setdefault("timeout", self.timeout)
        headers = kwargs.setdefault("headers", {})
        session = self.session
        headers["Authorization"] = f"Bearer {session}"
        resp: requests.Response = send(*args, **kwargs)
        if resp.status_code in (401, 403):
            # The daemon forgets all sessions when it restarts, so our session might just be outdated.
            # Another request might have renewed it already in the meantime though.
            if self.session in (None, session):
                self.renew_session()
            # A request that fails the auth check is not processed, so it is safe to send it again,
            # as long as its body can be sent a second time
            if rewind():
                resp.close()
                headers["Authorization"] = f"Bearer {self.session}"
                resp = send(*args, **kwargs)
        if self.raise_errors:
            self._raise_for_status(resp)
        return resp

    def _post(self, *args, **kwargs) -> requests.Response:
        return self._request("post", *args, **kwargs)

    def post(self, *args, **kwargs) -> bytes:
        return self._post(*args, **kwargs).content

    def _get(self, *args, **kwargs) -> requests.Response:
        return self._request("get", *args, **kwargs)

    def get(self, *args, **kwargs) -> bytes:
        return self._get(*args, **kwargs).content

    def _call(self, call: ApiCall):
        """
        Performs a call to an API endpoint and returns its result.
        Returns None if the call failed and errors are not raised.
        """
        resp = self._request(call.method, f"{self.base_url}{call.path}", **call.request_args())
        return call.result(resp.content) if resp.status_code < 400 else None

    def store_query(self, categories: str = "**", stores: str = "**", types: str = "*") -> List[str]:
        return self._call(_api.store_query(categories, stores, types))

    def store_info(self, uuids: Union[str, List[str]]) -> List[dict]:
        return self._call(_api.store_info(uuids))

    def store_add(self, name: str, conn_data: dict, validate: bool = False, category: str = None) -> str:
        return self._call(_api.store_add(name, conn_data, validate, category))

    def category_add(self, name: str, parent: str) -> str:
        return self._call(_api.category_add(name, parent))

    def category_query(self, category_filter: str = "**") -> List[str]:
        return self._call(_api.category_query(category_filter))

    def category_info(self, uuids: Union[str, List[str]]) -> List[dict]:
        return self._call(_api.category_info(uuids))

    def category_remove(self, uuids: Union[str, List[str]], remove_children_categories: bool, remove_contents: bool):
        self._call(_api.category_remove(uuids, remove_children_categories, remove_contents))

    def store_remove(self, uuids: Union[str, List[str]]):
        self._call(_api.store_remove(uuids))

    def store_refresh(self, store: str):
        self._call(_api.store_refresh(store))

    def get_stores(self, categories: str = "**", stores: str = "**", types: str = "*") -> List[dict]:
        """Convenience method to chain store/query with store/info"""
        uuids = self.store_query(categories, stores, types)
        if uuids is None:
            return None
        return self.store_info(uuids) if uuids else []

    def daemon_version(self) -> dict:
        return self._call(_api.daemon_version())

    def shell_start(self, conn_uuid: str) -> dict:
        return self._call(_api.shell_start(conn_uuid))

    def shell_stop(self, conn_uuid: str):
        self._call(_api.shell_stop(conn_uuid))

    def shell_exec(self, conn_uuid: str, command: str) -> dict:
        return self._call(_api.shell_exec(conn_uuid, command))

    def fs_blob(self, blob_data: Union[bytes, str, BinaryIO]) -> str:
        return self._call(_api.fs_blob(blob_data))

    def fs_write(self, store: str, blob: str, path: str):
        self._call(_api.fs_write(store, blob, path))

    def fs_script(self, store: str, blob: str) -> str:
        return self._call(_api.fs_script(store, blob))

    def _fs_read(self, store: str, path: str) -> requests.Response:
        # Internal version of the function that returns the raw response object
        # Here so clients can do things like stream the response to disk if it's a big file
        call = _api.fs_read(store, path)
        return self._post(f"{self.base_url}{call.path}", stream=True, **call.request_args())

    def fs_read(self, store: str, path: str) -> bytes:
        resp = self._fs_read(store, path)
        return resp.content if resp.status_code < 400 else None

    def action(self, action_data: dict, confirm: bool):
        self._call(_api.action(action_data, confirm))

    def secret_encrypt_default(self, secret: str):
        return self._call(_api.secret_encrypt(secret))

    def secret_encrypt(self, secret: str, principals: List[str]):
        return self._call(_api.secret_encrypt(secret, principals))

    def secret_decrypt(self, encrypted: dict):
        return self._call(_api.secret_decrypt(encrypted))


class AsyncClient(Client):
    _renewal: Optional[asyncio.Future] = None

    @classmethod
    def from_sync_client(cls, sync: Client) -> "AsyncClient":
        async_client = cls(
            token=sync.token, base_url=sync.base_url, raise_errors=sync.raise_errors, timeout=sync.timeout
        )
        async_client.auth_type = sync.auth_type
        async_client.session = sync.session
        async_client._auth_file = sync._auth_file
        return async_client

    async def _send(self, method: str, *args, **kwargs) -> aiohttp.ClientResponse:
        timeout = kwargs.get("timeout", self.timeout)
        if not isinstance(timeout, aiohttp.ClientTimeout):
            # Same meaning as for the sync client: A limit for connecting and for each read, not for the whole request
            timeout = aiohttp.ClientTimeout(total=None, sock_connect=timeout, sock_read=timeout)
        kwargs["timeout"] = timeout
        # Use a short-lived HTTP session per request, just like the sync client does. This way, there is no
        # HTTP session that the caller would have to close or that is bound to one specific event loop.
        async with aiohttp.ClientSession() as http_session:
            resp = await http_session.request(method, *args, **kwargs)
            # Buffer the body so that it can still be read from the response once the connection is gone.
            # The response is intentionally not released explicitly, as it would refuse to return the body then.
            await resp.read()
            return resp

    @staticmethod
    async def _raise_for_status(resp: aiohttp.ClientResponse):
        if not resp.ok:
            raise ClientResponseError(
                resp.request_info,
                resp.history,
                status=resp.status,
                message=_error_message(resp.status, resp.url, await resp.text()),
                headers=resp.headers,
            )

    async def renew_session(self):
        # Requests that run at the same time share one handshake instead of each of them doing their own
        renewal = self._renewal
        if renewal is None or renewal.done() or renewal.get_loop() is not asyncio.get_running_loop():
            renewal = self._renewal = asyncio.ensure_future(self._handshake())
        # Shielded, so that one cancelled request does not cancel the handshake for all the others
        await asyncio.shield(renewal)

    async def _handshake(self):
        resp = await self._send("post", f"{self.base_url}/handshake", json=self._handshake_data())
        parsed = await resp.json(content_type=None)
        session_token = parsed.get("sessionToken", None)
        if not session_token:
            raise AuthFailedException(json.dumps(parsed))
        # Only start to use the new session once it is clear that the daemon is supported
        headers = {"Authorization": f"Bearer {session_token}"}
        version_response = await self._send("get", f"{self.base_url}/daemon/version", headers=headers)
        await self._raise_for_status(version_response)
        self._check_version(await version_response.json(content_type=None))
        self.session = session_token

    async def _request(self, method: str, *args, **kwargs) -> aiohttp.ClientResponse:
        if not self.session:
            await self.renew_session()
        rewind = _body_rewinder(kwargs.get("data"))
        headers = kwargs.setdefault("headers", {})
        session = self.session
        headers["Authorization"] = f"Bearer {session}"
        resp = await self._send(method, *args, **kwargs)
        if resp.status in (401, 403):
            # The daemon forgets all sessions when it restarts, so our session might just be outdated.
            # Another request might have renewed it already in the meantime though.
            if self.session in (None, session):
                await self.renew_session()
            # A request that fails the auth check is not processed, so it is safe to send it again,
            # as long as its body can be sent a second time
            if rewind():
                headers["Authorization"] = f"Bearer {self.session}"
                resp = await self._send(method, *args, **kwargs)
        if self.raise_errors:
            await self._raise_for_status(resp)
        return resp

    async def _post(self, *args, **kwargs) -> aiohttp.ClientResponse:
        return await self._request("post", *args, **kwargs)

    async def post(self, *args, **kwargs) -> bytes:
        resp = await self._post(*args, **kwargs)
        return await resp.read()

    async def _get(self, *args, **kwargs) -> aiohttp.ClientResponse:
        return await self._request("get", *args, **kwargs)

    async def get(self, *args, **kwargs) -> bytes:
        resp = await self._get(*args, **kwargs)
        return await resp.read()

    async def _call(self, call: ApiCall):
        """
        Performs a call to an API endpoint and returns its result.
        Returns None if the call failed and errors are not raised.
        """
        resp = await self._request(call.method, f"{self.base_url}{call.path}", **call.request_args())
        return call.result(await resp.read()) if resp.ok else None

    async def store_query(self, categories: str = "**", stores: str = "**", types: str = "*") -> List[str]:
        return await self._call(_api.store_query(categories, stores, types))

    async def store_info(self, uuids: Union[str, List[str]]) -> List[dict]:
        return await self._call(_api.store_info(uuids))

    async def store_add(self, name: str, conn_data: dict, validate: bool = False, category: str = None) -> str:
        return await self._call(_api.store_add(name, conn_data, validate, category))

    async def category_add(self, name: str, parent: str) -> str:
        return await self._call(_api.category_add(name, parent))

    async def category_query(self, category_filter: str = "**") -> List[str]:
        return await self._call(_api.category_query(category_filter))

    async def category_info(self, uuids: Union[str, List[str]]) -> List[dict]:
        return await self._call(_api.category_info(uuids))

    async def category_remove(self, uuids: Union[str, List[str]], remove_children_categories: bool, remove_contents: bool):
        await self._call(_api.category_remove(uuids, remove_children_categories, remove_contents))

    async def store_remove(self, uuids: Union[str, List[str]]):
        await self._call(_api.store_remove(uuids))

    async def store_refresh(self, store: str):
        await self._call(_api.store_refresh(store))

    async def get_stores(self, categories: str = "**", stores: str = "**", types: str = "*") -> List[dict]:
        """Convenience method to chain store/query with store/info"""
        uuids = await self.store_query(categories, stores, types)
        if uuids is None:
            return None
        return (await self.store_info(uuids)) if uuids else []

    async def daemon_version(self) -> dict:
        return await self._call(_api.daemon_version())

    async def shell_start(self, conn_uuid: str) -> dict:
        return await self._call(_api.shell_start(conn_uuid))

    async def shell_stop(self, conn_uuid: str):
        await self._call(_api.shell_stop(conn_uuid))

    async def shell_exec(self, conn_uuid: str, command: str) -> dict:
        return await self._call(_api.shell_exec(conn_uuid, command))

    async def fs_blob(self, blob_data: Union[bytes, str, BinaryIO]) -> str:
        if not isinstance(blob_data, (bytes, bytearray, str)):
            # Read a file upfront. The HTTP client would close it otherwise, and it could not be sent a second time
            blob_data = await asyncio.get_running_loop().run_in_executor(None, blob_data.read)
        return await self._call(_api.fs_blob(blob_data))

    async def fs_write(self, store: str, blob: str, path: str):
        await self._call(_api.fs_write(store, blob, path))

    async def fs_script(self, store: str, blob: str) -> str:
        return await self._call(_api.fs_script(store, blob))

    async def _fs_read(self, store: str, path: str) -> aiohttp.ClientResponse:
        # Internal version of the function that returns the raw response object
        # Unlike the sync version, the body of the response is already fully read into memory at this point
        call = _api.fs_read(store, path)
        return await self._post(f"{self.base_url}{call.path}", **call.request_args())

    async def fs_read(self, store: str, path: str) -> bytes:
        resp = await self._fs_read(store, path)
        return (await resp.read()) if resp.ok else None

    async def action(self, action_data: dict, confirm: bool):
        await self._call(_api.action(action_data, confirm))

    async def secret_encrypt_default(self, secret: str):
        return await self._call(_api.secret_encrypt(secret))

    async def secret_encrypt(self, secret: str, principals: List[str]):
        return await self._call(_api.secret_encrypt(secret, principals))

    async def secret_decrypt(self, encrypted: dict):
        return await self._call(_api.secret_decrypt(encrypted))
