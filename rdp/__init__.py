"""Local RDP connection management built on FreeRDP for Windows."""
from .freerdp_capabilities import (  # noqa: F401
    FreeRdpCapabilities,
    clear_capability_cache,
    detect_capabilities,
)
from .local_rdp_manager import (  # noqa: F401
    LocalRdpManager,
    RdpConnection,
    classify_freerdp_output,
)

__all__ = [
    "FreeRdpCapabilities",
    "LocalRdpManager",
    "RdpConnection",
    "classify_freerdp_output",
    "clear_capability_cache",
    "detect_capabilities",
]
