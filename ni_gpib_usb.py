#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 John Clark
# The USB protocol and chip setup are derived from the Linux kernel's drivers/gpib/ni_usb,
# Copyright (C) 2004 Frank Mori Hess and contributors.
"""User-space driver for National Instruments GPIB-USB-HS adapters.

Needs Python 3.9 or later and libusb 1.0. Run with --help for the commands; README.md has a tour and
PROTOCOL.md explains the USB messages.

    from ni_gpib_usb import Adapter
    with Adapter() as bus:
        bus.take_bus()
        print(bus.instrument(3).query("*IDN?"))
"""
import argparse
import ctypes as C
import ctypes.util
import sys
import time

VENDOR = 0x3923
# Product ID: name, bulk out endpoint, bulk in endpoint, tested
MODELS = {
    0x709B: ("NI GPIB-USB-HS", 0x02, 0x84, True),
    0x7618: ("NI GPIB-USB-HS+", 0x01, 0x82, False),
    0x725C: ("Keithley KUSB-488A", 0x02, 0x84, False),
    0x725D: ("Measurement Computing USB-488", 0x02, 0x84, False),
}

# USB message types, sent on the bulk out endpoint
TAKE_CONTROL, STANDBY, REG_READ, REG_WRITE = 0x01, 0x06, 0x08, 0x09
READ, COMMAND, WRITE, PULSE_IFC = 0x0A, 0x0C, 0x0D, 0x0F
END_OF_MESSAGE = b"\x04\x00\x00\x00"
# Block types in replies
REG_DATA, DATA_15, DATA_30, READ_STATUS = 0x34, 0x36, 0x37, 0x38
# Vendor requests on the control endpoint
GET_STATUS, GET_READY = 0x21, 0x40

# Registers of the TNT4882 GPIB chip (group 1), and two groups of the adapter's own
CHIP, SUB2, SUB3 = 1, 2, 3
IMR1, IMR2, AUXCR, ADMR, AUXMR, ADR = 0x02, 0x04, 0x06, 0x08, 0x0A, 0x0C
HSSEL, IMR3, KEYREG, CMDR, IMR0, BSR = 0x0D, 0x12, 0x17, 0x1C, 0x1D, 0x1F
CLEAR_SC, SET_SC, SOFT_RESET = 0x02, 0x03, 0x22                         # CMDR values
AUX_DISABLE_SC, AUX_CLEAR_IFC, AUX_CLEAR_REN, AUX_SET_REN = 0x14, 0x16, 0x17, 0x1F
AUX_HOLDOFF, AUX_CLEAR_END = 0x51, 0x55

LINES = ("REN", "IFC", "SRQ", "EOI", "NRFD", "NDAC", "DAV", "ATN")      # BSR bits 0 to 7
REN, IFC, SRQ, NDAC, ATN = 0x01, 0x02, 0x04, 0x20, 0x80

# Bits of the state word (ibsta)
IS_LISTENER, HAS_ATN, IS_CONTROLLER, GOT_END = 0x0004, 0x0010, 0x0020, 0x2000

# GPIB command bytes, sent with ATN asserted
GTL, SDC, GET, LLO, DCL, SPE, SPD = 0x01, 0x04, 0x08, 0x11, 0x14, 0x18, 0x19
LISTEN, UNL, TALK, UNT, SECONDARY = 0x20, 0x3F, 0x40, 0x5F, 0x60

TIMED_OUT, NOBODY_THERE, NO_LISTENER = 10, 5, 8
ERRORS = {1: "stopped", 2: "ATN is in the wrong state", 3: "the adapter isn't addressed",
          4: "bad end-of-string setting", NOBODY_THERE: "nothing on the bus responded",
          NO_LISTENER: "no instrument is listening", TIMED_OUT: "timed out"}

TIMEOUT_CODES = ((0.01, 0xF7), (0.03, 0xF8), (0.1, 0xF9), (0.3, 0xFA), (1, 0xFB), (3, 0xFC), (10, 0xFD),
                 (30, 0xFE), (100, 0xFF), (300, 0x01), (1000, 0x02))

# The adapter accepts nothing else until a transfer ends, so giving up on USB too soon makes a working one
# look dead. The one tested ends a read nobody answers after 14.8 s, whatever timeout it is sent, and a
# write after 2.4 times the timeout.
PATIENCE = 20
CHUNK = 4096                                                            # bytes asked for per read


