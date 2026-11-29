"""Protocol and driver tests against simulated devices (no Home Assistant needed)."""

from __future__ import annotations

import struct
import time

import pytest

from custom_components.ble_battery_monitor.drivers import (
    Advertisement,
    DriverError,
    detect,
    konnwei,
    leagend,
)
from custom_components.ble_battery_monitor.drivers.konnwei import (
    Frame,
    KonnweiDriver,
    StreamDecoder,
)
from custom_components.ble_battery_monitor.drivers.leagend import LeagendDriver

from .fakes import bm2_device, bm6_device, konnwei_device, konnwei_reply

BK400_ADV = Advertisement(
    address="B4:00:00:00:12:34",
    name=None,
    manufacturer_data={0x00B4: bytes.fromhex("00001234")},
    service_uuids=["0000fff0-0000-1000-8000-00805f9b34fb"],
)


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(konnwei, "REPLY_TIMEOUT", 0.3)
    monkeypatch.setattr(konnwei, "STREAM_WAIT", 0.6)
    monkeypatch.setattr(konnwei, "STREAM_COLLECT", 0.3)
    monkeypatch.setattr(konnwei, "DOWNLOAD_TIMEOUT", 0.5)


def test_app_hardcoded_frame():
    # The one literal frame in the BK400 app (HexUtil#sendWriteData, "0301").
    assert konnwei.build_request(0x0301).hex().upper() == "40400A00030133D30D0A"


def test_decoder_frames_and_samples_split_across_notifications():
    d = StreamDecoder()
    t = konnwei_reply(0x4B0C, struct.pack("<h", 2345))
    items = d.feed(struct.pack("<HH", 0x4000 | 1265, 0) + t[:5]) + d.feed(t[5:])
    assert items[:2] == [(1, 12.65), (0, 0.0)]
    assert isinstance(items[2], Frame) and items[2].crc_ok and items[2].cmd == 0x4B0C
    w = struct.pack("<H", 0x4000 | 1301)
    assert d.feed(w[:1]) == [] and d.feed(w[1:]) == [(1, 13.01)]


def test_decoder_fake_header_in_samples():
    # A sample word that happens to be 24 24 must not swallow the stream.
    d = StreamDecoder()
    items = d.feed(b"\x24\x24" + struct.pack("<H", 0x4000 | 1250) * 3)
    assert (1, 12.5) in items


def test_detect():
    assert detect(BK400_ADV) == (KonnweiDriver, "BK400")
    wrong_mac = Advertisement(
        "B4:00:00:00:03:7A", None, BK400_ADV.manufacturer_data, BK400_ADV.service_uuids
    )
    assert detect(wrong_mac) is None
    no_fff0 = Advertisement(BK400_ADV.address, None, BK400_ADV.manufacturer_data, [])
    assert detect(no_fff0) is None
    bm6 = Advertisement(
        "50:54:7B:00:00:B6", None, {76: leagend.BM6_IBEACON_PREFIX + b"\x11\x64\x00\x00\xcd"}, []
    )
    assert detect(bm6) == (LeagendDriver, "BM6")
    bm2 = Advertisement(
        "50:54:7B:00:00:B2",
        "Battery Monitor",
        {76: bytes.fromhex("0215655f83caae16a10a702e31f30d58dd8200010002c5")},
        ["0000fff0-0000-1000-8000-00805f9b34fb"],
    )
    assert detect(bm2) == (LeagendDriver, "BM2")
    # Generic FFF0 device with an unrelated name must not be claimed.
    shield = Advertisement(
        "AA:BB:CC:DD:EE:FF", "SHIELD Remote", {}, ["0000fff0-0000-1000-8000-00805f9b34fb"]
    )
    assert detect(shield) is None
    # BM2 by name needs FFF0 too.
    assert detect(Advertisement("AA:BB:CC:DD:EE:FF", "Battery Monitor", {}, [])) is None


