"""Resumable replacement-disk rebuild (disk swap) tests.

A rebuild checkpoints after every batch (at most 256 stripes), so a power
loss mid-rebuild is resumed on the next start instead of leaving a
zeros-padded image that reports healthy.  A pending journal intent is
replayed onto the surviving disks *before* the rebuild reads them and is
only cleared once the replacement is fully durable.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.api import create_app
from app.array import XorArray
from app.config import BLOCK_SIZE, Settings
from app.errors import SimulatedRebuildCrash, VolumeCorrupt
from app.journal import Journal
from app.rebuild import SLOT_SIZE, SLOTS, RebuildTracker

from conftest import block, make_settings, read, read_bytes, write

DISKS = ("data0", "data1", "parity")


def rebuild_settings(
    tmp_path,
    *,
    stripes: int = 5,
    batch: int = 2,
    crash_after: int | None = None,
    offline: str | None = None,
) -> Settings:
    return Settings(
        data_dir=tmp_path,
        stripes=stripes,
        offline_disk=offline,
        rebuild_batch_stripes=batch,
        rebuild_crash_after_batches=crash_after,
    )


def seed(client: TestClient, stripes: int) -> None:
    for index in range(stripes):
        assert write(client, index, "data0", block(0x10 + index)).status_code == 200
        assert write(client, index, "data1", block(0xA0 + index)).status_code == 200


def snapshot(client: TestClient, stripes: int) -> dict:
    return {
        (disk, index): read_bytes(client, index, disk)
        for index in range(stripes)
        for disk in DISKS
    }


def test_interrupted_rebuild_resumes_from_checkpoint(tmp_path):
    with TestClient(create_app(rebuild_settings(tmp_path))) as c:
        seed(c, 5)
        expected = snapshot(c, 5)

    (tmp_path / "data1.img").unlink()  # operator swaps in a fresh disk

    # Power loss after the first checkpointed batch (stripes 0-1 of 5).
    with pytest.raises(SimulatedRebuildCrash):
        XorArray(rebuild_settings(tmp_path, crash_after=1))

    state = RebuildTracker(tmp_path / "rebuild.state").load()
    assert state is not None
    assert (state.target, state.confirmed, state.stripes) == ("data1", 2, 5)
    # The partial image shows exactly what the bug used to hide: confirmed
    # batches are in place, everything past the checkpoint is still zeros.
    partial = (tmp_path / "data1.img").read_bytes()
    assert partial[: 2 * BLOCK_SIZE] == b"".join(
        expected[("data1", i)] for i in range(2)
    )
    assert partial[2 * BLOCK_SIZE :] == bytes(3 * BLOCK_SIZE)

    # Restart resumes from the checkpoint instead of reporting healthy.
    with TestClient(create_app(rebuild_settings(tmp_path))) as c:
        status = c.get("/api/status").json()
        assert status["mode"] == "healthy"
        assert status["writable"] is True
        assert status["rebuilt_disks"] == ["data1"]
        rebuild = status["rebuild"]
        assert rebuild["target"] == "data1"
        assert rebuild["resumed_from"] == 2
        assert rebuild["batches"] == 2  # only the missing batches reran
        assert rebuild["batch_stripes"] == 2
        assert rebuild["completed"] is True
        assert snapshot(c, 5) == expected
        assert c.get("/api/verify").json()["consistent"] is True
        # writes are open again once rebuild finished
        assert write(c, 0, "data0", block(0x01)).status_code == 200
    assert not (tmp_path / "rebuild.state").exists()


def test_crash_after_final_checkpoint_only_needs_cleanup(tmp_path):
    with TestClient(create_app(rebuild_settings(tmp_path, stripes=3))) as c:
        seed(c, 3)
        expected = snapshot(c, 3)

    (tmp_path / "data0.img").unlink()

    # Crash after the last batch was checkpointed but before the checkpoint
    # file was removed: nothing is left to rebuild, only to finalize.
    with pytest.raises(SimulatedRebuildCrash):
        XorArray(rebuild_settings(tmp_path, stripes=3, crash_after=2))
    state = RebuildTracker(tmp_path / "rebuild.state").load()
    assert state is not None and state.confirmed == 3

    with TestClient(create_app(rebuild_settings(tmp_path, stripes=3))) as c:
        status = c.get("/api/status").json()
        assert status["rebuild"]["resumed_from"] == 3
        assert status["rebuild"]["batches"] == 0
        assert status["rebuild"]["completed"] is True
        assert snapshot(c, 3) == expected
        assert c.get("/api/verify").json()["consistent"] is True
    assert not (tmp_path / "rebuild.state").exists()


def test_rebuild_replays_pending_journal_and_clears_only_when_complete(tmp_path):
    with TestClient(create_app(rebuild_settings(tmp_path))) as c:
        seed(c, 5)
        confirmed = snapshot(c, 5)
        # Data blocks of stripe 1 landed, parity is stale, then power died.
        response = write(c, 1, "data0", block(0x5E), power_loss="data")
        assert response.status_code == 503

    (tmp_path / "data1.img").unlink()  # disk swapped while the intent is pending

    # First rebuild attempt dies after one checkpointed batch; the journal
    # intent must be retained because the replacement is not durable yet.
    with pytest.raises(SimulatedRebuildCrash):
        XorArray(rebuild_settings(tmp_path, crash_after=1))
    _header, journal_state = Journal(tmp_path / "journal.img").read_header()
    assert journal_state == "prepared"

    with TestClient(create_app(rebuild_settings(tmp_path))) as c:
        status = c.get("/api/status").json()
        assert status["mode"] == "healthy"
        assert status["writable"] is True
        assert status["journal"]["state"] == "clear"
        recovery = status["last_recovery"]
        assert recovery["recovered"] is True
        assert recovery["journal_cleared"] is True
        assert recovery["awaiting_rebuild"] is None
        assert set(recovery["applied_to"]) == {"data0", "data1", "parity"}
        # The journaled stripe was rolled forward on all three disks...
        assert read_bytes(c, 1, "data0") == block(0x5E)
        assert read_bytes(c, 1, "data1") == confirmed[("data1", 1)]
        assert read(c, 1, "parity")["consistent"] is True
        # ...while every other stripe kept its last confirmed bytes.
        for index in range(5):
            if index == 1:
                continue
            for disk in DISKS:
                assert read_bytes(c, index, disk) == confirmed[(disk, index)]
        assert c.get("/api/verify").json()["consistent"] is True

    # A further restart is a clean no-op: nothing left to replay or rebuild.
    with TestClient(create_app(rebuild_settings(tmp_path))) as c:
        status = c.get("/api/status").json()
        assert status["last_recovery"] is None
        assert status["rebuild"] is None
        assert snapshot(c, 5)[("data0", 1)] == block(0x5E)


def test_rebuild_of_parity_disk_resumes(tmp_path):
    with TestClient(create_app(rebuild_settings(tmp_path))) as c:
        seed(c, 5)
        expected = snapshot(c, 5)

    (tmp_path / "parity.img").unlink()
    with pytest.raises(SimulatedRebuildCrash):
        XorArray(rebuild_settings(tmp_path, crash_after=1))

    with TestClient(create_app(rebuild_settings(tmp_path))) as c:
        status = c.get("/api/status").json()
        assert status["rebuilt_disks"] == ["parity"]
        assert status["rebuild"]["resumed_from"] == 2
        assert snapshot(c, 5) == expected
        assert c.get("/api/verify").json()["consistent"] is True


def test_replacement_vanishing_again_restarts_rebuild_from_zero(tmp_path):
    with TestClient(create_app(rebuild_settings(tmp_path))) as c:
        seed(c, 5)
        expected = snapshot(c, 5)

    (tmp_path / "data1.img").unlink()
    with pytest.raises(SimulatedRebuildCrash):
        XorArray(rebuild_settings(tmp_path, crash_after=1))

    # The replacement disk is pulled again before the rebuild finished; its
    # confirmed batches are gone with the file, so the rebuild starts over.
    (tmp_path / "data1.img").unlink()

    with TestClient(create_app(rebuild_settings(tmp_path))) as c:
        status = c.get("/api/status").json()
        assert status["rebuild"]["resumed_from"] == 0
        assert status["rebuild"]["batches"] == 3
        assert snapshot(c, 5) == expected
        assert c.get("/api/verify").json()["consistent"] is True


def test_degraded_start_with_unfinished_rebuild_of_offline_disk(tmp_path):
    with TestClient(create_app(rebuild_settings(tmp_path))) as c:
        seed(c, 5)
        expected = snapshot(c, 5)

    (tmp_path / "data1.img").unlink()
    with pytest.raises(SimulatedRebuildCrash):
        XorArray(rebuild_settings(tmp_path, crash_after=1))

    # A degraded start with the half-rebuilt disk offline leaves the
    # checkpoint and the partial image untouched and still serves reads.
    with TestClient(create_app(rebuild_settings(tmp_path, offline="data1"))) as c:
        status = c.get("/api/status").json()
        assert status["mode"] == "degraded"
        assert status["rebuilt_disks"] == []
        assert status["rebuild"] is None
        for index in range(5):
            result = read(c, index, "data1")
            assert result["source"] == "reconstructed"
        assert snapshot(c, 5) == expected
        assert write(c, 0, "data0", block(1)).status_code == 409
    state = RebuildTracker(tmp_path / "rebuild.state").load()
    assert state is not None and state.confirmed == 2

    # The later healthy start resumes exactly where the crash stopped.
    with TestClient(create_app(rebuild_settings(tmp_path))) as c:
        assert c.get("/api/status").json()["rebuild"]["resumed_from"] == 2
        assert snapshot(c, 5) == expected
        assert c.get("/api/verify").json()["consistent"] is True


def test_degraded_start_with_unfinished_rebuild_of_online_disk_refuses(tmp_path):
    with TestClient(create_app(rebuild_settings(tmp_path))) as c:
        seed(c, 5)

    (tmp_path / "data1.img").unlink()
    with pytest.raises(SimulatedRebuildCrash):
        XorArray(rebuild_settings(tmp_path, crash_after=1))

    # data1 is half-rebuilt (cannot serve reads) and data0 would be offline:
    # two disks are effectively down, so starting degraded must be refused.
    with pytest.raises(VolumeCorrupt):
        XorArray(rebuild_settings(tmp_path, offline="data0"))


def test_rebuild_batch_size_is_capped_at_256(tmp_path):
    with pytest.raises(ValueError, match="REBUILD_BATCH_STRIPES"):
        Settings(data_dir=tmp_path, stripes=4, rebuild_batch_stripes=257)
    with pytest.raises(ValueError, match="REBUILD_BATCH_STRIPES"):
        Settings(data_dir=tmp_path, stripes=4, rebuild_batch_stripes=0)


def test_tracker_torn_latest_slot_falls_back_to_previous_checkpoint(tmp_path):
    path = tmp_path / "rebuild.state"
    tracker = RebuildTracker(path)
    assert tracker.load() is None

    tracker.begin("data1", 10)
    tracker.advance(4)
    latest = tracker.advance(8)
    assert tracker.load() is not None
    assert tracker.load().confirmed == 8

    # Tear the newest slot: the previous checkpoint must survive, so the
    # restart redoes at most the one batch that was in flight.
    raw = bytearray(path.read_bytes())
    raw[latest.seq % SLOTS * SLOT_SIZE] ^= 0xFF
    path.write_bytes(bytes(raw))

    fallen_back = RebuildTracker(path).load()
    assert fallen_back is not None
    assert fallen_back.confirmed == 4

    # With every slot torn the checkpoint is unreadable as a whole.
    raw = bytearray(path.read_bytes())
    for slot in range(SLOTS):
        raw[slot * SLOT_SIZE : slot * SLOT_SIZE + 8] = b"\x00" * 8
    path.write_bytes(bytes(raw))
    tracker = RebuildTracker(path)
    assert tracker.load() is None
    assert tracker.exists()


def test_corrupt_checkpoint_with_all_disks_present_refuses_to_start(tmp_path):
    with TestClient(create_app(make_settings(tmp_path))) as c:
        seed(c, 4)

    # A checkpoint file exists but is undecodable and no disk is missing:
    # the incomplete disk cannot be identified, so refuse to guess.
    (tmp_path / "rebuild.state").write_bytes(b"\xff" * 64)
    with pytest.raises(VolumeCorrupt):
        XorArray(make_settings(tmp_path))


def test_corrupt_checkpoint_with_one_missing_disk_rebuilds_that_disk(tmp_path):
    with TestClient(create_app(make_settings(tmp_path))) as c:
        seed(c, 4)
        expected = snapshot(c, 4)

    (tmp_path / "data1.img").unlink()
    (tmp_path / "rebuild.state").write_bytes(b"\xff" * 64)

    with TestClient(create_app(make_settings(tmp_path))) as c:
        status = c.get("/api/status").json()
        assert status["rebuilt_disks"] == ["data1"]
        assert status["rebuild"]["resumed_from"] == 0
        assert snapshot(c, 4) == expected
        assert c.get("/api/verify").json()["consistent"] is True
    assert not (tmp_path / "rebuild.state").exists()


def test_single_batch_rebuild_still_checkpoints(tmp_path):
    # The default configuration (16 stripes, 256-stripe batches) rebuilds in
    # one batch; a crash before its checkpoint still restarts from zero.
    with TestClient(create_app(make_settings(tmp_path, stripes=4))) as c:
        seed(c, 4)
        expected = snapshot(c, 4)

    (tmp_path / "data1.img").unlink()
    with pytest.raises(SimulatedRebuildCrash):
        XorArray(
            Settings(
                data_dir=tmp_path,
                stripes=4,
                rebuild_crash_after_batches=1,
            )
        )
    state = RebuildTracker(tmp_path / "rebuild.state").load()
    assert state is not None and state.confirmed == 4

    with TestClient(create_app(make_settings(tmp_path, stripes=4))) as c:
        assert c.get("/api/status").json()["rebuild"]["batch_stripes"] == 256
        assert snapshot(c, 4) == expected
        assert c.get("/api/verify").json()["consistent"] is True