class GpibError(Exception):
    """Anything that went wrong. code is the adapter's error code, if it sent one."""
    def __init__(self, what, code=None):
        super().__init__(f"{what}: {ERRORS.get(code, f'error {code}')}" if code else what)
        self.code = code


class GpibTimeout(GpibError):
    """An instrument took too long. data holds whatever arrived before that."""
    data = b""


class AdapterDead(GpibError):
    def __init__(self):
        super().__init__("the adapter has stopped responding; unplug its USB end, then plug it back in")


# ---------------------------------------------------------------- USB

class _Descriptor(C.Structure):
    _fields_ = [("bLength", C.c_uint8), ("bDescriptorType", C.c_uint8), ("bcdUSB", C.c_uint16),
                ("bDeviceClass", C.c_uint8), ("bDeviceSubClass", C.c_uint8), ("bDeviceProtocol", C.c_uint8),
                ("bMaxPacketSize0", C.c_uint8), ("idVendor", C.c_uint16), ("idProduct", C.c_uint16),
                ("bcdDevice", C.c_uint16), ("iManufacturer", C.c_uint8), ("iProduct", C.c_uint8),
                ("iSerialNumber", C.c_uint8), ("bNumConfigurations", C.c_uint8)]


def _load_libusb():
    for name in (ctypes.util.find_library("usb-1.0"), "libusb-1.0.so.0", "/opt/homebrew/lib/libusb-1.0.dylib",
                 "/usr/local/lib/libusb-1.0.dylib", "/opt/local/lib/libusb-1.0.dylib"):
        try:
            if name:
                lib = C.CDLL(name)
                break
        except OSError:
            pass
    else:
        raise GpibError("libusb 1.0 wasn't found; see Setup in README.md")
    ptr, num, u8, u16 = C.c_void_p, C.c_int, C.c_uint8, C.c_uint16
    for function, result, arguments in (
            ("init", num, [ptr]), ("error_name", C.c_char_p, [num]),
            ("get_device_list", C.c_ssize_t, [ptr, C.POINTER(C.POINTER(ptr))]),
            ("free_device_list", None, [C.POINTER(ptr), num]),
            ("get_device_descriptor", num, [ptr, C.POINTER(_Descriptor)]),
            ("get_string_descriptor_ascii", num, [ptr, u8, ptr, num]),
            ("open", num, [ptr, C.POINTER(ptr)]), ("close", None, [ptr]),
            ("claim_interface", num, [ptr, num]), ("release_interface", num, [ptr, num]),
            ("control_transfer", num, [ptr, u8, u8, u16, u16, ptr, u16, C.c_uint]),
            ("bulk_transfer", num, [ptr, u8, ptr, num, C.POINTER(num), C.c_uint])):
        f = getattr(lib, "libusb_" + function)
        f.restype, f.argtypes = result, arguments
    if lib.libusb_init(None) < 0:
        raise GpibError("libusb couldn't start")
    return lib


