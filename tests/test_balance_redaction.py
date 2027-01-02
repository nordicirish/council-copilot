"""Account amounts are hidden in Council text and stock prices are kept. Every figure here is made up."""

import os
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "python"))

from balance_redaction import REDACTED, redact_balances


class TestBalanceRedaction(unittest.TestCase):
    def test_account_amounts_are_hidden_whole(self):
        for text in (
            "NAV $250,000", "NAV: 250,000", "NAV is $1.2M", "Total NAV USD 250,000.50", "net liquidation value of $8,100",
            "cash is $5,000", "$5,000 in cash", "cash balance below $900", "cash $5k", "buying power $7,500", "account value: $8,200",
            "portfolio value $8,200.10", "equity value slipped to $8,200", "Unrealized P&L +$1,300.25", "P&L -$700", "est. $900 proceeds",
            "`~$900.00` est. proceeds", "$5,000 available", "about \u20ac3,900 free", "EUR 3,900.10", "3,900 EUR", "\\u20ac3,900.10",
            '"unallocated_cash_usd": "3900.10"', "cash_eur=3900.10", "a pilot order of $12,500", "**cash** reconciled at **$4,100.20 USD**",
            "cash $**5,000**", "cash **$**5,000", "cash $~5,000", "\u20ac**3,900**", "**3,900** EUR", "3,900 **EUR**", "5,000\u20ac", "5000 \u20ac",
            "cash at close: $5,000", "cash at the open $5,000", "Cash after trim: $5,000", "cash after the sell is $5,000", "cash in IBKR: $5,000",
            "Unallocated cash after trade = $5,000", "cash to buy: $5,000", "cash available to buy: $5,000", "cash from the trim $900",
            "buying power after stop: $5,000", "NAV at close $9,400", "portfolio value at the close: $9,400", "proceeds from the sell $2,500",
            "P&L on closed trades $1,300", "P&L on the sell: -$700", "P&L: $-500", "sell proceeds $900", "net proceeds after sell $900",
            "buy with cash $900", "cash at entry $5,000", "cash vs target $5,000", "CASH LEFT $5,000", "Cash target $5,000", "target cash $5,000",
            "cash GTC $5,000", "AVAILABLE $5,000", "TOTAL ASSETS $9,500", "cash above $640", "cash level $640", "cash is low ($640)",
            "cash raised $5,000", "cash offered $900", "cash $5,000-6,000", "\u20ac1,000-1,500 cash", "realized profit of $1,300",
            "unrealized loss -$700", "NAV 250k", "NAV (250,000)", "| NAV | 9,400 |", '{"cash_usd": 640}', '{"note": "ok\\nNAV $9,400"}',
            "EUR 3,900 USD 4,212", "Net worth $9,876", "Cash after the ACME trim: $5,000", "Cash EOD $5,000", "Cash in EUR at $640", "P&L YTD: $1,300", "NAV (est. $9,400)",
            "P/L: -$700", "$900 realized P&L", "ACME position value $8,200", "Total value: $8,765", "Your holdings are worth $8,765", "Position value $3,456",
            "Position size: $3,456", "Exposure: $3,456", "Unrealised loss of $1,234", "Profit of $1,234", "Realised P/L: $1,234", "Gain: +$1,234",
            "a $1,234 profit", "Cash (EUR): 5,432.10", "Cash (settled): 5,432.10",
        ):
            with self.subTest(text):
                out = redact_balances(text)
                self.assertIn(REDACTED, out)
                self.assertNotRegex(out, r"\d")

    def test_both_halves_of_a_conversion_are_hidden(self):
        for text in (
            "Zero unallocated cash (\u20ac1,000.00 / 1,080.00 USD)", "trims totaling ~$1,080 gross (\u20ac1,000)", "cash \u20ac1,000 ($1,080)",
            "Proof: ($1080.00 / 1.080000) = EUR 1000.00", "Proof: (1000.00 * 1.080000) = $1,080.00", "cash rose from $5,000 to $6,000",
            "equity MV ($8,000.00 / $9,000.00)", "NAV fell to $9,400 from $9,800", "cash between $5,000 and $6,000", "Cash: $1,111 -> $5,432", "Cash: $1,111 \u2192 $5,432",
            "gross $1,080 (\u2248 \u20ac1,000)", "$1,080 (about \u20ac1,000)", "$1,080 (~\u20ac1,000)", "Cash after the trim is $5,000 and NAV is $9,400",
        ):
            with self.subTest(text):
                self.assertNotRegex(redact_balances(text).replace("1.080000", ""), r"\d")

    def test_stock_prices_and_company_figures_are_kept(self):
        for text in (
            "BUY ACME above $130, stop $118, target $150", "BUY on a liquidity sweep above $41.20", "a thin liquidity pocket to VWAP (`$41.20`)",
            "do not deploy cash (watchlisted at $141.20)", "raise cash: sell 30 sh limit $41.20", "limit $41.20\u2013$41.60, stop $39",
            "cash is tight, ACME $41.20", "$0.50 cash dividend", "$300M working capital and $120M cash", "ACME equity offering priced at $41.20",
            "portfolio risk is high; ACME trades at $41.20", "NAV/share $41.20", "1.0800 EUR/USD", "at EURUSD 1.0800", "cash 12.50% of NAV",
            "BTC $95,000", "$250,000 premium in calls", "GIANT spot $1,250.50", "sell ACME $40 cash-secured put", "stop_loss: $118.00", "take_profit: $150", "reduce exposure below $38.10",
            "hold cash for ACME entry $41.20", "position size * 0.50", "portfolio_total_value * 0.05", "NAV * 0.01", "raise cash if ACME loses $38.10", "use cash to add ACME below $41.20", "buy-side liquidity resting at $42.00",
            "take profit $150", "cut exposure at $41.20 resistance", "exposure rises if $41.20 flip breaks", "stop loss $118", "a loss of $0.52 per share", "$150 profit target", "risk 1% of NAV, invalidation $38.10", "5% of NAV at $41.20",
            "P&L +12%, ACME now $41.20", "2% NAV: ACME pullback $41.20 to $42.00", "market cap $12,000,000,000", "gold $12,650", "Nasdaq $21,000",
            "hold cash until ACME reclaims $41.20", "raise cash: sell 30 sh at $41.20", "NAV risk aside, ACME carries an unused $40.5M shelf",
        ):
            with self.subTest(text):
                self.assertEqual(redact_balances(text), text)

    def test_only_the_account_amount_is_hidden_in_a_mixed_call(self):
        out = redact_balances("TRIM ACME: sell 30 sh limit ~$41.20 (sweep $40.90 if unfilled; ~$1,236 / \u20ac1,144); cash then $5,000, stop $38.")
        self.assertEqual(out, f"TRIM ACME: sell 30 sh limit ~$41.20 (sweep $40.90 if unfilled; ~{REDACTED} / {REDACTED}); cash then {REDACTED}, stop $38.")
        self.assertEqual(redact_balances(out), out)
        self.assertEqual(redact_balances("limit $41.20 net proceeds $1,236"), f"limit $41.20 net proceeds {REDACTED}")
        self.assertEqual(redact_balances("Sell 30 sh for $1,236 proceeds, buy with $900 cash; NAV +3% to $9,400"),
                         f"Sell 30 sh for {REDACTED} proceeds, buy with {REDACTED} cash; NAV +3% to {REDACTED}")
        self.assertEqual(redact_balances("(`60%` of NAV, `$9,400`)"), f"(`60%` of NAV, `{REDACTED}`)")
        for lead in ("limit $41.20\u2013$41.60 (front-run $42.00 \u2248 ", "gap above $42.00 \u2014 ", "sell into the gap at $42.00 ("):
            self.assertEqual(redact_balances(lead + "$1,236 / \u20ac1,144)"), f"{lead}{REDACTED} / {REDACTED})")
        self.assertEqual(redact_balances("sell 30 sh at $41.20 (est. $1,236 / \u20ac1,144; leaves 60 sh)"),
                         f"sell 30 sh at $41.20 (est. {REDACTED} / {REDACTED}; leaves 60 sh)")

    def test_empty_and_awkward_text(self):
        self.assertEqual([redact_balances(x) for x in (None, "", 5)], ["", "", "5"])
        for text in ("1," * 10000, "$1 " * 7000, "cash " * 4000, "cash" + " " * 20000 + "x", "cash$**" * 3000, "NAV_" * 5000, "\u20ac " * 9000, "$ " * 10000, "1" * 20000, "NAV$" + "9" * 400):
            started = time.perf_counter()
            redact_balances(text)
            self.assertLess(time.perf_counter() - started, 3)


if __name__ == "__main__":
    unittest.main()
