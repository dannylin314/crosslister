"""Exporting Vinted payment and sold-order history to a spreadsheet.

The scrape reads whatever the wallet/orders pages ask their own API for, so the
parsing has to cope with shapes we haven't seen: different wrapper keys, nested
amounts, repeated pages.
"""
import pytest

from app.vinted_payments import (dedupe, export_filename, extract_rows, to_csv)


# ---------- reading a response ----------

def test_rows_come_out_of_whatever_key_wraps_them():
    for key in ("invoices", "transactions", "wallet_invoices", "items"):
        payload = {key: [{"id": 1, "amount": "5.00"}, {"id": 2, "amount": "6.00"}],
                   "pagination": {"page": 1}}
        assert len(extract_rows(payload)) == 2, key


def test_a_nested_amount_becomes_its_own_columns():
    rows = extract_rows({"invoices": [
        {"id": 7, "amount": {"value": "12.50", "currency_code": "GBP"}}]})
    assert rows[0]["amount_value"] == "12.50"
    assert rows[0]["amount_currency_code"] == "GBP"


def test_a_bare_list_is_read():
    assert len(extract_rows([{"id": 1}, {"id": 2}])) == 2


def test_a_single_record_response_is_a_row():
    assert extract_rows({"id": 9, "amount": "3.00"})[0]["id"] == 9


def test_the_pagination_block_is_not_mistaken_for_data():
    payload = {"pagination": {"per_page": 20, "total_pages": 3},
               "invoices": [{"id": 1}, {"id": 2}, {"id": 3}]}
    assert len(extract_rows(payload)) == 3


@pytest.mark.parametrize("payload", ["", None, 5, {"pagination": {"page": 1}}])
def test_nothing_useful_yields_nothing(payload):
    assert extract_rows(payload) == []


# ---------- the same record arriving twice ----------

def test_repeated_pages_are_collapsed_by_id():
    rows = [{"id": 1, "amount": "5"}, {"id": 2, "amount": "6"}, {"id": 1, "amount": "5"}]
    assert len(dedupe(rows)) == 2


def test_records_without_an_id_fall_back_to_their_content():
    rows = [{"date": "2026-08-01", "amount": "5"},
            {"date": "2026-08-01", "amount": "5"},
            {"date": "2026-08-02", "amount": "5"}]
    assert len(dedupe(rows)) == 2


# ---------- the spreadsheet ----------

def test_the_statement_columns_come_first():
    csv_text = to_csv([{"weird_extra": "x", "amount_value": "5", "date": "2026-08-01",
                        "account": "closed-account", "source": "payment"}])
    header = csv_text.splitlines()[0]
    assert header.startswith("account,source,date")
    assert header.endswith("weird_extra")


def test_every_field_any_row_had_becomes_a_column():
    csv_text = to_csv([{"id": 1, "fee": "0.50"}, {"id": 2, "payout_ref": "abc"}])
    header = csv_text.splitlines()[0]
    assert "fee" in header and "payout_ref" in header
    # and a row missing a field just leaves it blank rather than shifting columns
    assert len(csv_text.splitlines()) == 3
    for line in csv_text.splitlines()[1:]:
        assert line.count(",") == header.count(",")


def test_an_empty_export_says_so_rather_than_writing_a_bare_header():
    assert "no transactions" in to_csv([])


def test_the_filename_names_the_account_and_when():
    name = export_filename("closed-account")
    assert name.startswith("vinted-payments-closed-account-")
    assert name.endswith(".csv")


def test_a_label_that_is_not_filename_safe_is_cleaned():
    name = export_filename("seller-two@example.com")
    assert "@" not in name and "/" not in name
    assert name.endswith(".csv")


# ---------- combining accounts ----------