class Usb:
    """One adapter on USB. Everything above this class only calls control, write, read and close."""
    _lib = None
    TIMEOUT = -7

    @classmethod
    def _each(cls):
        """Every known adapter, opened: (handle or None, product ID, serial number or error)."""
        cls._lib = lib = cls._lib or _load_libusb()
        devices = C.POINTER(C.c_void_p)()
        count = lib.libusb_get_device_list(None, C.byref(devices))
        try:
            for i in range(max(count, 0)):
                d = _Descriptor()
                if lib.libusb_get_device_descriptor(devices[i], C.byref(d)) < 0 or d.idVendor != VENDOR \
                        or d.idProduct not in MODELS:
                    continue
                handle = C.c_void_p()
                result = lib.libusb_open(devices[i], C.byref(handle))
                if result < 0:
                    yield None, d.idProduct, lib.libusb_error_name(result).decode()
                    continue
                text = C.create_string_buffer(128)
                size = lib.libusb_get_string_descriptor_ascii(handle, d.iSerialNumber, text, 128)
                yield handle, d.idProduct, text.raw[:max(size, 0)].decode("ascii", "replace")
        finally:
            lib.libusb_free_device_list(devices, 1)

    @classmethod
    def list(cls):
        """(product ID, serial number or error, could it be opened) for every known adapter."""
        found = []
        for handle, product, serial in cls._each():
            found.append((product, serial, bool(handle)))
            if handle:
                cls._lib.libusb_close(handle)
        return found

    def __init__(self, serial=None, untested=False):
        self.handle, problem = None, None
        for handle, product, name in self._each():
            wanted = (serial is None or name == serial) and (untested or MODELS[product][3])
            if handle and wanted and not self.handle:
                self.handle, self.product, self.serial = handle, product, name
            elif handle:
                self._lib.libusb_close(handle)
                if not wanted and serial in (None, name):
                    problem = f"found a {MODELS[product][0]}, which is untested; add --untested to try it"
            else:
                problem = f"found a {MODELS[product][0]} but couldn't open it ({name}); see Setup in README.md"
        if not self.handle:
            raise GpibError(problem or "no adapter found")
        _, self.ep_out, self.ep_in, _ = MODELS[self.product]
        result = self._lib.libusb_claim_interface(self.handle, 0)
        if result < 0:
            self._lib.libusb_close(self.handle)
            raise GpibError("another program or driver is using the adapter"
                            if result == -6 else self._name(result))

    def _name(self, result):
        return "USB: " + self._lib.libusb_error_name(result).decode()

    def control(self, request, value, index, length):
        data = C.create_string_buffer(length)
        count = self._lib.libusb_control_transfer(self.handle, 0xC0, request, value, index, data, length, 1000)
        if count < 0:
            raise GpibError(self._name(count))
        return data.raw[:count]

    def write(self, data, seconds):
        """Send one message. False if the adapter didn't take it in time."""
        done = C.c_int()
        result = self._lib.libusb_bulk_transfer(self.handle, self.ep_out, data, len(data), C.byref(done),
                                                int(seconds * 1000))
        if result < 0 and result != self.TIMEOUT:
            raise GpibError(self._name(result))
        return result == 0

    def read(self, length, seconds):
        """Receive one message, or None if none came in time. Waits in short steps so Ctrl-C works."""
        data, end = b"", time.monotonic() + seconds
        while True:
            left = max(end - time.monotonic(), 0.001)
            part, done = C.create_string_buffer(length), C.c_int()
            result = self._lib.libusb_bulk_transfer(self.handle, self.ep_in, part, length, C.byref(done),
                                                    max(1, int(min(left, 0.25) * 1000)))
            data += part.raw[:done.value]
            if result == 0:
                return data
            if result != self.TIMEOUT:
                raise GpibError(self._name(result))
            if not done.value and data.endswith(END_OF_MESSAGE):
                return data                                             # it exactly filled its last USB packet
            if time.monotonic() >= end:
                return None

    def close(self):
        self._lib.libusb_release_interface(self.handle, 0)
        self._lib.libusb_close(self.handle)


# ---------------------------------------------------------------- the adapter

def _negative(count):
    """Counts travel as 16-bit two's complement."""
    return -count & 0xFFFF


def _pad(data):
    return data + bytes(-len(data) % 4)


def _status(block):
    """State word, error code, and how many bytes were not transferred."""
    if len(block) < 6:
        raise GpibError(f"short reply from the adapter: {block.hex(' ')}")
    return block[1] << 8 | block[2], block[3], _negative(block[4] | block[5] << 8)


def _timeout(seconds):
    """The code for the shortest timeout that is long enough, and how long to wait for the adapter's reply."""
    limit, code = next((t for t in TIMEOUT_CODES if seconds <= t[0]), TIMEOUT_CODES[-1])
    return code, max(PATIENCE, 3 * limit + 5)


def line_names(bits):
    return " ".join(name for i, name in enumerate(LINES) if bits >> i & 1) or "none"


