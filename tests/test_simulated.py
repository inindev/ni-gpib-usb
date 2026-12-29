# SPDX-License-Identifier: GPL-2.0-only
"""Tests against a simulated adapter and instrument. They need no hardware:

    python3 -m unittest discover tests

The simulation is written from PROTOCOL.md and measurements of one adapter. It checks this program's logic; it
can't show that a real adapter or instrument behaves the same way."""
import io
import os
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import ni_gpib_usb as gpib
from ni_gpib_usb import Adapter, AdapterDead, GpibError, GpibTimeout

END = gpib.END_OF_MESSAGE


class FakeInstrument:
    def __init__(self, replies=None, eoi=True, terminator=b"\n", secondary=None):
        self.replies = {b"*IDN?": b"MAKER,MODEL,0,1\n", **(replies or {})}
        self.eoi, self.terminator, self.secondary = eoi, terminator, secondary
        self.received, self.output, self.commands = [], b"", []
        self.partial, self.silent_reads = b"", 0

    def take(self, data, eoi):
        self.partial += data
        if eoi or (self.terminator and self.partial.endswith(self.terminator)):
            text, self.partial = self.partial, b""
            self.received.append(text)
            self.output = self.replies.get(text.rstrip(b"\r\n"), b"")


class FakeUsb:
    """Stands in for gpib.Usb. host_control says whether STANDBY and TAKE_CONTROL work as in Linux."""
    product, serial = 0x709B, "SIMULATED"

    def __init__(self, instruments=None, host_control=False, foreign=0):
        self.instruments = {3: FakeInstrument()} if instruments is None else instruments
        self.host_control, self.foreign = host_control, foreign
        self.replies, self.log = [], []
        self.system, self.ren, self.atn, self.lost = False, False, False, False
        self.listeners, self.talker, self.polling, self.last = set(), None, False, None
        self.closed, self.deaf, self.old_error = False, False, 0

    def close(self):
        self.closed = True

    def control(self, request, value, index, length):
        if request == gpib.GET_READY:
            return bytes.fromhex("40 01 00 01 30 01 1a 03 00 00 78")
        return bytes((0x21,)) + self.state().to_bytes(2, "big") + bytes(5)

    def state(self):
        return (0x20 if self.system else 0) | (0x10 if self.atn else 0) | (4 if self.listeners & {0} else 0)

    def read(self, length, seconds):
        return self.replies.pop(0) if self.replies else None

    def reply(self, kind, error=0, missing=0, extra=b""):
        count = -missing & 0xFFFF
        state = self.state()
        if kind in (0x0C, 0x0D):
            self.old_error = error
        elif kind == 0x09:
            error = self.old_error                                      # as the adapter tested does
        self.replies.append(bytes((kind, state >> 8, state & 255, error, count & 255, count >> 8, 255, 255))
                            + extra + END)

    def write(self, data, seconds):
        if self.deaf:
            return False
        assert len(data) % 4 == 0 and data.endswith(END), data.hex(" ")
        body = data[:-4]
        self.log.append(body)
        {0x01: self.take_control, 0x06: self.standby, 0x08: self.reg_read, 0x09: self.reg_write,
         0x0A: self.do_read, 0x0C: self.do_command, 0x0D: self.do_write, 0x0F: self.ifc}[body[0]](body)
        return True

    def take_control(self, body):
        if self.host_control:
            self.atn = True
        self.reply(0x01)

    def standby(self, body):
        self.atn = False
        self.lost = not self.host_control
        self.reply(0x06)

    def reg_read(self, body):
        held = any(a in self.listeners for a in self.instruments)
        bits = (self.foreign | (gpib.REN if self.ren else 0) | (gpib.ATN if self.atn else 0)
                | (gpib.NDAC if held or (self.atn and self.instruments) else 0))
        self.replies.append(bytes((0x34, bits, 0, 0, 0x35, 1, 0, 0)) + END)

    def reg_write(self, body):
        for i in range(3, 3 + 3 * body[1], 3):
            write = tuple(body[i:i + 3])
            if write == (1, gpib.CMDR, gpib.SET_SC):
                self.system = True
            elif write == (1, gpib.CMDR, gpib.CLEAR_SC):
                self.system = self.ren = self.atn = False
            elif write == (1, gpib.AUXMR, gpib.AUX_SET_REN):
                self.ren = True
            elif write == (1, gpib.AUXMR, gpib.AUX_CLEAR_REN):
                self.ren = False
        self.reply(0x09, extra=bytes((body[1], 0, 0, 0)))

    def ifc(self, body):
        self.atn, self.lost, self.listeners, self.talker = self.system, False, set(), None
        self.reply(0x0F)

    def do_command(self, body):
        count = -body[1] & 0xFF
        assert 1 <= count <= 16
        if self.host_control and not self.atn:
            return self.reply(0x0C, error=2, missing=count)
        if not self.instruments:
            return self.reply(0x0C, error=5, missing=count)
        self.atn = True
        for c in body[4:4 + count]:
            if c == gpib.UNL:
                self.listeners = set()
            elif c == gpib.UNT:
                self.talker = None
            elif c in (gpib.SPE, gpib.SPD):
                self.polling = c == gpib.SPE
            elif 0x20 <= c < 0x3F:
                self.listeners.add(c & 31)
                self.last = "listen", c & 31
            elif 0x40 <= c < 0x5F:
                self.talker = c & 31
                self.last = "talk", c & 31
            elif c >= 0x60:
                role, address = self.last
                if self.instruments[address].secondary != c & 31:
                    self.listeners.discard(address)
                    self.talker = None if role == "talk" else self.talker
            else:
                for a in self.listeners & set(self.instruments):
                    self.instruments[a].commands.append(c)
        self.reply(0x0C)

    def data_problem(self):
        if self.lost:
            return 3
        if self.host_control and self.atn:
            return 2
        self.atn = False
        return 0

    def do_write(self, body):
        count = -(body[1] | body[2] << 8) & 0xFFFF
        error = self.data_problem()
        targets = self.listeners & set(self.instruments)
        if not error and not targets:
            error = 5
        for a in targets if not error else ():
            self.instruments[a].take(body[8:8 + count], body[6] & 8)
        self.reply(0x0D, error, count if error else 0)

    def do_read(self, body):
        count, error, end = -(body[4] | body[5] << 8) & 0xFFFF, self.data_problem(), False
        source, data = self.instruments.get(self.talker), b""
        if not error and source and self.polling:
            data = bytes((0x10 if source.output else 0,))
        elif not error and source and source.silent_reads:
            source.silent_reads -= 1
            error = 10
        elif not error and source and source.output:
            data = source.output[:count]
            if body[1] & 4 and body[2] in data:
                data, end = data[:data.index(body[2]) + 1], True
            source.output = source.output[len(data):]
            if not end and not source.output:
                end = source.eoi
                error = 0 if end or len(data) == count else 10
        elif not error:
            error = 10
        blocks, size = b"", 30 if len(data) > 15 else 15
        for i in range(0, len(data), size):
            blocks += (b"\x37\0" if size == 30 else b"\x36") + data[i:i + size].ljust(size, b"\xAA")
        missing = -(count - len(data)) & 0xFFFF
        state = self.state() | (0x2000 if end else 0)
        self.replies.append(blocks + bytes((0x38, state >> 8, state & 255, error, missing & 255, missing >> 8, 255,
                            255, 0, len(data) % size, 0, 0))
                            # The Linux driver expects this extra status block; the adapter tested leaves it out
                            + (bytes.fromhex("09 00 00 00 00 00 ff ff 02 00 00 00") if self.host_control else b"")
                            + END)


