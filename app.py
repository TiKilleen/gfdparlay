import hmac
from datetime import date
from decimal import Decimal, InvalidOperation

from flask import Flask, abort, redirect, render_template, request, session, url_for
from flask_migrate import Migrate

import analytics
import config
from extensions import db
from models import Bet, BetType, Bettor, Leg, Player, PropCategory, RESULT_VALUES
from odds import combined_decimal_odds, compute_bet_outcome, money

migrate = Migrate()


def create_app():
    app = Flask(__name__)
    app.config.from_object(config)

    db.init_app(app)
    migrate.init_app(app, db)

    @app.template_filter("money")
    def money_filter(value):
        if value is None:
            return "-"
        return f"-${-value:.2f}" if value < 0 else f"${value:.2f}"

    OPEN_PATHS = {"/", "/login", "/health"}

    @app.before_request
    def require_login():
        # Left unset, the app stays fully open -- this only starts gating
        # anything once EDIT_PASSWORD is actually configured.
        if not config.EDIT_PASSWORD:
            return
        if request.path in OPEN_PATHS or request.path.startswith("/static"):
            return
        if session.get("authorized"):
            return
        return redirect(url_for("login", next=request.path))

    @app.context_processor
    def inject_auth_state():
        return {"password_gate_enabled": bool(config.EDIT_PASSWORD), "is_authorized": bool(session.get("authorized"))}

    register_routes(app)
    return app


def get_or_create_player(name):
    name = name.strip()
    if not name:
        return None
    player = Player.query.filter(func_lower_eq(Player.display_name, name)).first()
    if player:
        return player
    player = Player(display_name=name, source="manual")
    db.session.add(player)
    db.session.flush()
    return player


def get_or_create_prop_category(name):
    name = name.strip()
    category = PropCategory.query.filter(func_lower_eq(PropCategory.name, name)).first()
    if category:
        return category
    category = PropCategory(name=name)
    db.session.add(category)
    db.session.flush()
    return category


def func_lower_eq(column, value):
    return db.func.lower(column) == value.lower()


def parse_optional_decimal(raw_value):
    if raw_value is None or not raw_value.strip():
        return None
    return Decimal(raw_value)


def parse_sport_filter(param_name, default):
    raw = request.args.get(param_name, default)
    return raw, (None if raw == "all" else raw)


def parse_bet_type_filter(param_name):
    raw = request.args.get(param_name, "all")
    return raw, (None if raw == "all" else int(raw))


def parse_legs_from_form(form):
    bettor_ids = form.getlist("leg_bettor_id")
    player_names = form.getlist("leg_player_name")
    category_names = form.getlist("leg_prop_category")
    descriptions = form.getlist("leg_description")
    odds_values = form.getlist("leg_odds")

    if not bettor_ids:
        abort(400, "A bet needs at least one leg")

    legs = []
    for i in range(len(bettor_ids)):
        legs.append(
            {
                "bettor_id": int(bettor_ids[i]),
                "player": get_or_create_player(player_names[i]),
                "prop_category": get_or_create_prop_category(category_names[i]),
                "description": descriptions[i].strip(),
                "odds": int(odds_values[i]),
            }
        )
    return legs


