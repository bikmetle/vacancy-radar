"""The one-shot run: its steps and their order, the report, the lock."""
import asyncio

import pytest

from hh import scanner


def run(coro):
    return asyncio.run(coro)


def site(name, job, prefix=""):
    return prefix, f"{name} scan", job


class TestScanOnce:
    def test_sites_then_matching_then_sending_then_telegram(self):
        order = []

        def blocking(name, summary=""):
            return lambda: order.append(name) or summary

        def send(name, count):
            async def go():
                order.append(name)
                return count
            return go

        async def tg_scan():
            order.append("tg scan")
            return "5 new"

        report = run(scanner.scan_once(
            [site("hh.ru", blocking("hh", "hh done")), site("Habr Career", blocking("habr", "1 new"), "Habr Career: ")],
            match_fn=blocking("match", "checked 2"), send_fn=send("send", 2),
            tg_scan_fn=tg_scan, tg_match_fn=blocking("tg match", "checked 5"), tg_send_fn=send("tg send", 0),
        ))
        assert order == ["hh", "habr", "match", "send", "tg scan", "tg match", "tg send"]
        assert report == ["hh done", "Habr Career: 1 new", "CV matching: checked 2", "Sent 2 vacancies.",
                          "Telegram: 5 new", "Telegram CV matching: checked 5"]

    def test_a_failed_step_is_reported_and_the_others_still_run(self):
        calls = []

        def boom():
            raise RuntimeError("status 403")

        async def tg_scan():
            raise RuntimeError("not logged in")

        async def send():
            raise RuntimeError("db locked")

        report = run(scanner.scan_once(
            [site("founditgulf", boom), site("bayt", lambda: calls.append("bayt") or "")],
            match_fn=lambda: calls.append("match") or "", send_fn=send,
            tg_scan_fn=tg_scan, tg_match_fn=lambda: calls.append("tg match") or "",
        ))
        assert calls == ["bayt", "match", "tg match"]
        assert report == ["founditgulf scan failed: status 403", "Sending the matching vacancies failed: db locked",
                          "Telegram scan failed: not logged in"]

    def test_silent_steps_leave_no_lines(self):
        async def nothing():
            return 0

        assert run(scanner.scan_once([site("hh.ru", lambda: "done")], match_fn=lambda: "", send_fn=nothing)) == ["done"]


class TestSiteScans:
    def names(self):
        return [failure for _, failure, _ in scanner.site_scans()]

    def test_default_and_switches(self, monkeypatch):
        assert self.names() == ["hh.ru scan", "Habr Career scan", "founditgulf scan"]
        monkeypatch.setenv("BAYT_SCAN", "1")
        monkeypatch.setenv("FG_SCAN", "0")
        assert self.names() == ["hh.ru scan", "Habr Career scan", "bayt scan"]


class TestRun:
    def test_the_report_goes_to_the_admin(self, monkeypatch):
        sent = []

        class Bot:
            admin_id = 1

            def notify(self, text):
                sent.append(text)

        async def fake_scan_once(sites, **steps):
            assert "tg_scan_fn" not in steps  # Telegram is not configured in the tests
            return ["one", "two"]

        monkeypatch.setattr(scanner, "scan_once", fake_scan_once)
        run(scanner.run(Bot()))
        assert sent == ["one\ntwo"]


class TestLock:
    def test_only_one_holder_at_a_time(self, tmp_path):
        path = tmp_path / "logs" / "scan.lock"
        with scanner.lock(path):
            with pytest.raises(scanner.AlreadyRunning):
                with scanner.lock(path):
                    pass
        with scanner.lock(path):  # released
            pass

    def test_a_second_scan_does_nothing(self, tmp_path, monkeypatch):
        calls = []
        monkeypatch.setenv("TG_BOT_TOKEN", "1:t")
        monkeypatch.setenv("TG_ADMIN_ID", "1")
        monkeypatch.setattr(scanner, "LOCK_PATH", tmp_path / "scan.lock")
        monkeypatch.setattr(scanner, "run", lambda bot: calls.append(1))
        with scanner.lock():
            scanner.main()
        assert calls == []
