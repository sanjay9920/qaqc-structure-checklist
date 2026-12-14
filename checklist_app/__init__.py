from datetime import datetime, timedelta
import json
import math
from pathlib import Path
import time
from urllib import error as url_error
from urllib import request as url_request
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from firebase_admin import auth as firebase_auth
from google.api_core.exceptions import ResourceExhausted
from flask import (
    Flask,
    Response,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)
from werkzeug.middleware.proxy_fix import ProxyFix

from .auth import admin_required, current_user, login_required
from .dashboard_analytics import build_dashboard_intelligence
from .config import settings
from .exports import (
    export_all_xlsx,
    export_equipment_csv,
    export_equipment_history_csv,
    export_history_csv,
    export_structures_csv,
)
from .equipment_catalog import get_equipment_catalog, get_equipment_template
from .equipment_services import (
    build_equipment_family_summaries,
    build_equipment_summary,
    build_equipment_template_summaries,
    create_equipment_checklist,
    delete_equipment_checklist,
    get_equipment_checklist,
    get_equipment_history,
    get_next_equipment_record_number,
    list_equipment_checklists,
    normalize_equipment_id,
    update_equipment_final_remark,
    update_equipment_details,
    update_equipment_measurements,
    update_equipment_remark,
    update_equipment_status,
    update_equipment_value,
)
from .pdf_exports import build_checklists_pdf, safe_pdf_filename
from .signatures import SIGNATURE_ROLES, save_checklist_signature
from .firebase_client import get_db, initialize_firebase
from .qr import generate_equipment_qr_bytes, generate_qr_bytes, generate_qr_zip
from .services import (
    add_checklist_item,
    create_project,
    create_structure,
    create_structures_bulk,
    delete_checklist_item,
    delete_project,
    delete_structure,
    display_project_name,
    display_block,
    extract_structure_number,
    format_structure_id,
    build_project_summary,
    get_active_checklist_items,
    get_history,
    get_project_display_name,
    get_next_structure_id,
    get_structure,
    list_project_records,
    list_projects,
    list_structures,
    normalize_block,
    normalize_project,
    normalize_scope,
    normalize_structure_id,
    update_checklist_remark,
    update_checklist_item_label,
    update_checklist_status,
    update_final_remark,
    update_project_block_count,
    update_project_block_structure_count,
    update_project_display_name,
)


BASE_DIR = Path(__file__).resolve().parent.parent


