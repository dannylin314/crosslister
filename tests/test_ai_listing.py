import app.ai_listing as ai
from app.ai_listing import _extract_json, build_description


def test_backend_selection(monkeypatch):
    # api backend only when a key is present
    monkeypatch.setattr(ai, "_cfg", lambda: {"backend": "api"})
    monkeypatch.setattr(ai, "_cli_command", lambda: None)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert ai._backend() == ""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    assert ai._backend() == "api"

    # cli backend only when explicitly chosen and the CLI is available
    monkeypatch.setattr(ai, "_cfg", lambda: {"backend": "cli"})
    monkeypatch.setattr(ai, "_cli_command", lambda: "/usr/bin/claude")
    assert ai._backend() == "cli"

    # auto uses the API key when present and does NOT auto-use the (agentic) CLI
    monkeypatch.setattr(ai, "_cfg", lambda: {"backend": "auto"})
    monkeypatch.setattr(ai, "_cli_command", lambda: "/usr/bin/claude")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    assert ai._backend() == "api"
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert ai._backend() == ""  # CLI present but auto won't use it


def test_extract_json_plain_and_fenced():
    assert _extract_json('{"brand": "Nike"}')["brand"] == "Nike"
    assert _extract_json('```json\n{"brand": "Nike"}\n```')["brand"] == "Nike"
    assert _extract_json('Here you go: {"a": 1} thanks')["a"] == 1


def test_build_description_matches_format():
    attrs = {
        "brand": "Yves Saint Laurent",
        "style": "Short Sleeve Button Up Shirt",
        "colour": "White / Blue Stripe",
        "material": "100% Cotton",
        "condition": "Very Good",
        "size": "Large",
        "title": "Yves Saint Laurent Pour Homme White Blue Stripe Short Sleeve Shirt",
    }
    measurements = {"collar": '15"', "shoulder": '17"', "pit_to_pit": '24"', "length": '29"'}
    body = build_description(attrs, measurements)

    assert "Brand: Yves Saint Laurent" in body
    assert "Size: Large (See Measurements)" in body  # size gets the tag when measured
    assert "Measurement Guide:" in body
    assert "Pit to Pit: Armpit to armpit" in body    # guide blurb
    assert "Measurements:" in body
    assert 'Pit to Pit: 24"' in body                 # actual value
    assert body.strip().endswith(attrs["title"])     # title as last line
    # order: guide section comes before the measurements section
    assert body.index("Measurement Guide:") < body.index("Measurements:")


def test_extract_listing_parses_labeled_text():
    text = ("Title:\nNike Air Max 90 White UK 9\n\nDescription:\n\n"
            "Brand: Nike\nModel: Air Max 90\nColour: White\nSize: UK 9\n"
            "Material: Leather\nCondition: Very Good Used Condition\n\n"
            "Condition Notes:\n\nSmall scuff\n\nCategory: Men > Shoes > Trainers")
    a = ai.extract_listing(text)
    assert a["title"] == "Nike Air Max 90 White UK 9"
    assert a["brand"] == "Nike"
    assert a["colour"] == "White"
    assert a["size"] == "UK 9"
    assert a["category"] == "Men > Shoes > Trainers"
    assert "Brand: Nike" in a["description"]      # written body kept
    assert "Title:" not in a["description"]


def test_extract_listing_still_accepts_json():
    a = ai.extract_listing('{"brand": "Nike", "title": "Nike Tee"}')
    assert a["brand"] == "Nike" and "description" not in a


def test_build_description_without_measurements():
    attrs = {"brand": "Nike", "style": "Tee", "colour": "Black", "size": "M",
             "condition": "Good", "title": "Nike Black Tee M"}
    body = build_description(attrs, None)
    assert "Measurement Guide" not in body
    assert "Size: M" in body and "(See Measurements)" not in body
    assert body.strip().endswith("Nike Black Tee M")
