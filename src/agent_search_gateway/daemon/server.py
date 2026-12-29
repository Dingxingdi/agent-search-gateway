"""Foreground Unix-socket daemon and graceful shutdown lifecycle."""

import asyncio
import fcntl
import logging
import os
import socket
import stat
import sys
import time
import traceback
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from typing import Protocol

from ..concurrency import join_cleanup
from ..config.connections import ResolvedCredential
from ..config.diagnostics import Validation
from ..config.loader import load_toml
from ..config.resolve import DependencyTargets, resolve_config
from ..contracts.inventory import PublicInventory, encode_inventory
from ..contracts.requests import (
    Request,
    SearchRequest,
    ShutdownRequest,
    StatusRequest,
    URLFetchRequest,
)
from ..contracts.results import ErrorResponse, Response, SuccessResponse
from ..errors import ConfigFailure, ErrorCode, GatewayError
from ..observability import DebugLoggingSession, elapsed_ms, log_event
from ..observability.request_ids import (
    RequestIdFactory,
    RequestIdRegistry,
    bind_request_id,
    generate_request_id,
)
from ..providers.native.registry import builtin_definitions
from ..runtime.assembly import Runtime
from ..runtime.preflight import prepare_local, startup_cwd
from ..runtime.privacy import OptionPrivacy
from ..storage.paths import RuntimePaths
from .protocol import NDJSONDecoder, encode_daemon_response
from .socket_probe import SocketState, probe_unix_socket

_SHUTDOWN_GRACE_SECONDS = 10.0
_RESPONSE_DRAIN_SECONDS = 1.0
_SOCKET_PROBE_TIMEOUT_SECONDS = 2.0


class _SearchOrchestratorLike(Protocol):
    async def search(self, request: SearchRequest, *, request_id: str) -> str: ...


class _FetchOrchestratorLike(Protocol):
    async def url_fetch(self, request: URLFetchRequest) -> str: ...


class RuntimeLike(Protocol):
    @property
    def public_providers(self) -> PublicInventory: ...

    @property
    def option_privacy(self) -> OptionPrivacy: ...

    @property
    def search_orchestrator(self) -> _SearchOrchestratorLike: ...

    @property
    def fetch_orchestrator(self) -> _FetchOrchestratorLike: ...

    async def aclose(self) -> None: ...


RuntimeFactory = Callable[[], RuntimeLike]
ShutdownWaiter = Callable[[tuple[asyncio.Task[object], ...], float], Awaitable[None]]
MonotonicClock = Callable[[], float]


async def _default_shutdown_waiter(
    tasks: tuple[asyncio.Task[object], ...],
    timeout: float,
) -> None:
    if not tasks:
        return
    _, pending = await asyncio.wait(tasks, timeout=timeout)
    if pending:
        raise TimeoutError