def create_app():
    app = Flask(
        __name__,
        template_folder=str(BASE_DIR / "templates"),
        static_folder=str(BASE_DIR / "static"),
    )
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    app.secret_key = settings.session_secret
    app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024
    dashboard_cache = {}
    dashboard_source_cache = {}
    dashboard_cache_ttl = 60

    @app.errorhandler(ResourceExhausted)
    def firebase_quota_exceeded(_error):
        if request.path.startswith("/api/") or request.accept_mimetypes.best == "application/json":
            return jsonify({"error": "Firebase quota exceeded. Please try again after quota reset."}), 429
        return render_template("firebase_quota.html"), 429

    @app.before_request
    def load_user():
        g.user = current_user()

    @app.after_request
    def add_security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault(
            "Permissions-Policy", "camera=(self), microphone=(), geolocation=()"
        )
        if request.is_secure:
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )
        if (
            request.path.startswith(("/api/", "/admin", "/auth/", "/account"))
            or response.mimetype == "text/html"
        ):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.context_processor
    def inject_globals():
        return {
            "current_user": g.get("user"),
            "firebase_web_config": settings.firebase_web_config,
            "status_options": settings.status_options,
            "settings": settings,
        }

    @app.template_filter("status_label")
    def status_label(value):
        return settings.status_options.get(value, value)

    @app.template_filter("status_badge")
    def status_badge(value):
        classes = {
            "completed": "text-bg-success",
            "pending": "text-bg-warning",
            "na": "text-bg-secondary",
        }
        return classes.get(value, "text-bg-light")

    @app.template_filter("scope_name")
    def scope_name(value):
        return (value or "").replace("-", " ")

    @app.template_filter("block_label")
    def block_label(value):
        return display_block(value)

    def db():
        return get_db()

    def public_base_url():
        configured = settings.app_base_url.strip().rstrip("/")
        if configured:
            return configured
        return request.url_root.rstrip("/")

    def wants_json_response():
        return (
            request.headers.get("X-Requested-With") == "fetch"
            or request.accept_mimetypes.best == "application/json"
        )

    def safe_next_url(value, fallback=None):
        fallback = fallback or url_for("admin_dashboard")
        candidate = (value or "").strip()
        if (
            not candidate
            or not candidate.startswith("/")
            or candidate.startswith("//")
            or "\\" in candidate
        ):
            return fallback
        parsed = urlsplit(candidate)
        if parsed.scheme or parsed.netloc:
            return fallback
        return candidate

    def clear_dashboard_cache():
        dashboard_cache.clear()
        dashboard_source_cache.clear()

    def cached_project_records(database):
        cache_key = "project_records"
        now = time.monotonic()
        cached = dashboard_source_cache.get(cache_key)
        if cached and now - cached["created"] <= dashboard_cache_ttl:
            return cached["payload"]
        records = list_project_records(database)
        dashboard_source_cache[cache_key] = {
            "created": now,
            "payload": records,
        }
        return records

    def cached_project_work(database, project_id):
        cache_key = f"project_work:{project_id}"
        now = time.monotonic()
        cached = dashboard_source_cache.get(cache_key)
        if cached and now - cached["created"] <= dashboard_cache_ttl:
            return cached["payload"]
        payload = {
            "structures": list_structures(database, project=project_id),
            "equipment": list_equipment_checklists(database, project=project_id),
        }
        dashboard_source_cache[cache_key] = {
            "created": now,
            "payload": payload,
        }
        return payload

    def firebase_auth_request(action, payload):
        if not settings.firebase_api_key:
            raise ValueError("Firebase API key is missing.")
        if action not in {"signInWithPassword", "sendOobCode"}:
            raise ValueError("Unsupported Firebase authentication action.")

        body = json.dumps(payload).encode("utf-8")
        request_url = (
            f"https://identitytoolkit.googleapis.com/v1/accounts:{action}"
            f"?key={settings.firebase_api_key}"
        )
        request_obj = url_request.Request(
            request_url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            # The URL is built from the fixed Google Identity Toolkit HTTPS host.
            with url_request.urlopen(request_obj, timeout=30) as response:  # nosec B310
                return json.loads(response.read().decode("utf-8"))
        except url_error.HTTPError as exc:
            try:
                payload = json.loads(exc.read().decode("utf-8"))
                message = payload.get("error", {}).get("message", str(exc))
            except Exception:
                message = str(exc)
            raise ValueError(message) from exc

    def auth_error_message(error):
        messages = {
            "EMAIL_EXISTS": "This email is already registered. Please sign in or reset the password.",
            "EMAIL_NOT_FOUND": "No user found for this email.",
            "INVALID_EMAIL": "Please enter a valid email address.",
            "INVALID_LOGIN_CREDENTIALS": "Email or password is incorrect.",
            "INVALID_PASSWORD": "Email or password is incorrect.",
            "MISSING_PASSWORD": "Please enter a password.",
            "OPERATION_NOT_ALLOWED": "Email/password login is not enabled in Firebase Authentication.",
            "TOO_MANY_ATTEMPTS_TRY_LATER": "Too many attempts. Please try again later.",
            "USER_DISABLED": "This user access is disabled. Contact admin.",
            "WEAK_PASSWORD : Password should be at least 6 characters": "Password must be at least 6 characters.",
        }
        return messages.get(str(error), "Request failed. Please try again.")

    def create_auth_user(name, email, password):
        initialize_firebase()
        try:
            return firebase_auth.create_user(
                email=email,
                password=password,
                display_name=name,
                disabled=False,
            )
        except firebase_auth.EmailAlreadyExistsError:
            existing = firebase_auth.get_user_by_email(email)
            if not existing.disabled:
                raise
            firebase_auth.delete_user(existing.uid)
            return firebase_auth.create_user(
                email=email,
                password=password,
                display_name=name,
                disabled=False,
            )

    def create_session_response(id_token):
        expires_in = timedelta(days=5)
        initialize_firebase()
        firebase_auth.verify_id_token(id_token, clock_skew_seconds=10)
        try:
            session_cookie = firebase_auth.create_session_cookie(
                id_token, expires_in=expires_in
            )
        except Exception as exc:
            if "Token used too early" not in str(exc):
                raise
            time.sleep(3)
            session_cookie = firebase_auth.create_session_cookie(
                id_token, expires_in=expires_in
            )

        response = jsonify({"ok": True})
        response.set_cookie(
            "firebase_session",
            session_cookie,
            max_age=int(expires_in.total_seconds()),
            httponly=True,
            secure=settings.cookie_secure,
            samesite="Lax",
        )
        return response

    def format_auth_timestamp(value):
        if not value:
            return "-"
        try:
            timestamp = int(value) / 1000
            moment = datetime.fromtimestamp(timestamp, ZoneInfo(settings.app_timezone))
            return moment.strftime("%d-%m-%Y %I:%M %p")
        except Exception:
            return "-"

    def user_is_admin(user_record):
        claims = user_record.custom_claims or {}
        email = (user_record.email or "").lower()
        return bool(claims.get("admin")) or email in settings.admin_emails

    def normalize_project_list(projects):
        normalized = []
        for project in projects or []:
            project_id = normalize_project(str(project))
            if project_id and project_id not in normalized:
                normalized.append(project_id)
        return normalized

    def user_claim_payload(is_admin, all_projects=False, projects=None):
        project_ids = normalize_project_list(projects)
        all_access = bool(all_projects) or is_admin
        return {
            "admin": bool(is_admin),
            "role": "admin" if is_admin else "worker",
            "all_projects": all_access,
            "projects": [] if all_access else project_ids,
        }

    def project_access_from_form():
        return (
            request.form.get("all_projects") == "1",
            normalize_project_list(request.form.getlist("projects")),
        )

    def user_project_access(user_record):
        claims = user_record.custom_claims or {}
        is_admin = user_is_admin(user_record)
        all_projects = bool(claims.get("all_projects")) or is_admin
        projects = [] if all_projects else normalize_project_list(claims.get("projects"))
        return all_projects, projects

    def user_can_access_structure(user, structure):
        if not user:
            return False
        if user.get("is_admin") or user.get("all_projects"):
            return True
        project_id = normalize_project(structure.get("project") or "")
        if not project_id:
            return False
        return project_id in set(normalize_project_list(user.get("projects")))

    def structure_access_denied_response(structure=None):
        if request.path.startswith("/api/") or wants_json_response():
            return jsonify({"error": "You do not have access to this project."}), 403
        return render_template("access_denied.html", structure=structure), 403

    def load_allowed_structure(structure_id):
        structure = get_structure(db(), structure_id)
        if not structure:
            return None, jsonify({"error": "Structure not found."}), 404
        if not user_can_access_structure(g.user, structure):
            response, status = structure_access_denied_response(structure)
            return None, response, status
        return structure, None, None

    def load_allowed_equipment(equipment_id):
        equipment = get_equipment_checklist(db(), equipment_id)
        if not equipment:
            return None, jsonify({"error": "Equipment checklist not found."}), 404
        if not user_can_access_structure(g.user, equipment):
            response, status = structure_access_denied_response(equipment)
            return None, response, status
        return equipment, None, None

    def can_edit_structure(structure):
        return user_can_access_structure(g.get("user"), structure)

    def public_structure_payload(structure, can_edit=False):
        payload = dict(structure)
        payload["can_edit"] = bool(can_edit)
        if can_edit:
            return payload

        payload["updated_by"] = None
        payload["created_by"] = None
        payload["final_remark"] = ""
        payload["final_remark_updated_by"] = None
        payload["signatures"] = {}
        payload["checklist"] = [
            {
                "item_id": item.get("item_id"),
                "label": item.get("label"),
                "status": item.get("status", "pending"),
            }
            for item in structure.get("checklist", [])
        ]
        return payload

    def public_equipment_payload(equipment, can_edit=False):
        payload = dict(equipment)
        payload["can_edit"] = bool(can_edit)
        if can_edit:
            return payload
        payload["updated_by"] = None
        payload["created_by"] = None
        payload["final_remark"] = ""
        payload["final_remark_updated_by"] = None
        payload["signatures"] = {}
        payload["checklist"] = [
            {
                "item_id": item.get("item_id"),
                "label": item.get("label"),
                "status": item.get("status", "pending"),
                "check_type": item.get("check_type", ""),
                "acceptance_criteria": item.get("acceptance_criteria", ""),
                "section": item.get("section", ""),
                "measurement_fields": item.get("measurement_fields", []),
                "measurements": item.get("measurements", {}),
                "has_measurements": item.get("has_measurements", False),
                "value_enabled": bool(item.get("value_enabled")),
                "value_label": item.get("value_label", "Recorded Value / Reading"),
                "value": item.get("value", "") if item.get("value_enabled") else "",
            }
            for item in equipment.get("checklist", [])
        ]
        return payload

    def build_auth_user_rows(search="", project_records=None):
        initialize_firebase()
        project_records = project_records or []
        project_display_names = {
            item["project_id"]: item["display_name"] for item in project_records
        }
        query = (search or "").strip().lower()
        users = []
        for user in firebase_auth.list_users().iterate_all():
            claims = user.custom_claims or {}
            email = user.email or ""
            display_name = user.display_name or ""
            haystack = " ".join([user.uid, email, display_name]).lower()
            if query and query not in haystack:
                continue
            metadata = user.user_metadata
            is_admin = user_is_admin(user)
            all_projects, projects = user_project_access(user)
            project_labels = [
                project_display_names.get(project_id, display_project_name(project_id))
                for project_id in projects
            ]
            users.append(
                {
                    "uid": user.uid,
                    "email": email,
                    "display_name": display_name,
                    "disabled": bool(user.disabled),
                    "email_verified": bool(user.email_verified),
                    "is_admin": is_admin,
                    "role": claims.get("role") or ("admin" if is_admin else "worker"),
                    "all_projects": all_projects,
                    "projects": projects,
                    "project_labels": project_labels,
                    "access_label": "All projects" if all_projects else (
                        ", ".join(project_labels) if project_labels else "No project access"
                    ),
                    "created_at": format_auth_timestamp(
                        metadata.creation_timestamp if metadata else None
                    ),
                    "last_sign_in": format_auth_timestamp(
                        metadata.last_sign_in_timestamp if metadata else None
                    ),
                }
            )
        users.sort(key=lambda item: (item["disabled"], item["email"].lower()))
        summary = {
            "total": len(users),
            "active": sum(1 for user in users if not user["disabled"]),
            "disabled": sum(1 for user in users if user["disabled"]),
            "admins": sum(1 for user in users if user["is_admin"]),
        }
        return users, summary

    def dashboard_project_records_for_user(user, project_records):
        if user.get("is_admin") or user.get("all_projects"):
            return project_records, None
        allowed_ids = set(normalize_project_list(user.get("projects")))
        return (
            [
                project
                for project in project_records
                if project["project_id"] in allowed_ids
            ],
            allowed_ids,
        )

    def user_can_access_project(user, project_id):
        project_id = normalize_project(project_id)
        if not project_id:
            return True
        if user.get("is_admin") or user.get("all_projects"):
            return True
        return project_id in set(normalize_project_list(user.get("projects")))

    def dashboard_access_denied_response(project_id):
        if request.path.startswith("/api/") or wants_json_response():
            return jsonify({"error": "You do not have access to this project."}), 403
        return render_template(
            "access_denied.html",
            structure={
                "project": project_id,
                "project_display_name": get_project_display_name(db(), project_id),
            },
        ), 403

    def project_access_error(project_id):
        if user_can_access_project(g.user, project_id):
            return None
        return dashboard_access_denied_response(project_id)

    def require_project_access(project_id):
        error = project_access_error(project_id)
        if error:
            return error
        return None

    def build_dashboard_payload(
        search,
        project_id,
        block_id,
        allowed_project_ids=None,
        project_records=None,
    ):
        allowed_set = None
        if allowed_project_ids is not None:
            allowed_set = set(normalize_project_list(allowed_project_ids))
        cache_key = (
            normalize_structure_id(search) if search else "",
            project_id or "",
            block_id or "",
            ",".join(sorted(allowed_set)) if allowed_set is not None else "__ALL__",
        )
        cached = dashboard_cache.get(cache_key)
        now = time.monotonic()
        if cached and now - cached["created"] <= dashboard_cache_ttl:
            return cached["payload"]

        database = db()
        all_project_records = (
            project_records
            if project_records is not None
            else cached_project_records(database)
        )
        project_records = [
            item
            for item in all_project_records
            if allowed_set is None or item["project_id"] in allowed_set
        ]
        project_display_names = {
            item["project_id"]: item["display_name"] for item in project_records
        }
        project_block_counts = {
            item["project_id"]: int(item.get("block_count") or 0)
            for item in project_records
        }
        project_block_structure_counts = {
            item["project_id"]: item.get("block_structure_counts") or {}
            for item in project_records
        }
        project_block_count = project_block_counts.get(project_id, 0)
        project_work = (
            cached_project_work(database, project_id)
            if project_id and (allowed_set is None or project_id in allowed_set)
            else {"structures": [], "equipment": []}
        )
        project_structures = project_work["structures"]
        equipment_records = [
            item
            for item in project_work["equipment"]
            if not block_id or item.get("block") == block_id
        ]
        block_structure_count = 0
        if block_id:
            block_counts = project_block_structure_counts.get(project_id, {})
            if block_id in block_counts:
                try:
                    block_structure_count = int(block_counts.get(block_id) or 0)
                except (TypeError, ValueError):
                    block_structure_count = 0
            else:
                for structure in project_structures:
                    if structure.get("block") != block_id:
                        continue
                    number = extract_structure_number(structure.get("structure_id", ""))
                    if number.isdigit():
                        block_structure_count = max(block_structure_count, int(number))
        normalized_search = normalize_structure_id(search) if search else ""
        structures = []
        for structure in project_structures:
            if block_id and structure.get("block") != block_id:
                continue
            if normalized_search:
                candidates = [
                    structure.get("structure_id", ""),
                    structure.get("structure_number", ""),
                    structure.get("project", ""),
                    structure.get("block", ""),
                    structure.get("block_display", ""),
                ]
                if not any(
                    normalized_search in normalize_structure_id(candidate)
                    for candidate in candidates
                ):
                    continue
            structures.append(structure)
        total = len(structures)
        completed = sum(1 for item in structures if item["counts"]["pending"] == 0)
        pending = total - completed
        project_summary = build_project_summary(
            project_structures,
            block_id,
            block_count=project_block_count,
            equipment_records=equipment_records,
        )
        equipment_template_summaries = build_equipment_template_summaries(
            get_equipment_catalog(), equipment_records
        )
        scope_structures = [
            item
            for item in project_structures
            if not block_id or item.get("block") == block_id
        ]
        next_structure_number = max(
            (
                int(extract_structure_number(item.get("structure_id", "")))
                for item in scope_structures
                if extract_structure_number(item.get("structure_id", "")).isdigit()
            ),
            default=0,
        ) + 1
        payload = {
            "structures": structures,
            "equipment_records": equipment_records,
            "equipment_summary": build_equipment_summary(equipment_records),
            "equipment_family_summaries": build_equipment_family_summaries(
                equipment_records
            ),
            "equipment_template_summaries": equipment_template_summaries,
            "total": total,
            "completed": completed,
            "pending": pending,
            "project_summary": project_summary,
            "smart_tracking": build_dashboard_intelligence(
                scope_structures,
                equipment_records,
                block_rows=project_summary["blocks"],
                template_summaries=equipment_template_summaries,
                project=project_id,
                block=block_id,
            ),
            "project": project_id,
            "project_display_name": project_display_names.get(
                project_id,
                display_project_name(project_id),
            ),
            "project_block_count": project_block_count,
            "block_structure_count": block_structure_count,
            "block": block_id,
            "next_structure_id": (
                format_structure_id(
                    next_structure_number,
                    project=project_id,
                    block=block_id,
                )
                if project_id and block_id
                else ""
            ),
            "search": search,
            "projects": [item["project_id"] for item in project_records],
            "project_records": project_records,
            "project_display_names": project_display_names,
        }
        dashboard_cache[cache_key] = {"created": now, "payload": payload}
        return payload

    @app.get("/")
    def index():
        if g.user:
            return redirect(url_for("admin_dashboard"))
        return redirect(url_for("login"))

    @app.get("/login")
    def login():
        if g.user:
            next_url = safe_next_url(request.args.get("next"))
            return redirect(next_url)
        return render_template(
            "login.html",
            next_url=safe_next_url(request.args.get("next"), url_for("admin_dashboard")),
        )

    @app.get("/account")
    @login_required
    def worker_account():
        return render_template("account.html")

    @app.post("/account/password")
    @login_required
    def change_account_password():
        current_password = request.form.get("current_password", "")
        new_password = request.form.get("new_password", "")
        confirm_password = request.form.get("confirm_password", "")
        if not current_password or not new_password or not confirm_password:
            flash("Enter current password and the new password twice.", "danger")
            return redirect(url_for("worker_account"))
        if len(new_password) < 6:
            flash("New password must be at least 6 characters.", "danger")
            return redirect(url_for("worker_account"))
        if new_password != confirm_password:
            flash("New password and confirmation do not match.", "danger")
            return redirect(url_for("worker_account"))
        if new_password == current_password:
            flash("New password must be different from the current password.", "danger")
            return redirect(url_for("worker_account"))

        try:
            result = firebase_auth_request(
                "signInWithPassword",
                {
                    "email": g.user.get("email", ""),
                    "password": current_password,
                    "returnSecureToken": True,
                },
            )
            if result.get("localId") != g.user.get("uid"):
                raise ValueError("INVALID_LOGIN_CREDENTIALS")
            initialize_firebase()
            firebase_auth.update_user(g.user["uid"], password=new_password)
            firebase_auth.revoke_refresh_tokens(g.user["uid"])
        except ValueError as exc:
            flash(auth_error_message(exc), "danger")
            return redirect(url_for("worker_account"))
        except Exception:
            app.logger.exception("Password change failed for %s", g.user.get("uid"))
            flash("Could not change password. Please try again.", "danger")
            return redirect(url_for("worker_account"))

        flash("Password changed. Sign in again with your new password.", "success")
        response = redirect(url_for("login"))
        response.delete_cookie("firebase_session")
        return response

    @app.get("/scan")
    @login_required
    def scan_qr():
        return render_template("scanner.html")

    @app.get("/service-worker.js")
    def service_worker():
        response = app.send_static_file("service-worker.js")
        response.headers["Content-Type"] = "application/javascript; charset=utf-8"
        response.headers["Service-Worker-Allowed"] = "/"
        response.headers["Cache-Control"] = "no-cache"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        return response

    @app.post("/auth/login")
    def auth_login():
        payload = request.get_json(silent=True) or {}
        email = (payload.get("email") or "").strip()
        password = payload.get("password") or ""
        if not email or not password:
            return jsonify({"error": "Please enter email and password."}), 400

        try:
            result = firebase_auth_request(
                "signInWithPassword",
                {"email": email, "password": password, "returnSecureToken": True},
            )
            return create_session_response(result["idToken"])
        except Exception as exc:
            return jsonify({"error": auth_error_message(exc)}), 401

    @app.post("/auth/forgot-password")
    def auth_forgot_password():
        payload = request.get_json(silent=True) or {}
        email = (payload.get("email") or "").strip().lower()
        if not email:
            return jsonify({"error": "Please enter your email address."}), 400

        try:
            firebase_auth_request(
                "sendOobCode",
                {"requestType": "PASSWORD_RESET", "email": email},
            )
        except Exception as exc:
            if str(exc) not in {"EMAIL_NOT_FOUND", "INVALID_EMAIL"}:
                return jsonify({"error": auth_error_message(exc)}), 400

        return jsonify(
            {
                "ok": True,
                "message": "If this email is registered, a password reset link has been sent.",
            }
        )

    @app.post("/auth/signup")
    @admin_required
    def auth_signup():
        payload = request.get_json(silent=True) or {}
        name = (payload.get("name") or "").strip()
        email = (payload.get("email") or "").strip().lower()
        password = payload.get("password") or ""
        if not name or not email or not password:
            return jsonify({"error": "Please enter name, email and password."}), 400
        if len(password) < 6:
            return jsonify({"error": "Password must be at least 6 characters."}), 400

        try:
            user = create_auth_user(name, email, password)
            firebase_auth.set_custom_user_claims(
                user.uid, user_claim_payload(False, False, [])
            )
            return jsonify({"ok": True, "uid": user.uid})
        except firebase_auth.EmailAlreadyExistsError:
            return jsonify({"error": auth_error_message("EMAIL_EXISTS")}), 409
        except Exception as exc:
            return jsonify({"error": auth_error_message(exc)}), 400

    @app.post("/auth/reset")
    @admin_required
    def auth_reset():
        payload = request.get_json(silent=True) or {}
        email = (payload.get("email") or "").strip()
        if not email:
            return jsonify({"error": "Please enter email."}), 400

        try:
            firebase_auth_request(
                "sendOobCode",
                {"requestType": "PASSWORD_RESET", "email": email},
            )
        except Exception as exc:
            if str(exc) not in {"EMAIL_NOT_FOUND", "INVALID_EMAIL"}:
                return jsonify({"error": auth_error_message(exc)}), 400
        return jsonify({"ok": True})

    @app.post("/session-login")
    def session_login():
        payload = request.get_json(silent=True) or {}
        id_token = payload.get("idToken")
        if not id_token:
            return jsonify({"error": "Missing Firebase ID token."}), 400

        try:
            return create_session_response(id_token)
        except Exception:
            app.logger.exception("Firebase session creation failed")
            return jsonify({"error": "Could not create session. Please sign in again."}), 401

    @app.get("/logout")
    def logout():
        response = redirect(url_for("login"))
        response.delete_cookie("firebase_session")
        return response

    @app.get("/structure/<structure_id>")
    def structure_page(structure_id):
        structure = get_structure(db(), structure_id)
        if not structure:
            return render_template("not_found.html", structure_id=structure_id), 404
        structure["project_display_name"] = get_project_display_name(
            db(), structure.get("project")
        )
        return render_template(
            "structure.html",
            structure=structure,
            can_edit_structure=can_edit_structure(structure),
            can_edit=can_edit_structure(structure),
            signatures=structure.get("signatures") or {},
            signature_roles=SIGNATURE_ROLES,
            signature_endpoint=url_for(
                "api_save_structure_signature", structure_id=structure["structure_id"], role="__role__"
            ),
        )

    @app.get("/structure/<structure_id>/qr.png")
    def structure_qr(structure_id):
        normalized_id = normalize_structure_id(structure_id)
        if not get_structure(db(), normalized_id):
            return Response("Structure not found.", status=404)
        png = generate_qr_bytes(normalized_id, public_base_url())
        return send_file(
            png,
            mimetype="image/png",
            as_attachment=request.args.get("download") == "1",
            download_name=f"{normalized_id}.png",
        )

    @app.get("/api/structure/<structure_id>")
    def api_structure(structure_id):
        structure = get_structure(db(), structure_id)
        if not structure:
            return jsonify({"error": "Structure not found."}), 404
        editable = can_edit_structure(structure)
        structure["project_display_name"] = get_project_display_name(
            db(), structure.get("project")
        )
        return jsonify(public_structure_payload(structure, editable))

    @app.post("/api/structure/<structure_id>/items/<item_id>")
    @login_required
    def api_update_item(structure_id, item_id):
        payload = request.get_json(silent=True) or {}
        new_status = payload.get("status")
        _structure, error_response, status = load_allowed_structure(structure_id)
        if error_response:
            return error_response, status
        try:
            result = update_checklist_status(db(), structure_id, item_id, new_status, g.user)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception:
            app.logger.exception("Checklist update failed for %s/%s", structure_id, item_id)
            return jsonify({"error": "Could not update checklist. Please try again."}), 500
        if not result:
            return jsonify({"error": "Structure not found."}), 404
        clear_dashboard_cache()
        return jsonify(result)

    @app.post("/api/structure/<structure_id>/items/<item_id>/remark")
    @login_required
    def api_update_item_remark(structure_id, item_id):
        payload = request.get_json(silent=True) or {}
        _structure, error_response, status = load_allowed_structure(structure_id)
        if error_response:
            return error_response, status
        try:
            result = update_checklist_remark(
                db(), structure_id, item_id, payload.get("remark", ""), g.user
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception:
            app.logger.exception("Remark update failed for %s/%s", structure_id, item_id)
            return jsonify({"error": "Could not update remark. Please try again."}), 500
        if not result:
            return jsonify({"error": "Structure not found."}), 404
        clear_dashboard_cache()
        return jsonify(result)

    @app.post("/api/structure/<structure_id>/final-remark")
    @login_required
    def api_update_final_remark(structure_id):
        payload = request.get_json(silent=True) or {}
        _structure, error_response, status = load_allowed_structure(structure_id)
        if error_response:
            return error_response, status
        try:
            result = update_final_remark(
                db(), structure_id, payload.get("remark", ""), g.user
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception:
            app.logger.exception("Final remark update failed for %s", structure_id)
            return jsonify({"error": "Could not update final remark. Please try again."}), 500
        if not result:
            return jsonify({"error": "Structure not found."}), 404
        clear_dashboard_cache()
        return jsonify(result)

    @app.post("/api/structure/<structure_id>/signatures/<role>")
    @login_required
    def api_save_structure_signature(structure_id, role):
        payload = request.get_json(silent=True) or {}
        _structure, error_response, status = load_allowed_structure(structure_id)
        if error_response:
            return error_response, status
        try:
            signatures = save_checklist_signature(
                db(), "structures", normalize_structure_id(structure_id), role, payload, g.user
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception:
            app.logger.exception("Structure signature update failed for %s", structure_id)
            return jsonify({"error": "Could not save signature. Please try again."}), 500
        if signatures is None:
            return jsonify({"error": "Structure not found."}), 404
        clear_dashboard_cache()
        return jsonify({"signature": signatures})

    @app.get("/equipment/<equipment_id>")
    def equipment_page(equipment_id):
        equipment = get_equipment_checklist(db(), equipment_id)
        if not equipment:
            return render_template("not_found.html", structure_id=equipment_id), 404
        editable = can_edit_structure(equipment)
        equipment["project_display_name"] = get_project_display_name(
            db(), equipment.get("project")
        )
        history = (
            get_equipment_history(db(), equipment_id=equipment["equipment_id"], limit=50)
            if editable
            else []
        )
        return render_template(
            "equipment.html",
            equipment=equipment,
            equipment_history=history,
            can_edit_equipment=editable,
            can_edit=editable,
            signatures=equipment.get("signatures") or {},
            signature_roles=SIGNATURE_ROLES,
            signature_endpoint=url_for(
                "api_save_equipment_signature", equipment_id=equipment["equipment_id"], role="__role__"
            ),
        )

    @app.get("/equipment/<equipment_id>/qr.png")
    def equipment_qr(equipment_id):
        normalized_id = normalize_equipment_id(equipment_id)
        if not get_equipment_checklist(db(), normalized_id):
            return Response("Equipment checklist not found.", status=404)
        png = generate_equipment_qr_bytes(normalized_id, public_base_url())
        return send_file(
            png,
            mimetype="image/png",
            as_attachment=request.args.get("download") == "1",
            download_name=f"{normalized_id}.png",
        )

    def equipment_dashboard_payload(
        project_id,
        block_id,
        template_id,
        search="",
        status="all",
        page=1,
        per_page=50,
    ):
        template_id = (template_id or "").strip().lower()
        template = next(
            (
                item
                for item in get_equipment_catalog()
                if item.get("template_id") == template_id
            ),
            None,
        )
        if not template:
            return None
        all_records = list_equipment_checklists(
            db(),
            project=project_id,
            block=block_id,
            template_id=template_id,
        )
        normalized_search = str(search or "").strip().lower()
        allowed_statuses = {"all", "completed", "in_progress", "not_started", "missing_id"}
        status = status if status in allowed_statuses else "all"

        def record_state(record):
            counts = record.get("counts") or {}
            if counts.get("pending", 0) == 0 and counts.get("total", 0) > 0:
                return "completed"
            if counts.get("completed", 0) > 0:
                return "in_progress"
            return "not_started"

        filtered_records = []
        for record in all_records:
            state = record_state(record)
            if normalized_search and normalized_search not in str(
                record.get("identity_search_text") or ""
            ).lower():
                continue
            if status == "missing_id":
                if record.get("equipment_identification"):
                    continue
            elif status != "all" and state != status:
                continue
            filtered_records.append(record)

        try:
            page = max(1, int(page or 1))
        except (TypeError, ValueError):
            page = 1
        per_page = max(10, min(100, int(per_page or 50)))
        filtered_total = len(filtered_records)
        total_pages = max(1, math.ceil(filtered_total / per_page))
        page = min(page, total_pages)
        start = (page - 1) * per_page

        def dashboard_record(record):
            return {
                "equipment_id": record.get("equipment_id", ""),
                "project": record.get("project", ""),
                "block": record.get("block", ""),
                "template_id": record.get("template_id", ""),
                "template_name": record.get("template_name", ""),
                "record_number": record.get("record_number", ""),
                "work_id": record.get("work_id", ""),
                "equipment_identification": record.get(
                    "equipment_identification", ""
                ),
                "specification": record.get("specification", ""),
                "vendor_name": record.get("vendor_name", ""),
                "identity_details": record.get("identity_details", {}),
                "identity_details_text": record.get("identity_details_text", ""),
                "identity_search_text": record.get("identity_search_text", ""),
                "counts": record.get("counts", {}),
                "state": record_state(record),
                "updated_at": record.get("updated_at"),
            }

        page_records = [
            dashboard_record(record)
            for record in filtered_records[start : start + per_page]
        ]
        records_by_block = {}
        for record in all_records:
            records_by_block.setdefault(record.get("block", ""), []).append(record)
        block_summaries = []
        for record_block, block_records in records_by_block.items():
            block_summary = build_equipment_summary(block_records)
            block_summaries.append(
                {
                    "block": record_block,
                    "block_display": display_block(record_block) or "Unassigned",
                    **block_summary,
                }
            )
        block_summaries.sort(
            key=lambda item: (
                0,
                int(item["block_display"]),
            )
            if str(item["block_display"]).isdigit()
            else (1, str(item["block_display"]))
        )
        return {
            "project": project_id,
            "block": block_id,
            "template": template,
            "records": page_records,
            "summary": build_equipment_summary(all_records),
            "block_summaries": block_summaries,
            "family_summaries": build_equipment_family_summaries(all_records),
            "smart_tracking": build_dashboard_intelligence(
                [],
                all_records,
                template_summaries=build_equipment_template_summaries(
                    [template], all_records
                ),
                project=project_id,
                block=block_id,
            ),
            "next_record_number": get_next_equipment_record_number(all_records),
            "filters": {"search": search, "status": status},
            "pagination": {
                "page": page,
                "per_page": per_page,
                "total": filtered_total,
                "total_pages": total_pages,
                "start": start + 1 if filtered_total else 0,
                "end": min(start + per_page, filtered_total),
                "has_previous": page > 1,
                "has_next": page < total_pages,
            },
        }

    @app.get("/admin/equipment-dashboard/<template_id>")
    @login_required
    def admin_equipment_dashboard(template_id):
        project_id, block_id = normalize_scope(
            request.args.get("project", ""), request.args.get("block", "")
        )
        access_error = require_project_access(project_id)
        if access_error:
            return access_error
        payload = equipment_dashboard_payload(
            project_id,
            block_id,
            template_id,
            search=request.args.get("q", ""),
            status=request.args.get("status", "all"),
            page=request.args.get("page", 1),
        )
        if not payload:
            return render_template("not_found.html", structure_id=template_id), 404
        return render_template(
            "admin/equipment_dashboard.html",
            **payload,
            project_display_name=get_project_display_name(db(), project_id),
        )

    @app.get("/admin/api/equipment-dashboard/<template_id>")
    @login_required
    def admin_equipment_dashboard_api(template_id):
        project_id, block_id = normalize_scope(
            request.args.get("project", ""), request.args.get("block", "")
        )
        if not project_id:
            return jsonify({"error": "Project is required."}), 400
        if not user_can_access_project(g.user, project_id):
            return jsonify({"error": "You do not have access to this project."}), 403
        payload = equipment_dashboard_payload(
            project_id,
            block_id,
            template_id,
            search=request.args.get("q", ""),
            status=request.args.get("status", "all"),
            page=request.args.get("page", 1),
        )
        if not payload:
            return jsonify({"error": "Checklist dashboard not found."}), 404
        return jsonify(payload)

    @app.get("/api/equipment/<equipment_id>")
    def api_equipment(equipment_id):
        equipment = get_equipment_checklist(db(), equipment_id)
        if not equipment:
            return jsonify({"error": "Equipment checklist not found."}), 404
        editable = can_edit_structure(equipment)
        equipment["project_display_name"] = get_project_display_name(
            db(), equipment.get("project")
        )
        return jsonify(public_equipment_payload(equipment, editable))

    @app.post("/api/equipment/<equipment_id>/items/<item_id>")
    @login_required
    def api_update_equipment_item(equipment_id, item_id):
        payload = request.get_json(silent=True) or {}
        _equipment, error_response, status = load_allowed_equipment(equipment_id)
        if error_response:
            return error_response, status
        try:
            result = update_equipment_status(
                db(), equipment_id, item_id, payload.get("status"), g.user
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception:
            app.logger.exception(
                "Equipment checklist update failed for %s/%s", equipment_id, item_id
            )
            return jsonify({"error": "Could not update checklist. Please try again."}), 500
        clear_dashboard_cache()
        return jsonify(result)

    @app.post("/api/equipment/<equipment_id>/items/<item_id>/remark")
    @login_required
    def api_update_equipment_item_remark(equipment_id, item_id):
        payload = request.get_json(silent=True) or {}
        _equipment, error_response, status = load_allowed_equipment(equipment_id)
        if error_response:
            return error_response, status
        try:
            result = update_equipment_remark(
                db(), equipment_id, item_id, payload.get("remark", ""), g.user
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception:
            app.logger.exception(
                "Equipment remark update failed for %s/%s", equipment_id, item_id
            )
            return jsonify({"error": "Could not update remark. Please try again."}), 500
        clear_dashboard_cache()
        return jsonify(result)

    @app.post("/api/equipment/<equipment_id>/items/<item_id>/value")
    @login_required
    def api_update_equipment_item_value(equipment_id, item_id):
        payload = request.get_json(silent=True) or {}
        _equipment, error_response, status = load_allowed_equipment(equipment_id)
        if error_response:
            return error_response, status
        try:
            result = update_equipment_value(
                db(), equipment_id, item_id, payload.get("value", ""), g.user
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception:
            app.logger.exception(
                "Equipment reading update failed for %s/%s", equipment_id, item_id
            )
            return jsonify({"error": "Could not update reading. Please try again."}), 500
        clear_dashboard_cache()
        return jsonify(result)

    @app.post("/api/equipment/<equipment_id>/items/<item_id>/measurements")
    @login_required
    def api_update_equipment_item_measurements(equipment_id, item_id):
        payload = request.get_json(silent=True) or {}
        _equipment, error_response, status = load_allowed_equipment(equipment_id)
        if error_response:
            return error_response, status
        try:
            result = update_equipment_measurements(
                db(), equipment_id, item_id, payload.get("measurements", {}), g.user
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception:
            app.logger.exception(
                "Equipment measurements update failed for %s/%s",
                equipment_id,
                item_id,
            )
            return jsonify({"error": "Could not update observations. Please try again."}), 500
        clear_dashboard_cache()
        return jsonify(result)

    @app.post("/api/equipment/<equipment_id>/final-remark")
    @login_required
    def api_update_equipment_final_remark(equipment_id):
        payload = request.get_json(silent=True) or {}
        _equipment, error_response, status = load_allowed_equipment(equipment_id)
        if error_response:
            return error_response, status
        try:
            result = update_equipment_final_remark(
                db(), equipment_id, payload.get("remark", ""), g.user
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception:
            app.logger.exception("Equipment final remark update failed for %s", equipment_id)
            return jsonify({"error": "Could not update final remark. Please try again."}), 500
        clear_dashboard_cache()
        return jsonify(result)

    @app.post("/api/equipment/<equipment_id>/signatures/<role>")
    @login_required
    def api_save_equipment_signature(equipment_id, role):
        payload = request.get_json(silent=True) or {}
        _equipment, error_response, status = load_allowed_equipment(equipment_id)
        if error_response:
            return error_response, status
        try:
            signatures = save_checklist_signature(
                db(), "equipment_checklists", normalize_equipment_id(equipment_id), role, payload, g.user
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception:
            app.logger.exception("Equipment signature update failed for %s", equipment_id)
            return jsonify({"error": "Could not save signature. Please try again."}), 500
        if signatures is None:
            return jsonify({"error": "Checklist not found."}), 404
        clear_dashboard_cache()
        return jsonify({"signature": signatures})

    @app.post("/api/equipment/<equipment_id>/details")
    @login_required
    def api_update_equipment_details(equipment_id):
        payload = request.get_json(silent=True) or {}
        _equipment, error_response, status = load_allowed_equipment(equipment_id)
        if error_response:
            return error_response, status
        try:
            result = update_equipment_details(
                db(), equipment_id, payload, g.user, partial=True
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception:
            app.logger.exception("Equipment details update failed for %s", equipment_id)
            return jsonify({"error": "Could not update checklist details."}), 500
        if not result:
            return jsonify({"error": "Equipment checklist not found."}), 404
        clear_dashboard_cache()
        return jsonify(result)

    @app.get("/admin/users")
    @admin_required
    def admin_users():
        search = request.args.get("q", "").strip()
        project_records = list_project_records(db())
        users, summary = build_auth_user_rows(search, project_records)
        return render_template(
            "admin/users.html",
            users=users,
            summary=summary,
            search=search,
            project_records=project_records,
        )

    @app.post("/admin/users")
    @admin_required
    def admin_create_user():
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        role = request.form.get("role", "worker")
        all_projects, projects = project_access_from_form()
        if not name or not email or not password:
            flash("Name, email and password are required.", "danger")
            return redirect(url_for("admin_users"))
        if len(password) < 6:
            flash("Password must be at least 6 characters.", "danger")
            return redirect(url_for("admin_users"))
        if role != "admin" and not all_projects and not projects:
            flash("Select at least one project or All projects for worker access.", "danger")
            return redirect(url_for("admin_users"))

        try:
            user = create_auth_user(name, email, password)
            is_admin = role == "admin"
            firebase_auth.set_custom_user_claims(
                user.uid,
                user_claim_payload(is_admin, all_projects, projects),
            )
        except firebase_auth.EmailAlreadyExistsError:
            flash("This email is already registered.", "danger")
            return redirect(url_for("admin_users", q=email))
        except Exception as exc:
            flash(auth_error_message(exc), "danger")
            return redirect(url_for("admin_users"))

        flash(f"User {email} created.", "success")
        return redirect(url_for("admin_users", q=email))

    @app.post("/admin/users/<uid>/access")
    @admin_required
    def admin_update_user_access(uid):
        action = request.form.get("action", "")
        if uid == g.user.get("uid"):
            flash("You cannot remove your own active login.", "danger")
            return redirect(url_for("admin_users"))

        try:
            initialize_firebase()
            user = firebase_auth.get_user(uid)
            if action == "delete":
                email = user.email or uid
                firebase_auth.delete_user(uid)
                flash(f"User {email} permanently deleted.", "success")
            elif action == "disable":
                # Keep this branch for older browser pages or bookmarked forms.
                firebase_auth.update_user(uid, disabled=True)
                firebase_auth.revoke_refresh_tokens(uid)
                flash(f"Access disabled for {user.email or uid}.", "success")
            elif action == "enable":
                firebase_auth.update_user(uid, disabled=False)
                flash(f"Access enabled for {user.email or uid}.", "success")
            else:
                flash("Invalid access action.", "danger")
        except Exception:
            app.logger.exception("Could not update or delete user %s", uid)
            flash("Could not update this user account. Please try again.", "danger")
        return redirect(url_for("admin_users"))

    @app.post("/admin/users/<uid>/role")
    @admin_required
    def admin_update_user_role(uid):
        role = request.form.get("role", "worker")
        is_admin = role == "admin"
        if uid == g.user.get("uid") and not is_admin:
            flash("You cannot remove admin access from your own active login.", "danger")
            return redirect(url_for("admin_users"))

        try:
            initialize_firebase()
            user = firebase_auth.get_user(uid)
            claims = user.custom_claims or {}
            firebase_auth.set_custom_user_claims(
                uid,
                user_claim_payload(
                    is_admin,
                    claims.get("all_projects"),
                    claims.get("projects"),
                ),
            )
            firebase_auth.revoke_refresh_tokens(uid)
            flash(f"Role updated for {user.email}.", "success")
        except Exception:
            app.logger.exception("Could not update user role for %s", uid)
            flash("Could not update user role. Please try again.", "danger")
        return redirect(url_for("admin_users"))

    @app.post("/admin/users/<uid>/projects")
    @admin_required
    def admin_update_user_projects(uid):
        all_projects, projects = project_access_from_form()
        if not all_projects and not projects:
            flash("Select at least one project or All projects.", "danger")
            return redirect(url_for("admin_users"))

        try:
            initialize_firebase()
            user = firebase_auth.get_user(uid)
            if user_is_admin(user):
                firebase_auth.set_custom_user_claims(
                    uid,
                    user_claim_payload(True, True, []),
                )
                flash("Admin users already have all project access.", "info")
            else:
                firebase_auth.set_custom_user_claims(
                    uid,
                    user_claim_payload(False, all_projects, projects),
                )
                firebase_auth.revoke_refresh_tokens(uid)
                flash(f"Project access updated for {user.email}.", "success")
        except Exception:
            app.logger.exception("Could not update project access for %s", uid)
            flash("Could not update project access. Please try again.", "danger")
        return redirect(url_for("admin_users"))

    @app.post("/admin/users/<uid>/reset")
    @admin_required
    def admin_reset_user_password(uid):
        try:
            initialize_firebase()
            user = firebase_auth.get_user(uid)
            if not user.email:
                flash("This user does not have an email address.", "danger")
                return redirect(url_for("admin_users"))
            firebase_auth_request(
                "sendOobCode",
                {"requestType": "PASSWORD_RESET", "email": user.email},
            )
            flash(f"Password reset link sent to {user.email}.", "success")
        except Exception as exc:
            flash(auth_error_message(exc), "danger")
        return redirect(url_for("admin_users"))

    @app.get("/admin")
    @login_required
    def admin_dashboard():
        search = request.args.get("q", "").strip()
        project = request.args.get("project", "").strip()
        block = request.args.get("block", "").strip()
        project_id, block_id = normalize_scope(project, block)
        if g.user.get("is_admin") or g.user.get("all_projects"):
            project_records = None
            allowed_project_ids = None
        else:
            project_records, allowed_project_ids = dashboard_project_records_for_user(
                g.user, cached_project_records(db())
            )
        if project_id and not user_can_access_project(g.user, project_id):
            return dashboard_access_denied_response(project_id)
        if (
            not project_id
            and allowed_project_ids is not None
            and len(project_records) == 1
        ):
            return redirect(
                url_for("admin_dashboard", project=project_records[0]["project_id"])
            )

        payload = build_dashboard_payload(
            search,
            project_id,
            block_id,
            allowed_project_ids=allowed_project_ids,
            project_records=project_records,
        )
        create_id = normalize_structure_id(request.args.get("create_id", "").strip())
        if not create_id and project_id and block_id:
            create_id = payload["next_structure_id"]
        selected_structure = request.args.get("selected_structure", "").strip()
        selected_structure_number = 0
        if selected_structure:
            selected_structure = extract_structure_number(selected_structure)
            if selected_structure.isdigit():
                selected_structure_number = int(selected_structure)
        return render_template(
            "admin/dashboard.html",
            structures=payload["structures"],
            search=payload["search"],
            total=payload["total"],
            completed=payload["completed"],
            pending=payload["pending"],
            project_summary=payload["project_summary"],
            smart_tracking=payload["smart_tracking"],
            project=project_id,
            project_display_name=payload["project_display_name"],
            project_display_names=payload["project_display_names"],
            project_block_count=payload["project_block_count"],
            block_structure_count=payload["block_structure_count"],
            block=block_id,
            projects=payload["projects"],
            project_records=payload["project_records"],
            user_can_manage_project=bool(project_id and user_can_access_project(g.user, project_id)),
            create_structure_id=extract_structure_number(create_id) if create_id else "",
            bulk_start=request.args.get("bulk_start"),
            bulk_end=request.args.get("bulk_end"),
            bulk_project=request.args.get("bulk_project", ""),
            bulk_block=request.args.get("bulk_block", ""),
            selected_structure_number=selected_structure_number,
            equipment_templates=get_equipment_catalog(),
            equipment_records=payload["equipment_records"],
            equipment_summary=payload["equipment_summary"],
            equipment_family_summaries=payload["equipment_family_summaries"],
            equipment_template_summaries=payload[
                "equipment_template_summaries"
            ],
        )

    @app.get("/admin/api/structures")
    @login_required
    def admin_structures_api():
        search = request.args.get("q", "").strip()
        project_id, block_id = normalize_scope(
            request.args.get("project", "").strip(),
            request.args.get("block", "").strip(),
        )
        project_records, allowed_project_ids = dashboard_project_records_for_user(
            g.user, list_project_records(db())
        )
        if project_id and not user_can_access_project(g.user, project_id):
            response, status = dashboard_access_denied_response(project_id)
            return response, status
        return jsonify(
            build_dashboard_payload(
                search,
                project_id,
                block_id,
                allowed_project_ids=allowed_project_ids,
                project_records=project_records,
            )
        )

    @app.post("/admin/projects")
    @admin_required
    def admin_create_project():
        project = request.form.get("project", "").strip()
        try:
            project_data = create_project(db(), project, g.user["email"])
        except ValueError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("admin_dashboard"))

        clear_dashboard_cache()
        flash(f"Project {project_data['display_name']} is ready.", "success")
        return redirect(
            url_for(
                "admin_dashboard",
                project=project_data["project_id"],
            )
        )

    @app.post("/admin/projects/<project_id>/rename")
    @admin_required
    def admin_rename_project(project_id):
        access_error = require_project_access(project_id)
        if access_error:
            return access_error
        display_name = request.form.get("display_name", "").strip()
        try:
            project_data = update_project_display_name(
                db(), project_id, display_name, g.user["email"]
            )
        except ValueError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("admin_dashboard", project=project_id))

        clear_dashboard_cache()
        flash(f"Project renamed to {project_data['display_name']}.", "success")
        return redirect(url_for("admin_dashboard", project=project_data["project_id"]))

    @app.post("/admin/projects/<project_id>/blocks")
    @admin_required
    def admin_update_project_blocks(project_id):
        access_error = require_project_access(project_id)
        if access_error:
            return access_error
        try:
            project_data = update_project_block_count(
                db(),
                project_id,
                request.form.get("block_count", "0"),
                g.user["email"],
            )
        except ValueError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("admin_dashboard", project=project_id))

        clear_dashboard_cache()
        flash(f"Saved {project_data['block_count']} blocks for this project.", "success")
        return redirect(url_for("admin_dashboard", project=project_data["project_id"]))

    @app.post("/admin/projects/<project_id>/blocks/<block_id>/structures")
    @login_required
    def admin_update_block_structures(project_id, block_id):
        access_error = require_project_access(project_id)
        if access_error:
            return access_error
        try:
            block_data = update_project_block_structure_count(
                db(),
                project_id,
                block_id,
                request.form.get("structure_count", "0"),
                g.user["email"],
            )
        except ValueError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("admin_dashboard", project=project_id, block=block_id))

        clear_dashboard_cache()
        flash(
            f"Saved {block_data['structure_count']} structures for Block {display_block(block_data['block'])}.",
            "success",
        )
        return redirect(
            url_for(
                "admin_dashboard",
                project=block_data["project_id"],
                block=block_data["block"],
                manage_structures="1",
            )
        )

    @app.post("/admin/open-structure-checklist")
    @login_required
    def admin_open_structure_checklist():
        project_id, block_id = normalize_scope(
            request.form.get("project", "").strip(),
            request.form.get("block", "").strip(),
        )
        access_error = require_project_access(project_id)
        if access_error:
            return access_error
        try:
            number = int(request.form.get("structure_number", "0"))
        except ValueError:
            number = 0
        if not project_id or not block_id or number < 1 or number > 999999:
            flash("Select a valid structure number.", "danger")
            return redirect(url_for("admin_dashboard", project=project_id, block=block_id))

        structure = create_structure(
            db(),
            format_structure_id(number, project=project_id, block=block_id),
            g.user["email"],
            base_url=public_base_url(),
            project=project_id,
            block=block_id,
        )
        clear_dashboard_cache()
        return redirect(url_for("structure_page", structure_id=structure["structure_id"]))

    @app.post("/admin/equipment")
    @login_required
    def admin_create_equipment():
        project_id, block_id = normalize_scope(
            request.form.get("project", "").strip(),
            request.form.get("block", "").strip(),
        )
        access_error = require_project_access(project_id)
        if access_error:
            return access_error
        template_id = request.form.get("template_id", "").strip()
        template = get_equipment_template(template_id)
        record_number = request.form.get("record_number", "").strip()
        if not record_number:
            template_records = [
                record
                for record in list_equipment_checklists(
                    db(),
                    project=project_id,
                    block=block_id,
                    template_id=template_id,
                )
            ]
            record_number = get_next_equipment_record_number(template_records)
        try:
            identity_details = {
                field["key"]: request.form.get(field["key"], "")
                for field in (template or {}).get("identity_profile", {}).get(
                    "fields", []
                )
            }
            equipment = create_equipment_checklist(
                db(),
                project_id,
                block_id,
                template_id,
                record_number,
                g.user["email"],
                base_url=public_base_url(),
                vendor_name=request.form.get("vendor_name", ""),
                equipment_identification=request.form.get(
                    "equipment_identification", ""
                ),
                specification=request.form.get("specification", ""),
                identity_details=identity_details,
            )
        except ValueError as exc:
            flash(str(exc), "danger")
            return redirect(
                url_for("admin_dashboard", project=project_id, block=block_id)
            )
        clear_dashboard_cache()
        return redirect(
            url_for("equipment_page", equipment_id=equipment["equipment_id"])
        )

    @app.post("/admin/equipment/<equipment_id>/delete")
    @login_required
    def admin_delete_equipment(equipment_id):
        equipment, error_response, status = load_allowed_equipment(equipment_id)
        if error_response:
            return error_response, status
        deleted = delete_equipment_checklist(db(), equipment["equipment_id"])
        if not deleted:
            if wants_json_response():
                return jsonify({"error": "Equipment checklist not found."}), 404
            flash("Equipment checklist not found.", "warning")
            return redirect(url_for("admin_dashboard"))
        clear_dashboard_cache()
        if wants_json_response():
            return jsonify({"deleted": deleted})
        flash(
            f"Deleted {deleted['template_name']} record {deleted['record_number']}.",
            "success",
        )
        return redirect(
            url_for(
                "admin_dashboard",
                project=deleted["project"],
                block=deleted["block"],
            )
        )

    @app.post("/admin/projects/<project_id>/delete")
    @admin_required
    def admin_delete_project(project_id):
        access_error = require_project_access(project_id)
        if access_error:
            return access_error
        try:
            deleted = delete_project(db(), project_id, cascade=True)
        except ValueError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("admin_dashboard", project=project_id))

        clear_dashboard_cache()
        flash(
            f"Project {deleted['project_id']} deleted with "
            f"{deleted['structures_deleted']} structures and "
            f"{deleted['equipment_deleted']} equipment checklists.",
            "success",
        )
        return redirect(url_for("admin_dashboard"))

    @app.post("/admin/structures")
    @login_required
    def admin_create_structure():
        project = request.form.get("project", "").strip()
        block = request.form.get("block", "").strip()
        project_id, block_id = normalize_scope(project, block)
        if not project_id:
            flash("Select a project first.", "danger")
            return redirect(url_for("admin_dashboard"))
        access_error = require_project_access(project_id)
        if access_error:
            return access_error
        structure_id = request.form.get("structure_id", "").strip()
        if not structure_id:
            structure_id = get_next_structure_id(
                db(), project=project_id, block=block_id
            )
        structure = create_structure(
            db(),
            structure_id,
            g.user["email"],
            base_url=public_base_url(),
            project=project_id,
            block=block_id,
        )
        clear_dashboard_cache()
        flash(f"Structure {structure['structure_id']} is ready.", "success")
        return redirect(url_for("admin_structure_detail", structure_id=structure["structure_id"]))

    @app.post("/admin/structures/<structure_id>/delete")
    @login_required
    def admin_delete_structure(structure_id):
        structure, error_response, status = load_allowed_structure(structure_id)
        if error_response:
            return error_response, status
        deleted = delete_structure(db(), structure_id)
        if not deleted:
            if wants_json_response():
                return jsonify({"error": "Structure not found or already deleted."}), 404
            flash("Structure not found or already deleted.", "warning")
            return redirect(url_for("admin_dashboard"))

        clear_dashboard_cache()
        if wants_json_response():
            return jsonify({"deleted": deleted})

        flash(
            f"Deleted {deleted['structure_id']}. Same ID is ready in the create box.",
            "success",
        )
        return redirect(
            url_for(
                "admin_dashboard",
                project=deleted.get("project", ""),
                block=deleted.get("block", ""),
                create_id=deleted["structure_id"],
            )
        )

    @app.post("/admin/structures/bulk")
    @login_required
    def admin_create_bulk():
        project = request.form.get("project", "").strip()
        block = request.form.get("block", "").strip()
        project_id, block_id = normalize_scope(project, block)
        if not project_id:
            flash("Select a project first.", "danger")
            return redirect(url_for("admin_dashboard"))
        access_error = require_project_access(project_id)
        if access_error:
            return access_error
        try:
            start = int(request.form.get("start_number", "1"))
            end = int(request.form.get("end_number", "1"))
        except ValueError:
            flash("Start and end must be numbers.", "danger")
            return redirect(url_for("admin_dashboard"))
        if end < start or end - start > 500:
            flash("Bulk range must be ascending and limited to 500 structures.", "danger")
            return redirect(url_for("admin_dashboard"))

        structures = create_structures_bulk(
            db(),
            start,
            end,
            g.user["email"],
            base_url=public_base_url(),
            project=project_id,
            block=block_id,
        )
        scope = " / ".join(item for item in [project_id, block_id] if item)
        label = f" for {scope}" if scope else ""
        clear_dashboard_cache()
        flash(f"Bulk created or verified {len(structures)} structures{label}.", "success")
        return redirect(
            url_for(
                "admin_dashboard",
                project=project_id,
                block=block_id,
                bulk_start=start,
                bulk_end=end,
                bulk_project=project_id,
                bulk_block=block_id,
            )
        )

    @app.get("/admin/structures/<structure_id>")
    @login_required
    def admin_structure_detail(structure_id):
        structure, error_response, status = load_allowed_structure(structure_id)
        if error_response:
            return error_response, status
        structure["project_display_name"] = get_project_display_name(
            db(), structure.get("project")
        )
        history = get_history(db(), structure_id=structure["structure_id"], limit=100)
        return render_template(
            "admin/structure_detail.html",
            structure=structure,
            history=history,
            base_url=public_base_url(),
        )

    @app.get("/admin/structures/<structure_id>/qr.png")
    @login_required
    def admin_structure_qr(structure_id):
        _structure, error_response, status = load_allowed_structure(structure_id)
        if error_response:
            return error_response, status
        png = generate_qr_bytes(normalize_structure_id(structure_id), public_base_url())
        return send_file(
            png,
            mimetype="image/png",
            as_attachment=request.args.get("download") == "1",
            download_name=f"{structure_id}.png",
        )

    @app.get("/admin/qr-codes.zip")
    @login_required
    def admin_qr_zip():
        raw_ids = request.args.get("ids", "").strip()
        if raw_ids:
            structure_ids = [normalize_structure_id(item) for item in raw_ids.split(",") if item]
            for structure_id in structure_ids:
                _structure, error_response, status = load_allowed_structure(structure_id)
                if error_response:
                    return error_response, status
        else:
            project = request.args.get("project", "").strip()
            block = request.args.get("block", "").strip()
            project_id, block_id = normalize_scope(project, block)
            if not project_id and not (g.user.get("is_admin") or g.user.get("all_projects")):
                return dashboard_access_denied_response(project_id)
            access_error = require_project_access(project_id)
            if access_error:
                return access_error
            try:
                start = int(request.args.get("start", "1"))
                end = int(request.args.get("end", "1"))
            except ValueError:
                return Response("Invalid range.", status=400)
            if end < start or end - start > 500:
                return Response("Invalid range.", status=400)
            structure_ids = [
                format_structure_id(number, project=project_id, block=block_id)
                for number in range(start, end + 1)
            ]

        archive = generate_qr_zip(structure_ids, public_base_url())
        return send_file(
            archive,
            mimetype="application/zip",
            as_attachment=True,
            download_name="structure-qr-codes.zip",
        )

    @app.route("/admin/checklist-items", methods=["GET", "POST"])
    @admin_required
    def admin_checklist_items():
        if request.method == "POST":
            label = request.form.get("label", "").strip()
            if not label:
                flash("Checklist item label is required.", "danger")
            else:
                add_checklist_item(db(), label, g.user["email"])
                clear_dashboard_cache()
                flash("Checklist item added.", "success")
            return redirect(url_for("admin_checklist_items"))

        items = get_active_checklist_items(db())
        return render_template("admin/checklist_items.html", items=items)

    @app.post("/admin/checklist-items/<item_id>/remove")
    @admin_required
    def admin_remove_checklist_item(item_id):
        deleted = delete_checklist_item(db(), item_id, g.user["email"])
        if not deleted:
            flash("Checklist item not found or already deleted.", "warning")
            return redirect(url_for("admin_checklist_items"))
        clear_dashboard_cache()
        flash(
            f"{deleted['label']} permanently deleted from "
            f"{deleted['updated_structures']} structures.",
            "success",
        )
        return redirect(url_for("admin_checklist_items"))

    @app.post("/admin/checklist-items/<item_id>/rename")
    @admin_required
    def admin_rename_checklist_item(item_id):
        label = request.form.get("label", "").strip()
        try:
            result = update_checklist_item_label(db(), item_id, label, g.user["email"])
        except ValueError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("admin_checklist_items"))

        clear_dashboard_cache()
        flash(
            f"Checklist item renamed. Updated {result['updated_structures']} structures.",
            "success",
        )
        return redirect(url_for("admin_checklist_items"))

    @app.get("/admin/history")
    @login_required
    def admin_history():
        structure_id = request.args.get("structure_id", "").strip()
        project = request.args.get("project", "").strip()
        block = request.args.get("block", "").strip()
        project_id, block_id = normalize_scope(project, block)
        if structure_id:
            _structure, error_response, status = load_allowed_structure(structure_id)
            if error_response:
                return error_response, status
        elif project_id:
            access_error = require_project_access(project_id)
            if access_error:
                return access_error
        elif not (g.user.get("is_admin") or g.user.get("all_projects")):
            return dashboard_access_denied_response(project_id)
        history = get_history(
            db(),
            structure_id=structure_id or None,
            project=project_id,
            block=block_id,
            limit=300,
        )
        return render_template(
            "admin/history.html",
            history=history,
            structure_id=structure_id,
            project=project_id,
            block=block_id,
        )

    @app.get("/admin/export/structures.csv")
    @login_required
    def admin_export_structures_csv():
        project_id, block_id = normalize_scope(
            request.args.get("project", "").strip(),
            request.args.get("block", "").strip(),
        )
        if not project_id and not (g.user.get("is_admin") or g.user.get("all_projects")):
            return dashboard_access_denied_response(project_id)
        access_error = require_project_access(project_id)
        if access_error:
            return access_error
        csv_text = export_structures_csv(db(), project=project_id, block=block_id)
        return Response(
            csv_text,
            mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=structures.csv"},
        )

    @app.get("/admin/export/history.csv")
    @login_required
    def admin_export_history_csv():
        project_id, block_id = normalize_scope(
            request.args.get("project", "").strip(),
            request.args.get("block", "").strip(),
        )
        if not project_id and not (g.user.get("is_admin") or g.user.get("all_projects")):
            return dashboard_access_denied_response(project_id)
        access_error = require_project_access(project_id)
        if access_error:
            return access_error
        csv_text = export_history_csv(db(), project=project_id, block=block_id)
        return Response(
            csv_text,
            mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=history.csv"},
        )

    @app.get("/admin/export/equipment.csv")
    @login_required
    def admin_export_equipment_csv():
        project_id, block_id = normalize_scope(
            request.args.get("project", "").strip(),
            request.args.get("block", "").strip(),
        )
        if not project_id and not (g.user.get("is_admin") or g.user.get("all_projects")):
            return dashboard_access_denied_response(project_id)
        access_error = require_project_access(project_id)
        if access_error:
            return access_error
        csv_text = export_equipment_csv(db(), project=project_id, block=block_id)
        return Response(
            csv_text,
            mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=equipment-checklists.csv"},
        )

    @app.get("/admin/export/equipment-history.csv")
    @login_required
    def admin_export_equipment_history_csv():
        project_id, block_id = normalize_scope(
            request.args.get("project", "").strip(),
            request.args.get("block", "").strip(),
        )
        if not project_id and not (g.user.get("is_admin") or g.user.get("all_projects")):
            return dashboard_access_denied_response(project_id)
        access_error = require_project_access(project_id)
        if access_error:
            return access_error
        csv_text = export_equipment_history_csv(
            db(), project=project_id, block=block_id
        )
        return Response(
            csv_text,
            mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=equipment-history.csv"},
        )

    @app.get("/admin/export/all.xlsx")
    @login_required
    def admin_export_all_xlsx():
        project_id, block_id = normalize_scope(
            request.args.get("project", "").strip(),
            request.args.get("block", "").strip(),
        )
        if not project_id and not (g.user.get("is_admin") or g.user.get("all_projects")):
            return dashboard_access_denied_response(project_id)
        access_error = require_project_access(project_id)
        if access_error:
            return access_error
        workbook = export_all_xlsx(db(), project=project_id, block=block_id)
        return send_file(
            workbook,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            as_attachment=True,
            download_name="quality-checklist-export.xlsx",
        )

    @app.get("/admin/export/checklists.pdf")
    @login_required
    def admin_export_checklists_pdf():
        project_id, block_id = normalize_scope(
            request.args.get("project", "").strip(),
            request.args.get("block", "").strip(),
        )
        equipment_id = normalize_equipment_id(request.args.get("equipment_id", ""))
        structure_id = normalize_structure_id(request.args.get("structure_id", "").strip())
        template_id = request.args.get("template_id", "").strip().lower()
        structures = []
        equipment_records = []

        if equipment_id:
            record = get_equipment_checklist(db(), equipment_id)
            if not record:
                return Response("Checklist record not found.", status=404)
            access_error = require_project_access(record.get("project", ""))
            if access_error:
                return access_error
            equipment_records = [record]
            project_id = record.get("project", "")
            block_id = record.get("block", "")
        elif structure_id:
            record = get_structure(db(), structure_id)
            if not record:
                return Response("Structure checklist not found.", status=404)
            access_error = require_project_access(record.get("project", ""))
            if access_error:
                return access_error
            structures = [record]
            project_id = record.get("project", "")
            block_id = record.get("block", "")
        else:
            if template_id and not get_equipment_template(template_id):
                return Response("Checklist type not found.", status=404)
            if not project_id and not (g.user.get("is_admin") or g.user.get("all_projects")):
                return dashboard_access_denied_response(project_id)
            access_error = require_project_access(project_id)
            if access_error:
                return access_error
            if not template_id:
                structures = list_structures(db(), project=project_id, block=block_id)
            equipment_records = list_equipment_checklists(
                db(), project=project_id, block=block_id, template_id=template_id or None
            )

        project_display = get_project_display_name(db(), project_id) if project_id else "All Projects"
        scope_parts = [project_display]
        if block_id:
            scope_parts.append(f"Block {display_block(block_id)}")
        if template_id:
            template = get_equipment_template(template_id)
            if template:
                scope_parts.append(template["name"])
        scope_label = " / ".join(scope_parts)
        pdf = build_checklists_pdf(
            structures,
            equipment_records,
            scope_label=scope_label,
            project_name=project_display if project_id else "",
        )
        filename = f"{safe_pdf_filename(scope_label)}-checklists.pdf"
        return send_file(
            pdf,
            mimetype="application/pdf",
            as_attachment=True,
            download_name=filename,
        )

    return app
