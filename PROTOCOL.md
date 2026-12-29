# How the GPIB-USB-HS works

NI doesn't publish this protocol. What follows comes from two places, marked throughout:

- **[L]** the Linux kernel's `drivers/gpib/ni_usb`
- **[M]** measured on one GPIB-USB-HS (`3923:709b`, device release 1.01) with an HP 53132A at address 3

## The parts

The adapter holds a USB controller running NI's firmware and a GPIB chip that looks like NI's TNT4882 [L]. The host sends short
messages over USB. The firmware carries them out, driving the chip through whole transfers, so the host never deals with
single bytes on the bus. A few messages write the chip's registers directly.

| Endpoint | Use |
|---|---|
| control | readiness and state |
| `0x02` bulk out | messages to the adapter |
| `0x84` bulk in | one reply to each message |
| `0x81` interrupt in | state changes; not used here |
| `0x06`, `0x88` bulk | not used here |

The HS+ uses `0x01` and `0x82` for the messages and replies [L].

## GPIB in one minute

Eight data lines are shared by everyone, and three handshake lines (DAV, NRFD, NDAC) make each byte wait for the slowest
listener. The other five are for control:

| Line | Meaning when asserted |
|---|---|
| ATN | the bytes on the bus are commands, not data |
| IFC | everyone, stop and reset your bus interface |
| REN | instruments may be put under remote control |
| SRQ | some instrument wants attention |
| EOI | with data: this is the last byte |

A controller asserts ATN, sends commands saying who talks and who listens, releases ATN, and the data flows. To address:
`0x20 + address` is listen, `0x40 + address` is talk, `0x3F` is unlisten, `0x5F` is untalk. The adapter's own address is 0.

## Messages

Each message is padded with zeros to a multiple of 4 bytes and followed by `04 00 00 00`. Send exactly one per USB transfer:
putting three messages in one transfer, each without its own ending, stopped the adapter [M].

| First byte | Message | Rest |
|---|---|---|
| `01` | take control (assert ATN) | 1 = in step with the handshake, 0 = at once; `00 00` |
| `06` | standby (release ATN) | `00 00 00` |
| `08` | read registers | count, then (group, register) for each |
| `09` | write registers | count, `00`, then (group, register, value) for each |
| `0a` | read data | end mode, end byte, timeout, count (2 bytes), `00 00`, then a `09` message; see below |
| `0c` | send GPIB commands | count (1 byte), `00`, timeout, then up to 16 command bytes |
| `0d` | write data | count (2 bytes), timeout, `00 00`, `08` to end with EOI or `00`, `00`, then the data |
| `0f` | pulse IFC | `00 00 00` |

Counts are negative, low byte first: 6 bytes is `fa ff`.

A read carries a second message that writes two chip commands: `51`, hold off the next byte, and `55`, clear the end flag.
End mode `00` ends only on EOI or the count. `04` also ends on the end byte, and `10` added to that compares all
8 bits. With end mode `00`, the end byte must be `00` too [L].

### Replies

Most replies are one 8-byte status block and `04 00 00 00`:

| Byte | |
|---|---|
| 0 | the message type |
| 1, 2 | state word, high byte first |
| 3 | error code |
| 4, 5 | bytes *not* transferred, negative, low byte first |
| 6, 7 | not known |

Bytes 4 and 5 mean something only after a transfer. After other messages they hold leftovers.

State bits used here: `0x2000` a read ended by EOI or the end byte, `0x0020` controller, `0x0010` ATN asserted, `0x0008` talker,
`0x0004` listener.

| Error | Meaning |
|---|---|
| 0 | none |
| 1 | stopped by the host [L] |
| 2 | ATN in the wrong state [L] |
| 3 | the adapter isn't addressed to talk or listen |
| 4 | bad end mode [L] |
| 5 | nothing on the bus responded |
| 8 | no listener [L]; the adapter tested sends 5 instead [M] |
| 10 | timed out |

A **register read** replies with `34`, up to three values, padding, `35`, the count modulo 3, padding, then the usual
ending. A **register write** adds the number of writes done after the status block. Judge it by that number: its error code can be left
over from the last transfer. After a command that nothing answered, a register write that worked still said 5 [M].

A **data read** replies with blocks, then a status block of type `38`. A block is `36` and 15 bytes, or `37 00` and 30
bytes. The last one is padded, not always with zeros, so take the length from the status block: the count asked for
minus the count not transferred. After `38` come 4 more bytes, the second being the number of valid bytes in the last block [L].
Linux also expects a status block for the embedded register write there; the adapter tested leaves it out [M].

### Timeouts

The timeout is a code, from `f1` (10 µs) through `fb` (1 s), `fc` (3 s), `fd` (10 s) and `ff` (100 s) to `02` (1000 s) [L].

