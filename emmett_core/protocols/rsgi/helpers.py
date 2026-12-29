import asyncio
from collections.abc import AsyncGenerator

from ...http.response import HTTPBytesResponse, HTTPResponse
from ...http.wrappers.request import RequestBodyError
from ...http.wrappers.response import ResponseStream as _ResponseStream


WS_CLOSE_NORMAL = 1000
WS_CLOSE_ERROR = 1011


class BodyWrapper:
    __slots__ = ["proto", "timeout"]

    def __init__(self, proto, timeout):
        self.proto = proto
        self.timeout = timeout

    def __await__(self):
        if self.timeout:
            return self._await_with_timeout().__await__()
        return self._await().__await__()

    async def _await(self):
        try:
            return await self.proto.read()
        except RuntimeError:
            raise RequestBodyError

    async def _await_with_timeout(self):
        try:
            rv = await asyncio.wait_for(self.proto.read(), timeout=self.timeout)
        except TimeoutError:
            raise HTTPBytesResponse(408, b"Request timeout")
        except RuntimeError:
            raise RequestBodyError
        return rv

    async def __aiter__(self) -> AsyncGenerator[bytes, None]:
        try:
            async for chunk in self.proto.reader():
                yield chunk
        except RuntimeError:
            raise RequestBodyError


class ResponseStream(_ResponseStream):
    __slots__ = ["_exc"]

    def __call__(self):
        self._exc = None
        ctl_event = asyncio.Event()
        task_stream = asyncio.create_task(self._handle_stream(ctl_event))
        task_transport = asyncio.create_task(self._handle_conn(self._proto, task_stream, ctl_event))
        return self._control_flow(ctl_event, task_transport)

    async def _handle_stream_iter(self, transport):
        try:
            async for item in self._target:
                await self.send(transport, self._item_wrapper(item))
        except Exception as exc:
            transport.abort()
            exc.__traceback__ = None

    async def _handle_stream(self, ctl_event):
        try:
            for method in self.response._flow_stream:
                method()
            transport = self._proto.writer(self.response.status, list(HTTPResponse.rsgi_headers(self)))
            await self._handle_stream_iter(transport)
        except Exception as exc:
            self._exc = exc
        finally:
            ctl_event.set()

    async def _handle_conn(self, protocol, stream_task, ctl_event):
        if ctl_event.is_set():
            return
        await protocol.watch()
        if ctl_event.is_set():
            return
        stream_task.cancel()
        ctl_event.set()

    async def _control_flow(self, event, transport_task):
        await event.wait()
        transport_task.cancel()
        if self._exc is not None:
            raise self._exc
        return noop_response

    def send(self, transport, data):
        if isinstance(data, str):
            return transport.write_str(data)
        return transport.write_bytes(data)


class NoopResponse:
    def rsgi(self, scope, protocol):
        return


class WSTransport:
    __slots__ = ["protocol", "reader", "writer", "accepted", "interrupted", "input", "status", "close_code", "noop"]

    def __init__(self, protocol) -> None:
        self.protocol = protocol
        self.reader = None
        self.writer = None
        self.accepted = asyncio.Event()
        self.input = asyncio.Queue()
        self.interrupted = False
        self.status = 200
        self.close_code = WS_CLOSE_NORMAL
        self.noop = asyncio.Event()

    async def init(self):
        self.reader, self.writer = await self.protocol.accept()
        self.accepted.set()

    @property
    def receive(self):
        return self.input.get


noop_response = NoopResponse()
