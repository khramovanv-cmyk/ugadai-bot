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


class PrizeTickets(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = b.Store(folder.name)
        env = patch.multiple(b, ADMIN_IDS=frozenset({101}), BOT_USERNAME="example_bot",
                             store=self.store, publish_lock=asyncio.Lock())
        env.start()
        self.addCleanup(env.stop)

    def draft(self, st, text="17 Winner", vi=None):
        return dict(base=st.get("contest_id"), rows=b.parse_gifts(text), vi=vi)

    def test_batch_is_atomic_and_checks_variant(self):
        st = contest((16, 17), (17, 18))
        self.assertFalse(b.issue_gifts(st, self.draft(st), 101)[0])
        self.assertFalse(b.issue_gifts(st, self.draft(st, "16 One, 16 Two"), 101)[0])
        self.assertFalse(b.issue_gifts(st, self.draft(st, "16 One\n19 Two"), 101)[0])
        self.assertFalse(b.issue_gifts(st, self.draft(st, "18 Two", 0), 101)[0])
        self.assertFalse(b.orders(st))
        self.assertTrue(b.issue_gifts(st, self.draft(st, vi=1), 101)[0])
        self.assertFalse(b.issue_gifts(st, self.draft(st, vi=1), 101)[0])
        self.assertFalse(b.issue_gifts(st, self.draft(st), 101)[0])
        self.assertEqual(st["variants"][0]["free"], [16, 17])
        self.assertTrue(b.issue_gifts(st, self.draft(st, "16 One\n18 @someone"), 101)[0])
        self.assertEqual(len(b.orders(st, status="gift")), 3)
        self.assertEqual(st["variants"][1]["sold"]["17"]["verified_by"], 101)
        self.assertEqual(st["variants"][0]["free"], [17])

    def test_no_payment_or_expiry_and_manual_review(self):
        st = contest((16, 17))
        b.reserve(st, message(), [16])
        self.assertTrue(b.issue_gifts(st, self.draft(st), 101)[0])
        gift, = b.orders(st, status="gift")
        self.assertEqual(gift.amount, 0)
        self.assertNotIn("paid_at", gift.first)
        self.assertNotIn("check_file_id", gift.first)
        self.assertEqual(b.phase(st), "collect")
        self.assertFalse(b.orders(st, status="verified"))
        b.receive(st, 31, receipt())
        b.expire(st, b.now() + timedelta(days=2))
        self.assertEqual(b.phase(st), "review")
        self.assertIn("СТОП", b.status_text(st))
        self.assertNotIn("Winner", b.status_text(st))
        self.assertFalse(b.decide(st, "reject", gift.id, 101))
        pending = b.orders(st, status="pending")
        self.assertEqual([o.numbers for o in pending], [[16]])
        self.assertEqual(len(b.decide(st, "approveall", b.snapshot(pending), 101)), 1)
        self.assertEqual(b.phase(st), "ready")
        self.assertEqual(len(b.orders(st, status="verified")), 1)
        self.assertEqual(len(b.orders(st, status="gift")), 1)

    def test_occupied_and_stale(self):
        st = contest((16, 17))
        draft = self.draft(st, "16 First, 17 Second")
        self.assertFalse(b.issue_gifts(st, draft, 31)[0])
        order, _ = b.reserve(st, message(), [17])
        for stage in ("open", "pending", "verified"):
            if stage == "pending":
                b.receive(st, 31, receipt())
            if stage == "verified":
                b.decide(st, "ok", order.id, 101)
            self.assertFalse(b.issue_gifts(st, draft, 101)[0])
            self.assertEqual(st["variants"][0]["free"], [16])
            self.assertEqual(b.orders(st, 31)[0].status, stage)
        fresh = contest((16, 17))
        self.assertFalse(b.issue_gifts(fresh, draft, 101)[0])
        self.assertEqual(fresh["variants"][0]["free"], [16, 17])

    async def test_gift_vs_buyer_one_owner(self):
        st = contest()
        await self.store.run(lambda data: data.update(st))
        gift, buyer = await asyncio.gather(
            self.store.run(lambda data: b.issue_gifts(data, self.draft(st), 101)),
            self.store.run(lambda data: b.reserve(data, message(), [17])),
        )
        self.assertEqual(int(gift[0]) + int(buyer[0] is not None), 1)
        saved = await b.Store(self.store.path.parent).run()
        self.assertEqual(len(b.orders(saved)), 1)
        self.assertFalse(saved["variants"][0]["free"])

    async def test_names_only_in_admin_list_and_pin_updated(self):
        st = contest((16, 18))
        await self.store.run(lambda data: data.update(st))
        bot = AsyncMock()
        previous = await b.publish(bot)
        self.store.changed.clear()
        await self.store.run(lambda data: b.issue_gifts(data, self.draft(st), 101))
        self.assertTrue(self.store.changed.is_set())
        await b.publish(bot, previous)
        edit = bot.edit_message_text.await_args.kwargs
        self.assertEqual(edit["message_id"], 21)
        self.assertIn("Свободные — 16, 18", edit["text"])
        self.assertNotIn("Winner", edit["text"])
        admin = message(101, "Список", False)
        await b.people(admin)
        listing = admin.answer.await_args.args[0]
        self.assertIn("№ 17 · Winner · 🎁", listing)
        self.assertNotIn("ID 0", listing)
        for history in (False, True):
            await b.show_checks(admin, history)
            self.assertNotIn("Winner", admin.answer.await_args.args[0])
        self.assertFalse(admin.bot.send_document.called)
        self.assertFalse(admin.bot.send_photo.called)

    async def test_gift_is_private(self):
        self.assertIn(b.GIFT_BUTTON, [k.text for row in b.ADMIN_KB.keyboard for k in row])
        self.assertIn("gift", dict(b.CONTROL))
        self.assertNotIn("gift", dict(b.PERSONAL))
        await self.store.run(lambda data: data.update(contest()))
        for uid, group in [(31, False), (101, True), (31, True)]:
            m = message(uid, "/gift 17 Winner", group)
            state = AsyncMock()
            await b.gift(m, state)
            q = SimpleNamespace(message=m, from_user=m.from_user, data="gift:" + "a"*20 + ":ok",
                                answer=AsyncMock())
            await b.gift_click(q, state)
            state.set_data.assert_not_called()
            state.get_data.assert_not_called()
            q.answer.assert_awaited_once()
        self.assertFalse(b.orders(await self.store.run()))

    async def test_real_dispatcher_button_to_confirm(self):
        # Use actual aiogram filters, per-user state and Telegram update types, with no network.
        from aiogram.types import Update, User, Chat
        from aiogram.methods import SendMessage

        bot = b.Bot("12345:offline", session=AsyncMock())
        chat = Chat(id=101, type="private")
        admin = User(id=101, first_name="Admin", is_bot=False)
        robot = User(id=bot.id, first_name="Bot", is_bot=True)
        sent = 0

        async def send(value, click=False):
            nonlocal sent
            sent += 1
            msg = b.Message(chat=chat, message_id=sent, date=b.now(), text="prompt" if click else value,
                            from_user=robot if click else admin)
            if click:
                query = b.CallbackQuery(id=str(sent), from_user=admin, chat_instance="local",
                                        data=value, message=msg)
                update = Update(update_id=sent, callback_query=query)
            else:
                update = Update(update_id=sent, message=msg)
            bot.session.reset_mock()
            await b.dp.feed_update(bot, update)
            replies = [c.args[1] for c in bot.session.await_args_list if isinstance(c.args[1], SendMessage)]
            return replies[-1] if replies else None

        def pick(reply, label):
            return next(btn.callback_data for row in reply.reply_markup.inline_keyboard
                        for btn in row if btn.text.startswith(label))

        await self.store.run(lambda data: data.update(contest((1, 20), (1, 20))))
        variants = await send("🎁 Выдать билет")
        ask = await send(pick(variants, "2."), True)
        self.assertIn("имя", ask.text)
        numbers = await send("Победитель @test")
        page = await send(pick(numbers, "Дальше"), True)
        preview = await send(pick(page, "17"), True)
        self.assertIn("Вариант 2", preview.text)
        self.assertIn("Победитель @test", preview.text)
        self.assertFalse(b.orders(await self.store.run()))
        ok = pick(preview, "✅")
        success = await send(ok, True)
        self.assertIn("Закреплено без оплаты", success.text)
        self.assertIsNone(await send(ok, True))
        st = await self.store.run()
        self.assertEqual(len(b.orders(st)), 1)
        self.assertIn(17, st["variants"][0]["free"])
        self.assertNotIn(17, st["variants"][1]["free"])
        self.assertIn("Победитель @test", (await send("Список")).text)
        self.assertIn("нескольких", (await send("/gift 10 Person")).text)

        await self.store.run(lambda data: data.update(contest((1, 2))))
        command = await send("/gift 1 One\n2 Two")
        self.assertIn("One", command.text)
        self.assertIn("Two", command.text)
        await send(pick(command, "Отмена"), True)
        self.assertFalse(b.orders(await self.store.run()))
        await send("/gift")
        await send("Someone")
        preview = await send("2")
        await self.store.run(lambda data: b.reserve(data, message(), [2]))
        result = await send(pick(preview, "✅"), True)
        self.assertIn("уже занят", result.text)
        self.assertFalse(b.orders(await self.store.run(), status="gift"))
        await send("/gift")
        self.assertIn("отменена", (await send("/cancel")).text)

    async def test_gift_only_and_archive(self):
        st = contest()
        self.assertTrue(b.issue_gifts(st, self.draft(st), 101)[0])
        b.expire(st, b.now() + timedelta(days=30))
        self.assertIsNone(b.reserve(st, message(), [17])[0])
        self.assertIn("прямом эфире", b.status_text(st))
        self.assertNotIn("чеки", b.status_text(st))
        self.assertEqual(b.phase(st), "ready")
        self.assertEqual(b.start_contest(st, config((17, 18), base=st["contest_id"])), 1)
        self.assertTrue(st["past_contests"][0]["variants"][0]["sold"]["17"]["free_gift"])
        self.assertFalse(b.orders(st))

    async def test_anonymous_binding_hint(self):
        m = message(101, "/setgroup")
        m.sender_chat = m.chat
        await b.set_group(m)
        self.assertIn("личного профиля", m.answer.await_args.args[0])
        m.bot.pin_chat_message.assert_not_called()
        self.assertIsNone((await self.store.run())["group_id"])


class CatalogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = b.Store(folder.name)
        env = patch.multiple(b, ADMIN_IDS=frozenset({101}), BOT_USERNAME="example_bot",
                             store=self.store, publish_lock=asyncio.Lock())
        env.start()
        self.addCleanup(env.stop)

    def preview(self, st, indices, area="active"):
        entry = b.catalog.entry_for(st, area, indices)
        return dict(area=area, indices=indices, revision=b.catalog.revision(st), admin=101,
                    snapshot=b.catalog.digest(entry))

    def apply(self, st, plan, uid=101):
        return b.catalog.commit(st, plan, uid, b.now().isoformat(), b.phase)

    def test_remove_one_variant_preserves_other_orders_and_bindings(self):
        st = contest((1, 3), (1, 4))
        b.select_variant(st, -1001, 31, 1)
        order, _ = b.reserve(st, message(), [1])
        b.receive(st, 31, receipt("one"))
        b.select_variant(st, -1001, 32, 0)
        b.select_variant(st, -1001, 33, 1)
        st["rejected"] = [{"variant": 0, "user_id": 1}, {"variant": 1, "user_id": 2}]
        plan = self.preview(st, [0])
        self.assertTrue(self.apply(st, plan))
        self.assertIsNone(self.apply(st, plan))
        self.assertEqual((st["group_id"], st["status_message_id"]), (-1001, 21))
        self.assertEqual(st["seen_files"], ["one"])
        self.assertEqual(st["rejected"], [{"variant": 0, "user_id": 2}])
        self.assertNotIn("Вариант 1", b.status_text(st))
        self.assertEqual(b.orders(st, 31, "pending")[0].id, order.id)
        self.assertIsNone(b.reserve(st, message(32), [2])[0])
        self.assertEqual(b.reserve(st, message(33), [2])[0].vi, 0)
        self.assertEqual(len(b.decide(st, "ok", order.id, 101)), 1)
        self.assertTrue(self.apply(st, self.preview(st, [0], "bin")))
        self.assertEqual(b.orders(st, 31, "verified")[0].vi, 1)
        self.assertEqual(b.orders(st, 33)[0].vi, 1)
        self.assertEqual(sorted(r["variant"] for r in st["rejected"]), [0, 1])
        self.assertEqual(st["variants"][1]["free"], [3, 4])

    def test_separate_contests_and_legacy_variants(self):
        st = contest((10, 11), (20, 21))
        for v in st["variants"]:
            for k in ("event_id", "event_title", "event_subtitle", "variant_id"):
                v.pop(k, None)
        st.pop("contest_id")
        d = config((30, 31))
        d.update(title="Новый", sbp_phone="NEW")
        b.add_variants(st, d)
        self.assertEqual([i for _, i in b.catalog.choices(st, "active")], [[0, 1], [0], [1], [2]])
        self.assertFalse(self.apply(st, self.preview(st, [1, 2])))
        self.assertTrue(self.apply(st, self.preview(st, [2])))
        self.assertEqual(st["title"], "Тест")
        self.assertEqual(st["sbp_phone"], "TEST_ONLY")
        self.assertTrue(self.apply(st, self.preview(st, [0, 1])))
        self.assertFalse(st["variants"])
        self.assertFalse(st["sbp_phone"])
        self.assertIsNone(b.variant_kb(st))
        self.assertEqual(st["group_id"], -1001)
        self.assertIn("ещё не запущен", b.status_text(st))

    def test_stale_confirmation_ownership_receipts_and_replacement(self):
        st = contest()
        plan = self.preview(st, [0])
        self.assertIsNone(self.apply(st, plan, 77))
        order, _ = b.reserve(st, message(), [17])
        self.assertIsNone(self.apply(st, plan))
        plan = self.preview(st, [0])
        b.receive(st, 31, receipt("updated"))
        self.assertIsNone(self.apply(st, plan))
        plan = self.preview(st, [0])
        b.decide(st, "ok", order.id, 101)
        self.assertIsNone(self.apply(st, plan))
        plan = self.preview(st, [0])
        b.start_contest(st, config((17, 17), base=st["contest_id"]))
        self.assertIsNone(self.apply(st, plan))
        self.assertEqual(len(st["past_contests"]), 1)
        self.assertEqual(len(st["variants"]), 1)

    def test_detach_only_upload_references_for_deleted_choice(self):
        st = contest((1, 1), (2, 2))
        first, _ = b.reserve(st, message(), [1])
        other, _ = b.reserve(st, message(), [2])
        _, key = b.receive(st, 31, receipt("two"))
        self.apply(st, self.preview(st, [0]))
        self.assertEqual(st["uploads"]["31"]["ids"], [other.id])
        self.assertIsNone(b.bind_upload(st, 31, key, first.id)[0])
        self.assertEqual(b.bind_upload(st, 31, key, other.id)[0].id, other.id)

    def test_finish_requires_review_and_preserves_the_archive(self):
        st = contest()
        self.assertIsNone(self.apply(st, self.preview(st, [0], "finish")))
        order, _ = b.reserve(st, message(), [17])
        b.receive(st, 31, receipt())
        self.assertIsNone(self.apply(st, self.preview(st, [0], "finish")))
        b.decide(st, "ok", order.id, 101)
        self.assertIn("Завершить", b.status_text(st, for_admin=True))
        self.assertNotIn("Завершить", b.status_text(st))
        self.assertTrue(self.apply(st, self.preview(st, [0], "finish")))
        self.assertIn("завершён", b.status_text(st))
        self.assertFalse(st["variants"])
        self.assertEqual(st["past_contests"][0]["variants"][0]["sold"]["17"]["check_file_id"], "one")
        b.start_contest(st, config((1, 2), base=st["contest_id"]))
        self.assertFalse(st["finished"])
        rev = st["contest_id"]
        self.assertTrue(self.apply(st, self.preview(st, [0], "archive")))
        self.assertEqual(st["contest_id"], rev)
        self.assertEqual(st["past_contests"], [])
        self.assertTrue(self.apply(st, self.preview(st, [0], "bin")))
        self.assertEqual(st["variants"][0]["free"], [1, 2])
        self.assertEqual(len(st["past_contests"]), 1)
        self.assertEqual(b.orders(st["past_contests"][0])[0].id, order.id)

    async def test_after_restart_restore_to_archive_instead_of_new_contest(self):
        st = contest()
        self.apply(st, self.preview(st, [0]))
        b.start_contest(st, config((3, 4), base=st["contest_id"]))
        await self.store.run(lambda data: data.update(st))
        reloaded = await b.Store(self.store.path.parent).run()
        self.assertEqual(b.contest_preview(reloaded, "bin", [0])[1], "Вернуть в архив")
        self.apply(reloaded, self.preview(reloaded, [0], "bin"))
        self.assertEqual(reloaded["variants"][0]["free"], [3, 4])
        self.assertEqual(reloaded["past_contests"][0]["variants"][0]["free"], [17])

    async def test_private_controls_and_callback_guard(self):
        self.assertIn("deletecontest", dict(b.CONTROL))
        self.assertNotIn("deletecontest", dict(b.PERSONAL))
        for uid, group in [(31, False), (101, True)]:
            m = message(uid, "/deletecontest", group)
            state = AsyncMock()
            await b.delete_contest(m, state)
            await b.contest_click(SimpleNamespace(message=m, from_user=m.from_user, answer=AsyncMock(),
                                                   data="contest:" + "a" * 20 + ":0"), state)
            state.set_data.assert_not_called()
            state.get_data.assert_not_called()

    async def test_admin_delete_undo_and_archive_via_dispatcher(self):
        # Use actual aiogram filters, per-user state and Telegram update types, with no network.
        from aiogram.types import Update, User, Chat
        from aiogram.methods import SendMessage

        bot = b.Bot("54321:offline", session=AsyncMock())
        chat = Chat(id=101, type="private")
        admin = User(id=101, first_name="Admin", is_bot=False)
        robot = User(id=bot.id, first_name="Bot", is_bot=True)
        sent = 0

        async def send(value, click=False):
            nonlocal sent
            sent += 1
            msg = b.Message(chat=chat, message_id=sent, date=b.now(), text="prompt" if click else value,
                            from_user=robot if click else admin)
            if click:
                query = b.CallbackQuery(id=str(sent), from_user=admin, chat_instance="local",
                                        data=value, message=msg)
                update = Update(update_id=sent, callback_query=query)
            else:
                update = Update(update_id=sent, message=msg)
            bot.session.reset_mock()
            await b.dp.feed_update(bot, update)
            replies = [c.args[1] for c in bot.session.await_args_list if isinstance(c.args[1], SendMessage)]
            return replies[-1] if replies else None

        def pick(reply, label):
            return next(btn.callback_data for row in reply.reply_markup.inline_keyboard
                        for btn in row if btn.text.startswith(label))

        await self.store.run(lambda st: st.update(contest((1, 1), (2, 2))))
        menu = await send(b.DELETE_BUTTON)
        preview = await send(pick(menu, "1. Только"), True)
        self.assertIn("Вариант 1", preview.text)
        self.assertNotIn("Вариант 2", preview.text)
        old = pick(preview, "Да, удалить")
        await send(pick(preview, "Отмена"), True)
        self.assertIsNone(await send(old, True))
        self.assertEqual(len((await self.store.run())["variants"]), 2)
        menu = await send("/deletecontest")
        preview = await send(pick(menu, "1. Только"), True)
        confirm = pick(preview, "Да, удалить")
        self.assertIn("Удалено", (await send(confirm, True)).text)
        self.assertIsNone(await send(confirm, True))
        self.assertEqual(len((await self.store.run())["variants"]), 1)
        mock_bot = AsyncMock()
        await b.publish(mock_bot)
        edit = mock_bot.edit_message_text.await_args.kwargs
        self.assertEqual(edit["message_id"], 21)
        self.assertIn("Вариант 2", edit["text"])
        self.assertNotIn("Вариант 1", edit["text"])
        menu = await send(b.DELETE_BUTTON)
        trash = await send(pick(menu, "Корзина"), True)
        preview = await send(pick(trash, "1."), True)
        self.assertIn("Восстановлено", (await send(pick(preview, "Вернуть"), True)).text)
        menu = await send("/finishcontest")
        blocked = await send(pick(menu, "Весь конкурс"), True)
        self.assertIn("нельзя завершить", blocked.text)
        await send("/cancel")
        for uid, number in ((31, 1), (32, 2)):
            order, _ = await self.store.run(lambda st: b.reserve(st, message(uid), [number]))
            await self.store.run(lambda st: b.receive(st, uid, receipt(str(uid))))
            await self.store.run(lambda st: b.decide(st, "ok", order.id, 101))
        menu = await send(b.FINISH_BUTTON)
        confirm = await send(pick(menu, "Весь конкурс"), True)
        self.assertIn("завершён", (await send(pick(confirm, "🏁 Да"), True)).text)
        await b.publish(mock_bot)
        edit = mock_bot.edit_message_text.await_args.kwargs
        self.assertIn("завершён", edit["text"])
        self.assertIsNone(edit["reply_markup"])
        archive = await send(b.ARCHIVE_BUTTON)
        entry = await send(pick(archive, "1."), True)
        names = await send(pick(entry, "Участники"), True)
        self.assertIn("№ 1 · Test", names.text)
        self.assertIn("№ 2 · Test", names.text)
        checks = await send(pick(entry, "Проверенные чеки"), True)
        self.assertIn("из 2", checks.text)
        self.assertEqual(len((await self.store.run())["past_contests"]), 1)


if __name__ == "__main__":
    unittest.main()