def register_routes(app):
    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.route("/login", methods=["GET", "POST"])
    def login():
        error = None
        if request.method == "POST":
            entered = request.form.get("password", "")
            if config.EDIT_PASSWORD and hmac.compare_digest(entered, config.EDIT_PASSWORD):
                session.permanent = True
                session["authorized"] = True
                return redirect(request.args.get("next") or url_for("dashboard"))
            error = "Wrong password."
        return render_template("login.html", error=error)

    @app.get("/logout")
    def logout():
        session.pop("authorized", None)
        return redirect(url_for("dashboard"))

    @app.get("/")
    def dashboard():
        pending_bets = (
            Bet.query.filter_by(result="pending")
            .order_by(Bet.placed_date)
            .all()
        )

        bs_sport_raw, bs_sport = parse_sport_filter("bs_sport", "all")
        bs_bet_type_raw, bs_bet_type_id = parse_bet_type_filter("bs_bet_type")
        pl_sport_raw, pl_sport = parse_sport_filter("pl_sport", "NFL")
        pc_sport_raw, pc_sport = parse_sport_filter("pc_sport", "NFL")

        return render_template(
            "dashboard.html",
            pending_bets=pending_bets,
            sports=analytics.distinct_sports(),
            bet_types=BetType.query.order_by(BetType.name).all(),
            group_players=analytics.player_leaderboard(is_group_bet=True, sport=pl_sport),
            group_bettors=analytics.bettor_scoreboard(
                is_group_bet=True, sport=bs_sport, bet_type_id=bs_bet_type_id
            ),
            group_categories=analytics.category_breakdown(is_group_bet=True, sport=pc_sport),
            selected={
                "bs_sport": bs_sport_raw,
                "bs_bet_type": bs_bet_type_raw,
                "pl_sport": pl_sport_raw,
                "pc_sport": pc_sport_raw,
            },
        )

    @app.get("/performance")
    def performance():
        """My Overall Performance, split off the public dashboard onto its
        own route specifically so it falls under the password gate --
        real money and personal picking-record data, not something to
        show friends along with the shared dashboard link.
        """
        roi_sport_raw, roi_sport = parse_sport_filter("roi_sport", "all")
        roi_bet_type_raw, roi_bet_type_id = parse_bet_type_filter("roi_bet_type")
        bc_sport_raw, bc_sport = parse_sport_filter("bc_sport", "all")

        bettors = Bettor.query.order_by(Bettor.name).all()
        bc_bettor_code = request.args.get("bc_bettor", "ME")
        bc_bettor = next((b for b in bettors if b.short_code == bc_bettor_code), None)
        if bc_bettor is None:
            bc_bettor = next((b for b in bettors if b.short_code == "ME"), None)

        my_roi = analytics.overall_roi_by_sport_and_type(
            sport=roi_sport, bet_type_id=roi_bet_type_id
        )

        return render_template(
            "performance.html",
            sports=analytics.distinct_sports(),
            bet_types=BetType.query.order_by(BetType.name).all(),
            bettors=bettors,
            my_categories=analytics.bet_category_breakdown_by_bettor(
                bc_bettor.id, sport=bc_sport
            )
            if bc_bettor
            else [],
            my_roi=my_roi,
            my_roi_total=analytics.roi_total(my_roi),
            selected={
                "roi_sport": roi_sport_raw,
                "roi_bet_type": roi_bet_type_raw,
                "bc_sport": bc_sport_raw,
                "bc_bettor": bc_bettor.short_code if bc_bettor else "ME",
            },
        )

    @app.get("/bets")
    def bets_list():
        scope = request.args.get("scope", "all")
        status = request.args.get("status", "all")

        query = Bet.query
        if scope == "group":
            query = query.filter(Bet.is_group_bet.is_(True))
        elif scope == "solo":
            query = query.filter(Bet.is_group_bet.is_(False))
        if status == "pending":
            query = query.filter(Bet.result == "pending")
        elif status == "graded":
            query = query.filter(Bet.result != "pending")

        bets = query.order_by(Bet.placed_date.desc(), Bet.id.desc()).all()
        return render_template("bets_list.html", bets=bets, scope=scope, status=status)

    @app.route("/bets/new", methods=["GET", "POST"])
    def bets_new():
        if request.method == "GET":
            return render_template(
                "bets_form.html",
                bet_types=BetType.query.order_by(BetType.name).all(),
                bettors=Bettor.query.order_by(Bettor.name).all(),
                player_names=[p.display_name for p in Player.query.all()],
                category_names=[c.name for c in PropCategory.query.all()],
                today=date.today().isoformat(),
            )

        form = request.form
        try:
            bet_type_id = int(form["bet_type_id"])
            placed_date = date.fromisoformat(form["placed_date"])
            risk_amount = Decimal(form["risk_amount"])
            to_win_override = parse_optional_decimal(form.get("to_win_override"))
        except (KeyError, ValueError, InvalidOperation):
            abort(400, "Missing or invalid bet fields")

        legs = parse_legs_from_form(request.form)

        bet = Bet(
            sport=form["sport"].strip(),
            bet_type_id=bet_type_id,
            is_group_bet="is_group_bet" in form,
            sportsbook=form.get("sportsbook") or None,
            placed_date=placed_date,
            risk_amount=risk_amount,
            notes=form.get("notes") or None,
            is_parlay=len(legs) > 1,
            to_win_override=to_win_override,
        )
        bet.legs = [Leg(**leg_data) for leg_data in legs]

        combined = combined_decimal_odds(leg["odds"] for leg in legs)
        bet.to_win_amount = money(risk_amount * (combined - 1))

        db.session.add(bet)
        db.session.commit()
        return redirect(url_for("bet_detail", bet_id=bet.id))

    @app.get("/bets/<int:bet_id>")
    def bet_detail(bet_id):
        bet = Bet.query.get_or_404(bet_id)
        return render_template("bets_detail.html", bet=bet, result_values=RESULT_VALUES)

    @app.route("/bets/<int:bet_id>/edit", methods=["GET", "POST"])
    def bet_edit(bet_id):
        bet = Bet.query.get_or_404(bet_id)

        if request.method == "GET":
            existing_legs = [
                {
                    "bettor_id": leg.bettor_id,
                    "player_name": leg.player.display_name if leg.player else "",
                    "prop_category": leg.prop_category.name,
                    "description": leg.description,
                    "odds": leg.odds,
                }
                for leg in bet.legs
            ]
            return render_template(
                "bets_edit.html",
                bet=bet,
                bet_types=BetType.query.order_by(BetType.name).all(),
                bettors=Bettor.query.order_by(Bettor.name).all(),
                player_names=[p.display_name for p in Player.query.all()],
                category_names=[c.name for c in PropCategory.query.all()],
                existing_legs=existing_legs,
            )

        form = request.form
        try:
            bet_type_id = int(form["bet_type_id"])
            placed_date = date.fromisoformat(form["placed_date"])
            risk_amount = Decimal(form["risk_amount"])
            to_win_override = parse_optional_decimal(form.get("to_win_override"))
        except (KeyError, ValueError, InvalidOperation):
            abort(400, "Missing or invalid bet fields")

        legs = parse_legs_from_form(form)

        bet.sport = form["sport"].strip()
        bet.bet_type_id = bet_type_id
        bet.is_group_bet = "is_group_bet" in form
        bet.sportsbook = form.get("sportsbook") or None
        bet.placed_date = placed_date
        bet.risk_amount = risk_amount
        bet.notes = form.get("notes") or None
        bet.is_parlay = len(legs) > 1
        bet.to_win_override = to_win_override

        existing_leg_rows = list(bet.legs)
        if len(existing_leg_rows) == len(legs):
            # Same leg count -- update in place so any existing grading
            # on this bet survives the edit.
            for leg_row, leg_data in zip(existing_leg_rows, legs):
                leg_row.bettor_id = leg_data["bettor_id"]
                leg_row.player = leg_data["player"]
                leg_row.prop_category = leg_data["prop_category"]
                leg_row.description = leg_data["description"]
                leg_row.odds = leg_data["odds"]
        else:
            # Leg count changed -- no reliable way to map old results onto
            # a different set of legs, so replace them and reset grading.
            bet.legs = [Leg(**leg_data) for leg_data in legs]
            bet.result = "pending"
            bet.profit = None

        combined = combined_decimal_odds(leg["odds"] for leg in legs)
        bet.to_win_amount = money(risk_amount * (combined - 1))

        bet.result, bet.profit = compute_bet_outcome(bet)

        db.session.commit()
        return redirect(url_for("bet_detail", bet_id=bet.id))

    @app.post("/bets/<int:bet_id>/grade")
    def bet_grade(bet_id):
        bet = Bet.query.get_or_404(bet_id)
        for leg in bet.legs:
            result = request.form.get(f"leg_result_{leg.id}")
            if result in RESULT_VALUES:
                leg.result = result

        bet.result, bet.profit = compute_bet_outcome(bet)
        db.session.commit()
        return redirect(url_for("bet_detail", bet_id=bet.id))

    @app.post("/bets/<int:bet_id>/override")
    def bet_override(bet_id):
        bet = Bet.query.get_or_404(bet_id)
        try:
            bet.to_win_override = parse_optional_decimal(request.form.get("to_win_override"))
        except InvalidOperation:
            abort(400, "Invalid override amount")

        # Refresh stored profit now rather than waiting for a re-grade that
        # may never happen.
        bet.result, bet.profit = compute_bet_outcome(bet)
        db.session.commit()
        return redirect(url_for("bet_detail", bet_id=bet.id))

    @app.post("/bets/<int:bet_id>/cashout")
    def bet_cashout(bet_id):
        bet = Bet.query.get_or_404(bet_id)
        try:
            amount = parse_optional_decimal(request.form.get("cashout_amount"))
        except InvalidOperation:
            abort(400, "Invalid cash out amount")
        if amount is not None and (not amount.is_finite() or amount < 0):
            abort(400, "Invalid cash out amount")

        bet.cashout_amount = amount
        bet.result, bet.profit = compute_bet_outcome(bet)
        db.session.commit()
        return redirect(url_for("bet_detail", bet_id=bet.id))

    @app.route("/bettors", methods=["GET", "POST"])
    def bettors_page():
        if request.method == "POST":
            name = request.form.get("name", "").strip()
            short_code = request.form.get("short_code", "").strip().upper()
            if name and short_code:
                db.session.add(
                    Bettor(
                        name=name,
                        short_code=short_code,
                        include_in_scoring="include_in_scoring" in request.form,
                    )
                )
                db.session.commit()
            return redirect(url_for("bettors_page"))
        return render_template(
            "bettors.html", bettors=Bettor.query.order_by(Bettor.name).all()
        )

    @app.post("/bettors/<int:bettor_id>/scoring")
    def bettor_scoring(bettor_id):
        bettor = Bettor.query.get_or_404(bettor_id)
        bettor.include_in_scoring = not bettor.include_in_scoring
        db.session.commit()
        return redirect(url_for("bettors_page"))

    @app.route("/bet-types", methods=["GET", "POST"])
    def bet_types_page():
        if request.method == "POST":
            name = request.form.get("name", "").strip()
            default_is_group = "default_is_group" in request.form
            if name:
                db.session.add(BetType(name=name, default_is_group=default_is_group))
                db.session.commit()
            return redirect(url_for("bet_types_page"))
        return render_template(
            "bet_types.html", bet_types=BetType.query.order_by(BetType.name).all()
        )

    @app.route("/players", methods=["GET", "POST"])
    def players_page():
        if request.method == "POST":
            name = request.form.get("display_name", "").strip()
            if name:
                get_or_create_player(name)
                db.session.commit()
            return redirect(url_for("players_page"))
        return render_template(
            "players.html", players=Player.query.order_by(Player.display_name).all()
        )


app = create_app()

if __name__ == "__main__":
    import os

    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=True)
