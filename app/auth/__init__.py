from flask import Blueprint, abort, current_app, request
from flask_login import current_user, logout_user

auth_bp = Blueprint('auth', __name__)

# Everything that exists only for user accounts: Flask-Security's pages ("user"),
# ORCID sign-in, profiles, and the empty admin page
ACCOUNT_BLUEPRINTS = frozenset({'user', 'orcid', 'auth', 'profile', 'admin'})


@auth_bp.before_app_request
def accounts_switch():
    """
    While ACCOUNTS_ENABLED is off, account pages answer 404 and sessions
    signed in earlier are ended. Nothing is removed from the database.
    """
    if current_app.config['ACCOUNTS_ENABLED'] or request.endpoint == 'static':
        return
    if request.blueprint in ACCOUNT_BLUEPRINTS:
        abort(404)
    if current_user.is_authenticated:
        logout_user()


from app.auth import routes  # noqa: F401, E402
