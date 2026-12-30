"""Income declarations: the figure comes from the bank, by the day the money arrived.

All data here is made up. The rates are passed in, so nothing reaches the network.
"""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from navig_cabinet.paperwork import declarations as dec
from navig_cabinet.paperwork.commands.paperwork import paperwork_app
from navig_cabinet.paperwork.space import PaperworkPaths
from typer.testing import CliRunner

runner = CliRunner()
TODAY = date(2026, 6, 10)

RULES = """
accounts:
  bank: "*mutuel*.csv"
  wallet: "*revolut-usd*.csv"
income:
  - {match: "ACME", kind: turnover}
  - {match: "VIR CAF", kind: benefit}
  - {match: "STORE PAYOUT", kind: undecided}
sites: [urssaf, france-travail, caf]
caf_month: 2
"""

MUTUEL_HEAD = "Date;Date de valeur;Débit;Crédit;Libellé;Solde\n"
REVOLUT_HEAD = "Type,Produit,Date de début,Date de fin,Description,Montant,Frais,Devise,État,Solde\n"

BANK = MUTUEL_HEAD + (
    "02/01/2026;02/01/2026;-10,00;;CARTE CAFE;90,00\n"
    "05/05/2026;05/05/2026;;1 200,50;VIR ACME SARL;1290,50\n"
    "06/05/2026;06/05/2026;;500,00;VIR CAF HERAULT;1790,50\n"
)
WALLET = REVOLUT_HEAD + (
    "Paiement,Actuel,2026-01-01 09:00:00,2026-01-01 10:00:00,Coffee,-3.00,0.00,USD,TERMINÉ,20.00\n"
)


def rate(currency: str, day: date) -> Decimal:
    return Decimal(1) if currency == "EUR" else Decimal("0.5")


@pytest.fixture
def paths(tmp_path) -> PaperworkPaths:
    root = tmp_path / "money-space"
    (root / ".navig").mkdir(parents=True)
    (root / dec.STATEMENTS_DIR).mkdir(parents=True)
    (root / dec.RULES_FILE).write_text(RULES, encoding="utf-8")
    p = PaperworkPaths(root)
    put(p, "2026-06-09-credit-mutuel.csv", BANK)
    put(p, "2026-06-09-revolut-usd.csv", WALLET)
    return p


def put(paths: PaperworkPaths, name: str, text: str, encoding: str = "utf-8") -> Path:
    f = paths.space_root / dec.STATEMENTS_DIR / name
    f.write_bytes(text.encode(encoding))
    return f


def books(paths: PaperworkPaths, rate=rate) -> dec.Books:
    return dec.Books(paths, dec.load_rules(paths), rate=rate)


def one(paths: PaperworkPaths, site: str, period: str, *, today: date = TODAY, rate=rate) -> dec.Declaration:
    items = dec.review(paths, books(paths, rate), today=today, since="2026-02")
    return next(d for d in items if (d.site, d.period) == (site, period))


# ── reading statements ──────────────────────────────────────────────────────


def test_french_amounts_and_the_older_bank_encoding(paths):
    f = put(paths, "2026-06-09-x.csv", BANK, "cp1252")
    lines = dec.load_statement(f).lines
    assert [x.amount for x in lines] == [Decimal("-10.00"), Decimal("1200.50"), Decimal("500.00")]
    assert lines[1].day == date(2026, 5, 5)


def test_revolut_is_read_by_shape_and_unfinished_rows_are_not_money():
    russian = (
        "Тип,Продукт,Начало,Завершено,Описание,Сумма,Комиссия,Валюта,Статус,Баланс\n"
        "Пополнение,Текущий,2026-05-01 09:00:00,2026-05-03 10:00:00,Store payout,100.25,0.00,USD,ВЫПОЛНЕНО,1\n"
        "Пополнение,Текущий,2026-05-04 09:00:00,,Store payout,999.00,0.00,USD,ОТМЕНЕНО,\n"
    )
    lines = dec.parse_statement(russian)
    assert [(x.day, x.amount, x.currency) for x in lines] == [(date(2026, 5, 3), Decimal("100.25"), "USD")]