class Adapter:
    """The adapter as the bus's controller.

    Opening it drives nothing. take_bus() makes it the controller; close() lets go again.
    sequence says who switches the ATN line between commands and data:
      "adapter"  the adapter does it by itself
      "host"     we send TAKE_CONTROL and STANDBY messages, as Linux does
      "auto"     take_bus() finds out which of these works
    """
    def __init__(self, serial=None, untested=False, sequence="auto", usb=None):
        if sequence not in ("auto", "adapter", "host"):
            raise ValueError("sequence must be auto, adapter or host")
        self.usb = usb or Usb(serial, untested)
        self.sequence = sequence
        self.controller = self.pending = self.dead = False
        try:
            self._catch_up()
            self._wait_ready()
            self._set_up_chip()
        except BaseException:
            self.usb.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    # ---- messages

    def _catch_up(self):
        """Wait out a transfer that an interrupted program left running, and drop its late replies."""
        self._drain()
        if not self.usb.write(bytes((REG_READ, 1, CHIP, BSR)) + END_OF_MESSAGE, PATIENCE):
            self.dead = True
            raise AdapterDead()
        while True:
            reply = self.usb.read(0x4000, PATIENCE)
            if reply is None:
                self.dead = True
                raise AdapterDead()
            if reply[:1] == bytes((REG_DATA,)):
                break
        self._drain()
        self.pending = False

    def _drain(self):
        while self.usb.read(0x4000, 0.02) is not None:
            pass

    def _exchange(self, message, reply_length=0x200, patience=PATIENCE):
        """Send one message and return its reply. The adapter hangs if two share a USB transfer."""
        self.pending = True                                             # stays set if we are interrupted
        reply = None
        if self.usb.write(_pad(message) + END_OF_MESSAGE, PATIENCE):
            reply = self.usb.read(reply_length, patience)
        if reply is None:
            self.dead = True
            raise AdapterDead()
        self.pending = False
        return reply

    def _wait_ready(self):
        for _ in range(50):
            reply = self.usb.control(GET_READY, 0, 0, 16)
            if any(reply[i] for i in (6, 7, 10) if i < len(reply)):
                return
            time.sleep(0.1)
        raise GpibError("the adapter never became ready")

    def _write_registers(self, *writes):
        """Each write is (group, register, value)."""
        reply = self._exchange(bytes((REG_WRITE, len(writes), 0)) + b"".join(map(bytes, writes)))
        # The error code here can be left over from the last transfer; the count of writes done is what matters
        if len(reply) < 9 or reply[0] != REG_WRITE or reply[8] != len(writes):
            raise GpibError(f"register write failed, reply {reply.hex(' ')}")

    def state(self):
        """The state word, read without disturbing the bus."""
        return _status(self.usb.control(GET_STATUS, 0x200, 0, 8))[0]

    def lines(self):
        """The bus lines now, as bits named by LINES."""
        reply = self._exchange(bytes((REG_READ, 1, CHIP, BSR)))
        if reply[0] != REG_DATA:
            raise GpibError(f"unexpected register reply {reply.hex(' ')}")
        return reply[1]

    # ---- the bus

    def _set_up_chip(self):
        """Reset the GPIB chip without driving the bus. Before this, all lines read as asserted.

        This is the Linux driver's sequence, with the system controller role left off."""
        self._write_registers(
            (SUB3, 0x10, 0x00),                                         # purpose unknown
            (CHIP, CMDR, SOFT_RESET),
            (CHIP, AUXMR, 0x81), (CHIP, AUXCR, 0x81),                   # hold off after each byte received
            (CHIP, HSSEL, 0x01),                                        # one-chip mode
            (CHIP, AUXMR, 0x02),                                        # chip reset
            (CHIP, IMR0, 0x80), (CHIP, IMR1, 0), (CHIP, IMR2, 0), (CHIP, IMR3, 0),      # no interrupts
            (CHIP, AUXMR, AUX_HOLDOFF),
            (CHIP, AUXMR, 0xE1), (CHIP, AUXMR, 0xA0), (CHIP, KEYREG, 0),    # 2 us settling time (T1)
            (CHIP, AUXMR, 0x48),                                        # don't talk without listeners
            (CHIP, CMDR, CLEAR_SC), (CHIP, AUXMR, AUX_CLEAR_IFC),
            (CHIP, ADR, 0), (SUB2, 0, 0),                               # our own address is 0
            (CHIP, ADR, 0xE0), (CHIP, ADMR, 0x31), (SUB2, 1, 0),        # and has no secondary address
            (SUB2, 2, 0xFD), (CHIP, 0x0F, 0x11),                        # purpose unknown
            (CHIP, AUXMR, 0x00), (CHIP, AUXMR, 0x01))                   # go on line; clear parallel poll

    def other_controller(self, seconds=0.3):
        """Lines that only a controller drives, seen while we weren't one: nonzero means there is another."""
        seen, end = 0, time.monotonic() + seconds
        while time.monotonic() < end:
            seen |= self.lines() & (REN | IFC | ATN)
        return seen

    def _claim_bus(self):
        self.controller = True
        self._write_registers((CHIP, CMDR, SET_SC), (CHIP, AUXMR, AUX_CLEAR_IFC))
        self._exchange(bytes((PULSE_IFC, 0, 0, 0)))
        self.remote_enable(True)

    def take_bus(self, force=False):
        """Become the controller: pulse IFC, assert REN and ATN."""
        if not force and not self.controller:
            seen = self.other_controller()
            if seen:
                raise GpibError(f"another controller is driving this bus ({line_names(seen)}); disconnect it first")
        self._claim_bus()
        if self.sequence == "auto":
            self.sequence = "host" if self._host_control_works() else "adapter"
            self._claim_bus()

    def _host_control_works(self):
        """Release ATN with a message, then see whether another message brings it back."""
        self._exchange(bytes((STANDBY, 0, 0, 0)))
        self._exchange(bytes((TAKE_CONTROL, 0, 0, 0)))
        return self.state() & (IS_CONTROLLER | HAS_ATN) == IS_CONTROLLER | HAS_ATN

    def remote_enable(self, on):
        self._write_registers((CHIP, AUXMR, AUX_SET_REN if on else AUX_CLEAR_REN))

    def command(self, *data):
        """Send command bytes: addressing, clear, trigger and so on."""
        if not self.controller:
            raise GpibError("take_bus() comes first")
        for i in range(0, len(data), 16):
            part = data[i:i + 16]
            if self.sequence == "host":
                state = self.state()
                if not state & HAS_ATN:
                    in_step = 1 if state & IS_LISTENER else 0           # wait for the handshake if we can
                    self._exchange(bytes((TAKE_CONTROL, in_step, 0, 0)))
                    if in_step and not self.state() & HAS_ATN:
                        self._exchange(bytes((TAKE_CONTROL, 0, 0, 0)))
            reply = self._exchange(bytes((COMMAND, -len(part) & 0xFF, 0, _timeout(1)[0], *part)))
            _, error, _ = _status(reply)
            if error:
                raise GpibError("GPIB command", error)

    def _before_data(self):
        if self.sequence == "host":
            self._exchange(bytes((STANDBY, 0, 0, 0)))

    def send_data(self, data, eoi=True, timeout=10):
        """Send bytes to whoever has been addressed to listen."""
        self._before_data()
        code, patience = _timeout(timeout)
        for i in range(0, len(data), CHUNK):
            part = data[i:i + CHUNK]
            count = _negative(len(part))
            last = i + CHUNK >= len(data)
            reply = self._exchange(bytes((WRITE, count & 0xFF, count >> 8, code, 0, 0,
                                          0x08 if eoi and last else 0, 0)) + part, patience=patience)
            _, error, _ = _status(reply)
            if error == TIMED_OUT:
                raise GpibTimeout("sending", error)
            if error:
                raise GpibError("sending", error)

    def receive_data(self, length, timeout=10, end_byte=None):
        """One read of up to length bytes: the bytes, and whether EOI or end_byte ended it.
        Call this repeatedly without addressing again to continue a reply."""
        code, patience = _timeout(timeout)
        count = _negative(length)
        ending = (0, 0) if end_byte is None else (0x14, end_byte)       # 0x04: end on a byte; 0x10: all 8 bits
        message = bytes((READ, *ending, code, count & 0xFF, count >> 8, 0, 0,
                         REG_WRITE, 2, 0, CHIP, AUXMR, AUX_HOLDOFF, CHIP, AUXMR, AUX_CLEAR_END))
        # Data comes in blocks of 15 or 30 bytes with a 1 or 2 byte header, then up to 28 bytes of status.
        room = ((length // 15 + 2) * 32 + 0x40 + 511) // 512 * 512
        reply = self._exchange(message, room, patience)
        data, i = b"", 0
        while i < len(reply) and reply[i] in (DATA_15, DATA_30):
            start, size = (i + 1, 15) if reply[i] == DATA_15 else (i + 2, 30)
            data += reply[start:start + size]
            i = start + size
        if i >= len(reply) or reply[i] != READ_STATUS:
            raise GpibError(f"unexpected read reply {reply.hex(' ')}")
        state, error, missing = _status(reply[i:i + 8])
        data = data[:length - missing]                                  # the last block is padded
        if error == TIMED_OUT:
            problem = GpibTimeout("reading", error)
            problem.data = data
            raise problem
        if error:
            raise GpibError("reading", error)
        return data, bool(state & GOT_END)

    # ---- things that concern the whole bus

    def scan(self):
        """Primary addresses where something listens."""
        found = []
        try:
            for address in range(1, 31):
                self._claim_bus()
                self.command(UNL, TALK, LISTEN | address)
                self._exchange(bytes((STANDBY, 0, 0, 0)))               # ATN off: only the addressed one holds NDAC
                if self.lines() & NDAC:
                    found.append(address)
        except GpibError as e:
            if e.code != NOBODY_THERE:
                raise
        finally:
            if not self.dead:
                self._claim_bus()                                       # STANDBY can leave the adapter without ATN
        return found

    def clear_all(self):
        self.command(DCL)

    def local_lockout(self):
        """Disable the front panel "local" buttons of instruments in remote. Undo with remote_enable(False)."""
        self.command(LLO)

    def wait_srq(self, timeout=10):
        """Wait for an instrument to request service. False if none did."""
        end = time.monotonic() + timeout
        while not self.lines() & SRQ:
            if time.monotonic() > end:
                return False
            time.sleep(0.005)
        return True

    def instrument(self, address, secondary=None, **options):
        return Instrument(self, address, secondary, **options)

    def close(self):
        """Release REN, ATN and the bus, then the adapter."""
        try:
            if self.controller and not self.dead:
                if self.pending:
                    self._catch_up()
                self._exchange(bytes((STANDBY, 0, 0, 0)))
                self._write_registers((CHIP, AUXMR, AUX_CLEAR_REN), (CHIP, AUXMR, AUX_CLEAR_IFC),
                                      (CHIP, AUXMR, AUX_DISABLE_SC), (CHIP, CMDR, CLEAR_SC))
        finally:
            self.controller = False
            self.usb.close()


# ---------------------------------------------------------------- an instrument

class Instrument:
    """One instrument, and the ways instruments differ.

    terminator  added to everything written (bytes; b"" for none)
    eoi         assert EOI with the last byte written
    end_byte    also end a reply at this byte value, for instruments that don't assert EOI
    ready_bit   status byte bit that means "reply waiting": 16 on IEEE 488.2 instruments. When set,
                query() polls for it before reading. Some older instruments use this bit for something else.
    timeout     seconds to wait for a reply. Without ready_bit, the adapter's own limit is the least you
                can get: 14.8 s on the one tested.
    write_timeout  seconds an instrument may take to accept what is written. The one tested waits 2.4 times
                as long.
    """
    def __init__(self, bus, address, secondary=None, terminator=b"\n", eoi=True, end_byte=None, ready_bit=None,
                 timeout=10, write_timeout=3):
        if not 1 <= address <= 30:
            raise ValueError("the address must be 1 to 30; 0 is the adapter")
        if secondary is not None and not 0 <= secondary <= 30:
            raise ValueError("the secondary address must be 0 to 30")
        self.bus, self.address = bus, address
        self.timeout, self.write_timeout = timeout, write_timeout
        self.terminator, self.eoi, self.end_byte, self.ready_bit = terminator, eoi, end_byte, ready_bit
        self.secondary = () if secondary is None else (SECONDARY | secondary,)

    def _listen(self):
        self.bus.command(UNL, TALK, LISTEN | self.address, *self.secondary)

    def _talk(self):
        self.bus.command(UNL, LISTEN, TALK | self.address, *self.secondary)

    def write(self, data):
        """Send text or bytes, followed by the terminator."""
        data = (data.encode("latin-1") if isinstance(data, str) else bytes(data)) + self.terminator
        self._listen()
        try:
            self.bus.send_data(data, self.eoi, self.write_timeout)
        except GpibError as e:
            if e.code in (NOBODY_THERE, NO_LISTENER):
                raise GpibError(f"no instrument answers at address {self.address}") from None
            raise

    def read_bytes(self, limit=None):
        """A whole reply: up to EOI, end_byte, or limit bytes."""
        end = time.monotonic() + self.timeout
        self._talk()
        self.bus._before_data()
        data = b""
        while limit is None or len(data) < limit:
            want = CHUNK if limit is None else min(CHUNK, limit - len(data))
            try:
                part, done = self.bus.receive_data(want, max(end - time.monotonic(), 0.01), self.end_byte)
            except GpibTimeout as e:
                data += e.data
                if e.data or time.monotonic() < end:
                    continue                                            # slow, not silent
                problem = GpibTimeout(f"no complete reply from address {self.address}")
                problem.data = data
                raise problem from None
            data += part
            if done:
                break
        return data

    def read(self):
        """A reply as text, without its line ending."""
        return self.read_bytes().decode("latin-1").rstrip("\r\n")

    def wait_ready(self):
        """Poll the status byte until ready_bit says a reply is waiting."""
        end, pause = time.monotonic() + self.timeout, 0.001
        while not self.poll() & self.ready_bit:
            if time.monotonic() > end:
                raise GpibTimeout(f"no reply from address {self.address} within {self.timeout:g} s")
            time.sleep(pause)
            pause = min(pause * 2, 0.05)

    def query_bytes(self, data):
        self.write(data)
        if self.ready_bit:
            self.wait_ready()
        return self.read_bytes()

    def query(self, text):
        """Send text and return the reply as text."""
        return self.query_bytes(text).decode("latin-1").rstrip("\r\n")

    def poll(self):
        """Serial poll: the status byte."""
        self.bus.command(UNL, LISTEN, SPE, TALK | self.address, *self.secondary)
        try:
            self.bus._before_data()
            return self.bus.receive_data(1, 1)[0][0]
        except GpibTimeout:
            raise GpibTimeout(f"address {self.address} didn't answer a serial poll") from None
        finally:
            if not self.bus.dead and not self.bus.pending:
                self.bus.command(SPD, UNT)

    def clear(self):
        """Device clear: abandons what the instrument is doing. Most keep their settings."""
        self.bus.command(UNL, LISTEN | self.address, *self.secondary, SDC, UNL)

    def trigger(self):
        self.bus.command(UNL, LISTEN | self.address, *self.secondary, GET, UNL)

    def local(self):
        """Give the front panel back."""
        self.bus.command(UNL, LISTEN | self.address, *self.secondary, GTL, UNL)


# ---------------------------------------------------------------- command line

def parse_address(text):
    try:
        parts = [int(p) for p in text.split(":")]
        if len(parts) <= 2 and 1 <= parts[0] <= 30 and all(0 <= p <= 30 for p in parts):
            return parts[0], parts[1] if len(parts) == 2 else None
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("use 1 to 30, or primary:secondary such as 9:2")


def do_list():
    found = Usb.list()
    for product, serial, usable in found:
        name, _, _, tested = MODELS[product]
        print(f"{name}  {VENDOR:04x}:{product:04x}  " + (f"serial {serial}" if usable else f"can't open: {serial}")
              + ("" if tested else "  (untested model)"))
    if not found:
        raise GpibError("no adapter found")


def do_selftest(args):
    """Checks that need no instrument. With one connected, it is found by the scan."""
    failures = 0

    def check(what, good, detail=""):
        nonlocal failures
        failures += not good
        print(f"{'PASS' if good else 'FAIL'}  {what}" + (f": {detail}" if detail else ""))

    with Adapter(args.serial, args.untested, args.sequence) as bus:
        print(f"      {MODELS[bus.usb.product][0]}, USB {VENDOR:04x}:{bus.usb.product:04x}")
        check("adapter answers on USB", True)
        seen = bus.other_controller()
        check("no other controller on the bus", not seen, line_names(seen) if seen else "")
        if seen:
            raise GpibError("stopping, so as not to disturb the other controller")
        bus.take_bus()
        now = bus.lines()
        check("takes the bus: REN and ATN asserted", now & (REN | ATN) == REN | ATN, line_names(now))
        print(f"      ATN is switched by: the {bus.sequence}")
        bus.remote_enable(False)
        off = bus.lines()
        bus.remote_enable(True)
        check("REN turns off and on again", not off & REN and bool(bus.lines() & REN))
        started = time.monotonic()
        for _ in range(500):
            bus.lines()
        check("500 USB round trips", True, f"{(time.monotonic() - started) * 2:.2f} ms each")
        found = bus.scan()
        print("      instruments found at: " + (", ".join(map(str, found)) if found else
                                               "none (expected if nothing is connected)"))
    with Adapter(args.serial, args.untested, args.sequence) as bus:
        now = bus.lines() & (REN | IFC | ATN)
        check("lets go of the bus when closed", not now, line_names(now) if now else "")
    print("Self-test passed." if not failures else f"{failures} checks failed.")
    return 1 if failures else 0


def do_stress(device, args):
    first, wrong, slowest = device.query_bytes(args.text), 0, 0
    print(f"reference reply: {first!r}")
    started = time.monotonic()
    for i in range(args.count):
        t = time.monotonic()
        reply = device.query_bytes(args.text)
        slowest = max(slowest, time.monotonic() - t)
        if reply != first:
            wrong += 1
            if wrong <= 5:
                print(f"query {i + 1}: {reply!r}")
    each = (time.monotonic() - started) / args.count
    print(f"{args.count} queries, {wrong} different, {each * 1000:.1f} ms each, slowest {slowest * 1000:.1f} ms")
    return 1 if wrong else 0


def build_parser():
    p = argparse.ArgumentParser(description="User-space driver for National Instruments GPIB-USB-HS adapters.")
    p.add_argument("--serial", help="which adapter to use, if there are several (see list)")
    p.add_argument("--untested", action="store_true", help="also use adapter models nobody has tested")
    p.add_argument("--sequence", choices=("auto", "adapter", "host"), default="auto",
                   help="who switches the ATN line (default: find out)")
    p.add_argument("--force", action="store_true", help="take the bus even if another controller seems active")
    sub = p.add_subparsers(dest="action", required=True, metavar="COMMAND")

    def add(name, text, addressed=True):
        s = sub.add_parser(name, help=text, description=text)
        if addressed:
            s.add_argument("--addr", type=parse_address, required=True, metavar="N[:M]",
                           help="GPIB address, with a secondary address if it has one")
            s.add_argument("--timeout", type=float, default=10, help="seconds to wait (default 10)")
            s.add_argument("--terminator", choices=("lf", "cr", "crlf", "none"), default="lf",
                           help="added to what is sent (default lf)")
            s.add_argument("--no-eoi", action="store_true", help="don't assert EOI with the last byte sent")
            s.add_argument("--end-byte", type=lambda t: int(t, 0), metavar="B",
                           help="also end a reply at this byte, such as 10 for a line feed")
            s.add_argument("--ready-bit", type=lambda t: int(t, 0), metavar="B",
                           help="poll for this status bit before reading; 16 for IEEE 488.2 instruments")
        return s

    add("list", "list the adapters on USB", False)
    add("selftest", "check the adapter; needs no instrument", False)
    add("lines", "show the bus lines without driving them", False)
    add("scan", "find instruments", False)
    s = add("query", "send text and print the reply")
    s.add_argument("text", nargs="+")
    s.add_argument("--output", help="write the raw reply to this file; - is standard output")
    s = add("write", "send text")
    s.add_argument("text", nargs="+")
    s = add("read", "print a reply without sending anything first")
    s.add_argument("--output", help="write the raw reply to this file; - is standard output")
    s = add("stress", "repeat a query and count replies that differ from the first")
    s.add_argument("text")
    s.add_argument("--count", type=int, default=1000)
    add("poll", "print the status byte (serial poll)")
    add("clear", "device clear")
    add("trigger", "group execute trigger")
    add("local", "give the front panel back")
    s = add("wait-srq", "wait for an instrument to request service", False)
    s.add_argument("--timeout", type=float, default=10)
    return p


def show(data, output):
    if output is None:
        print(data.decode("latin-1").rstrip("\r\n"))
    elif output == "-":
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
    else:
        with open(output, "wb") as f:
            f.write(data)


def run(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.action == "list":
        do_list()
        return 0
    if args.action == "selftest":
        return do_selftest(args)
    if args.action == "stress" and args.count < 1:
        parser.error("--count must be at least 1")
    if getattr(args, "output", None) and args.action == "query" and len(args.text) > 1:
        parser.error("--output takes one query at a time")
    with Adapter(args.serial, args.untested, args.sequence) as bus:
        if args.action == "lines":
            print(line_names(bus.lines()))
            return 0
        bus.take_bus(args.force)
        if args.action == "scan":
            found = bus.scan()
            print("\n".join(map(str, found)) if found else "nothing found")
            return 0 if found else 1
        if args.action == "wait-srq":
            requested = bus.wait_srq(args.timeout)
            print("service requested" if requested else "no request")
            return 0 if requested else 1
        address, secondary = args.addr
        device = bus.instrument(
            address, secondary, eoi=not args.no_eoi, end_byte=args.end_byte, ready_bit=args.ready_bit,
            timeout=args.timeout, terminator={"lf": b"\n", "cr": b"\r", "crlf": b"\r\n", "none": b""}[args.terminator])
        if args.action == "query":
            for text in args.text:
                show(device.query_bytes(text), args.output)
        elif args.action == "write":
            for text in args.text:
                device.write(text)
        elif args.action == "read":
            show(device.read_bytes(), args.output)
        elif args.action == "stress":
            return do_stress(device, args)
        elif args.action == "poll":
            print(device.poll())
        else:
            getattr(device, args.action)()
    return 0


def main():
    try:
        sys.exit(run())
    except GpibError as e:
        sys.exit(f"ni_gpib_usb: {e}")
    except KeyboardInterrupt:
        sys.exit("ni_gpib_usb: interrupted")


if __name__ == "__main__":
    main()