def opened(usb=None, **options):
    usb = usb or FakeUsb()
    bus = Adapter(usb=usb, **options)
    with mock.patch.object(bus, "other_controller", return_value=usb.foreign):
        bus.take_bus()
    return bus, usb


class Sequences(unittest.TestCase):
    def test_finds_out_who_switches_atn(self):
        self.assertEqual(opened(FakeUsb(host_control=False))[0].sequence, "adapter")
        self.assertEqual(opened(FakeUsb(host_control=True))[0].sequence, "host")

    def test_query_works_with_both(self):
        for host in (False, True):
            bus, _ = opened(FakeUsb(host_control=host))
            for ready in (None, 16):
                device = bus.instrument(3, ready_bit=ready)
                self.assertEqual([device.query("*IDN?") for _ in range(3)], ["MAKER,MODEL,0,1"] * 3)

    def test_wrong_sequence_fails(self):
        bus, _ = opened(FakeUsb(host_control=False), sequence="host")
        with self.assertRaises(GpibError):
            bus.instrument(3).query("*IDN?")


class Bus(unittest.TestCase):
    def test_opening_drives_nothing(self):
        usb = FakeUsb()
        Adapter(usb=usb)
        self.assertFalse(usb.system or usb.ren or usb.atn)

    def test_close_lets_go(self):
        bus, usb = opened()
        bus.close()
        self.assertFalse(usb.system or usb.ren or usb.atn)
        self.assertTrue(usb.closed)

    def test_refuses_a_bus_with_another_controller(self):
        usb = FakeUsb(foreign=gpib.REN)
        bus = Adapter(usb=usb)
        with self.assertRaisesRegex(GpibError, "another controller"):
            bus.take_bus()
        self.assertFalse(usb.system)
        bus.take_bus(force=True)
        self.assertTrue(usb.system)

    def test_scan(self):
        for host in (False, True):
            bus, _ = opened(FakeUsb({3: FakeInstrument(), 22: FakeInstrument()}, host_control=host))
            self.assertEqual(bus.scan(), [3, 22])
            self.assertEqual(bus.instrument(22).query("*IDN?"), "MAKER,MODEL,0,1")
        self.assertEqual(opened(FakeUsb({}))[0].scan(), [])

    def test_old_replies_are_dropped_on_opening(self):
        usb = FakeUsb()
        usb.replies = [bytes.fromhex("38 00 74 0a 00 fc ff ff 00 00 00 00")]
        bus, _ = opened(usb)
        self.assertEqual(bus.instrument(3).query("*IDN?"), "MAKER,MODEL,0,1")

    def test_dead_adapter(self):
        bus, usb = opened()
        usb.deaf = True
        with self.assertRaises(AdapterDead):
            bus.lines()
        bus.close()
        self.assertTrue(usb.closed)

    def test_command_needs_the_bus(self):
        with self.assertRaisesRegex(GpibError, "take_bus"):
            Adapter(usb=FakeUsb()).instrument(3).clear()