async def test_bk400_streaming_read():
    drv = KonnweiDriver("BK400")
    client = konnwei_device(volts=12.65, temp=21.37)
    r = await drv.async_read(client)
    assert r.voltage == 12.65 and r.temperature == 21.4
    assert drv.details.model == "BK400" and drv.details.sw_version == "V2.3"
    sent = [struct.unpack_from(">H", w, 4)[0] for w in client.writes]
    assert sent == [0x0203, 0x0301, 0x0100, 0x0B01, 0x0B0C]
    # Second poll does not re-read device info.
    client2 = konnwei_device()
    await drv.async_read(client2)
    assert 0x0301 not in [struct.unpack_from(">H", w, 4)[0] for w in client2.writes]


async def test_bk400_late_temperature_reply_is_used():
    """Live 2026-11-29: 4B0C came back 5 s after 0B0C, past REPLY_TIMEOUT."""
    drv = KonnweiDriver("BK400")
    drv.logging_enabled = True  # log-state queries go unanswered, keeping the session open
    client = konnwei_device(temp=20.3, temp_delay=0.4, answer={0x0203, 0x0301, 0x0100, 0x0B0C})
    r = await drv.async_read(client)
    assert r.temperature == 20.3


async def test_bk400_temperature_held_briefly(monkeypatch):
    drv = KonnweiDriver("BK400")
    no_temp = {0x0203, 0x0301, 0x0100, 0x0B01}
    assert (await drv.async_read(konnwei_device(temp=19.5))).temperature == 19.5
    r = await drv.async_read(konnwei_device(answer=no_temp))
    assert r.temperature == 19.5 and "temperature_age" in r.extra
    now = time.time()
    monkeypatch.setattr(konnwei.time, "time", lambda: now + konnwei.TEMP_HOLD + 1)
    assert (await drv.async_read(konnwei_device(answer=no_temp))).temperature is None


async def test_bk300_poll_fallback():
    drv = KonnweiDriver("BK400")
    r = await drv.async_read(konnwei_device(volts=13.2, streaming=False, dev_name=b"BK300"))
    assert r.voltage == 13.2
    assert drv.details.model == "BK300"


async def test_silent_device_fails_fast():
    drv = KonnweiDriver("BK400")
    with pytest.raises(DriverError, match="no voltage"):
        await drv.async_read(konnwei_device(answer=set()))


async def test_bootloader_mode_refused():
    drv = KonnweiDriver("BK400")
    client = konnwei_device(mode=1)
    with pytest.raises(DriverError, match="firmware-update"):
        await drv.async_read(client)
    assert len(client.writes) == 1  # nothing after the mode query


async def test_bm6_read():
    r = await LeagendDriver("BM6").async_read(bm6_device(volts=12.81, temp=-5, soc=87, state=2))
    assert (r.voltage, r.temperature, r.soc, r.state) == (12.81, -5.0, 87, "charging")


async def test_bm6_timeout(monkeypatch):
    monkeypatch.setattr(leagend, "REPLY_TIMEOUT", 0.2)
    client = bm6_device()
    client.on_write = lambda *a: None
    with pytest.raises(DriverError, match="no real-time reply"):
        await LeagendDriver("BM6").async_read(client)


@pytest.mark.parametrize(("empty", "writes"), [("then_real", 1), ("resend", 2), ("write_first", 3)])
async def test_bm6_skips_empty_realtime_ack(monkeypatch, empty, writes):
    """d15507ff + zeros is an ack, not 0 V (seen live on a BM6, 2026-11-28)."""
    monkeypatch.setattr(leagend, "REALTIME_GRACE", 0.1)
    client = bm6_device(volts=12.64, temp=7, soc=81, state=0, empty=empty)
    r = await LeagendDriver("BM6").async_read(client)
    assert (r.voltage, r.temperature, r.soc, r.state) == (12.64, 7.0, 81, "ok")
    assert len(client.writes) == writes
    assert not client._callbacks  # unsubscribed afterwards