class ForegroundDaemon:
    def __init__(
        self,
        paths: RuntimePaths,
        *,
        runtime_factory: RuntimeFactory | None = None,
        environ: Mapping[str, str] | None = None,
        logger: logging.Logger | None = None,
        shutdown_waiter: ShutdownWaiter = _default_shutdown_waiter,
        request_id_factory: RequestIdFactory = generate_request_id,
        debug: bool = False,
        logging_session: DebugLoggingSession | None = None,
        monotonic: MonotonicClock = time.monotonic,
    ) -> None:
        self.paths = paths
        self.ready = asyncio.Event()
        self.stopped = asyncio.Event()
        self._logger = logger or logging.getLogger(__name__)
        self._environ = dict(os.environ if environ is None else environ)
        self._runtime_factory = runtime_factory
        self._shutdown_waiter = shutdown_waiter
        self._request_ids = RequestIdRegistry(paths.results_dir, factory=request_id_factory)
        self._debug = debug
        self._logging_session = logging_session
        self._monotonic = monotonic
        self._session_started = False
        self._session_stopped = False
        self._runtime: RuntimeLike | None = None
        self._server: asyncio.AbstractServer | None = None
        self._socket_identity: tuple[int, int] | None = None
        self._state_lock = asyncio.Lock()
        self._shutting_down = False
        self._shutdown_task: asyncio.Task[None] | None = None
        self._shutdown_response_ready = asyncio.Event()
        self._active_workflows: set[asyncio.Task[object]] = set()
        self._connections: dict[asyncio.Task[object], asyncio.StreamWriter] = {}
        self._idle_writers: set[asyncio.StreamWriter] = set()

    @property
    def shutting_down(self) -> bool:
        return self._shutting_down

    @contextmanager
    def _socket_startup_lock(self) -> Iterator[None]:
        """Serialize ASG probes and binds, including the gap from bind to listen.

        This advisory lock only coordinates participating starters. Socket cleanup
        still checks ownership in case another process has replaced the path.
        """
        path = self.paths.socket_file
        lock = path.with_name(f".{path.name}.lock")
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(lock, flags, 0o600)
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_nlink != 1
                or info.st_size != 0
                or stat.S_IMODE(info.st_mode) != 0o600
            ):
                raise OSError("Unsafe daemon socket lock")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # A previous holder could have removed its file between open and flock.
            if not os.path.samestat(info, lock.lstat()):
                raise OSError("Daemon socket lock changed during startup")
            try:
                yield
            finally:
                try:
                    if os.path.samestat(info, lock.lstat()):
                        lock.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    log_event(self._logger, logging.ERROR, "daemon_socket_lock_unlink_failed")
        finally:
            try:
                os.close(fd)
            except OSError:
                log_event(self._logger, logging.ERROR, "daemon_socket_lock_close_failed")

    async def _initialize(self) -> None:
        """Only return once the complete runtime owns a listening socket."""
        try:
            for directory in (self.paths.socket_file.parent, self.paths.results_dir):
                message = f"Failed to prepare daemon directory: {directory}"
                directory.mkdir(parents=True, exist_ok=True)
            message = f"Unable to inspect daemon socket: {self.paths.socket_file}"
            with self._socket_startup_lock():
                await self._prepare_socket_path()
            message = "Failed to initialize daemon runtime"
            self._runtime = await self._create_runtime()
            message = f"Failed to bind daemon socket: {self.paths.socket_file}"
            try:
                with self._socket_startup_lock():
                    self._server = await self._bind_socket()
            except BaseException:
                with suppress(asyncio.CancelledError):
                    await join_cleanup(
                        asyncio.create_task(self._close_runtime_after_startup_failure())
                    )
                raise
            return
        except ConfigFailure as exc:
            failure = ConfigFailure(exc.code, exc.message, reason=exc.reason)
        except Exception:
            failure = ConfigFailure(ErrorCode.CONFIG_ERROR, message)
        # Leave the handler so neither a cause nor an implicit context can expose details.
        raise failure

    async def start(self) -> None:
        try:
            await self._initialize()
            if self._debug:
                log_event(
                    self._logger,
                    logging.INFO,
                    "session_started",
                    pid=os.getpid(),
                    debug=True,
                )
                self._session_started = True
            self.ready.set()
            await self.stopped.wait()
        except (asyncio.CancelledError, KeyboardInterrupt):
            await self.stop_for_test()
            raise

    async def _bind_socket(self) -> asyncio.AbstractServer:
        # Passing a path to asyncio can unlink a different listener created after the probe.
        # Bind without replacement and retain responsibility for path cleanup.
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            path = self.paths.socket_file
            listener.bind(os.fspath(path))
            info = path.lstat()
            if not stat.S_ISSOCK(info.st_mode):
                raise OSError("Daemon socket changed during startup")
            self._socket_identity = (info.st_dev, info.st_ino)
            if sys.version_info >= (3, 13):
                return await asyncio.start_unix_server(
                    self._handle_connection, sock=listener, cleanup_socket=False
                )
            return await asyncio.start_unix_server(self._handle_connection, sock=listener)
        except BaseException:
            try:
                listener.close()
            except Exception:
                log_event(self._logger, logging.ERROR, "daemon_socket_close_failed")
            self._unlink_owned_socket()
            raise

    async def _prepare_socket_path(self) -> None:
        path = self.paths.socket_file
        probe = await probe_unix_socket(
            path,
            timeout_seconds=_SOCKET_PROBE_TIMEOUT_SECONDS,
            connector=asyncio.open_unix_connection,
        )
        if probe.state is SocketState.MISSING:
            return
        if probe.state is SocketState.LIVE:
            raise ConfigFailure(
                ErrorCode.CONFIG_ERROR,
                f"Daemon is already running at: {path}",
            )
        if probe.state is SocketState.TIMEOUT:
            raise ConfigFailure(
                ErrorCode.CONFIG_ERROR,
                f"Daemon socket did not respond in time: {path}",
            )
        if probe.state is SocketState.NOT_SOCKET:
            raise ConfigFailure(
                ErrorCode.CONFIG_ERROR,
                f"Daemon socket path is not a Unix socket: {path}",
            )
        if probe.state is SocketState.OS_ERROR:
            raise ConfigFailure(
                ErrorCode.CONFIG_ERROR,
                f"Unable to inspect daemon socket: {path}",
            )

        identity = probe.identity
        if probe.state is not SocketState.REFUSED or identity is None:
            raise RuntimeError("unexpected daemon socket probe state")
        try:
            current = path.lstat()
        except FileNotFoundError:
            return
        except OSError:
            raise ConfigFailure(
                ErrorCode.CONFIG_ERROR, f"Unable to inspect daemon socket: {path}"
            ) from None
        if not stat.S_ISSOCK(current.st_mode) or (current.st_dev, current.st_ino) != identity:
            raise ConfigFailure(
                ErrorCode.CONFIG_ERROR,
                f"Daemon socket changed during startup: {path}",
            )
        try:
            path.unlink()
        except FileNotFoundError:
            return
        except OSError:
            raise ConfigFailure(
                ErrorCode.CONFIG_ERROR,
                f"Failed to remove stale daemon socket: {path}",
            ) from None

    async def _create_runtime(self) -> RuntimeLike:
        if self._runtime_factory is not None:
            return self._runtime_factory()
        data = load_toml(self.paths.config_file)
        config = resolve_config(data, builtin_definitions(), self._environ)
        if self._logging_session is not None:
            self._logging_session.add_secrets(
                secret
                for provider in config.providers
                if provider.active and provider.kind != "agent"
                for credential in provider.credentials
                if isinstance(credential, ResolvedCredential)
                for secret in (credential.api_key, credential.contact_email)
                if secret is not None
            )
        prepared = await prepare_local(
            DependencyTargets.from_config(config),
            self._environ,
            startup_cwd(),
            Validation("first"),
        )
        return await Runtime.build(config, self.paths, prepared=prepared)

    async def _close_runtime_after_startup_failure(self) -> None:
        runtime = self._runtime
        self._runtime = None
        if runtime is None:
            return
        try:
            await runtime.aclose()
        except (asyncio.CancelledError, Exception):
            log_event(self._logger, logging.ERROR, "daemon_runtime_close_failed")

    async def _handle_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        decoder = NDJSONDecoder()
        current = asyncio.current_task()
        assert current is not None
        self._connections[current] = writer
        try:
            while not self._shutdown_response_ready.is_set():
                self._idle_writers.add(writer)
                data = await reader.read(4096)
                self._idle_writers.discard(writer)
                if not data:
                    break
                for decoded in decoder.feed(data):
                    if isinstance(decoded, ErrorResponse):
                        response: Response = decoded
                    else:
                        # Drain one request at shutdown, even if its socket stays open.
                        try:
                            response = await asyncio.create_task(self._dispatch(decoded))
                        except Exception:
                            # Reservation or snapshot failures precede workflow privacy checks.
                            log_event(
                                self._logger,
                                logging.ERROR,
                                "daemon_dispatch_failed",
                                exc_info=False,
                            )
                            response = ErrorResponse(
                                ErrorCode.PROTOCOL_ERROR, "Internal daemon error"
                            )
                    writer.write(
                        encode_daemon_response(response, status=isinstance(decoded, StatusRequest))
                    )
                    await writer.drain()
        except (ConnectionError, BrokenPipeError):
            return
        finally:
            self._idle_writers.discard(writer)
            writer.close()
            try:
                with suppress(ConnectionError, BrokenPipeError):
                    await writer.wait_closed()
            finally:
                self._connections.pop(current)

    async def _dispatch(self, request: Request) -> Response:
        if isinstance(request, ShutdownRequest):
            await self._begin_shutdown()
            await self._shutdown_response_ready.wait()
            return SuccessResponse("Daemon stopped.")
        if isinstance(request, StatusRequest):
            async with self._state_lock:
                if self._shutting_down:
                    return ErrorResponse(ErrorCode.DAEMON_SHUTTING_DOWN, "Daemon is shutting down")
                providers = self._require_runtime().public_providers
            return SuccessResponse(encode_inventory(providers))
        if not isinstance(request, (SearchRequest, URLFetchRequest)):
            return ErrorResponse(ErrorCode.BAD_REQUEST, "Unknown request type")

        is_search = isinstance(request, SearchRequest)
        with (
            self._request_ids.reserve(may_write_search_result=is_search) as request_id,
            bind_request_id(request_id),
        ):
            return await self._dispatch_business(request, request_id=request_id)

    async def _dispatch_business(
        self,
        request: SearchRequest | URLFetchRequest,
        *,
        request_id: str,
    ) -> Response:
        command = "search" if isinstance(request, SearchRequest) else "fetch"
        started = self._monotonic()
        log_event(self._logger, logging.DEBUG, "workflow_started", command=command)
        current = asyncio.current_task()
        if current is None:
            return self._internal_workflow_failure(command, started, RuntimeError("missing task"))

        async with self._state_lock:
            if self._shutting_down:
                log_event(
                    self._logger,
                    logging.DEBUG,
                    "workflow_rejected",
                    command=command,
                    elapsed_ms=elapsed_ms(self._monotonic, started),
                    error_code=ErrorCode.DAEMON_SHUTTING_DOWN.value,
                )
                return ErrorResponse(
                    ErrorCode.DAEMON_SHUTTING_DOWN,
                    "Daemon is shutting down",
                )
            self._active_workflows.add(current)

        private = True
        try:
            runtime = self._require_runtime()
            private = runtime.option_privacy.is_private(request)
            if isinstance(request, SearchRequest):
                text = await runtime.search_orchestrator.search(request, request_id=request_id)
            else:
                text = await runtime.fetch_orchestrator.url_fetch(request)
        except asyncio.CancelledError:
            log_event(
                self._logger,
                logging.DEBUG,
                "workflow_cancelled",
                command=command,
                elapsed_ms=elapsed_ms(self._monotonic, started),
            )
            raise
        except GatewayError as exc:
            log_event(
                self._logger,
                logging.DEBUG,
                "workflow_failed",
                command=command,
                elapsed_ms=elapsed_ms(self._monotonic, started),
                error_code=exc.code.value,
                error_type="GatewayError" if private else type(exc).__name__,
            )
            return ErrorResponse(exc.code, exc.message)
        except Exception as exc:
            return self._internal_workflow_failure(command, started, exc, private=private)
        else:
            log_event(
                self._logger,
                logging.DEBUG,
                "workflow_completed",
                command=command,
                elapsed_ms=elapsed_ms(self._monotonic, started),
            )
            return SuccessResponse(text)
        finally:
            async with self._state_lock:
                self._active_workflows.discard(current)

    def _internal_workflow_failure(
        self,
        command: str,
        started: float,
        exc: Exception,
        *,
        private: bool = False,
    ) -> ErrorResponse:
        error_type = "Exception"
        if not private and type(exc).__module__ == "builtins":
            error_type = type(exc).__name__
        if self._debug:
            # Never format an arbitrary exception, source line or chained cause.
            details = {}
            if not private:
                details["traceback"] = " -> ".join(
                    f"{frame.f_code.co_name}:{line}"
                    for frame, line in traceback.walk_tb(exc.__traceback__)
                )
            log_event(
                self._logger,
                logging.ERROR,
                "workflow_failed",
                command=command,
                elapsed_ms=elapsed_ms(self._monotonic, started),
                error_type=error_type,
                exc_info=False,
                **details,
            )
        else:
            self._logger.error(
                "unexpected daemon workflow failure type=%s",
                error_type,
            )
        return ErrorResponse(ErrorCode.PROTOCOL_ERROR, "Internal daemon error")

    def _require_runtime(self) -> RuntimeLike:
        if self._runtime is None:
            raise RuntimeError("daemon runtime is not initialized")
        return self._runtime

    async def _begin_shutdown(self) -> asyncio.Task[None]:
        async with self._state_lock:
            if self._shutdown_task is None:
                self._shutting_down = True
                self._shutdown_task = asyncio.create_task(self._shutdown_coordinator())
            return self._shutdown_task

    async def _shutdown_coordinator(self) -> None:
        server: asyncio.AbstractServer | None = None
        try:
            async with self._state_lock:
                active = tuple(self._active_workflows)
            try:
                await self._shutdown_waiter(active, _SHUTDOWN_GRACE_SECONDS)
            except TimeoutError:
                for task in active:
                    if not task.done():
                        task.cancel()
                if active:
                    await asyncio.gather(*active, return_exceptions=True)
            server = await self._cleanup_before_response()
            self._shutdown_response_ready.set()
            await self._close_connections()
            if server is not None:
                try:
                    await server.wait_closed()
                except Exception:
                    self._logger.error("daemon socket server close failed")
        finally:
            self._shutdown_response_ready.set()
            self.stopped.set()

    async def _close_connections(self) -> None:
        # No more requests can arrive once the listener closes. Wake idle readers
        # immediately, but let in-flight replies (including shutdown) flush first.
        for writer in self._idle_writers:
            writer.close()
        if not self._connections:
            return
        _, pending = await asyncio.wait(self._connections, timeout=_RESPONSE_DRAIN_SECONDS)
        for task in pending:
            # close() alone can hang forever when the peer stops reading.
            self._connections[task].transport.abort()
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def _cleanup_before_response(self) -> asyncio.AbstractServer | None:
        self._emit_session_stopped()
        runtime = self._runtime
        self._runtime = None
        if runtime is not None:
            try:
                await runtime.aclose()
            except Exception:
                self._logger.error("daemon runtime close failed")

        server = self._server
        self._server = None
        # Keep the socket live until unlinked so another startup cannot see it as stale.
        try:
            self._unlink_owned_socket()
        finally:
            if server is not None:
                try:
                    server.close()
                except Exception:
                    self._logger.error("daemon socket server close failed")
        return server

    def _emit_session_stopped(self) -> None:
        if not self._session_started or self._session_stopped:
            return
        self._session_stopped = True
        log_event(
            self._logger,
            logging.INFO,
            "session_stopped",
            pid=os.getpid(),
            debug=self._debug,
        )

    def _unlink_owned_socket(self) -> None:
        identity = self._socket_identity
        self._socket_identity = None
        if identity is None:
            return
        path = self.paths.socket_file
        try:
            info = path.lstat()
            if stat.S_ISSOCK(info.st_mode) and (info.st_dev, info.st_ino) == identity:
                path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            log_event(self._logger, logging.ERROR, "daemon_socket_unlink_failed")

    async def stop_for_test(self) -> None:
        task = await self._begin_shutdown()
        await join_cleanup(task)
