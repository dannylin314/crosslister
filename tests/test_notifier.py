from app.notifier import DiscordNotifier, _safe_print


def test_safe_print_never_raises_on_emoji(capsys):
    # would raise UnicodeEncodeError on a cp1252 console without the guard
    _safe_print("💰 sold ⬇️ ⏳ emoji")  # noqa: RUF001


def test_discord_notifier_swallows_network_errors(monkeypatch):
    # a broken webhook must not raise (sale handling must not break)
    n = DiscordNotifier("https://example.invalid/webhook", also_console=False)
    n.send("hello")  # no exception


def test_discord_notifier_posts(monkeypatch):
    sent = {}

    def fake_post(url, **kwargs):
        sent["url"] = url
        sent["content"] = kwargs.get("json", {}).get("content")
        class R: status_code = 204
        return R()

    import httpx
    monkeypatch.setattr(httpx, "post", fake_post)
    DiscordNotifier("https://wh/x", also_console=False).send("💰 SOLD test")
    assert sent["url"] == "https://wh/x"
    assert "SOLD" in sent["content"]
