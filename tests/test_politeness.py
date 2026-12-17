import asyncio

import pytest

from rb_butler.politeness import HostGate


class FakeTime:
    def __init__(self):
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(round(seconds, 3))
        self.now += seconds
        await asyncio.sleep(0)


async def test_spaces_requests_to_one_host():
    t = FakeTime()
    gate = HostGate(clock=t.clock, sleep=t.sleep)
    starts = []
    for _ in range(3):
        async with gate.slot("https://a.example", 2.0):
            starts.append(t.now)
    assert starts == [0.0, 2.0, 4.0]


async def test_other_hosts_do_not_wait():
    t = FakeTime()
    gate = HostGate(clock=t.clock, sleep=t.sleep)
    async with gate.slot("https://a.example", 5.0):
        pass
    async with gate.slot("https://b.example", 5.0):
        pass
    assert t.sleeps == []
    assert gate.busy() == {"https://a.example", "https://b.example"}
    t.now = 10
    assert gate.busy() == set()


async def test_slow_responses_add_breathing_room():
    t = FakeTime()
    gate = HostGate(clock=t.clock, sleep=t.sleep)
    async with gate.slot("https://a.example", 2.0):
        t.now += 10  # the server took ten seconds
    assert gate.ready_at("https://a.example") == 11.0


async def test_back_off_pushes_the_next_request_out():
    t = FakeTime()
    gate = HostGate(clock=t.clock, sleep=t.sleep)
    gate.back_off("https://a.example", 30)
    assert gate.strikes("https://a.example") == 1
    async with gate.slot("https://a.example", 1.0):
        assert t.now == 30
    gate.forgive("https://a.example")
    assert gate.strikes("https://a.example") == 0


async def test_per_host_limit():
    gate = HostGate(per_host=2)
    active = 0
    peak = 0

    async def hit():
        nonlocal active, peak
        async with gate.slot("https://a.example", 0):
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1

    await asyncio.gather(*(hit() for _ in range(6)))
    assert peak == 2


def test_rejects_zero():
    with pytest.raises(ValueError):
        HostGate(per_host=0)