class Instruments(unittest.TestCase):
    def test_terminators(self):
        for terminator in (b"\n", b"\r", b"\r\n", b""):
            bus, usb = opened()
            bus.instrument(3, terminator=terminator).write("F1")
            self.assertEqual(usb.instruments[3].received, [b"F1" + terminator])

    def test_without_eoi(self):
        bus, usb = opened(FakeUsb({3: FakeInstrument({b"R": b"1.5\n"}, eoi=False)}))
        self.assertEqual(bus.instrument(3, end_byte=10).query("R"), "1.5")
        bus.instrument(3, eoi=False, terminator=b"").write("R")
        self.assertEqual(usb.instruments[3].partial, b"R")

    def test_binary_and_long_replies(self):
        for size in (1, 14, 15, 16, 29, 30, 31, 4095, 4096, 4097, 10000):
            data = bytes(i * 7 & 255 for i in range(size))
            for host in (False, True):
                bus, _ = opened(FakeUsb({3: FakeInstrument({b"D": data})}, host_control=host))
                self.assertEqual(bus.instrument(3).query_bytes("D"), data, size)

    def test_limited_read_has_no_padding(self):
        bus, _ = opened()
        device = bus.instrument(3)
        device.write("*IDN?")
        self.assertEqual(device.read_bytes(7), b"MAKER,M")
        self.assertEqual(device.read_bytes(), b"ODEL,0,1\n")

    def test_long_write_keeps_eoi_for_the_end(self):
        bus, usb = opened()
        data = bytes(range(256)) * 40
        bus.instrument(3, terminator=b"").write(data)
        writes = [m for m in usb.log if m[0] == gpib.WRITE]
        self.assertEqual([m[6] for m in writes], [0, 0, 8])

    def test_slow_reply_outlasts_the_adapter(self):
        bus, usb = opened()
        usb.instruments[3].silent_reads = 2
        self.assertEqual(bus.instrument(3, timeout=60).query("*IDN?"), "MAKER,MODEL,0,1")

    def test_no_reply(self):
        bus, _ = opened()
        with self.assertRaises(GpibTimeout):
            bus.instrument(3, timeout=0).query("SILENT")
        with self.assertRaises(GpibTimeout):
            bus.instrument(3, timeout=0.02, ready_bit=16).query("SILENT")
        self.assertEqual(bus.instrument(3).query("*IDN?"), "MAKER,MODEL,0,1")

    def test_nobody_at_the_address(self):
        bus, _ = opened()
        with self.assertRaisesRegex(GpibError, "no instrument answers at address 9"):
            bus.instrument(9).query("*IDN?")

    def test_secondary_address(self):
        bus, usb = opened(FakeUsb({9: FakeInstrument(secondary=2)}))
        self.assertEqual(bus.instrument(9, 2).query("*IDN?"), "MAKER,MODEL,0,1")
        with self.assertRaises(GpibError):
            bus.instrument(9, 4).query("*IDN?")

    def test_clear_trigger_local_poll(self):
        bus, usb = opened()
        device = bus.instrument(3)
        device.clear(), device.trigger(), device.local()
        self.assertEqual(usb.instruments[3].commands, [gpib.SDC, gpib.GET, gpib.GTL])
        self.assertEqual(device.poll(), 0)
        device.write("*IDN?")
        self.assertEqual(device.poll(), 16)

    def test_bad_addresses(self):
        bus, _ = opened()
        for wrong in ((0,), (31,), (3, 31)):
            with self.assertRaises(ValueError):
                bus.instrument(*wrong)


