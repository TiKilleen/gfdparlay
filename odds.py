from decimal import Decimal, ROUND_HALF_UP


def american_to_decimal(odds):
    odds = Decimal(odds)
    if odds > 0:
        return Decimal(1) + odds / Decimal(100)
    return Decimal(1) + Decimal(100) / abs(odds)


def combined_decimal_odds(american_odds_list):
    combined = Decimal(1)
    for odds in american_odds_list:
        combined *= american_to_decimal(odds)
    return combined


def money(value):
    return Decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def compute_bet_outcome(bet):
    """(result, profit) for a Bet. The result always follows the legs; a
    cash out replaces only the profit, and is known even while legs are
    still pending.
    """
    result, profit = _outcome_from_legs(bet)
    if bet.cashout_amount is not None:
        profit = money(Decimal(bet.cashout_amount) - Decimal(bet.risk_amount))
    return result, profit


def _outcome_from_legs(bet):
    """Derive (result, profit) for a Bet from its legs' results and stake.

    Mirrors standard sportsbook parlay rules: any losing leg loses the whole
    bet; push legs are dropped and odds recombined over the remaining legs;
    if every leg pushes, the whole bet pushes (stake returned). A win pays
    out bet.to_win_override when set -- sportsbook boosts/promos don't
    follow plain odds math, so a manually-entered real payout takes
    precedence over the odds-derived estimate.
    """
    risk = Decimal(bet.risk_amount)
    override = bet.to_win_override

    if not bet.is_parlay:
        leg = bet.legs[0]
        if leg.result == "pending":
            return "pending", None
        if leg.result == "loss":
            return "loss", money(-risk)
        if leg.result == "push":
            return "push", money(0)
        if override is not None:
            return "win", money(override)
        decimal_odds = american_to_decimal(leg.odds)
        return "win", money(risk * (decimal_odds - 1))

    leg_results = [leg.result for leg in bet.legs]
    if "pending" in leg_results:
        return "pending", None
    if "loss" in leg_results:
        return "loss", money(-risk)

    winning_legs = [leg for leg in bet.legs if leg.result == "win"]
    if not winning_legs:
        return "push", money(0)

    if override is not None:
        return "win", money(override)

    combined = combined_decimal_odds(leg.odds for leg in winning_legs)
    return "win", money(risk * (combined - 1))