@pytest.mark.parametrize("text", ["", "a,b\n1,2\n", MUTUEL_HEAD + "not a date;;;1,00;X;1,00\n"])
def test_an_unknown_file_is_an_error_not_an_empty_statement(text):
    with pytest.raises(ValueError):
        dec.parse_statement(text)


def test_overlapping_exports_count_once_but_twins_in_one_file_count_twice(paths):
    twin = "07/05/2026;07/05/2026;;100,00;VIR ACME SARL;0,00\n"
    put(paths, "2026-06-09-credit-mutuel.csv", BANK + twin + twin)
    put(paths, "2026-06-10-credit-mutuel.csv", BANK + twin)
    assert books(paths).month("2026-05").total() == Decimal("1400.50")


# ── what may be called ready ────────────────────────────────────────────────


def test_only_turnover_is_declared(paths):
    d = one(paths, "urssaf", "2026-05")
    assert (d.status, d.total) == (dec.READY, Decimal("1200.50"))


def test_a_second_bank_left_out_is_never_a_ready_zero(paths):
    (paths.space_root / dec.STATEMENTS_DIR / "2026-06-09-revolut-usd.csv").unlink()
    d = one(paths, "urssaf", "2026-05")
    assert d.status == dec.NEEDS_DATA
    assert d.missing == ["wallet"]


@pytest.mark.parametrize("name", ["2026-05-31-revolut-usd.csv", "2026-05-20-revolut-usd.csv"])
def test_an_export_taken_before_the_month_ended_does_not_cover_it(paths, name):
    folder = paths.space_root / dec.STATEMENTS_DIR
    (folder / "2026-06-09-revolut-usd.csv").rename(folder / name)
    assert one(paths, "urssaf", "2026-05").status == dec.NEEDS_DATA


def test_an_export_that_starts_mid_month_does_not_cover_it(paths):
    put(paths, "2026-06-09-revolut-usd.csv", WALLET.replace("2026-01-01", "2026-05-12"))
    assert one(paths, "urssaf", "2026-05").status == dec.NEEDS_DATA


@pytest.mark.parametrize("label, kind", [("Store payout", "undecided"), ("Somebody new", dec.UNCLASSIFIED)])
def test_a_payment_nobody_explained_asks_for_a_decision(paths, label, kind):
    put(paths, "2026-06-09-revolut-usd.csv", WALLET
        + f"Top-up,Current,2026-05-14 09:00:00,2026-05-14 09:00:00,{label},80.00,0.00,USD,DONE,1\n")
    d = one(paths, "urssaf", "2026-05")
    assert d.status == dec.NEEDS_DECISION
    assert [(q.kind, q.eur) for q in d.questions] == [(kind, Decimal("40.00"))]
    assert d.total == Decimal("1200.50")


def test_turnover_without_an_exchange_rate_is_not_ready(paths):
    put(paths, "2026-06-09-revolut-usd.csv", WALLET
        + "Top-up,Current,2026-05-14 09:00:00,2026-05-14 09:00:00,ACME,80.00,0.00,USD,DONE,1\n")
    d = one(paths, "urssaf", "2026-05", rate=lambda c, _d: Decimal(1) if c == "EUR" else None)
    assert d.status == dec.NEEDS_DECISION


# ── dates ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("site, period, opens, due", [
    ("urssaf", "2026-12", date(2027, 1, 1), date(2027, 2, 1)),  # 31 January is a Sunday
    ("urssaf", "2026-05", date(2026, 6, 1), date(2026, 6, 30)),
    ("france-travail", "2026-12", date(2026, 12, 28), date(2027, 1, 15)),
    ("france-travail", "2027-02", date(2027, 2, 26), date(2027, 3, 15)),
])
def test_when_each_declaration_opens_and_closes(site, period, opens, due):
    d = dec.schedule(site, period)
    assert (d.opens, d.due) == (opens, due)


def test_caf_asks_every_third_month_for_an_earlier_quarter():
    d = dec.schedule("caf", "2027-02", caf_month=11)
    assert d.months == ("2026-10", "2026-11", "2026-12")
    assert dec.schedule("caf", "2027-01", caf_month=11) is None


def test_a_passed_date_with_no_record_is_late(paths):
    assert one(paths, "urssaf", "2026-04").status == dec.LATE


