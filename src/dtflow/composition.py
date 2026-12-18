"""Composition root: the one place that turns an explicit backend selection into a concrete adapter.

Services depend on the backend contract only. The CLI and a later Qt shell call this module; nothing falls back from one
backend to another, and credentials are read from the environment by providers, never passed on a command line.
"""

import hashlib
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from dtflow.backends.fake import FakeBackend
from dtflow.core.image_inputs import ImageInputSnapshot, PreparedImageInputs
from dtflow.core.image_operations import ImageOperationPermit
from dtflow.core.preview_gate import PreviewGate
from dtflow.core.models import (
    MAX_QUEUE_CONCURRENCY,
    Backend,
    Credential,
    CredentialProvider,
    TimeoutPolicy,
    ValidationError,
)
from dtflow.services.credentials import KEY, EnvironmentCredentials, resolve_credentials

if TYPE_CHECKING:  # the Draw Things provider library is slow to import, so it loads only when a backend needs it
    from dtflow.backends.drawthings.backend import DrawThingsEndpoint
    from dtflow.backends.drawthings.cloud_auth import CloudAuth
    from dtflow.backends.drawthings.tls import TlsPolicy

BACKENDS = ("fake", "local", "cloud")
SHARED_SECRET = "DRAWTHINGS_SHARED_SECRET"


class _NoSavedCredentials:
    """Used where no secure store exists; the environment is then the only cloud source."""

    async def get(self) -> Credential | None:
        return None


class _CloudCredentials:
    """Resolve at first use through the shared precedence rule; selection never changes after a failure."""

    def __init__(self, environ: Mapping[str, str], saved: CredentialProvider):
        self._environment = EnvironmentCredentials(environ)
        self._saved = saved

    async def get(self) -> Credential:
        return await resolve_credentials(self._environment, self._saved)


MAX_PINNED_CLIENTS = 4


class MissingCloudCredentialError(ValidationError):
    """No Draw Things cloud credential was configured for this owner."""