async def test_bm6_only_empty_replies_is_an_error(monkeypatch):
    monkeypatch.setattr(leagend, "REALTIME_GRACE", 0.05)
    monkeypatch.setattr(leagend, "REPLY_TIMEOUT", 0.4)
    client = bm6_device(empty="always")
    with pytest.raises(DriverError, match="only empty real-time replies"):
        await LeagendDriver("BM6").async_read(client)
    assert len(client.writes) == 3


def test_bm6_parse_rejects_empty_ack():
    with pytest.raises(DriverError, match="empty"):
        leagend.parse_realtime(leagend.EMPTY_REALTIME)
    # The live capture, decrypted: exactly the sentinel.
    assert bytes.fromhex("d15507ff000000000000000000000000") == leagend.EMPTY_REALTIME


def test_leagend_keys_and_published_samples():
    assert (
        bytes([108, 101, 97, 103, 101, 110, 100, 255, 254, 48, 49, 48, 48, 48, 48, 57])
        == leagend.BM6_KEY
    )
    # haxrob: f54f414c... -> 12.68 V, 76 %;  KrystianD: F5508164... -> 12.88 V
    r = leagend.parse_bm2(bytes.fromhex("f54f414c0b0f") + b"\0" * 10)
    assert (r.voltage, r.soc) == (12.68, 76)
    assert leagend.parse_bm2(bytes.fromhex("f550816400fa") + b"\0" * 10).voltage == 12.88
    # per-block IV restart: two identical blocks encrypt identically
    blk = bytes(range(16))
    enc = leagend.encrypt(blk * 2, leagend.BM2_KEY)
    assert enc[:16] == enc[16:] and leagend.decrypt(enc, leagend.BM2_KEY) == blk * 2


async def test_bm2_streaming_read():
    drv = LeagendDriver("BM2")
    client = bm2_device(volts=12.68, soc=76)
    r = await drv.async_read(client)
    assert (r.voltage, r.soc, r.temperature) == (12.68, 76, None)
    assert client.writes == []  # BM2 needs no commands
    assert drv.sensors == frozenset({"voltage", "soc"})


async def test_bm2_silent(monkeypatch):
    monkeypatch.setattr(leagend, "BM2_STREAM_TIMEOUT", 0.3)
    client = bm2_device(interval=10)
    client.start_notify = lambda char, cb: __import__("asyncio").sleep(0)
    with pytest.raises(DriverError, match="no BM2 reading"):
        await LeagendDriver("BM2").async_read(client)


# --- history (device log) ---------------------------------------------------


def test_bm2_history_record_matches_published_vector():
    # KrystianD bit_utils docstring: 4d411111 -> 1236 (12.36 V), k=1, 273, p=1
    (s,) = leagend.parse_bm2_history(bytes.fromhex("4d411111"), newest_ts=1000.0)
    assert (s.ts, s.voltage, s.soc, s.temperature) == (1000.0, 12.36, None, None)


def test_bm2_history_oldest_first_two_minute_steps():
    data = bytes.fromhex("4d411111") * 3
    ts = [s.ts for s in leagend.parse_bm2_history(data + b"\x00", newest_ts=10_000.0)]
    assert ts == [10_000.0 - 240, 10_000.0 - 120, 10_000.0]


def test_bm6_history_matches_published_vector():
    # bmgateway test: 52b4c170 -> 13.23 V, SoC 76, 23 C; newest first; zero slots skipped
    data = bytes.fromhex("52b4c17052b4d16000000000")
    newest, older = reversed(leagend.parse_bm6_history(data, newest_ts=5000.0))
    assert (newest.ts, newest.voltage, newest.soc, newest.temperature) == (5000.0, 13.23, 76, 23.0)
    assert (older.ts, older.voltage, older.soc, older.temperature) == (4880.0, 13.23, 77, 22.0)


