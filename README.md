# ni-gpib-usb

A user-space driver for the National Instruments GPIB-USB-HS adapter: one Python file that needs no kernel
driver and no NI software. It works as a command-line tool and as a Python module, on Linux and macOS.

It isn't affiliated with or endorsed by National Instruments.

## What it works with

| Adapter | USB ID | Status |
|---|---|---|
| NI GPIB-USB-HS | `3923:709b` | tested, on one unit |
| Keithley KUSB-488A | `3923:725c` | untested; add `--untested` to try it |
| Measurement Computing USB-488 | `3923:725d` | untested; add `--untested` to try it |
| NI GPIB-USB-HS+ | `3923:7618` | untested; add `--untested` to try it |
| NI GPIB-USB-B | `3923:702a`, `702b` | not supported: needs firmware loaded first |
| PCI, PCIe and Ethernet models | | not supported: they don't use this protocol |

| Instrument | Status |
|---|---|
| HP/Agilent 53132A counter | tested |

It should work with any IEEE 488.1 instrument, but only those listed are confirmed. The unit tested may not be typical
([PROTOCOL.md](PROTOCOL.md) explains why), so reports about other adapters and instruments are very welcome. Please
include the output of `selftest`, and of `stress` if you have an instrument. Neither shows your serial number.

## Setup

You need Python 3.9 or later and libusb 1.0. There are no Python packages to install.

**Linux:** libusb is often there already. If not, it is `libusb-1.0-0` on Debian and Ubuntu, and `libusb1` on Fedora.
To use the adapter without being root, install the permission rule, then unplug the adapter and plug it back in:

```
sudo cp 60-ni-gpib-usb.rules /etc/udev/rules.d/
sudo udevadm control --reload
```

If your system has the kernel's own `ni_usb_gpib` driver loaded, that driver holds the adapter, and only one of the two
can use it.

**macOS:** `brew install libusb`. Use a Python for the same processor type as your Homebrew.

## Hello, adapter

These three steps prove your setup one layer at a time.

### 1. The adapter alone

Plug the adapter into USB with **nothing on the GPIB side**:

```
$ python3 ni_gpib_usb.py selftest
      NI GPIB-USB-HS, USB 3923:709b
PASS  adapter answers on USB
PASS  no other controller on the bus
PASS  takes the bus: REN and ATN asserted: REN NDAC ATN
      ATN is switched by: the adapter
PASS  REN turns off and on again
PASS  500 USB round trips: 0.31 ms each
      instruments found at: none (expected if nothing is connected)
PASS  lets go of the bus when closed
Self-test passed.
```

This shows that USB, permissions, and the adapter's GPIB chip work. It can't show that the signals reach the connector;
the next step does. "ATN is switched by" can say `the host` on your adapter, and that is fine too.

### 2. One instrument

Connect an instrument, switch it on, and look for it:

```
$ python3 ni_gpib_usb.py scan
3
```

Then ask who it is, using the address you found:

```
$ python3 ni_gpib_usb.py query --addr 3 '*IDN?'
HEWLETT-PACKARD,53132A,0,4613
```

Instruments from before about 1990 often don't know `*IDN?`. Send something from the instrument's manual instead, or
use `read` if it sends readings without being asked.

### 3. Many times over

```
$ python3 ni_gpib_usb.py stress --addr 3 '*IDN?' --count 1000
reference reply: b'HEWLETT-PACKARD,53132A,0,4613\n'
1000 queries, 0 different, 2.4 ms each, slowest 11.6 ms
```

Use a query whose reply never changes. Any differences point to the cable, the connector, or this program.

## Commands

| Command | |
|---|---|
| `list` | adapters on USB, with serial numbers |
| `selftest` | check the adapter |
| `lines` | bus lines asserted now; drives nothing |
| `scan` | addresses where something listens |
| `query --addr N TEXT...` | send each text and print its reply |
| `write --addr N TEXT...` | send text |
| `read --addr N` | print a reply without sending anything |
| `stress --addr N TEXT` | repeat a query and count differences |
| `poll`, `clear`, `trigger`, `local` `--addr N` | serial poll, device clear, trigger, return to front panel |
| `wait-srq` | wait for an instrument to request service |

Options that choose the adapter (`--serial`, `--untested`, `--sequence`, `--force`) go before the command. The rest go
after it. `--help` after a command lists its options.

### When an instrument is different

| If the instrument | use |
|---|---|
| wants a different line ending | `--terminator cr`, `crlf` or `none` |
| ends replies with a line feed but no EOI | `--end-byte 10` |
| objects to EOI | `--no-eoi` |
| has a secondary address | `--addr 9:2` |
| follows IEEE 488.2 | `--ready-bit 16`: waits for the reply by polling, so timeouts are exact |
| sends binary data | `--output FILE` |

Don't use `--ready-bit 16` unless the manual says bit 4 of the status byte means "message available". Older instruments
use that bit for other things.

## From Python

```python
from ni_gpib_usb import Adapter, GpibError

with Adapter() as bus:
    bus.take_bus()
    counter = bus.instrument(3, ready_bit=16, timeout=5)
    print(counter.query("*IDN?"))
    raw = counter.query_bytes(":FETCH:FREQ?")
```

`Instrument` has `write`, `read`, `query`, `read_bytes`, `query_bytes`, `poll`, `clear`, `trigger` and `local`.
`Adapter` has `scan`, `lines`, `wait_srq`, `clear_all`, `local_lockout`, `remote_enable`, and `command` for raw GPIB
command bytes. [examples/log_readings.py](examples/log_readings.py) logs a reading at intervals to a CSV file.

An `Adapter` isn't safe to share between threads.

## If it doesn't work

| Message | Likely cause |
|---|---|
| `no adapter found` | not plugged in, or a model this doesn't know. Check for `3923:` in `lsusb` |
| `couldn't open it (LIBUSB_ERROR_ACCESS)` | the permission rule isn't installed, or the adapter wasn't replugged after it was |
| `another program or driver is using the adapter` | another copy of this program, or the kernel's GPIB driver |
| `nothing on the bus responded` | the instrument is off, or the connector isn't fully seated. The adapter's plug often hits the instrument's case; a short GPIB cable solves that |
| `no instrument answers at address N` | wrong address. Try `scan` |
| `no complete reply` | the instrument had nothing to say, or doesn't end its replies with EOI; see `--end-byte` |
| `another controller is driving this bus` | a second GPIB adapter is connected. Remove it; a bus can have only one controller |
| a pause of up to 15 s | see below |

**The adapter can look dead when it isn't.** The one tested ignores the timeout it is sent for reads: if nothing
answers, it does nothing else for 14.8 s, and then carries on normally. This program waits for that, including when the
previous program was killed in mid-read. It isn't necessary to unplug the adapter unless the program says so. With
`--ready-bit`, a missing reply never starts such a read.

## Limits

- It always acts as the bus's controller. It can't act as an instrument, pass control, or run parallel polls.
- Replies over about 240 bytes, secondary addresses, several instruments on one bus, and `--sequence host` have been
  tested only against the simulated adapter in `tests/`.
- It hasn't been tried on Windows.

## Tests

```
python3 -m unittest discover tests
```

These use a simulated adapter and need no hardware. `selftest` and `stress` are the tests for real hardware.

## Credits and license

The adapter's USB protocol was learned from the Linux kernel's `ni_usb` GPIB driver by Frank Mori Hess and contributors,
and the chip setup follows it. They haven't endorsed this project.

GPL-2.0, the same license as that driver. See [LICENSE](LICENSE).
