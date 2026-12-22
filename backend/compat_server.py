# -*- coding: utf-8 -*-
"""Extra listeners that serve legacy service APIs from inside the backend.

Older standalone services (the VSCC AI FAQ BGE API on port 80, the
web-PaddleOCR CLIP service on port 8081) are replaced by small FastAPI apps
that run on their old ports in the backend's own event loop. They share the
backend's models, request queues and idle manager, so callers keep their URLs
while only one process holds the weights.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
from typing import Callable, Iterable, Optional

import uvicorn
from fastapi import FastAPI

from backend.model_lifecycle import model_idle_manager

logger = logging.getLogger(__name__)

BIND_RETRY_SECONDS = 30.0


def read_port(env_name: str) -> Optional[int]:
    """Port from an environment variable, or None when unset or invalid."""
    raw = os.getenv(env_name, "").strip()
    if not raw:
        return None
    try:
        port = int(raw)
    except ValueError:
        logger.warning("%s=%r 不是整數，不啟動相容 API", env_name, raw)
        return None
    if not 1 <= port <= 65535:
        logger.warning("%s=%s 超出 1–65535，不啟動相容 API", env_name, port)
        return None
    return port


def read_host(env_name: str) -> str:
    return os.getenv(env_name, "").strip() or "0.0.0.0"


class _EmbeddedServer(uvicorn.Server):
    """uvicorn server that leaves signal handling to the main backend server."""

    @contextlib.contextmanager
    def capture_signals(self):
        yield


def _bind(host: str, port: int) -> socket.socket:
    # 不設 SO_REUSEADDR：在 Windows 上它允許兩個程序同時綁同一個埠
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind((host, port))
        sock.listen(2048)
    except OSError:
        sock.close()
        raise
    sock.setblocking(False)
    return sock


class CompatService:
    """Serve ``app_factory()`` on the port named by ``port_env`` while the backend runs.

    If the port is taken (for example the old standalone service is still
    running) it retries every ``retry_seconds``. ``keep_alive`` names idle-manager
    resources that stay loaded while the service is enabled.
    """

    def __init__(
        self,
        name: str,
        app_factory: Callable[[], FastAPI],
        port_env: str,
        host_env: str,
        keep_alive: Iterable[str] = (),
        retry_seconds: float = BIND_RETRY_SECONDS,
    ):
        self.name = name
        self.app_factory = app_factory
        self.port_env = port_env
        self.host_env = host_env
        self.keep_alive = tuple(keep_alive)
        self.retry_seconds = retry_seconds
        self.port: Optional[int] = None
        self.host = "0.0.0.0"
        self.listening = False
        self._server: Optional[_EmbeddedServer] = None
        self._task: Optional[asyncio.Task] = None
        self._stopping = False

    @property
    def enabled(self) -> bool:
        return self.port is not None

    def start(self, port: Optional[int] = None, host: Optional[str] = None) -> bool:
        """Start serving in the background; returns False when no port is configured."""
        self.port = port if port is not None else read_port(self.port_env)
        if self.port is None:
            return False
        self.host = host or read_host(self.host_env)
        for resource in self.keep_alive:
            model_idle_manager.set_keep_alive(resource, True)
        self._stopping = False
        self._task = asyncio.get_running_loop().create_task(self._run())
        return True

    async def _run(self) -> None:
        warned = False
        while not self._stopping:
            try:
                sock = _bind(self.host, self.port)
            except OSError as exc:
                if not warned:
                    logger.warning(
                        "%s 無法使用 %s:%s（%s）；可能舊服務仍在執行，每 %d 秒重試",
                        self.name, self.host, self.port, exc, int(self.retry_seconds),
                    )
                    warned = True
                await asyncio.sleep(self.retry_seconds)
                continue

            config = uvicorn.Config(
                self.app_factory(), lifespan="off", log_level="warning", access_log=False,
            )
            self._server = _EmbeddedServer(config)
            self.listening = True
            logger.info("%s 已在 %s:%s 提供服務", self.name, self.host, self.port)
            try:
                await self._server.serve(sockets=[sock])
            except (Exception, SystemExit):
                logger.exception("%s 意外停止", self.name)
            finally:
                self.listening = False
                sock.close()
            if not self._stopping:
                await asyncio.sleep(self.retry_seconds)

    async def stop(self) -> None:
        self._stopping = True
        if self._server is not None:
            self._server.should_exit = True
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=10)
            except asyncio.TimeoutError:
                self._task.cancel()
            except asyncio.CancelledError:
                pass
        self._task = None
        self._server = None
        if self.port is not None:
            for resource in self.keep_alive:
                with contextlib.suppress(KeyError):
                    model_idle_manager.set_keep_alive(resource, False)

    def status(self) -> dict:
        return {"enabled": self.enabled, "port": self.port, "listening": self.listening}