def test_bm6_history_request():
    assert leagend.bm6_history_request(3) == bytes.fromhex("d1550500000000030000000000000000")
    with pytest.raises(ValueError):
        leagend.bm6_history_request(0)


@pytest.fixture
def fast_history(monkeypatch):
    monkeypatch.setattr(leagend, "BM2_HISTORY_PAUSE", 0.0)
    monkeypatch.setattr(leagend, "HISTORY_IDLE", 0.4)


async def test_bm2_history_download(fast_history):
    volts = [round(12.40 + i / 100, 2) for i in range(40)]  # 40 records = 10 data blocks
    drv = LeagendDriver("BM2")
    assert drv.supports_history
    client = bm2_device(history=volts, interval=0.01)  # live packets interleave
    samples = await drv.async_read_history(client, since=0)
    assert [s.voltage for s in samples] == volts
    assert samples[-1].ts - samples[0].ts == 39 * 120
    assert drv.history_info["records"] == 40


async def test_bm2_history_empty(fast_history):
    assert await LeagendDriver("BM2").async_read_history(bm2_device(history=[]), since=0) == []


async def test_bm2_history_unanswered_fails_fast(fast_history):
    with pytest.raises(DriverError, match="history download timed out"):
        await LeagendDriver("BM2").async_read_history(bm2_device(history=None), since=0)


async def test_bm6_history_download(fast_history):
    import time

    recs = [(12.70 - i / 100, max(0, 90 - i), 20) for i in range(300)]  # newest first, > 1 page
    drv = LeagendDriver("BM6")
    client = bm6_device(history=recs)
    samples = await drv.async_read_history(client, since=time.time() - 3600)
    assert len(samples) == 256  # one page covers the last hour
    assert samples[-1].voltage == 12.70 and samples[-1].soc == 90
    assert samples[0].voltage == round(12.70 - 2.55, 2)
    samples = await drv.async_read_history(client, since=time.time() - 12 * 3600)
    assert len(samples) == 300  # two pages requested


def test_konnwei_history_support():
    assert KonnweiDriver("BK400").supports_history
    assert not KonnweiDriver("BK300").supports_history


# --- KONNWEI on-device logging -------------------------------------------------

LIVE_4B04 = bytes.fromhex(
    "24241e004b040100fefefd62066b60ea000007000000e004e004e004e004e004e004e004fefef2d70d0a"
)


def test_live_4b04_frame_and_records():
    # Captured from the Pontoon BK400 on 2026-11-24 (1 record, 7 samples at 1/min).
    assert konnwei.find_frame_end(LIVE_4B04 + bytes.fromhex("e044")) == len(LIVE_4B04)
    samples = konnwei.parse_records(LIVE_4B04[6:-4])
    assert [s.voltage for s in samples] == [12.48] * 7
    assert samples[0].ts == 0x6B0662FD and samples[6].ts == 0x6B0662FD + 360


def test_live_schedule_entry_roundtrip():
    entry = konnwei.schedule_entry(0x6B0662FD, 3_600_000, 60_000)
    assert entry.hex() == "fd62066b80ee360060ea000001"  # what we wrote, read back live via 4B03
    assert konnwei.parse_schedules(entry) == [(0x6B0662FD, 3_600_000, 60_000, True)]


def _bk400_logging(log):
    drv = KonnweiDriver("BK400")
    drv.logging_enabled = True
    return drv, konnwei_device(log=log)


async def test_bk400_starts_logging_then_backfills():
    import time

    from .fakes import KonnweiLog

    log = KonnweiLog()
    drv, client = _bk400_logging(log)
    await drv.async_read(client)
    assert drv.log_state["collecting"] is False and drv.history_wanted()
    assert await drv.async_read_history(client, since=0) == []
    ((start, dur, interval, on),) = log.schedules
    assert (dur, interval, on) == (24 * 3_600_000, 300_000, 1) and start > time.time()
    assert log.collecting and not drv.history_wanted()

    # Some hours later: 0B0A turns the running schedule into a record; download, clear, restart.
    log.pending = [12.50, 12.49, 12.47]
    samples = await drv.async_read_history(client, since=0)
    assert [s.voltage for s in samples] == [12.50, 12.49, 12.47]
    assert [s.ts - start for s in samples] == [0, 300, 600]
    assert log.records == [] and log.collecting
    assert log.commands[-5:] == [0x0B09, 0x0B0A, 0x0B04, 0x0B05, 0x0B02]