def test_rows_carry_the_account_and_source_so_a_sheet_can_mix_them():
    combined = [
        {"account": "closed-account", "source": "payment", "id": 1, "amount": "5"},
        {"account": "closed-account", "source": "sale", "id": 2, "amount": "12"},
        {"account": "seller-one", "source": "payment", "id": 3, "amount": "7"},
    ]
    csv_text = to_csv(dedupe(combined))
    lines = csv_text.splitlines()
    assert lines[0].startswith("account,source")
    assert len(lines) == 4
    assert any(line.startswith("seller-one,payment") for line in lines)
    assert any(line.startswith("closed-account,sale") for line in lines)


def test_ids_that_clash_across_accounts_are_both_kept():
    """Two accounts number their invoices from 1 — dropping one as a duplicate
    would lose real money records."""
    rows = dedupe([
        {"account": "closed-account", "source": "payment", "id": 1},
        {"account": "seller-one", "source": "payment", "id": 1},
    ])
    assert len(rows) == 2, rows


# ---------- the balance page's own transaction list ----------
#
# /wallet/history has no API behind it, so these rows are read off the page.

from app.vinted_payments import (history_rows, parse_history_date, parse_money,
                                 promo_line, promo_summary)


def test_a_charge_and_a_credit_both_keep_their_sign():
    assert parse_money("-\u00a350.00") == ("-50.00", "GBP")
    assert parse_money("\u00a325.00") == ("25.00", "GBP")
    assert parse_money("\u00a31,234.56") == ("1234.56", "GBP")


def test_a_cell_with_no_money_in_it_is_not_an_amount():
    assert parse_money("****4043") == ("", "")
    assert parse_money("") == ("", "")


def test_the_date_is_made_sortable():
    assert parse_history_date("31 August 2026") == "2026-08-31"
    assert parse_history_date("") == ""


def _cells():
    return [
        {"title": "", "body": "Ending balance", "amount": "\u00a30.00", "date": ""},
        {"title": "Withdrawal to bank account", "body": "****4043",
         "amount": "-\u00a350.00", "date": "31 August 2026",
         "href": "/wallet/payouts/869636906"},
        {"title": "Sold", "body": "Lululemon Tee", "amount": "\u00a325.00",
         "date": "31 August 2026"},
        {"title": "Bump order", "body": "", "amount": "-\u00a310.27",
         "date": "27 August 2026"},
        {"title": "Showcase order", "body": "", "amount": "-\u00a37.00",
         "date": "24 August 2026"},
    ]


def test_every_kind_of_row_on_the_page_is_read():
    rows = history_rows(_cells(), "seller-one")
    assert [r["type"] for r in rows] == [
        "Ending balance", "Withdrawal to bank account", "Sold", "Bump order",
        "Showcase order"]
    assert all(r["account"] == "seller-one" for r in rows)


def test_a_balance_line_is_not_filed_as_a_transaction():
    rows = history_rows(_cells())
    assert rows[0]["source"] == "balance"
    assert all(r["source"] == "transaction" for r in rows[1:])


def test_the_item_a_sale_was_for_is_kept():
    rows = history_rows(_cells())
    sold = next(r for r in rows if r["type"] == "Sold")
    assert sold["description"] == "Lululemon Tee"
    assert sold["amount"] == "25.00"


def test_two_identical_sales_on_one_day_stay_two_transactions():
    """The same item title, price and date is an ordinary second sale - losing
    one to deduplication would understate the takings."""
    same = {"title": "Sold", "body": "Lululemon Tee", "amount": "\u00a325.00",
            "date": "31 August 2026"}
    rows = dedupe(history_rows([dict(same), dict(same)], "closed-account"))
    assert len(rows) == 2


# ---------- what the promotions cost ----------

def test_bumps_and_spotlights_are_totalled_by_name():
    summary = promo_summary(history_rows(_cells()))
    assert summary["total"] == "17.27"
    assert summary["by_type"]["Bump order"] == {"count": 1, "total": "10.27"}
    assert summary["by_type"]["Showcase order"] == {"count": 1, "total": "7.00"}


