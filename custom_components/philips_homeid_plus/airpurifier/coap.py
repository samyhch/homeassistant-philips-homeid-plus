"""One cancellable Observe stream for the pinned aioairctrl 0.3.1 client.

The library's get_status() also registers Observe, but does not retain/cancel it.
Use one registration for both the initial response and subsequent notifications.
Private access is intentionally isolated here while the library is pinned.
"""

import json
import math
from collections.abc import AsyncIterator
from typing import Any

from aiocoap import GET, NON, Message
from aioairctrl import CoAPClient

DEFAULT_MAX_AGE = 60.0


async def observe_status(client: CoAPClient) -> AsyncIterator[tuple[dict[str, Any], float]]:
    """Yield fresh decoded status and that packet's advertised Max-Age."""
    request = Message(
        code=GET, mtype=NON,
        uri=f"coap://{client.host}:{client.port}{client.STATUS_PATH}",
    )
    request.opt.observe = 0
    requester = client._ctx.request(request)
    observation = requester.observation

    def decode(response) -> tuple[dict[str, Any], float]:
        if not response.code.is_successful():
            raise ConnectionError("Device rejected local CoAP observation")
        payload = client._enc.decrypt(response.payload.decode())
        reported = json.loads(payload)["state"]["reported"]
        if not isinstance(reported, dict):
            raise ValueError("Invalid local CoAP status structure")
        max_age = response.opt.max_age
        if max_age is None:
            max_age = DEFAULT_MAX_AGE
        max_age = float(max_age)
        if not math.isfinite(max_age) or max_age < 0:
            raise ValueError("Invalid local CoAP Max-Age")
        return reported, max_age

    try:
        yield decode(await requester.response)
        if observation is None:
            return
        async for response in observation:
            yield decode(response)
    finally:
        # aiocoap also cancels the observation itself on a terminal response.
        # Its cancel() asserts against a second call, which would mask the
        # original timeout/error during generator cleanup.
        if observation is not None and not observation.cancelled:
            observation.cancel()
        if not requester.response.done():
            requester.response.cancel()