def test_each_site_shows_exactly_one_upcoming_declaration(paths):
    items = dec.review(paths, books(paths), today=TODAY, since="2026-02")
    upcoming = [d.site for d in items if d.status == dec.UPCOMING]
    assert sorted(upcoming) == ["caf", "france-travail", "urssaf"]


def test_months_before_the_start_are_not_asked_about(paths):
    with (paths.space_root / dec.RULES_FILE).open("a", encoding="utf-8") as f:
        f.write("start: 2026-05\n")
    items = dec.review(paths, books(paths), today=TODAY)
    assert min(d.period for d in items) == "2026-05"
    # Asking for older months still shows them.
    assert min(d.period for d in dec.review(paths, books(paths), today=TODAY, since="2026-02")) == "2026-02"


# ── what was declared, against the bank ─────────────────────────────────────


def test_a_rounded_declaration_matches_and_a_wrong_one_does_not(paths):
    dec.record(paths, "urssaf", "2026-05", {"2026-05": Decimal(1200)})
    assert one(paths, "urssaf", "2026-05").status == dec.DECLARED
    dec.record(paths, "urssaf", "2026-05", {"2026-05": Decimal(0)})
    assert one(paths, "urssaf", "2026-05").status == dec.MISMATCH
    # A correction replaces it; the file keeps all three.
    dec.record(paths, "urssaf", "2026-05", {"2026-05": Decimal(1201)})
    assert one(paths, "urssaf", "2026-05").status == dec.DECLARED
    assert len((paths.space_root / dec.LOG_FILE).read_text(encoding="utf-8").splitlines()) == 3


def test_zero_declared_beside_an_undecided_payment_is_a_mismatch(paths):
    put(paths, "2026-06-09-revolut-usd.csv", WALLET
        + "Top-up,Current,2026-04-14 09:00:00,2026-04-14 09:00:00,Store payout,80.00,0.00,USD,DONE,1\n")
    dec.record(paths, "urssaf", "2026-04", {"2026-04": Decimal(0)})
    assert one(paths, "urssaf", "2026-04").status == dec.MISMATCH


def test_a_missing_statement_cannot_prove_too_much_was_declared(paths):
    (paths.space_root / dec.STATEMENTS_DIR / "2026-06-09-credit-mutuel.csv").unlink()
    dec.record(paths, "urssaf", "2026-05", {"2026-05": Decimal(1200)})
    d = one(paths, "urssaf", "2026-05")
    assert d.status == dec.DECLARED
    assert "not checked" in dec.what_next(d)


@pytest.mark.parametrize("site, period, amounts, problem", [
    ("tax-office", "2026-05", {"2026-05": Decimal(1)}, "unknown site"),
    ("urssaf", "2026-13", {"2026-13": Decimal(1)}, "not a month"),
    ("urssaf", "2026-05", {"2026-04": Decimal(1)}, "exactly: 2026-05"),
    ("urssaf", "2026-05", {"2026-05": Decimal(-1)}, "negative"),
    ("caf", "2026-06", {"2026-06": Decimal(1)}, "no declaration"),
])
def test_a_wrong_record_is_refused(paths, site, period, amounts, problem):
    with pytest.raises(ValueError, match=problem):
        dec.record(paths, site, period, amounts, caf_month=2)
    assert not (paths.space_root / dec.LOG_FILE).exists()


# ── rules ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("old, new", [
    ("kind: turnover", "kind: turnovr"),
    ("sites: [urssaf, france-travail, caf]", "sites: [ursaf]"),
    ("caf_month: 2", ""),
    ('match: "ACME"', 'match: ""'),
    ("caf_month: 2", "caf_month: 2\nstart: last year"),
])
def test_a_typo_in_the_rules_is_an_error(paths, old, new):
    f = paths.space_root / dec.RULES_FILE
    f.write_text(RULES.replace(old, new), encoding="utf-8")
    with pytest.raises(ValueError):
        dec.load_rules(paths)


def test_the_printed_example_is_valid(paths):
    (paths.space_root / dec.RULES_FILE).write_text(dec.EXAMPLE_RULES, encoding="utf-8")
    assert dec.load_rules(paths).sites == ("urssaf", "france-travail", "caf")