def test_sales_and_withdrawals_are_not_counted_as_promotion():
    summary = promo_summary(history_rows(_cells()))
    assert set(summary["by_type"]) == {"Bump order", "Showcase order"}


def test_promo_spend_is_reported_as_a_positive_cost():
    """The charges are negative on the statement; what was spent is not."""
    rows = history_rows([{"title": "Bump order", "body": "",
                          "amount": "-\u00a312.25", "date": "27 August 2026"}])
    assert promo_summary(rows)["total"] == "12.25"


def test_an_account_that_never_promoted_says_so():
    rows = history_rows([{"title": "Sold", "body": "A tee", "amount": "\u00a35.00",
                          "date": "1 August 2026"}])
    assert promo_summary(rows)["by_type"] == {}
    assert "no bump or spotlight" in promo_line(rows)


def test_the_promo_line_names_each_kind_and_the_total():
    line = promo_line(history_rows(_cells()))
    assert "17.27" in line and "Bump order" in line and "Showcase order" in line



def test_the_item_photo_record_is_kept_out_of_the_sheet():
    """A sold order arrives with a dozen thumbnail columns; a statement is about
    money, and they push the money columns off the screen."""
    csv_text = to_csv([{"account": "closed-account", "source": "sale", "amount": "25.00",
                        "photo_thumbnails_0_url": "https://\u2026",
                        "photo_dominant_color": "#fff", "title": "A tee"}])
    header = csv_text.splitlines()[0]
    assert "photo_" not in header
    assert "amount" in header and "title" in header


# ---------- naming what was sold ----------

from app.vinted_payments import add_item_columns, brand_for

BRANDS = ["Columbia Sportswear Company", "Burberry London", "Polo Ralph Lauren",
          "Lululemon", "Burberry", "Columbia", "Wrangler"]


def test_the_brand_is_read_off_the_front_of_the_title():
    assert brand_for("Lululemon Metal Vent Tech Short Sleeve Grey", BRANDS) == "Lululemon"
    assert brand_for("Wrangler Outdoor Performance Shorts W36", BRANDS) == "Wrangler"


def test_the_longer_brand_name_wins():
    """"Burberry London" must not be filed as "Burberry"."""
    assert brand_for("Burberry London Polo Shirt Mens Small Red", BRANDS) == "Burberry London"
    assert brand_for("Columbia Sportswear Company Fleece", BRANDS) == "Columbia Sportswear Company"


def test_a_brand_later_in_the_title_is_still_found():
    assert brand_for("Mens Vintage Columbia Fleece Large", BRANDS) == "Columbia"


def test_an_unknown_brand_is_left_blank_rather_than_guessed():
    assert brand_for("Plain Cotton T-Shirt Medium", BRANDS) == ""
    assert brand_for("", BRANDS) == ""


def test_a_sold_order_is_named_by_its_title():
    rows = add_item_columns(
        [{"source": "sale", "title": "Lululemon Zeroed In T-Shirt Red Medium"}], BRANDS)
    assert rows[0]["item"].startswith("Lululemon Zeroed In")
    assert rows[0]["brand"] == "Lululemon"


def test_a_sale_on_the_balance_page_is_named_by_its_description():
    rows = add_item_columns([{"source": "transaction", "type": "Sold",
                              "description": "Burberry London Polo Shirt Small"}], BRANDS)
    assert rows[0]["item"] == "Burberry London Polo Shirt Small"
    assert rows[0]["brand"] == "Burberry London"


def test_a_withdrawal_is_not_given_the_bank_mask_as_an_item_name():
    rows = add_item_columns([{"source": "transaction",
                              "type": "Withdrawal to bank account",
                              "description": "****4043"}], BRANDS)
    assert rows[0]["item"] == "" and rows[0]["brand"] == ""