class CommandLine(unittest.TestCase):
    def run_it(self, *arguments, usb=None):
        out = io.StringIO()
        usb = usb or FakeUsb()
        with mock.patch.object(gpib, "Usb", lambda *a: usb), redirect_stdout(out):
            code = gpib.run(list(arguments))
        return code, out.getvalue()

    def test_query(self):
        self.assertEqual(self.run_it("query", "--addr", "3", "*IDN?"), (0, "MAKER,MODEL,0,1\n"))

    def test_selftest(self):
        for usb in (FakeUsb({}), FakeUsb(), FakeUsb(host_control=True)):
            code, out = self.run_it("selftest", usb=usb)
            self.assertEqual(code, 0, out)

    def test_stress(self):
        code, out = self.run_it("stress", "--addr", "3", "*IDN?", "--count", "20")
        self.assertEqual(code, 0)
        self.assertIn("20 queries, 0 different", out)

    def test_addresses(self):
        self.assertEqual(gpib.parse_address("9:2"), (9, 2))
        self.assertEqual(gpib.parse_address("30"), (30, None))
        for wrong in ("0", "31", "x", "9:31", "1:2:3"):
            with self.assertRaises(Exception):
                gpib.parse_address(wrong)


if __name__ == "__main__":
    unittest.main()