class OwnerCloudAuth:
    """Reuse short tokens, inventory and HTTP connections within the desktop runner or CLI dispatch lifetime."""

    def __init__(self):
        self._clients: dict[tuple[str, bytes, str | None], CloudAuth] = {}

    async def get(self, saved: CredentialProvider | None) -> "CloudAuth":
        from dtflow.backends.drawthings.cloud_auth import CloudAuth

        saved = saved or _NoSavedCredentials()
        if KEY not in os.environ and isinstance(saved, _NoSavedCredentials):
            raise MissingCloudCredentialError(f"The cloud backend requires {KEY} in the environment.")
        credential = await _CloudCredentials(os.environ, saved).get()
        key = (credential.source, hashlib.sha256(credential.secret.encode()).digest(), credential.alias)
        client = self._clients.get(key)
        if client is None:

            class PinnedCredential:
                async def get(self) -> Credential:
                    return credential

            client = CloudAuth(PinnedCredential())
            self._clients[key] = client
            # Keep the few most recent keys; an older key's idle connections are closed instead of lingering.
            while len(self._clients) > MAX_PINNED_CLIENTS:
                await self._clients.pop(next(iter(self._clients))).aclose()
        return client

    async def invalidate_inventory(self) -> None:
        """An explicit Connection check retires cached observations for future dispatches."""
        for client in tuple(self._clients.values()):
            async with client.inventory_lock:
                client.inventories.clear()

    async def aclose(self) -> None:
        import asyncio

        clients, self._clients = tuple(self._clients.values()), {}
        results = await asyncio.gather(*(client.aclose() for client in clients), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result


class _SharedSecret:
    def __init__(self, environ: Mapping[str, str]):
        self._environ = environ

    async def get(self) -> Credential | None:
        value = self._environ.get(SHARED_SECRET, "").strip()
        return Credential("environment", value) if value else None


@dataclass(frozen=True, slots=True)
class BackendSelection:
    name: str
    endpoint: str | None = None
    cloud_concurrency: int = 4
    scenario: str = "success"
    delay: float = 0.0  # fake only: simulated generation seconds
    previews: bool = False  # fake only: emit preview images while the simulated wait runs


def parse_endpoint(text: str) -> "DrawThingsEndpoint":
    from dtflow.backends.drawthings.backend import DrawThingsEndpoint

    host, separator, port = text.strip().rpartition(":")
    if not separator or not host or not port.isdigit():
        raise ValidationError("Endpoint must be HOST:PORT.")
    return DrawThingsEndpoint(host.strip("[]"), int(port))


def endpoint_label(selection: BackendSelection) -> str | None:
    """The credential-free identity a local backend reports for this selection, for cache matching."""
    if selection.name != "local" or not selection.endpoint:
        return None
    return parse_endpoint(selection.endpoint).label


def image_endpoint_label(selection: BackendSelection) -> str:
    """Exact generation endpoint identity for permit checks, without a client."""
    if selection.name == "local" and selection.endpoint:
        return parse_endpoint(selection.endpoint).label
    if selection.name == "cloud":
        from dtflow.backends.drawthings.cloud import DirectCloudBackend

        return DirectCloudBackend.default_endpoint().label
    raise ValidationError("Image generation requires an explicit real backend endpoint.")


def create_backend(
    selection: BackendSelection,
    *,
    timeouts: TimeoutPolicy | None = None,
    environ: Mapping[str, str] | None = None,
    tls: "TlsPolicy | None" = None,
    saved: CredentialProvider | None = None,
    image_permits: tuple[ImageOperationPermit, ...] = (),
    image_inputs_loader: Callable[[ImageInputSnapshot], PreparedImageInputs] | None = None,
    allow_image_probe: bool = False,
    preview_images: bool | PreviewGate = True,
    owner_auth: "CloudAuth | None" = None,
) -> Backend:
    """Build the explicitly selected backend; ``tls`` is the injection point for fixture trust only.

    ``saved`` is the secure saved-key provider (the Qt shell passes Credential Manager on Windows); the CLI passes none,
    so headless runs stay environment-only.
    """
    environ = os.environ if environ is None else environ
    if type(preview_images) is not bool and not isinstance(preview_images, PreviewGate):
        raise ValidationError("Preview image policy must be a boolean or a preview gate.")
    if selection.name in ("local", "cloud"):
        from dtflow.backends.drawthings.backend import DrawThingsBackend, DrawThingsEndpoint
        from dtflow.backends.drawthings.cloud import DirectCloudBackend
        from dtflow.backends.drawthings.cloud_auth import CloudAuth
    if selection.name == "fake":
        if image_permits or allow_image_probe:
            raise ValidationError("Fake generation does not establish image-operation acceptance.")
        return FakeBackend(
            scenario=selection.scenario,
            delay=selection.delay,
            simulate=selection.delay > 0,
            previews=selection.previews and preview_images is not False,
        )
    if selection.name == "local":
        if not selection.endpoint:
            raise ValidationError("The local backend requires --endpoint HOST:PORT.")
        endpoint = parse_endpoint(selection.endpoint)
        if tls is not None:
            endpoint = DrawThingsEndpoint(endpoint.host, endpoint.port, tls)
        return DrawThingsBackend(
            endpoint,
            timeouts=timeouts,
            shared_secret=_SharedSecret(environ),
            image_permits=image_permits,
            image_inputs_loader=image_inputs_loader,
            allow_image_probe=allow_image_probe,
            preview_images=preview_images,
        )
    if selection.name == "cloud":
        if (
            type(selection.cloud_concurrency) is not int
            or not 1 <= selection.cloud_concurrency <= MAX_QUEUE_CONCURRENCY
        ):
            raise ValidationError(f"Cloud concurrency must be in 1..{MAX_QUEUE_CONCURRENCY}.")
        if image_permits or allow_image_probe:
            DirectCloudBackend.validate_image_permits(
                DirectCloudBackend.default_endpoint(), image_permits, image_inputs_loader, allow_image_probe
            )
        if saved is None:
            saved = _NoSavedCredentials()
        if KEY not in environ and isinstance(saved, _NoSavedCredentials):
            raise ValidationError(f"The cloud backend requires {KEY} in the environment.")
        return DirectCloudBackend(
            owner_auth if owner_auth is not None else CloudAuth(_CloudCredentials(environ, saved)),
            owns_auth=owner_auth is None,
            max_concurrency=selection.cloud_concurrency,
            timeouts=timeouts,
            image_permits=image_permits,
            image_inputs_loader=image_inputs_loader,
            allow_image_probe=allow_image_probe,
            preview_images=preview_images,
        )
    raise ValidationError("Unknown backend selection.")
