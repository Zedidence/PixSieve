"""
Unit tests for pixsieve/utils/io_probe.py.

Classification logic is tested with crafted ProbeResults; the measurement
itself is exercised with injected readers that emulate a seek-bound drive
(one read at a time, behind a lock) and a parallel one.
"""

import os
import threading
import time
from types import SimpleNamespace

import pytest

from pixsieve.utils import io_probe
from pixsieve.utils.disk_type import Bus, DriveProfile, Media, Tier
from pixsieve.utils.io_probe import ProbeResult


@pytest.fixture(autouse=True)
def _clear_probe_cache():
    io_probe.clear_cache()
    yield
    io_probe.clear_cache()


AMBIGUOUS = DriveProfile('usb', Media.UNKNOWN, Bus.USB)
NETWORK = DriveProfile('nas', Media.UNKNOWN, Bus.NETWORK, is_remote=True)


def _result(gain=6.0, mean_ms=0.2, cached=False):
    return ProbeResult(
        meta_latency_ms=0.1, read_latency_ms=mean_ms, mean_read_ms=mean_ms,
        rand_iops_qd1=1000 / mean_ms, rand_iops_qd8=1000 / mean_ms * gain,
        concurrency_gain=gain, cached_suspect=cached, elapsed_ms=150,
    )


FILES = [f'f{i}' for i in range(300)]


class TestShouldProbe:
    @pytest.mark.parametrize('profile,expected', [
        (AMBIGUOUS, True),
        (NETWORK, True),
        (DriveProfile('r', Media.UNKNOWN, Bus.RAID), True),
        (DriveProfile('h', Media.HDD, Bus.SATA), False),
        (DriveProfile('n', Media.SSD, Bus.NVME), False),
        (DriveProfile('u', Media.SSD, Bus.USB), False),
        (DriveProfile('v', Media.UNKNOWN, Bus.VIRTUAL), False),
        (DriveProfile('o', Media.UNKNOWN, Bus.USB, source='override'), False),
    ])
    def test_cases(self, profile, expected):
        assert io_probe.should_probe(profile, 500) is expected

    def test_small_jobs_are_not_probed(self):
        assert io_probe.should_probe(AMBIGUOUS, io_probe.MIN_FILES - 1) is False


class TestRefineProfile:
    def test_not_warranted(self):
        profile = DriveProfile('h', Media.HDD, Bus.SATA)
        assert io_probe.refine_profile(profile, FILES, probe=lambda f: pytest.fail()) == (profile, None)

    def test_ambiguous_without_concurrency_gain_is_hdd(self):
        refined, info = io_probe.refine_profile(AMBIGUOUS, FILES, probe=lambda f: _result(gain=1.1, mean_ms=0.5))
        assert refined.tier is Tier.HDD_EXTERNAL
        assert info['applied'] is True

    def test_ambiguous_with_slow_reads_is_hdd(self):
        refined, _ = io_probe.refine_profile(AMBIGUOUS, FILES, probe=lambda f: _result(gain=3, mean_ms=9))
        assert refined.media is Media.HDD

    def test_ambiguous_fast_and_parallel_is_ssd(self):
        refined, info = io_probe.refine_profile(AMBIGUOUS, FILES, probe=lambda f: _result(gain=5, mean_ms=0.3))
        assert refined.tier is Tier.SSD_EXTERNAL
        assert 'probe: ssd' in refined.detail

    def test_ambiguous_inconclusive(self):
        refined, info = io_probe.refine_profile(AMBIGUOUS, FILES, probe=lambda f: _result(gain=3, mean_ms=2))
        assert refined == AMBIGUOUS
        assert info['applied'] is False

    def test_network_without_gain_steps_down(self):
        refined, info = io_probe.refine_profile(NETWORK, FILES, probe=lambda f: _result(gain=1.0, mean_ms=3))
        assert refined == NETWORK
        assert info['step'] == -1

    def test_network_with_gain_is_unchanged(self):
        _, info = io_probe.refine_profile(NETWORK, FILES, probe=lambda f: _result(gain=4, mean_ms=3))
        assert info['step'] == 0 and info['applied'] is False

    def test_cached_results_are_ignored(self):
        refined, info = io_probe.refine_profile(AMBIGUOUS, FILES,
                                                probe=lambda f: _result(gain=1, mean_ms=0.01, cached=True))
        assert refined == AMBIGUOUS
        assert info['applied'] is False

    def test_timeout_is_ignored(self):
        refined, info = io_probe.refine_profile(AMBIGUOUS, FILES, probe=lambda f: None)
        assert refined == AMBIGUOUS
        assert info['applied'] is False

    def test_result_cached_per_drive(self):
        calls = []

        def probe(files):
            calls.append(1)
            return _result(gain=1.0)

        io_probe.refine_profile(AMBIGUOUS, FILES, probe=probe)
        io_probe.refine_profile(AMBIGUOUS, FILES, probe=probe)
        assert len(calls) == 1
        io_probe.clear_cache()
        io_probe.refine_profile(AMBIGUOUS, FILES, probe=probe)
        assert len(calls) == 2


@pytest.fixture
def big_files(tmp_path):
    """Four 2 MiB files: 32 distinct 256 KiB zones to read from."""
    paths = []
    for i in range(4):
        p = tmp_path / f'big{i}.bin'
        p.write_bytes(os.urandom(2 * 1024 * 1024))
        paths.append(str(p))
    return paths


