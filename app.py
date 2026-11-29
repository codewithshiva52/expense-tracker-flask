import math
import os
import re
import secrets
from datetime import date
from functools import wraps
from pathlib import Path

import click
from flask import (
    Flask,
    abort,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import and_, delete, event, func, inspect, or_, select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from werkzeug.exceptions import HTTPException
from werkzeug.security import check_password_hash, generate_password_hash


db = SQLAlchemy()

LEGACY_USER_EMAIL = "legacy-owner@local.invalid"
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
DEFAULT_CATEGORIES = (
    ("Food", "🍽️"),
    ("Transport", "🚌"),
    ("Bills", "🧾"),
    ("Shopping", "🛍️"),
    ("Entertainment", "🎬"),
)


class User(db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    full_name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(254), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(256), nullable=False)
    is_legacy_owner = db.Column(db.Boolean, nullable=False, default=False)
    role = db.Column(db.String(20), nullable=False, default="user", server_default="user")
    is_active = db.Column(db.Boolean, nullable=False, default=True, server_default="1")
    created_at = db.Column(
        db.DateTime,
        nullable=False,
        server_default=func.current_timestamp(),
    )
    expenses = db.relationship("Expense", back_populates="user")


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
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="RESTRICT"),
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
    user = db.relationship("User", back_populates="expenses")