The adapter tested treats it loosely [M]:

| Transfer | Asked for | Took |
|---|---|---|
| read with nobody talking | 1 ms, 10 ms, 100 ms, 300 ms, 1 s | 14.76 s every time |
| write with nobody listening | 0.3 s, 1 s, 3 s, 10 s | 0.73, 2.43, 7.29, 24.3 s |

Until a transfer ends, the adapter accepts no other message, although it still answers on the control endpoint. This looks
just like a crash. Setting the USB configuration again, a USB port reset, and the stop request (`20`) didn't shorten it. Waiting ends it:
the overdue reply arrives with error 10, and the adapter works normally. A new program must expect such a late reply from
an earlier one. This driver sends a register read when it opens the adapter and discards everything until that is
answered.

A reply slower than 14.8 s still arrives if you simply read again after the timeout. A 20 s measurement did [M].

### Control requests

All are vendor requests, device to host (`0xC0`):

| Request | Value | Reply |
|---|---|---|
| `40` ready? | 0 | ready when byte 6, 7 or 10 isn't zero [L] |
| `41` serial number | 0 | `41`, then 4 bytes, low byte first [L] |
| `21` state | `0x200` | a status block |
| `20` stop | 0 | a status block |

## Starting up

1. Wait until request `40` says ready.
2. Reset and set up the GPIB chip with 26 register writes in one message [L]. They are listed with their purposes in
   `_set_up_chip`. Two are to registers whose purpose nobody has published. **Until this is done, all eight bus lines read as asserted** [M].
3. Read register `1f` a few times. Its bits are REN, IFC, SRQ, EOI, NRFD, NDAC, DAV, ATN from bit 0 up. REN, IFC
   or ATN here means that another controller has the bus.
4. Become system controller: write `03` to register `1c`, then `16` to `0a`.
5. Pulse IFC with message `0f`. The adapter is now the active controller, with ATN asserted.
6. Assert REN: write `1f` to register `0a`.

To let go: standby, then write `17`, `16` and `14` to register `0a` and `02` to `1c`.

## Who switches ATN?

This is where the adapter tested differs from the Linux driver. Linux sends *standby* before data and *take control* before
the next commands. On this adapter [M]:

- After *standby* (`06`), the adapter forgets that it is the talker or listener, so the transfer fails with error 3.
- After that, or after any data transfer, *take control* (`01`) does nothing: ATN stays released.
- Without either message everything works. The firmware releases ATN when a data message starts and asserts it when a command
  message starts.

The Linux driver has worked for others for years, so units must exist that behave as it expects. Whether this one has different
firmware or isn't a genuine NI product isn't known. The driver tests for the difference: in `take_bus` it sends *standby*
and *take control*, and looks at whether ATN comes back. If it does, it uses Linux's messages (`host`); if not, it leaves ATN
to the adapter (`adapter`). A new IFC pulse then repairs the state. **Only `adapter` has been tried on real hardware.**

## Finding instruments

Address a listener, send *standby*, and look at the lines. With ATN released, only an addressed listener holds NDAC. Since *standby*
upsets the adapter tested, IFC is pulsed again before each address.

## One query, byte by byte

`*IDN?` to address 3, captured from the adapter [M]. `>` is to the adapter, `<` from it.

Commands: unlisten, adapter talks, 3 listens. The state afterward, `0078`, includes controller, ATN and talker.

```
> 0c fd 00 fb 3f 40 23 00 04 00 00 00
< 0c 00 78 00 00 00 ff ff 04 00 00 00
```

Write 6 bytes ending with EOI: `*IDN?` and a line feed. In the reply the error is 0 and nothing was left over. ATN is now released.

```
> 0d fa ff fc 00 00 08 00 2a 49 44 4e 3f 0a 00 00 04 00 00 00
< 0d 00 68 00 00 00 00 00 04 00 00 00
```

Commands: unlisten, adapter listens, 3 talks.

```
> 0c fd 00 fb 3f 20 43 00 04 00 00 00
< 0c 00 6c 00 00 00 ff ff 04 00 00 00
```

Read up to 4096 bytes (`00 f0`).

```
> 0a 00 00 fd 00 f0 00 00 09 02 00 01 0a 51 01 0a 55 00 00 00 04 00 00 00
< 37 00 48 45 57 4c 45 54 54 2d 50 41 43 4b 41 52 44 2c 35 33 31 33 32 41 2c 30 2c 34 36 31 33 0a
  38 20 6c 00 1e f0 ff ff e0 1e 00 00 04 00 00 00
```

One 30-byte block holds `HEWLETT-PACKARD,53132A,0,4613` and a line feed. Its status has state `206c`: the reply ended
with EOI. The count left over is `f01e`, or 4066, and 4096 - 4066 = 30 bytes.