class _FakeDevice:
    """
    A drive emulated in virtual time, so results don't depend on sleep()
    granularity or a loaded machine. Pass `clock`, `reader` and `stat` to
    probe_device(). Each thread keeps its own virtual time, starting from
    the latest time any thread has reached; a read advances it by `delay_ms`.
    A serial device serves one read at a time (a seek-bound disk); a
    parallel one serves every thread at once. stat() reports large files,
    so the probe runs with its real zone geometry and phase length and never
    runs out of blocks. The budget is raised only to give the threads real
    time to reach the probe's barrier; it doesn't change what is measured.
    """

    FILE_SIZE = 64 * 1024 * 1024

    def __init__(self, delay_ms, serial):
        self.delay = delay_ms / 1000
        self.serial = serial
        self.prepared = 0
        self._local = threading.local()
        self._lock = threading.Lock()
        self._latest = 0.0
        self._device_free = 0.0
        self.files = [f'/fake/f{i}' for i in range(io_probe._READ_FILES)]

    def clock(self):
        now = getattr(self._local, 'now', None)
        if now is None:
            with self._lock:
                now = self._local.now = self._latest
        return now

    def stat(self, path):
        return SimpleNamespace(st_size=self.FILE_SIZE)

    def prepare(self, paths):
        self.prepared += 1

    def __call__(self, path, offset, size):
        now = self.clock()
        with self._lock:
            begin = max(now, self._device_free) if self.serial else now
            done = begin + self.delay
            if self.serial:
                self._device_free = done
            self._latest = max(self._latest, done)
        self._local.now = done
        return size

    def probe(self, **kwargs):
        return io_probe.probe_device(self.files, reader=self, stat=self.stat, clock=self.clock,
                                     budget_ms=10_000, hard_timeout_ms=10_000, **kwargs)


class TestProbeDevice:
    def test_serial_device_shows_no_concurrency_gain(self):
        result = _FakeDevice(3, serial=True).probe()
        assert result is not None
        assert result.concurrency_gain == pytest.approx(1.0)
        assert result.mean_read_ms == pytest.approx(3.0)
        assert not result.cached_suspect

    def test_parallel_device_shows_concurrency_gain(self):
        result = _FakeDevice(3, serial=False).probe()
        assert result is not None
        assert result.concurrency_gain == pytest.approx(io_probe._CONCURRENCY)

    def test_prepare_called_outside_timing(self):
        device = _FakeDevice(1, serial=False)
        device.probe()
        assert device.prepared == 1 + io_probe._CONCURRENCY

    def test_instant_reads_are_flagged_as_cached(self):
        result = _FakeDevice(0.005, serial=False).probe()
        assert result is not None
        assert result.cached_suspect

    def test_small_files_cannot_be_measured(self, tmp_path):
        files = []
        for i in range(50):
            p = tmp_path / f's{i}.jpg'
            p.write_bytes(b'x' * 10_000)
            files.append(str(p))
        assert io_probe.probe_device(files) is None

    def test_empty_input(self):
        assert io_probe.probe_device([]) is None

    def test_hung_reader_hits_hard_deadline(self, big_files):
        called, release = threading.Event(), threading.Event()

        def hung(path, offset, size):
            called.set()
            release.wait(5)
            return size

        start = time.monotonic()
        try:
            result = io_probe.probe_device(big_files, reader=hung, hard_timeout_ms=150)
            elapsed = time.monotonic() - start
        finally:
            release.set()
        assert called.is_set()
        assert result is None
        assert elapsed < 1.5

    def test_reader_errors_yield_none(self, big_files):
        def broken(path, offset, size):
            raise OSError('gone')
        assert io_probe.probe_device(big_files, reader=broken, budget_ms=500) is None

    def test_default_reader_is_read_only(self, big_files, monkeypatch):
        flags_seen = []
        real_open = os.open

        def spy_open(path, flags, *args, **kwargs):
            flags_seen.append(flags)
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(io_probe.os, 'open', spy_open)
        before = {p: os.path.getmtime(p) for p in big_files}
        io_probe.probe_device(big_files, budget_ms=1000, hard_timeout_ms=3000)
        assert flags_seen
        write_bits = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC
        assert all(f & write_bits == 0 for f in flags_seen)
        assert before == {p: os.path.getmtime(p) for p in big_files}


class TestSampleDirectory:
    def test_limit_and_hidden_dirs(self, tmp_path):
        (tmp_path / 'a').mkdir()
        (tmp_path / '.hidden').mkdir()
        for i in range(5):
            (tmp_path / f'top{i}.jpg').write_bytes(b'x')
            (tmp_path / 'a' / f'nested{i}.jpg').write_bytes(b'x')
            (tmp_path / '.hidden' / f'h{i}.jpg').write_bytes(b'x')

        found = io_probe.sample_directory(str(tmp_path))
        assert len(found) == 10
        assert not any('.hidden' in f for f in found)
        assert len(io_probe.sample_directory(str(tmp_path), limit=3)) == 3

    def test_missing_directory(self, tmp_path):
        assert io_probe.sample_directory(str(tmp_path / 'nope')) == []