def test_a_rate_is_read_once_and_a_failure_is_not_remembered(tmp_path, monkeypatch):
    import io
    import urllib.error

    asked = []

    def down(req, timeout):
        raise urllib.error.URLError("offline")

    def up(req, timeout):
        asked.append(req.full_url)
        return io.BytesIO(b'{"rates": {"EUR": 0.9}}')

    day = date(2026, 5, 14)
    monkeypatch.setattr(dec.urllib.request, "urlopen", down)
    assert dec.RateBook(tmp_path / "fx.json")("USD", day) is None
    monkeypatch.setattr(dec.urllib.request, "urlopen", up)
    assert dec.RateBook(tmp_path / "fx.json")("USD", day) == Decimal("0.9")
    assert dec.RateBook(tmp_path / "fx.json")("USD", day) == Decimal("0.9")
    assert asked == ["https://api.frankfurter.dev/v1/2026-05-14?base=USD&symbols=EUR"]


# ── the message and the commands ────────────────────────────────────────────


def test_the_message_names_no_payer_and_is_empty_when_nothing_is_needed(paths):
    put(paths, "2026-06-09-revolut-usd.csv", WALLET
        + "Top-up,Current,2026-05-14 09:00:00,2026-05-14 09:00:00,Jane Doe,80.00,0.00,USD,DONE,1\n")
    d = one(paths, "urssaf", "2026-05")
    text = dec.message([d], today=TODAY)
    assert "URSSAF" in text and "2026-06-30" in text
    assert "Jane" not in text
    assert dec.message([one(paths, "caf", "2026-08")], today=TODAY) == ""


def test_the_commands_record_and_list(paths):
    space = ["--space", str(paths.space_root)]
    r = runner.invoke(paperwork_app, ["declared", "urssaf", "2026-05", "--amount", "1200,50", "--json", *space])
    assert r.exit_code == 0, r.output
    assert json.loads(r.output)["amounts"] == {"2026-05": "1200.50"}

    r = runner.invoke(paperwork_app, ["declarations", "--since", "2026-05", "--json", *space])
    assert r.exit_code == 0, r.output
    rows = {(d["site"], d["period"]): d for d in json.loads(r.output)["declarations"]}
    assert rows["urssaf", "2026-05"]["status"] == dec.DECLARED

    r = runner.invoke(paperwork_app, ["declarations", "--month", "2026-05", *space])
    assert r.exit_code == 0, r.output
    assert "Turnover: 1200.50 EUR" in r.output


def test_no_rules_file_explains_itself(paths):
    (paths.space_root / dec.RULES_FILE).unlink()
    r = runner.invoke(paperwork_app, ["declarations", "--space", str(paths.space_root)])
    assert r.exit_code == 1
    assert "accounts:" in r.output


@pytest.mark.parametrize("args", [
    ["declarations", "--month", "2026-5"],
    ["declarations", "--month", "2026-05", "--send"],
    ["declared", "urssaf", "2026-05", "--amount", "lots"],
    ["declared", "urssaf", "2026-05", "--amount", "NaN"],
])
def test_bad_arguments_exit_2(paths, args):
    assert runner.invoke(paperwork_app, [*args, "--space", str(paths.space_root)]).exit_code == 2


def test_send_is_silent_when_nothing_needs_the_operator(paths, monkeypatch):
    from navig_cabinet import _core

    sent = []
    monkeypatch.setattr(_core, "notify_available", lambda: True)
    monkeypatch.setattr(_core, "notify_operator", lambda text, **kw: sent.append((text, kw)) or True)
    monkeypatch.setattr(dec, "review", lambda *a, **k: [])
    args = ["declarations", "--send", "--space", str(paths.space_root)]
    assert runner.invoke(paperwork_app, args).exit_code == 0
    assert sent == []

    late = dec.schedule("urssaf", "2026-04")
    late.status = dec.LATE
    monkeypatch.setattr(dec, "review", lambda *a, **k: [late])
    assert runner.invoke(paperwork_app, args).exit_code == 0
    assert len(sent) == 1 and sent[0][1] == {"kind": "deadlines"}
