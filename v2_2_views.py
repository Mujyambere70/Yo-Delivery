"""HTTP adapters for version 2.2."""

from flask import abort, flash, jsonify, redirect, render_template, request, url_for

from core import ShopError


def register(app, store, h):
    @app.before_request
    def limit_tools():
        if request.endpoint in {"listing_help", "meals", "add_meal", "daily_games"}:
            if not store.rate_ok("tools", str(h.user_id() or request.remote_addr)):
                abort(429)

    @app.get("/api/v2/spellcheck")
    @app.post("/seller/products/check")
    @h.seller_required
    def listing_help():
        if request.shop["status"] != "Approved":
            abort(403)
        if "sku" in request.values:
            return jsonify(store.lookup_code(request.values["sku"][:80]))
        return jsonify(store.spellcheck(request.values.get("text", "")))

    @app.get("/meals")
    def meals():
        try:
            kits = store.meals(request.args.get("diet", ""), request.args.get("budget", ""))
        except ShopError as error:
            flash(str(error), "error")
            kits = []
        return render_template("meals.html", kits=kits)

    @app.post("/meals")
    @h.login_required
    def add_meal():
        try:
            store.add_meal(h.user_id(), request.form.get("kit"))
            h.act("Meal", "Added ingredients")
            return redirect(url_for("cart"))
        except ShopError as error:
            flash(str(error), "error")
            return redirect(url_for("meals"))

    @app.route("/rewards/games", methods=["GET", "POST"])
    @h.login_required
    def daily_games():
        if request.method == "GET":
            return render_template("rewards/games.html")
        f = request.form
        try:
            state = store.play_daily(h.user_id(), f.get("game"), f.get("version", ""), f.get("guess", "")[:100])
        except ShopError:
            return jsonify(error="invalid"), 409
        if state["result"] == "won" and f.get("version"):
            h.act("Daily games", f["game"])
        return jsonify(state)
