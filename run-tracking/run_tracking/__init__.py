"""Run-tracking: shared registry, launch wrapper, read/ack commands.

Implements the run-launch design rev3 (revision 5, SHIP-signed
2026-12-07). Generic code only; real profiles and mappings stay
local to each machine.
"""

FORMAT_VERSION = 1
