"""Offline checks for group booking. No real bot token, payment or Telegram connection."""
import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import bot as b


def message(uid=31, text="17", group=True):
    m = Mock(spec=b.Message)
    m.chat = SimpleNamespace(type="supergroup" if group else "private", id=-1001 if group else uid)
    m.from_user = SimpleNamespace(id=uid, full_name="Test", is_bot=False)
    m.text, m.sender_chat, m.reply_to_message = text, None, None
    m.photo, m.document = None, None
    m.answer, m.reply, m.bot = AsyncMock(), AsyncMock(), AsyncMock()
    return m


def config(*ranges, base=None):
    return dict(
        base=base, title="Тест", subtitle="", sbp_phone="TEST_ONLY", sbp_name="Test", sbp_comment="",
        variants=[dict(name=f"Вариант {i}", from_n=a, to_n=z, price=i * 10, minutes=10, prizes="")
                  for i, (a, z) in enumerate(ranges, 1)],
    )


def contest(*ranges):
    st = b.empty_state()
    b.start_contest(st, config(*(ranges or [(17, 17)])))
    b.set_post(st, -1001, 21, False)
    return st


def receipt(key="one"):
    return {"id": key, "unique": key, "kind": "document"}


class Booking(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.t = datetime(2026, 12, 1, 15, 0, tzinfo=b.MSK)
        env = patch.multiple(b, ADMIN_IDS=frozenset({101}), BOT_USERNAME="example_bot",
                             now=lambda: self.t, publish_lock=asyncio.Lock())
        env.start()
        self.addCleanup(env.stop)

    def test_expiry(self):
        st = contest()
        order, _ = b.reserve(st, message(), [17])
        self.assertEqual(b.local(order.first["until"]), self.t + timedelta(minutes=10))
        self.assertEqual(st["variants"][0]["free"], [])
        self.assertNotIn("СТОП", b.status_text(st))
        b.expire(st, self.t + timedelta(seconds=599))
        self.assertFalse(st["variants"][0]["free"])
        b.expire(st, self.t + timedelta(seconds=600))
        self.assertEqual(st["variants"][0]["free"], [17])
        self.assertIsNone(b.receive(st, 31, receipt())[0])

    def test_checks_then_live(self):
        st = contest((17, 17), (18, 18))
        self.assertEqual([r[0].text for r in b.variant_kb(st).inline_keyboard], ["Вариант 1", "Вариант 2"])
        for uid, number in [(31, 17), (32, 18)]:
            order, _ = b.reserve(st, message(uid), [number])
            self.assertIsNotNone(order)
            self.assertEqual(b.phase(st), "collect")
            b.receive(st, uid, receipt(str(uid)))
        b.expire(st, self.t + timedelta(days=1))
        self.assertIn("СТОП", b.status_text(st))
        self.assertIsNone(b.variant_kb(st))
        pending = b.orders(st, status="pending")
        self.assertEqual(len(b.decide(st, "approveall", b.snapshot(pending), 101)), 2)
        self.assertEqual(b.phase(st), "ready")
        self.assertIn("прямом эфире", b.status_text(st))

    def test_rejection_reopens_only_one_number(self):
        st = contest((17, 18))
        b.reserve(st, message(), [17])
        b.reserve(st, message(32), [18])
        first, _ = b.receive(st, 31, receipt())
        self.assertIsNone(b.receive(st, 32, receipt())[0])
        b.receive(st, 32, receipt("two"))
        self.assertEqual(b.phase(st), "review")
        b.decide(st, "reject", first.id, 101)
        self.assertEqual(b.phase(st), "collect")
        self.assertEqual(st["variants"][0]["free"], [17])
        self.assertEqual(b.orders(st, 32)[0].status, "pending")

    def test_shared_ranges(self):
        st = contest((10, 20), (17, 19))
        self.assertIsNone(b.reserve(st, message(), [17])[0])
        b.select_variant(st, -1001, 31, 1)
        self.assertIsNone(b.reserve(st, message(32), [17])[0])
        order, _ = b.reserve(st, message(), [17])
        self.assertEqual(order.vi, 1)
        self.assertFalse(st["selections"])
        self.assertIsNone(b.reserve(st, message(), [18])[0])
        self.assertIn(17, st["variants"][0]["free"])

    def test_group_scope_and_admin(self):
        st = contest()
        outsider = message()
        outsider.chat.id = -1002
        for m in (outsider, message(101)):
            self.assertIsNone(b.reserve(st, m, [17])[0])
        self.assertEqual(st["variants"][0]["free"], [17])
        self.assertIsNone(b.variant_kb(st))
        self.assertNotIn("TEST_ONLY", b.status_text(st))

    def test_archive_and_race(self):
        st = contest()
        d = config((1, 2), base=st["contest_id"])
        order, _ = b.reserve(st, message(), [17])
        self.assertEqual(b.start_contest(st, d), 0)
        b.receive(st, 31, receipt())
        self.assertEqual(b.start_contest(st, d), 0)
        b.decide(st, "ok", order.id, 101)
        self.assertEqual(b.start_contest(st, d), 1)
        self.assertIn("17", st["past_contests"][0]["variants"][0]["sold"])
        self.assertEqual(st["variants"][0]["free"], [1, 2])
        self.assertEqual(b.start_contest(st, d), 0)

    async def test_group_text_and_private_link(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(b, "store", b.Store(folder)):
            await b.store.run(lambda st: st.update(contest()))
            m = message()
            await b.text_handler(m)
            m.reply.assert_awaited_once()
            link = m.reply.await_args.kwargs["reply_markup"].inline_keyboard[0][0].url
            self.assertNotIn("TEST_ONLY", m.reply.await_args.args[0])
            self.assertIn("?start=receipt_", link)
            for uid in (32, 31):
                dm = message(uid, "/start " + link.split("?start=")[1], False)
                await b.start(dm, AsyncMock())
                self.assertEqual("TEST_ONLY" in dm.answer.await_args.args[0], uid == 31)
            m.photo = [SimpleNamespace(file_id="file", file_unique_id="unique")]
            await b.check_file(m)
            self.assertEqual(b.phase(await b.store.run()), "collect")
            dm.photo = m.photo
            await b.check_file(dm)
            self.assertEqual(b.phase(await b.store.run()), "review")

    async def test_race_and_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            store = b.Store(folder)
            await store.run(lambda st: st.update(contest()))
            results = await asyncio.gather(*(
                store.run(lambda st, uid=uid: b.reserve(st, message(uid), [17])) for uid in (31, 32)
            ))
            self.assertEqual(sum(r[0] is not None for r in results), 1)
            saved = await b.Store(folder).run()
            self.assertEqual(len(b.orders(saved)), 1)
            self.assertEqual(saved["variants"][0]["free"], [])

    async def test_pin_and_edit_same_message(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(b, "store", b.Store(folder)):
            m = message(101, "/setgroup")
            m.answer.return_value = SimpleNamespace(message_id=55)
            await b.set_group(m)
            await b.set_group(m)
            self.assertEqual(m.bot.pin_chat_message.await_count, 2)
            self.assertEqual(m.bot.pin_chat_message.await_args.kwargs["message_id"], 55)
            await b.store.run(lambda st: b.start_contest(st, config((1, 33))))
            await b.store.run(lambda st: b.reserve(st, message(), [17]))
            await b.publish(m.bot)
            edit = m.bot.edit_message_text.await_args.kwargs
            self.assertEqual(edit["message_id"], 55)
            self.assertIn("1–16, 18–33", edit["text"])

    async def test_admin_has_no_buyer_keyboard(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(b, "store", b.Store(folder)):
            await b.store.run(lambda st: st.update(contest((1, 3), (4, 6))))
            m = message(101, "/start", False)
            await b.start(m, AsyncMock())
            await b.status(m)
            self.assertEqual(m.answer.await_count, 2)
            for call in m.answer.await_args_list:
                self.assertIs(call.kwargs["reply_markup"], b.ADMIN_KB)


if __name__ == "__main__":
    unittest.main()