async def test_bk400_corrupt_download_keeps_log_and_keeps_logging():
    from .fakes import KonnweiLog

    log = KonnweiLog(collecting=True, schedules=[(1, 86_400_000, 300_000, 1)], pending=[12.4])
    log.corrupt = True
    drv, client = _bk400_logging(log)
    with pytest.raises(DriverError, match="no log download"):
        await drv.async_read_history(client, since=0)
    assert 0x0B05 not in log.commands  # never clear what we couldn't read
    assert log.records and log.collecting  # still logging


async def test_bk400_logging_disabled_sends_no_logging_commands():
    from .fakes import KonnweiLog

    log = KonnweiLog()
    drv = KonnweiDriver("BK400")
    client = konnwei_device(log=log)
    await drv.async_read(client)
    assert not drv.history_wanted()
    assert await drv.async_read_history(client, since=0) == []
    assert not set(log.commands) & {0x0B02, 0x0B03, 0x0B04, 0x0B05, 0x0B09, 0x0B0A}


async def test_bk400_clear_unacknowledged_still_returns_samples():
    """Marginal link: the download is good but the 4B05 reply is lost. Keep the data."""
    from .fakes import KonnweiLog

    log = KonnweiLog(
        collecting=True, schedules=[(1_000, 86_400_000, 300_000, 1)], pending=[12.48, 12.47]
    )
    log.drop = {0x0B05}
    drv, client = _bk400_logging(log)
    samples = await drv.async_read_history(client, since=0)
    assert [s.voltage for s in samples] == [12.48, 12.47]
    assert drv.history_info["error"] == "no reply to clear-log"
    assert log.records  # not cleared: the next download repeats them (import skips them)
    assert log.collecting and drv.log_state["collecting"]  # fresh schedule still written


async def test_bk400_link_lost_after_download_still_returns_samples():
    from .fakes import KonnweiLog

    log = KonnweiLog(collecting=True, schedules=[(1_000, 86_400_000, 300_000, 1)], pending=[12.5])
    log.fail = {0x0B05}
    drv, client = _bk400_logging(log)
    samples = await drv.async_read_history(client, since=0)
    assert [s.voltage for s in samples] == [12.5]
    assert drv.history_info["error"].startswith("link lost after download")
    # Schedule state unknown, so it's treated as not logging and rewritten next time.
    assert drv.log_state["collecting"] is False and drv.history_wanted()


async def test_bk400_link_lost_before_download_raises():
    from bleak.exc import BleakError

    from .fakes import KonnweiLog

    log = KonnweiLog(collecting=True, schedules=[(1_000, 86_400_000, 300_000, 1)], pending=[12.5])
    log.fail = {0x0B04}
    drv, client = _bk400_logging(log)
    with pytest.raises(BleakError):
        await drv.async_read_history(client, since=0)
    assert 0x0B05 not in log.commands


async def test_bk400_schedule_not_accepted_is_not_reported_as_logging():
    from .fakes import KonnweiLog

    log = KonnweiLog(collecting=True, schedules=[(1_000, 86_400_000, 300_000, 1)], pending=[12.5])
    log.drop = {0x0B02}
    drv, client = _bk400_logging(log)
    samples = await drv.async_read_history(client, since=0)
    assert len(samples) == 1 and not log.records  # downloaded and cleared
    assert drv.history_info["error"] == "schedule not accepted"
    assert drv.log_state["collecting"] is False and drv.history_wanted()