def create_app(test_config=None):
    app = Flask(__name__, instance_relative_config=True)
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("SECRET_KEY") or secrets.token_hex(32),
        SQLALCHEMY_DATABASE_URI=os.environ.get(
            "DATABASE_URL",
            f"sqlite:///{Path(app.instance_path, 'expense_tracker.db').as_posix()}",
        ),
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE", "").lower()
        in {"1", "true", "yes"},
        ADMIN_EMAIL=os.environ.get("ADMIN_EMAIL"),
        ADMIN_PASSWORD=os.environ.get("ADMIN_PASSWORD"),
    )
    if test_config:
        app.config.update(test_config)

    Path(app.instance_path).mkdir(parents=True, exist_ok=True)
    db.init_app(app)

    with app.app_context():
        if db.engine.dialect.name == "sqlite":
            event.listen(db.engine, "connect", _enable_sqlite_foreign_keys)
        db.create_all()
        _migrate_user_accounts()
        _migrate_expense_ownership()
        _ensure_admin_account(app)
        seed_default_categories()

    @app.before_request
    def load_user_and_validate_csrf():
        user_id = session.get("user_id")
        g.user = db.session.get(User, user_id) if type(user_id) is int else None
        if g.user is not None and not g.user.is_active:
            g.user = None
            session.clear()
        if user_id is not None and g.user is None:
            session.clear()

        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            expected_token = session.get("csrf_token")
            submitted_token = request.headers.get("X-CSRFToken") or request.form.get(
                "csrf_token"
            )
            if (
                not expected_token
                or not submitted_token
                or not secrets.compare_digest(expected_token, submitted_token)
            ):
                abort(400, description="The form expired. Refresh the page and try again.")

    @app.context_processor
    def inject_template_values():
        csrf_token = session.setdefault("csrf_token", secrets.token_urlsafe(32))
        return {"csrf_token": csrf_token, "current_user": g.get("user")}

    @app.get("/")
    @login_required
    def index():
        if g.user.role == "admin":
            return redirect(url_for("admin_dashboard"))
        return render_template("index.html")

    @app.route("/signup", methods=["GET", "POST"])
    def signup():
        if g.user:
            return redirect(url_for("admin_dashboard" if g.user.role == "admin" else "index"))
        if request.method == "GET":
            return render_template("auth.html", mode="signup")

        full_name = request.form.get("full_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")

        if not full_name or len(full_name) > 120:
            return _render_auth_error(
                "signup", "Enter a name between 1 and 120 characters.", full_name, email
            )
        if len(email) > 254 or not EMAIL_PATTERN.fullmatch(email):
            return _render_auth_error("signup", "Enter a valid email address.", full_name, email)
        if len(password) < 8 or len(password) > 128:
            return _render_auth_error(
                "signup", "Your password must be between 8 and 128 characters.", full_name, email
            )
        if password != confirm_password:
            return _render_auth_error(
                "signup", "The passwords do not match.", full_name, email
            )
        if db.session.execute(
            select(User.id).where(User.email == email)
        ).first() is not None:
            return _render_auth_error(
                "signup", "An account with that email already exists.", full_name, email, 409
            )

        user = User(
            full_name=full_name,
            email=email,
            password_hash=generate_password_hash(password),
        )
        db.session.add(user)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return _render_auth_error(
                "signup", "An account with that email already exists.", full_name, email, 409
            )
        except SQLAlchemyError:
            db.session.rollback()
            app.logger.exception("Unable to create account")
            return _render_auth_error(
                "signup", "Your account could not be created. Please try again.",
                full_name, email, 500,
            )

        session.clear()
        session["user_id"] = user.id
        flash("Your account is ready. Welcome to Pennywise!", "success")
        return redirect(url_for("index"))

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if g.user:
            return redirect(url_for("admin_dashboard" if g.user.role == "admin" else "index"))
        if request.method == "GET":
            return render_template("auth.html", mode="login")

        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        if not email or len(email) > 254 or len(password) > 128:
            return _render_auth_error(
                "login", "The email or password is incorrect.", email=email, status_code=401
            )
        user = db.session.execute(
            select(User).where(
                User.email == email,
                User.is_legacy_owner.is_(False),
                User.is_active.is_(True),
            )
        ).scalar_one_or_none()
        if user is None or not check_password_hash(user.password_hash, password):
            return _render_auth_error(
                "login", "The email or password is incorrect.", email=email, status_code=401
            )

        session.clear()
        session["user_id"] = user.id
        flash("You are now logged in.", "success")
        return redirect(url_for("admin_dashboard" if user.role == "admin" else "index"))

    @app.post("/logout")
    @login_required
    def logout():
        session.clear()
        flash("You have been logged out.", "success")
        return redirect(url_for("login"))

    @app.get("/admin")
    @admin_required
    def admin_dashboard():
        search = request.args.get("q", "").strip()[:120]
        page = request.args.get("page", 1, type=int)
        if page is None or page < 1:
            page = 1
        page_size = 20

        registered_users = User.query.filter_by(is_legacy_owner=False)
        matching_users = registered_users
        if search:
            pattern = f"%{search}%"
            matching_users = matching_users.filter(
                or_(User.full_name.ilike(pattern), User.email.ilike(pattern))
            )

        total_users = registered_users.count()
        active_users = registered_users.filter_by(is_active=True).count()
        result_count = matching_users.count()
        total_pages = max(1, (result_count + page_size - 1) // page_size)
        page = min(page, total_pages)
        users = (
            matching_users.order_by(User.created_at.desc(), User.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )
        return render_template(
            "admin.html",
            users=users,
            search=search,
            page=page,
            page_size=page_size,
            result_count=result_count,
            total_pages=total_pages,
            total_users=total_users,
            active_users=active_users,
        )

    @app.get("/admin/users/<int:user_id>")
    @admin_required
    def admin_user_profile(user_id):
        user = db.session.get(User, user_id)
        if user is None or user.is_legacy_owner:
            abort(404)
        expense_count = db.session.scalar(
            select(func.count(Expense.id)).where(Expense.user_id == user.id)
        )
        return render_template(
            "admin_user.html",
            user=user,
            expense_count=expense_count,
        )

    @app.post("/admin/users/<int:user_id>/status")
    @admin_required
    def admin_update_user_status(user_id):
        user = _get_admin_managed_user(user_id)
        if user.role != "user":
            abort(403)

        status = request.form.get("status")
        if status not in {"active", "inactive"}:
            abort(400, description="Choose a valid account status.")
        user.is_active = status == "active"
        try:
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            app.logger.exception("Unable to update account status for user %s", user_id)
            abort(500, description="The account status could not be updated.")

        flash(
            f"{user.full_name}'s account is now {'active' if user.is_active else 'inactive'}.",
            "success",
        )
        return redirect(url_for("admin_user_profile", user_id=user.id))

    @app.post("/admin/users/<int:user_id>/delete")
    @admin_required
    def admin_delete_user(user_id):
        user = _get_admin_managed_user(user_id)
        if user.role != "user":
            abort(403)

        name = user.full_name
        try:
            db.session.execute(delete(Expense).where(Expense.user_id == user.id))
            db.session.delete(user)
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            app.logger.exception("Unable to delete user %s", user_id)
            abort(500, description="The account and its expenses could not be deleted.")

        flash(f"{name}'s account and associated expenses were deleted.", "success")
        return redirect(url_for("admin_dashboard"))

    @app.get("/api/categories")
    @login_required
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
    @login_required
    def get_expenses():
        rows = db.session.execute(
            select(Expense, Category.name, Category.icon)
            .join(Category)
            .where(Expense.user_id == g.user.id)
            .order_by(Expense.date.desc(), Expense.created_at.desc(), Expense.id.desc())
        )
        return jsonify(
            expenses=[
                _expense_to_dict(expense, category_name, category_icon)
                for expense, category_name, category_icon in rows
            ]
        ), 200

    @app.post("/api/expenses")
    @login_required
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
            user_id=g.user.id,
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
    @login_required
    def update_expense(expense_id):
        expense = _get_user_expense(expense_id, g.user.id)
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
    @login_required
    def delete_expense(expense_id):
        expense = _get_user_expense(expense_id, g.user.id)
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
    @login_required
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
                Expense.user_id == g.user.id,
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
                    Expense.user_id == g.user.id,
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
        _migrate_user_accounts()
        _migrate_expense_ownership()
        _ensure_admin_account(app)
        seed_default_categories()
        click.echo("Database initialized and default categories are ready.")

    @app.cli.command("seed-categories")
    def seed_categories_command():
        """Add default categories when the category table is empty."""
        seed_default_categories()
        click.echo("Default categories are ready.")

    return app


def login_required(view):
    @wraps(view)
    def wrapped_view(**kwargs):
        if g.get("user") is None:
            if request.path.startswith("/api/"):
                return _error("Authentication is required.", 401)
            return redirect(url_for("login"))
        return view(**kwargs)

    return wrapped_view


def admin_required(view):
    @wraps(view)
    @login_required
    def wrapped_view(**kwargs):
        if g.user.role != "admin":
            abort(403)
        return view(**kwargs)

    return wrapped_view


def _get_admin_managed_user(user_id):
    user = db.session.get(User, user_id)
    if user is None or user.is_legacy_owner:
        abort(404)
    return user


def _render_auth_error(mode, message, full_name="", email="", status_code=400):
    return (
        render_template(
            "auth.html",
            mode=mode,
            error=message,
            full_name=full_name,
            email=email,
        ),
        status_code,
    )


def _enable_sqlite_foreign_keys(connection, _connection_record):
    cursor = connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


def _migrate_user_accounts():
    if db.engine.dialect.name != "sqlite":
        raise RuntimeError("User account migration currently requires SQLite.")

    columns = {column["name"] for column in inspect(db.engine).get_columns("users")}
    migrations = (
        ("role", "ALTER TABLE users ADD COLUMN role VARCHAR(20) NOT NULL DEFAULT 'user'"),
        ("is_active", "ALTER TABLE users ADD COLUMN is_active BOOLEAN NOT NULL DEFAULT 1"),
        ("created_at", "ALTER TABLE users ADD COLUMN created_at DATETIME"),
    )
    with db.engine.begin() as connection:
        for column_name, statement in migrations:
            if column_name not in columns:
                connection.exec_driver_sql(statement)
        if "created_at" not in columns:
            connection.exec_driver_sql(
                "UPDATE users SET created_at = CURRENT_TIMESTAMP WHERE created_at IS NULL"
            )
    db.session.expire_all()


def _ensure_admin_account(app):
    email = (app.config.get("ADMIN_EMAIL") or "").strip().lower()
    password = app.config.get("ADMIN_PASSWORD") or ""
    if not email and not password:
        return
    if not email or not password:
        raise RuntimeError("Set both ADMIN_EMAIL and ADMIN_PASSWORD to provision the admin.")
    if len(email) > 254 or not EMAIL_PATTERN.fullmatch(email):
        raise RuntimeError("ADMIN_EMAIL must be a valid email address.")
    if len(password) < 16 or len(password) > 128:
        raise RuntimeError("ADMIN_PASSWORD must be between 16 and 128 characters.")

    user = db.session.execute(select(User).where(User.email == email)).scalar_one_or_none()
    if user is not None:
        if user.role != "admin" or user.is_legacy_owner:
            raise RuntimeError(
                "ADMIN_EMAIL is already assigned to a non-admin account; choose a different email."
            )
        return

    db.session.add(
        User(
            full_name="Administrator",
            email=email,
            password_hash=generate_password_hash(password),
            role="admin",
            is_active=True,
        )
    )
    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        app.logger.exception("Unable to provision the initial administrator account")
        raise


def _migrate_expense_ownership():
    if db.engine.dialect.name != "sqlite":
        raise RuntimeError("Expense ownership migration currently requires SQLite.")

    inspector = inspect(db.engine)
    if "expense" not in inspector.get_table_names():
        return
    if "user_id" in {column["name"] for column in inspector.get_columns("expense")}:
        return

    legacy_user = db.session.execute(
        select(User).where(User.email == LEGACY_USER_EMAIL)
    ).scalar_one_or_none()
    if legacy_user is None:
        legacy_user = User(
            full_name="Legacy expense records",
            email=LEGACY_USER_EMAIL,
            password_hash=generate_password_hash(secrets.token_urlsafe(48)),
            is_legacy_owner=True,
        )
        db.session.add(legacy_user)
        db.session.commit()

    connection = db.engine.connect()
    try:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        connection.exec_driver_sql(
            """
            CREATE TABLE expense_new (
                id INTEGER NOT NULL PRIMARY KEY,
                amount FLOAT NOT NULL,
                category_id INTEGER NOT NULL,
                description VARCHAR(250) NOT NULL,
                date DATE NOT NULL,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
                user_id INTEGER NOT NULL,
                FOREIGN KEY(category_id) REFERENCES category (id) ON DELETE CASCADE,
                FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE RESTRICT
            )
            """
        )
        connection.execute(
            text(
                """
                INSERT INTO expense_new (
                    id, amount, category_id, description, date, created_at, user_id
                )
                SELECT id, amount, category_id, description, date, created_at, :user_id
                FROM expense
                """
            ),
            {"user_id": legacy_user.id},
        )
        connection.exec_driver_sql("DROP TABLE expense")
        connection.exec_driver_sql("ALTER TABLE expense_new RENAME TO expense")
        connection.exec_driver_sql(
            "CREATE INDEX ix_expense_category_id ON expense (category_id)"
        )
        connection.exec_driver_sql("CREATE INDEX ix_expense_date ON expense (date)")
        connection.exec_driver_sql("CREATE INDEX ix_expense_user_id ON expense (user_id)")
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _get_user_expense(expense_id, user_id):
    return db.session.execute(
        select(Expense).where(
            Expense.id == expense_id,
            Expense.user_id == user_id,
        )
    ).scalar_one_or_none()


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
