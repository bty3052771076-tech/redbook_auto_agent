"""Bounded, independent queues for model work.

LLM and image work use separate pools. Image generation remains capped at
two and publishing is handled by the caller's serial upload loop.
"""

from __future__ import annotations

from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from contextlib import nullcontext
from threading import BoundedSemaphore, Event, Lock
from typing import Callable, Generic, TypeVar
from src.agent.capabilities.dispatcher import contextual_callback
from .resources import memory_slot


T = TypeVar("T")


class ModelWorkStopped(CancelledError):
    """The batch stopped before this model callable was admitted."""


def _normalize_provider(value: object) -> str:
    return str(value or "").strip().lower().replace("-", "_")


def _cap_workers(value: int, *, maximum: int) -> int:
    return max(1, min(maximum, int(value)))


def infer_llm_provider(configs: object) -> str | None:
    """Return a provider only when every configured LLM is that provider."""
    try:
        providers = {
            _normalize_provider(getattr(config, "provider", ""))
            for config in configs  # type: ignore[union-attr]
            if _normalize_provider(getattr(config, "provider", ""))
        }
    except TypeError:
        return None
    return next(iter(providers)) if len(providers) == 1 else None


class ModelWorkQueues:
    """Own one bounded executor for LLM work and one for image work."""

    def __init__(
        self,
        *,
        llm_workers: int = 2,
        image_workers: int = 2,
        llm_provider: str | None = None,
        capacity=None,
        managed_writer: dict | None = None,
    ) -> None:
        self.llm_provider = _normalize_provider(llm_provider)
        self.capacity = capacity
        llm_maximum = 5 if self.llm_provider == "minimax" else 2
        # One candidate per process. Only the frozen, single local subscription
        # can use a third shared lease; mixed/fallback routes stay conservative.
        snapshot = managed_writer or {}
        luna = (snapshot.get("adapter") == "ccswitch_responses" and snapshot.get("namespace") == "agent"
                and snapshot.get("role") == "writer" and snapshot.get("upstream_model_id") == "gpt-6-luna"
                and snapshot.get("network") == "local" and snapshot.get("billing") == "subscription"
                and snapshot.get("auth_mode") == "none" and not snapshot.get("credential_ref")
                and not snapshot.get("fallbacks"))
        self.text_capacity = 3 if luna else llm_maximum
        self.llm_workers = _cap_workers(llm_workers, maximum=llm_maximum)
        self.image_workers = _cap_workers(image_workers, maximum=2)
        self.stop_event = Event()
        self._admission_lock = Lock()
        self.llm = ThreadPoolExecutor(max_workers=self.llm_workers, thread_name_prefix="redbook-llm")
        self.image = ThreadPoolExecutor(max_workers=self.image_workers, thread_name_prefix="redbook-image")
        self._pending = {self.llm: BoundedSemaphore(self.llm_workers * 2),
                         self.image: BoundedSemaphore(self.image_workers * 2)}

    @property
    def stopped(self) -> bool:
        return self.stop_event.is_set()

    def request_stop(self) -> None:
        with self._admission_lock:
            self.stop_event.set()

    def _invoke(self, fn: Callable[..., T], args: tuple, kwargs: dict, modality: str = "text") -> T:
        # Admission and stop are ordered; never hold this lock during IO.
        with self._admission_lock:
            if self.stopped:
                raise ModelWorkStopped("model work stopped before invocation")
        # Adapter fallback lists can reach the same account through different
        # aliases. Until every dispatch has explicit account identity, all text
        # invocations share the conservative group, including mixed providers.
        group = "text:shared-unclassified" if modality == "text" else "image:unknown"
        limit = self.text_capacity if modality == "text" else 2
        slot = (self.capacity.slot(group,modality=modality,limit=limit,stop_event=self.stop_event)
                if self.capacity else nullcontext())
        with memory_slot(modality, limit=limit, stop_event=self.stop_event), slot:
            return fn(*args, **kwargs)

    def _submit(self, executor: ThreadPoolExecutor, fn: Callable[..., T], args: tuple, kwargs: dict) -> Future[T]:
        permit = self._pending[executor]
        while not permit.acquire(timeout=.2):
            if self.stopped:
                raise ModelWorkStopped("model work stopped before submission")
        try:
            with self._admission_lock:
                if self.stopped:
                    raise ModelWorkStopped("model work stopped before submission")
                future = executor.submit(contextual_callback(self._invoke), fn, args, kwargs,
                                         "image" if executor is self.image else "text")
        except BaseException:
            permit.release()
            raise
        future.add_done_callback(lambda _: permit.release())
        return future

    def submit_llm(self, fn: Callable[..., T], *args, **kwargs) -> Future[T]:
        return self._submit(self.llm, fn, args, kwargs)

    def submit_image(self, fn: Callable[..., T], *args, **kwargs) -> Future[T]:
        return self._submit(self.image, fn, args, kwargs)

    def close(self) -> None:
        if self.stopped:
            # Cancel both pending lanes before waiting on either running lane.
            self.llm.shutdown(wait=False, cancel_futures=True)
            self.image.shutdown(wait=False, cancel_futures=True)
        self.llm.shutdown(wait=True, cancel_futures=self.stopped)
        self.image.shutdown(wait=True, cancel_futures=self.stopped)

    def __enter__(self) -> "ModelWorkQueues":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if exc_type is not None:
            self.request_stop()
        self.close()
