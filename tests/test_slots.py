"""The gate that reads its limit live."""

import asyncio

from nc_backup.jobs.slots import Slots


def _run(limit, scenario):
    async def main():
        gate = Slots(lambda: limit[0])
        running, order = set(), []

        async def hold(name, release):
            async with gate:
                running.add(name)
                order.append(name)
                await release.wait()
            running.discard(name)

        async def settle():
            for _ in range(5):
                await asyncio.sleep(0)

        await scenario(gate, hold, running, order, settle)

    asyncio.run(main())


def test_a_changed_limit_holds_for_the_next_holder():
    limit = [1]

    async def scenario(gate, hold, running, order, settle):
        releases = {n: asyncio.Event() for n in "abcd"}
        tasks = [asyncio.ensure_future(hold(n, releases[n])) for n in "abcd"]
        await settle()
        assert running == {"a"}

        limit[0] = 3  # raised: waiters come in once woken, in order
        gate.wake()
        await settle()
        assert running == {"a", "b", "c"}

        limit[0] = 1  # lowered: nobody new until the holders are down to it
        releases["a"].set()
        releases["b"].set()
        await settle()
        assert running == {"c"}
        releases["c"].set()
        await settle()
        assert running == {"d"} and order == list("abcd")
        releases["d"].set()
        await asyncio.gather(*tasks)

    _run(limit, scenario)


def test_a_waiter_that_is_cancelled_takes_no_slot():
    limit = [1]

    async def scenario(gate, hold, running, order, settle):
        releases = {n: asyncio.Event() for n in "abc"}
        a, b, c = (asyncio.ensure_future(hold(n, releases[n])) for n in "abc")
        await settle()
        b.cancel()
        await settle()
        releases["a"].set()
        await settle()
        assert running == {"c"}
        releases["c"].set()
        await asyncio.gather(a, c)
        assert b.cancelled()

    _run(limit, scenario)


def test_a_limit_below_one_still_lets_one_in():
    limit = [0]

    async def scenario(gate, hold, running, order, settle):
        release = asyncio.Event()
        task = asyncio.ensure_future(hold("a", release))
        await settle()
        assert running == {"a"}
        release.set()
        await task

    _run(limit, scenario)
