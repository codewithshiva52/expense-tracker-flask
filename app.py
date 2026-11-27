import math
import os
from datetime import date
from pathlib import Path

import click
from flask import Flask, jsonify, render_template, request
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import and_, func, select
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.exceptions import HTTPException


db = SQLAlchemy()

DEFAULT_CATEGORIES = (
    ("Food", "🍽️"),
    ("Transport", "🚌"),
    ("Bills", "🧾"),
    ("Shopping", "🛍️"),
    ("Entertainment", "🎬"),
)


class Category(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), unique=True, nullable=False)
    icon = db.Column(db.String(20), nullable=True)
    expenses = db.relationship(
        "Expense",
        back_populates="category",
        cascade="all, delete-orphan",
    )


class Expense(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    amount = db.Column(db.Float, nullable=False)
    category_id = db.Column(
        db.Integer,
        db.ForeignKey("category.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    description = db.Column(db.String(250), nullable=False, default="")
    date = db.Column(db.Date, nullable=False, index=True)
    created_at = db.Column(
        db.DateTime,
        nullable=False,
        server_default=func.current_timestamp(),
    )
    category = db.relationship("Category", back_populates="expenses")


def create_app(test_config=None):
    app = Flask(__name__, instance_relative_config=True)
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("SECRET_KEY", "change-this-development-secret"),
        SQLALCHEMY_DATABASE_URI=os.environ.get(
            "DATABASE_URL",
            f"sqlite:///{Path(app.instance_path, 'expense_tracker.db').as_posix()}",
        ),
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
    )
    if test_config:
        app.config.update(test_config)

    Path(app.instance_path).mkdir(parents=True, exist_ok=True)
    db.init_app(app)

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/api/categories")
    def get_categories():
        categories = db.session.execute(
            select(Category).order_by(Category.name.asc())
        ).scalars()
        return jsonify(
            categories=[
                {"id": item.id, "name": item.name, "icon": item.icon}
                for item in categories
            ]
        ), 200

    @app.get("/api/expenses")
    def get_expenses():
        rows = db.session.execute(
            select(Expense, Category.name, Category.icon)
            .join(Category)
            .order_by(Expense.date.desc(), Expense.created_at.desc(), Expense.id.desc())
        )
        return jsonify(
            expenses=[
                _expense_to_dict(expense, category_name, category_icon)
                for expense, category_name, category_icon in rows
            ]
        ), 200

    @app.post("/api/expenses")
    def create_expense():
        payload, error = _read_json_object()
        if error:
            return error

        values, error = _validate_expense_payload(payload)
        if error:
            return error

        category = db.session.get(Category, values["category_id"])
        if category is None:
            return _error("category_id does not match an existing category.", 400)

        expense = Expense(
            amount=values["amount"],
            category_id=values["category_id"],
            description=values["description"],
            date=values["date"],
        )
        db.session.add(expense)
        try:
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            app.logger.exception("Unable to create expense")
            return _error("The expense could not be saved.", 500)

        return jsonify(
            expense=_expense_to_dict(expense, category.name, category.icon)
        ), 201

    @app.put("/api/expenses/<int:expense_id>")
    def update_expense(expense_id):
        expense = db.session.get(Expense, expense_id)
        if expense is None:
            return _error("Expense not found.", 404)

        payload, error = _read_json_object()
        if error:
            return error

        values, error = _validate_expense_payload(payload, current=expense)
        if error:
            return error

        category = db.session.get(Category, values["category_id"])
        if category is None:
            return _error("category_id does not match an existing category.", 400)

        expense.amount = values["amount"]
        expense.category_id = values["category_id"]
        expense.description = values["description"]
        expense.date = values["date"]
        try:
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            app.logger.exception("Unable to update expense %s", expense_id)
            return _error("The expense could not be updated.", 500)

        return jsonify(
            expense=_expense_to_dict(expense, category.name, category.icon)
        ), 200

    @app.delete("/api/expenses/<int:expense_id>")
    def delete_expense(expense_id):
        expense = db.session.get(Expense, expense_id)
        if expense is None:
            return _error("Expense not found.", 404)

        db.session.delete(expense)
        try:
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            app.logger.exception("Unable to delete expense %s", expense_id)
            return _error("The expense could not be deleted.", 500)

        return jsonify(message="Expense deleted successfully."), 200

    @app.get("/api/summary")
    def get_summary():
        today = date.today()
        month_start = today.replace(day=1)
        if month_start.month == 12:
            next_month = month_start.replace(year=month_start.year + 1, month=1)
        else:
            next_month = month_start.replace(month=month_start.month + 1)

        month_total = db.session.execute(
            select(func.coalesce(func.sum(Expense.amount), 0.0)).where(
                Expense.date >= month_start,
                Expense.date < next_month,
            )
        ).scalar_one()

        category_totals = db.session.execute(
            select(
                Category.id,
                Category.name,
                Category.icon,
                func.coalesce(func.sum(Expense.amount), 0.0).label("total"),
            )
            .outerjoin(
                Expense,
                and_(
                    Expense.category_id == Category.id,
                    Expense.date >= month_start,
                    Expense.date < next_month,
                ),
            )
            .group_by(Category.id, Category.name, Category.icon)
            .order_by(Category.name.asc())
        )
        return jsonify(
            month=month_start.strftime("%Y-%m"),
            total=float(month_total),
            categories=[
                {
                    "id": category_id,
                    "name": name,
                    "icon": icon,
                    "total": float(total),
                }
                for category_id, name, icon, total in category_totals
            ],
        ), 200

    @app.errorhandler(HTTPException)
    def handle_http_error(error):
        if request.path.startswith("/api/"):
            return _error(error.description, error.code or 500)
        return error

    @app.errorhandler(Exception)
    def handle_unexpected_error(error):
        if isinstance(error, HTTPException):
            return handle_http_error(error)
        app.logger.exception("Unhandled application error")
        if request.path.startswith("/api/"):
            return _error("An unexpected server error occurred.", 500)
        return "An unexpected server error occurred.", 500

    @app.cli.command("init-db")
    def init_db_command():
        """Create the database tables and seed the default categories."""
        db.create_all()
        seed_default_categories()
        click.echo("Database initialized and default categories are ready.")

    @app.cli.command("seed-categories")
    def seed_categories_command():
        """Add default categories when the category table is empty."""
        seed_default_categories()
        click.echo("Default categories are ready.")

    return app


def seed_default_categories():
    """Create the standard categories only when no categories exist."""
    if db.session.execute(select(Category.id).limit(1)).first() is not None:
        return

    db.session.add_all(
        Category(name=name, icon=icon) for name, icon in DEFAULT_CATEGORIES
    )
    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        raise


def _read_json_object():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return None, _error("Request body must be a valid JSON object.", 400)
    return payload, None


def _validate_expense_payload(payload, current=None):
    amount = payload.get("amount", current.amount if current else None)
    if isinstance(amount, bool) or not isinstance(amount, (int, float)):
        return None, _error("amount must be a number greater than zero.", 400)
    amount = float(amount)
    if not math.isfinite(amount) or amount <= 0:
        return None, _error("amount must be a finite number greater than zero.", 400)

    category_id = payload.get(
        "category_id", current.category_id if current else None
    )
    if isinstance(category_id, bool) or not isinstance(category_id, int):
        return None, _error("category_id must be an integer.", 400)

    raw_date = payload.get(
        "date", current.date.isoformat() if current else date.today().isoformat()
    )
    if not isinstance(raw_date, str):
        return None, _error("date must be a valid YYYY-MM-DD string.", 400)
    try:
        expense_date = date.fromisoformat(raw_date)
    except ValueError:
        return None, _error("date must be a valid YYYY-MM-DD string.", 400)

    description = payload.get(
        "description", current.description if current else ""
    )
    if not isinstance(description, str):
        return None, _error("description must be a string.", 400)
    description = description.strip()
    if len(description) > 250:
        return None, _error("description must be 250 characters or fewer.", 400)

    return {
        "amount": amount,
        "category_id": category_id,
        "date": expense_date,
        "description": description,
    }, None


def _expense_to_dict(expense, category_name, category_icon):
    return {
        "id": expense.id,
        "amount": expense.amount,
        "category_id": expense.category_id,
        "category": category_name,
        "category_icon": category_icon,
        "description": expense.description,
        "date": expense.date.isoformat(),
        "created_at": (
            expense.created_at.isoformat() if expense.created_at else None
        ),
    }


def _error(message, status_code):
    return jsonify(error=message), status_code


app = create_app()


if __name__ == "__main__":
    app.run()
