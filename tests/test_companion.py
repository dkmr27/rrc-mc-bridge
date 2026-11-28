"""Companion client against the fake frame server."""

import asyncio

from fake_companion import FakeCompanion

from rrc_mc_bridge.config import hashtag_secret, scope_key
from rrc_mc_bridge.meshcore_link import ChannelSpec, CompanionClient, CompanionError


def test_setup_drain_receive_send():
    async def go():
        fake = FakeCompanion()
        port = await fake.start()
        fake.queue_channel_message(1, "old: backlog")
        c = CompanionClient("127.0.0.1", port)
        await c.connect()
        assert await c.start() == "rrc-bridge"
        await c.set_path_hash_bytes(2)
        assert fake.path_hash_mode == 1  # mode 1 = 2-byte hashes
        await c.set_path_hash_bytes(3)
        assert fake.path_hash_mode == 2
        await c.set_channel(ChannelSpec(1, "#rrc-test", hashtag_secret("#rrc-test")))
        await c.set_scope("#au-nsw", scope_key("#au-nsw"))
        assert fake.default_scope == ("#au-nsw", scope_key("#au-nsw"))
        assert fake.scope_override == scope_key("#au-nsw")
        assert await c.drain_backlog() == 1

        got = []

        async def handler(msg):
            got.append(msg)

        task = asyncio.create_task(c.receive_loop(handler))
        fake.queue_channel_message(1, "alice: hi")
        fake.push_msg_waiting()
        for _ in range(50):
            if got:
                break
            await asyncio.sleep(0.02)
        assert [(m.slot, m.raw_text) for m in got] == [(1, "alice: hi")]

        await c.send_channel_text(1, "<bob> hello")
        assert fake.sent == [(1, "<bob> hello")]

        await c.close()
        task.cancel()
        await fake.stop()

    asyncio.run(go())


def test_path_hash_readback_mismatch_fails():
    async def go():
        fake = FakeCompanion()
        port = await fake.start()
        orig = fake._reply

        def stuck(cmd, d):  # companion accepts the command but keeps 1-byte hashes
            if cmd == 61:
                return [bytes([0])]
            return orig(cmd, d)

        fake._reply = stuck
        c = CompanionClient("127.0.0.1", port)
        await c.connect()
        await c.start()
        try:
            await c.set_path_hash_bytes(2)
            raise AssertionError("expected CompanionError")
        except CompanionError as e:
            assert "read-back" in str(e)
        await c.close()
        await fake.stop()

    asyncio.run(go())