def test_a_bump_charge_has_no_item():
    rows = add_item_columns([{"source": "transaction", "type": "Bump order",
                              "description": ""}], BRANDS)
    assert rows[0]["item"] == "" and rows[0]["brand"] == ""


def test_item_and_brand_sit_near_the_front_of_the_sheet():
    header = to_csv([{"account": "a", "source": "sale", "date": "2026-08-01",
                      "type": "Sold", "item": "A tee", "brand": "Lululemon",
                      "amount": "25.00"}]).splitlines()[0]
    assert header.index("item") < header.index("amount")
    assert header.index("brand") < header.index("amount")


def test_the_older_dash_title_format_gives_up_its_brand():
    """"Orange Brooklyn Chino Shorts - Tommy Hilfiger - Size W33"."""
    from app.vinted_payments import brand_in_dashes
    assert brand_in_dashes(
        "Orange Brooklyn Chino Shorts \u2013 Tommy Hilfiger \u2013 Size W33"
    ) == "Tommy Hilfiger"
    assert brand_in_dashes("Levi\u2019s Grey Cargo Shorts \u2013 Size W28") == ""


def test_a_brand_learned_from_one_title_is_found_in_another():
    rows = add_item_columns([
        {"source": "sale",
         "title": "Orange Chino Shorts \u2013 Tommy Hilfiger \u2013 Size W33"},
        {"source": "sale", "title": "Tommy Hilfiger Polo Shirt Navy Medium"},
    ], BRANDS)
    assert [r["brand"] for r in rows] == ["Tommy Hilfiger", "Tommy Hilfiger"]


def test_an_abbreviated_brand_is_spelled_out():
    rows = add_item_columns(
        [{"source": "sale", "title": "YSL Dark Blue Checkered Shirt Medium"}], BRANDS)
    assert rows[0]["brand"] == "Yves Saint Laurent"


def test_a_bundle_is_left_without_a_brand():
    rows = add_item_columns([{"source": "sale", "title": "Bundle 3 items"}], BRANDS)
    assert rows[0]["item"] == "Bundle 3 items"
    assert rows[0]["brand"] == ""


def test_a_curly_apostrophe_is_the_same_brand_as_a_straight_one():
    rows = add_item_columns(
        [{"source": "sale", "title": "Blue Levi\u2019s Carpenter Jean Shorts W32"}],
        BRANDS)
    assert rows[0]["brand"] == "Levi's"


def test_brands_the_inventory_never_held_are_still_recognised():
    """The older accounts sold plenty that never reached this inventory."""
    for title, expected in (
        ("Khaki Dickies Long Sleeve Button-Up Work Shirt \u2013 Size XL", "Dickies"),
        ("Nike Vintage Dark Blue Navy Polo Shirt \u2013 Size Large/L", "Nike"),
        ("Cream Beige GAP Carpenter Shorts", "GAP"),
    ):
        rows = add_item_columns([{"source": "sale", "title": title}], BRANDS)
        assert rows[0]["brand"] == expected, title


def test_something_genuinely_unbranded_stays_blank():
    rows = add_item_columns(
        [{"source": "sale", "title": "Dark Grey Cargo Shorts"}], BRANDS)
    assert rows[0]["brand"] == ""


def test_a_column_blank_in_every_row_is_left_out():
    """One endpoint returning an empty object shouldn't add a dead column."""
    header = to_csv([{"account": "a", "source": "sale", "amount": "5", "photo": ""},
                     {"account": "a", "source": "sale", "amount": "6", "photo": ""}]
                    ).splitlines()[0]
    assert "photo" not in header
    assert "amount" in header


def test_a_sold_order_is_still_named_when_it_carries_its_own_type():
    rows = add_item_columns([{"source": "sale", "type": "Sale",
                              "title": "Lululemon Zeroed In T-Shirt Red"}], BRANDS)
    assert rows[0]["item"].startswith("Lululemon") and rows[0]["brand"] == "Lululemon"

