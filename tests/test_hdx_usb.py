"""Native HDX USB driver against a fake USB device (no libusb access, no hardware).

Checks reply matching by request number (late/duplicated replies), the typed no-reply error
that triggers a USB reset on open, and the bounded retries for spectra.
"""
import sys
from pathlib import Path

import numpy as np
import usb.core
import usb.util

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "app"))

from devices import hdx_usb as h  # noqa: E402

usb.util.claim_interface = lambda dev, intf: None
usb.util.release_interface = lambda dev, intf: None
usb.util.dispose_resources = lambda dev: None


def reply(msg_type: int, regarding: int, payload: bytes) -> bytes:
    if len(payload) <= 16:
        imm, imm_len, body = payload.ljust(16, b"\0"), len(payload), b""
    else:
        imm, imm_len, body = b"\0" * 16, 0, payload
    head = h.HEADER.pack(h.START, h.VERSION, 0, 0, msg_type, regarding, b"\0" * 6, 0, imm_len, imm,
                         len(body) + h.FOOTER.size)
    return head + body + h.FOOTER.pack(b"\0" * 16, h.END)


class FakeHDX:
    """Answers each request; `echo` decides whether replies carry the request number.
    `duplicate` repeats every spectrum reply once (a repeated USB transfer); `mute` never answers."""

    def __init__(self, echo=True, duplicate=False, mute=False):
        self.echo, self.duplicate, self.mute = echo, duplicate, mute
        self.queue, self.sent, self.spectra = [], [], 0
        self.bus, self.address = 1, 2

    def is_kernel_driver_active(self, intf):
        return False

    def write(self, ep, data, timeout):
        fields = h.HEADER.unpack(bytes(data[:h.HEADER.size]))
        msg_type, regarding = fields[4], fields[5]
        self.sent.append(msg_type)
        if self.mute:
            return len(data)
        reg = regarding if self.echo else 0
        if msg_type == h.GET_SERIAL:
            out = [reply(msg_type, reg, b"HDX0001\0")]
        elif msg_type == h.GET_RAW_SPECTRUM_HDX:
            self.spectra += 1
            pixels = np.full(h.HDX_PIXELS, self.spectra, dtype="<u2").tobytes()
            out = [reply(msg_type, reg, pixels)] * (2 if self.duplicate else 1)
        else:
            out = [reply(msg_type, reg, b"")]
        self.queue.extend(out)
        return len(data)

    def read(self, ep, size, timeout):
        if not self.queue:
            raise usb.core.USBTimeoutError("Operation timed out")
        return self.queue.pop(0)


def test_duplicate_reply_rejected_when_device_echoes():
    dev = FakeHDX(echo=True, duplicate=True)
    spec = h.HDXUSB(dev)
    assert spec.serial_number == "HDX0001" and spec.echoes_regarding is True
    first, second = spec.intensities(), spec.intensities()
    # Without request numbers the duplicate of spectrum 1 would be returned as spectrum 2.
    assert first[0] == 1 and second[0] == 2, (first[0], second[0])
    print("duplicate spectrum reply rejected by request number OK")


def test_device_without_echo_keeps_type_matching():
    dev = FakeHDX(echo=False)
    spec = h.HDXUSB(dev)
    assert spec.echoes_regarding is False
    assert spec.intensities()[0] == 1 and spec.intensities()[0] == 2
    print("device without request-number echo: type matching kept OK")


def test_no_reply_is_typed_and_spectrum_retries_bounded():
    dev = FakeHDX()
    spec = h.HDXUSB(dev)
    dev.mute = True
    dev.sent.clear()
    spec._int_us = 6_000  # short timeouts keep the test fast
    try:
        spec.intensities()
        raise AssertionError("mute device accepted")
    except h.HDXNoReply as exc:
        assert "after 2 attempts" in str(exc), exc
    assert dev.sent == [h.GET_RAW_SPECTRUM_HDX] * 2, dev.sent
    print("no reply: HDXNoReply after 2 spectrum attempts OK")


def test_open_resets_unresponsive_device():
    mute, fresh, resets = FakeHDX(mute=True), FakeHDX(), []
    original_find, original_reset = usb.core.find, h.HDXUSB._reset
    usb.core.find = lambda **kw: [mute]
    h.HDXUSB._reset = classmethod(lambda cls, dev: resets.append(dev) or fresh)
    try:
        spec = h.HDXUSB.open()
    finally:
        usb.core.find, h.HDXUSB._reset = original_find, original_reset
    assert resets == [mute] and spec._dev is fresh and spec.serial_number == "HDX0001"
    print("open: unresponsive HDX is USB-reset once OK")


if __name__ == "__main__":
    test_duplicate_reply_rejected_when_device_echoes()
    test_device_without_echo_keeps_type_matching()
    test_no_reply_is_typed_and_spectrum_retries_bounded()
    test_open_resets_unresponsive_device()
    print("ALL HDX USB TESTS PASSED (fake device, no hardware)")
