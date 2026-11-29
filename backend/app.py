"""Flask API for the Adyant Associates learning platform.

GitHub Contents API is used as the persistence layer. The GitHub token is
read only by this process and must never be exposed to the React application.
"""

from __future__ import annotations

import base64
import binascii
import csv
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import smtplib
import ssl
import threading
import urllib.error
import urllib.request
from urllib.parse import urlparse
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import formataddr
from typing import Any
from zoneinfo import ZoneInfo

from flask import Flask, jsonify, request
from dotenv import load_dotenv


load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
load_dotenv()

DISPLAY_TIME_ZONE = ZoneInfo("Asia/Kolkata")
MEMBER_ACCESS_ALLOWLIST = {"akashrbhat73@gmail.com"}


def split_datetime(value: Any) -> tuple[str, str]:
    """Render a timestamp as separate, human-friendly India date and time."""
    if not isinstance(value, str) or not value.strip():
        return "", ""
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        local_time = parsed.astimezone(DISPLAY_TIME_ZONE)
        return local_time.strftime("%d %b %Y"), local_time.strftime("%I:%M %p")
    except ValueError:
        return value, ""


def is_active_member_record(user: dict[str, Any], email: str) -> bool:
    if user.get("email", "").strip().lower() != email or user.get("is_member") is not True:
        return False
    expires_at = user.get("membership_expires_at")
    if not expires_at:
        return True
    try:
        expiry = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=UTC)
    except ValueError:
        return False
    return datetime.now(UTC) < expiry


def hash_password(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 310_000).hex()


def password_matches(password: str, salt: str, expected_hash: str) -> bool:
    if not password or not salt or not expected_hash:
        return False
    actual_hash = hash_password(password, salt)
    return hmac.compare_digest(actual_hash, expected_hash)


def validate_managed_link(value: str, label: str) -> None:
    if not value:
        return
    parsed = urlparse(value)
    if value.startswith("/") and not value.startswith("//") or value.startswith("#"):
        return
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return
    raise ValueError(f"{label} must be a site path, anchor, or http(s) URL.")


def normalize_program(payload: dict[str, Any]) -> dict[str, Any]:
    title = str(payload.get("title", "")).strip()
    program_id = str(payload.get("id", "")).strip().lower()
    if not title or not program_id:
        raise ValueError("Program title and ID are required.")
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", program_id):
        raise ValueError("Program ID must use lowercase letters, numbers, and hyphens.")
    highlights = payload.get("highlights", [])
    if isinstance(highlights, str):
        highlights = [item.strip() for item in highlights.split(",") if item.strip()]
    if not isinstance(highlights, list):
        raise ValueError("Program highlights must be a list or comma-separated text.")
    status = str(payload.get("status", "available")).strip().lower()
    if status not in {"available", "coming_soon", "hidden"}:
        raise ValueError("Program status must be available, coming_soon, or hidden.")
    for field, label in (("syllabus_url", "Syllabus link"), ("action_url", "Action link"), ("program_url", "Program link")):
        validate_managed_link(str(payload.get(field, "")).strip(), label)
    return {
        "id": program_id,
        "title": title[:120],
        "type": str(payload.get("type", "Program")).strip()[:80],
        "format": str(payload.get("format", "Self-paced")).strip()[:80],
        "description": str(payload.get("description", "")).strip()[:1000],
        "price_label": str(payload.get("price_label", "Start")).strip()[:40],
        "action_label": str(payload.get("action_label", "Enroll now")).strip()[:60],
        "rating": str(payload.get("rating", "")).strip()[:20],
        "alumni": str(payload.get("alumni", "")).strip()[:40],
        "old_price": str(payload.get("old_price", "")).strip()[:40],
        "highlights": [str(item).strip()[:80] for item in highlights if str(item).strip()][:12],
        "syllabus_url": str(payload.get("syllabus_url", "")).strip()[:300],
        "action_url": str(payload.get("action_url", "")).strip()[:300],
        "program_url": str(payload.get("program_url", "")).strip()[:300],
        "featured": bool(payload.get("featured", False)),
        "status": status,
    }


def normalize_cohort(payload: dict[str, Any], programs: list[dict[str, Any]]) -> dict[str, Any]:
    cohort_title = str(payload.get("title", "")).strip()
    program_id = str(payload.get("program_id", "")).strip()
    if not cohort_title or not program_id:
        raise ValueError("Cohort title and program are required.")
    if not any(program.get("id") == program_id for program in programs):
        raise ValueError("Choose an existing program for this cohort.")
    start_date = str(payload.get("start_date", "")).strip()
    try:
        datetime.strptime(start_date, "%Y-%m-%d")
    except ValueError as error:
        raise ValueError("Start date must use YYYY-MM-DD format.") from error
    try:
        seats_total = int(payload.get("seats_total", 0))
        seats_taken = int(payload.get("seats_taken", 0))
    except (TypeError, ValueError) as error:
        raise ValueError("Seat totals must be whole numbers.") from error
    if seats_total < 0 or seats_taken < 0 or seats_taken > seats_total:
        raise ValueError("Seat counts must be non-negative and taken seats cannot exceed capacity.")
    if not str(payload.get("schedule", "")).strip():
        raise ValueError("Schedule is required.")
    status = str(payload.get("status", "open")).strip().lower()
    if status not in {"open", "soon", "closed"}:
        raise ValueError("Cohort status must be open, soon, or closed.")
    validate_managed_link(str(payload.get("booking_url", "")).strip(), "Booking link")
    cohort_id = str(payload.get("id", "")).strip().lower()
    if not cohort_id:
        cohort_id = re.sub(r"[^a-z0-9]+", "-", f"{program_id}-{start_date}-{cohort_title}".lower()).strip("-")
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", cohort_id):
        raise ValueError("Cohort ID must use lowercase letters, numbers, and hyphens.")
    return {
        "id": cohort_id[:120],
        "program_id": program_id,
        "title": cohort_title[:120],
        "start_date": start_date,
        "schedule": str(payload.get("schedule", "")).strip()[:120],
        "time_ist": str(payload.get("time_ist", "")).strip()[:120],
        "time_est": str(payload.get("time_est", "")).strip()[:120],
        "instructor": str(payload.get("instructor", "")).strip()[:200],
        "instructor_role": str(payload.get("instructor_role", "")).strip()[:100],
        "seats_total": seats_total,
        "seats_taken": seats_taken,
        "booking_url": str(payload.get("booking_url", "")).strip()[:300],
        "status": status,
    }


DEFAULT_STORE: dict[str, list[dict[str, Any]]] = {
    "users": [],
    "member_logins": [],
    "student_leads": [],
    "admins": [],
    "assessments": [],
    "support_requests": [],
    "mock_interview_requests": [],
    "reset_requests": [],
    "bookings": [],
    "payments": [],
    "videos": [],
    "programs": [],
    "cohorts": [],
    "catalog_meta": [],
}

PROGRAMS = [
    {
        "id": "ai-for-qa-managers",
        "title": "AI for QA Managers",
        "type": "Leadership",
        "format": "Self-paced",
        "description": "Adopt AI across quality operations with practical governance, team workflows, risk controls, and outcome-based implementation guidance.",
        "price_label": "Start",
        "action_label": "Start this program",
        "rating": "5.0",
        "alumni": "New",
        "old_price": "",
        "highlights": ["AI strategy", "Responsible adoption", "Team playbooks"],
        "syllabus_url": "/syllabus/ai-for-qa-managers",
        "action_url": "/membership#curriculum",
        "program_url": "/membership#track-ai-for-qa-managers",
        "featured": True,
        "status": "available",
    },
    {
        "id": "interview-preparation-guide",
        "title": "Interview Preparation Guide",
        "type": "Career Prep",
        "format": "Self-paced",
        "description": "Prepare for QA manager and automation leadership interviews with role-specific questions, frameworks, stories, and practice plans.",
        "price_label": "Start",
        "action_label": "Start this program",
        "rating": "5.0",
        "alumni": "New",
        "old_price": "",
        "highlights": ["Role research", "Answer frameworks", "Practice plan"],
        "syllabus_url": "",
        "action_url": "/membership#curriculum",
        "program_url": "/membership#track-interview-preparation-guide",
        "featured": False,
        "status": "available",
    },
    {
        "id": "ready-mock-preparation",
        "title": "Ready Mock Preparation",
        "type": "Practice",
        "format": "Live interview",
        "description": "Take a realistic mock interview with targeted questions, answer feedback, and a clear action plan for your next opportunity.",
        "price_label": "Book",
        "action_label": "Book your mock",
        "rating": "5.0",
        "alumni": "New",
        "old_price": "",
        "highlights": ["Mock questions", "Expert feedback", "Next steps"],
        "syllabus_url": "",
        "action_url": "/checkout",
        "program_url": "/membership#track-ready-mock-preparation",
        "featured": False,
        "status": "available",
    },
]

COHORTS = [
    {
        "id": "ai-for-qa-managers-oct-2026",
        "program_id": "ai-for-qa-managers",
        "title": "Practical AI leadership workshop",
        "start_date": "2026-10-26",
        "schedule": "Sat & Sun",
        "time_ist": "07:30 PM – 10:00 PM IST",
        "time_est": "10:00 AM – 12:30 PM EST",
        "instructor": "Ganapati Heregange, Gaurish Hebbar & Kiran Kodlekere",
        "instructor_role": "QA Lecturers",
        "seats_total": 20,
        "seats_taken": 10,
        "booking_url": "/membership#curriculum",
        "status": "open",
    },
    {
        "id": "interview-preparation-guide-nov-2026",
        "program_id": "interview-preparation-guide",
        "title": "Role-focused preparation sessions",
        "start_date": "2026-11-04",
        "schedule": "Mon - Thu",
        "time_ist": "08:00 PM – 09:30 PM IST",
        "time_est": "10:30 AM – 12:00 PM EST",
        "instructor": "Ganapati Heregange",
        "instructor_role": "Interview Coach",
        "seats_total": 20,
        "seats_taken": 8,
        "booking_url": "/membership#curriculum",
        "status": "open",
    },
    {
        "id": "ready-mock-preparation-nov-2026",
        "program_id": "ready-mock-preparation",
        "title": "Live mock interview practice",
        "start_date": "2026-11-15",
        "schedule": "Sat & Sun",
        "time_ist": "06:00 PM – 08:30 PM IST",
        "time_est": "08:30 AM – 11:00 AM EST",
        "instructor": "Ganapati Heregange, Gaurish Hebbar & Kiran Kodlekere",
        "instructor_role": "QA Lecturers",
        "seats_total": 12,
        "seats_taken": 6,
        "booking_url": "/checkout",
        "status": "soon",
    },
]

BOOKING_PROMO_CODES = {
    "MOCK10": 10,
    "FIRSTMOCK15": 15,
}


class ConfigurationError(RuntimeError):
    """Raised when the GitHub persistence configuration is incomplete."""


class GitHubStore:
    def __init__(self, environ: dict[str, str] | None = None) -> None:
        env = environ or os.environ
        self.token = env.get("GITHUB_TOKEN", "").strip()
        self.repository = env.get("GITHUB_REPOSITORY", "").strip()
        self.path = env.get("GITHUB_DATA_PATH", "data/store.json").strip()
        self.api_url = env.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")

    def _validate_configuration(self) -> None:
        if not self.token or not self.repository:
            raise ConfigurationError(
                "Set GITHUB_TOKEN and GITHUB_REPOSITORY before using persistent API endpoints."
            )

    def _request(self, method: str, url: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self.token}",
            "User-Agent": "adyant-associates-api",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        encoded_body = json.dumps(body).encode("utf-8") if body is not None else None
        if encoded_body is not None:
            headers["Content-Type"] = "application/json"
        request_object = urllib.request.Request(
            url, data=encoded_body, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(request_object, timeout=10) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"GitHub API request failed ({error.code}): {detail}") from error
        except urllib.error.URLError as error:
            raise RuntimeError(f"GitHub API is unavailable: {error.reason}") from error

    def read(self) -> tuple[dict[str, list[dict[str, Any]]], str | None]:
        self._validate_configuration()
        url = f"{self.api_url}/repos/{self.repository}/contents/{self.path}"
        try:
            response = self._request("GET", url)
        except RuntimeError as error:
            if " (404):" not in str(error):
                raise
            return json.loads(json.dumps(DEFAULT_STORE)), None
        content = base64.b64decode(response["content"]).decode("utf-8")
        data = json.loads(content)
        return self._normalise(data), response["sha"]

    def write(self, data: dict[str, list[dict[str, Any]]], sha: str | None) -> None:
        self._validate_configuration()
        normalized = self._normalise(data)
        for attempt in range(3):
            try:
                self._write_file(
                    self.path,
                    (json.dumps(normalized, indent=2) + "\n").encode("utf-8"),
                    "Update platform records",
                    sha,
                )
                break
            except RuntimeError as error:
                if " (409):" not in str(error) or attempt == 2:
                    raise
                latest, sha = self.read()
                normalized = self._merge_new_records(latest, normalized)

        # GitHub renders CSV files as tables. Keep the complete login history in
        # the existing users collection and publish the useful columns beside it.
        parent = self.path.rsplit("/", 1)[0] if "/" in self.path else ""
        csv_path = f"{parent}/users.csv" if parent else "users.csv"
        for attempt in range(3):
            users_csv = io.StringIO(newline="")
            columns = ["id", "created_date", "created_time", "username", "email"]
            writer = csv.DictWriter(users_csv, fieldnames=columns, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(normalized["users"])
            try:
                self._write_file(
                    csv_path,
                    users_csv.getvalue().encode("utf-8"),
                    "Update login history table",
                )
                break
            except RuntimeError as error:
                if " (409):" not in str(error) or attempt == 2:
                    raise
                normalized, _ = self.read()

        # Keep assessment submissions in their own easy-to-review GitHub table.
        assessment_path = f"{parent}/assessments.csv" if parent else "assessments.csv"
        for attempt in range(3):
            assessments_csv = io.StringIO(newline="")
            columns = ["id", "created_date", "created_time", "role", "stack", "goal"]
            writer = csv.DictWriter(assessments_csv, fieldnames=columns, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(normalized["assessments"])
            try:
                self._write_file(
                    assessment_path,
                    assessments_csv.getvalue().encode("utf-8"),
                    "Update assessment submissions table",
                )
                break
            except RuntimeError as error:
                if " (409):" not in str(error) or attempt == 2:
                    raise
                normalized, _ = self.read()

        # Keep student browse sign-ups separate from member and assessment records.
        student_leads_path = f"{parent}/student_leads.csv" if parent else "student_leads.csv"
        for attempt in range(3):
            student_leads_csv = io.StringIO(newline="")
            columns = [
                "id",
                "created_date",
                "created_time",
                "last_visited_date",
                "last_visited_time",
                "visit_count",
                "email",
                "interest",
                "current_status",
                "current_status_details",
            ]
            writer = csv.DictWriter(student_leads_csv, fieldnames=columns, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(normalized["student_leads"])
            try:
                self._write_file(
                    student_leads_path,
                    student_leads_csv.getvalue().encode("utf-8"),
                    "Update student browse sign-ups table",
                )
                break
            except RuntimeError as error:
                if " (409):" not in str(error) or attempt == 2:
                    raise
                normalized, _ = self.read()

        # Publish the remaining submitted records as their own GitHub tables.
        table_exports = {
            "member_logins": ["id", "created_date", "created_time", "email", "name", "access_type", "status", "login_count"],
            "support_requests": ["id", "created_date", "created_time", "email", "question"],
            "mock_interview_requests": ["id", "created_date", "created_time", "name", "email", "message"],
            "reset_requests": ["id", "created_date", "created_time", "email"],
            "bookings": ["id", "created_date", "created_time", "name", "email", "plan_id", "amount_inr", "currency", "preferred_time", "payment_method", "promo_code", "discount_percent", "razorpay_order_id", "razorpay_payment_id", "status"],
            "payments": ["id", "created_date", "created_time", "booking_id", "email", "name", "plan_id", "amount_inr", "currency", "razorpay_order_id", "razorpay_payment_id", "status", "source"],
            "videos": ["id", "created_date", "created_time", "title", "url", "description"],
            "programs": ["id", "title", "type", "format", "description", "price_label", "action_label", "status", "highlights", "syllabus_url", "action_url", "program_url"],
            "cohorts": ["id", "program_id", "title", "start_date", "schedule", "time_ist", "time_est", "instructor", "instructor_role", "seats_total", "seats_taken", "status", "booking_url"],
        }
        for collection, columns in table_exports.items():
            csv_path = f"{parent}/{collection}.csv" if parent else f"{collection}.csv"
            for attempt in range(3):
                records_csv = io.StringIO(newline="")
                writer = csv.DictWriter(records_csv, fieldnames=columns, extrasaction="ignore")
                writer.writeheader()
                writer.writerows(normalized[collection])
                try:
                    self._write_file(
                        csv_path,
                        records_csv.getvalue().encode("utf-8"),
                        f"Update {collection.replace('_', ' ')} table",
                    )
                    break
                except RuntimeError as error:
                    if " (409):" not in str(error) or attempt == 2:
                        raise
                    normalized, _ = self.read()

    def write_admin_exports(self, admins: list[dict[str, Any]]) -> None:
        """Publish successful admin sign-ins without ever storing passwords."""
        parent = self.path.rsplit("/", 1)[0] if "/" in self.path else ""
        json_path = f"{parent}/admin.json" if parent else "admin.json"
        csv_path = f"{parent}/admin.csv" if parent else "admin.csv"
        admins = self._normalise({"admins": admins})["admins"]
        json_content = (json.dumps(admins, indent=2) + "\n").encode("utf-8")
        csv_file = io.StringIO(newline="")
        columns = ["id", "created_date", "created_time", "email", "event"]
        writer = csv.DictWriter(csv_file, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(admins)
        exports = [
            (json_path, json_content, "Update admin login history JSON"),
            (csv_path, csv_file.getvalue().encode("utf-8"), "Update admin login history table"),
        ]
        for path, content, message in exports:
            for attempt in range(3):
                try:
                    self._write_file(path, content, message)
                    break
                except RuntimeError as error:
                    if " (409):" not in str(error) or attempt == 2:
                        raise

    @staticmethod
    def _merge_new_records(
        latest: dict[str, list[dict[str, Any]]],
        attempted: dict[str, list[dict[str, Any]]],
    ) -> dict[str, list[dict[str, Any]]]:
        """Keep records added by this request while incorporating concurrent writes."""
        merged = GitHubStore._normalise(latest)
        for collection, attempted_records in attempted.items():
            known_ids = {record.get("id") for record in merged[collection]}
            merged[collection].extend(
                record
                for record in attempted_records
                if record.get("id") not in known_ids
            )
        return merged

    def _write_file(
        self, path: str, content: bytes, message: str, sha: str | None = None
    ) -> None:
        url = f"{self.api_url}/repos/{self.repository}/contents/{path}"
        body: dict[str, Any] = {
            "message": message,
            "content": base64.b64encode(content).decode("ascii"),
        }
        if sha is None:
            try:
                existing = self._request("GET", url)
                sha = existing.get("sha")
            except RuntimeError as error:
                if " (404):" not in str(error):
                    raise
        if sha:
            body["sha"] = sha
        self._request("PUT", url, body)

    @staticmethod
    def _normalise(data: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
        normalized = {
            key: json.loads(json.dumps(value)) if isinstance(value, list) else []
            for key, value in {**DEFAULT_STORE, **data}.items()
        }
        for records in normalized.values():
            for record in records:
                if not isinstance(record, dict):
                    continue
                timestamp = record.get("created_at_iso") or record.get("created_at")
                if timestamp:
                    record["created_date"], record["created_time"] = split_datetime(timestamp)
                    record.pop("created_at_iso", None)
                    record.pop("created_at", None)
        return normalized


def is_placeholder_secret(value: str) -> bool:
    normalized = value.strip().lower()
    return not normalized or "replace" in normalized or normalized.startswith("your-")


def razorpay_credentials(env: dict[str, str]) -> tuple[str, str]:
    key_id = env.get("RAZORPAY_KEY_ID", "").strip()
    key_secret = env.get("RAZORPAY_KEY_SECRET", "").strip()
    if is_placeholder_secret(key_id) or is_placeholder_secret(key_secret):
        return "", ""
    return key_id, key_secret


def payment_plans(env: dict[str, str]) -> list[dict[str, Any]]:
    def parse_inr(var_name: str, default: int) -> int:
        raw = env.get(var_name, "").strip()
        try:
            amount = int(raw)
            return amount if amount > 0 else default
        except ValueError:
            return default

    currency = env.get("RAZORPAY_CURRENCY", "INR").strip().upper() or "INR"
    return [
        {
            "id": "ready-mock-preparation",
            "title": "Ready Mock Preparation",
            "badge": "LIVE MOCK INTERVIEW // 1:1",
            "format": "Focused 1:1 mock interview",
            "coach": "Senior QA interviewer",
            "amount_inr": parse_inr("MOCK_INTERVIEW_FEE_INR", 1),
            "currency": currency,
            "requires_preferred_time": True,
        },
        {
            "id": "ai-for-qa-managers",
            "title": "AI for QA Managers",
            "badge": "LEADERSHIP PROGRAM // SELF-PACED + COHORT",
            "format": "GenAI, AI Agents, MCP & n8n",
            "coach": "Adyant Associates QA Faculty",
            "amount_inr": parse_inr("AI_QA_PROGRAM_FEE_INR", 1),
            "currency": currency,
            "requires_preferred_time": False,
        },
        {
            "id": "interview-preparation-guide",
            "title": "Interview Preparation Guide",
            "badge": "CAREER PREP // FRAMEWORKS & PLAYBOOKS",
            "format": "Self-paced interview prep",
            "coach": "Senior QA Leadership Mentors",
            "amount_inr": parse_inr("INTERVIEW_PREP_FEE_INR", 1),
            "currency": currency,
            "requires_preferred_time": False,
        },
    ]


def create_razorpay_order_via_api(
    key_id: str,
    key_secret: str,
    amount_paise: int,
    currency: str,
    receipt: str,
    notes: dict[str, str],
) -> dict[str, Any]:
    auth_bytes = base64.b64encode(f"{key_id}:{key_secret}".encode("utf-8")).decode("ascii")
    payload = json.dumps({
        "amount": amount_paise,
        "currency": currency,
        "receipt": receipt[:40],
        "notes": notes,
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.razorpay.com/v1/orders",
        data=payload,
        headers={
            "Authorization": f"Basic {auth_bytes}",
            "Content-Type": "application/json",
            "User-Agent": "adyant-associates-api",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Razorpay order creation failed ({error.code}): {detail}") from error
    except urllib.error.URLError as error:
        raise RuntimeError(f"Razorpay API is unavailable: {error.reason}") from error


def verify_razorpay_payment_signature(
    order_id: str, payment_id: str, signature: str, key_secret: str
) -> bool:
    if not order_id or not payment_id or not signature or not key_secret:
        return False
    expected = hmac.new(
        key_secret.encode("utf-8"),
        f"{order_id}|{payment_id}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, signature)


def verify_razorpay_webhook_signature(
    raw_body: bytes, signature: str, webhook_secret: str
) -> bool:
    if not raw_body or not signature or not webhook_secret:
        return False
    expected = hmac.new(
        webhook_secret.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, signature)


def create_app(
    environ: dict[str, str] | None = None,
    store: GitHubStore | None = None,
    razorpay_order_creator: Any = None,
) -> Flask:
    app = Flask(__name__)
    env = environ or os.environ
    order_creator = razorpay_order_creator or create_razorpay_order_via_api
    app.config["SECRET_KEY"] = env.get("SECRET_KEY", "").strip()
    app.config["CORS_ORIGINS"] = {
        origin.strip()
        for origin in env.get("CORS_ORIGINS", "http://localhost:3000").split(",")
        if origin.strip()
    }
    persistence = store or GitHubStore(env)
    # GitHub's Contents API uses optimistic concurrency (the file SHA). Keep
    # this process from issuing overlapping read/modify/write sequences.
    persistence_lock = threading.Lock()
    support_email = env.get("SUPPORT_EMAIL", "akashrbhat73@gmail.com").strip()

    def catalog_records(data: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        initialized = bool(data.get("catalog_meta"))
        programs = data["programs"] if initialized else data["programs"] or PROGRAMS
        cohorts = data["cohorts"] if initialized else data["cohorts"] or COHORTS
        return json.loads(json.dumps(programs)), json.loads(json.dumps(cohorts))

    def initialize_catalog(data: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        programs, cohorts = catalog_records(data)
        data["programs"] = programs
        data["cohorts"] = cohorts
        data["catalog_meta"] = [{"id": "catalog-v1", "initialized": True}]
        return programs, cohorts

    def send_support_email(subject: str, body: str, reply_to: str | None = None) -> None:
        smtp_host = env.get("SMTP_HOST", "").strip()
        smtp_username = env.get("SMTP_USERNAME", "").strip()
        smtp_password = env.get("SMTP_PASSWORD", "")
        from_email = env.get("SMTP_FROM_EMAIL", smtp_username).strip()
        try:
            smtp_port = int(env.get("SMTP_PORT", "587"))
        except ValueError as error:
            raise ConfigurationError("SMTP_PORT must be a valid port number.") from error
        missing_settings = [
            key for key, value in {
                "SMTP_HOST": smtp_host,
                "SMTP_USERNAME": smtp_username,
                "SMTP_PASSWORD": smtp_password,
                "SMTP_FROM_EMAIL": from_email,
                "SUPPORT_EMAIL": support_email,
            }.items() if not value
        ]
        if missing_settings:
            raise ConfigurationError(
                f"Set {', '.join(missing_settings)} in backend/.env to send email."
            )
        if reply_to and any(char in reply_to for char in "\r\n"):
            raise ValueError("Reply email address is invalid.")

        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = formataddr(("Adyant Associates", from_email))
        message["To"] = support_email
        if reply_to:
            message["Reply-To"] = reply_to
        message.set_content(body)
        try:
            with smtplib.SMTP(smtp_host, smtp_port, timeout=20) as smtp:
                smtp.ehlo()
                smtp.starttls(context=ssl.create_default_context())
                smtp.ehlo()
                smtp.login(smtp_username, smtp_password)
                smtp.send_message(message)
        except (OSError, smtplib.SMTPException) as error:
            raise RuntimeError(f"Email delivery failed: {error}") from error

    def email_failure(error: Exception) -> tuple[Any, int]:
        return jsonify({
            "error": f"Your request was saved, but the email could not be sent. {error}",
            "saved": True,
        }), 503

    @app.after_request
    def add_cors_headers(response: Any) -> Any:
        origin = request.headers.get("Origin")
        if origin in app.config["CORS_ORIGINS"]:
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Vary"] = "Origin"
            response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
            response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        return response

    @app.errorhandler(ConfigurationError)
    def configuration_error(error: ConfigurationError) -> tuple[Any, int]:
        return jsonify({"error": str(error)}), 503

    @app.errorhandler(RuntimeError)
    def runtime_error(error: RuntimeError) -> tuple[Any, int]:
        return jsonify({"error": str(error)}), 502

    @app.errorhandler(PermissionError)
    def permission_error(error: PermissionError) -> tuple[Any, int]:
        return jsonify({"error": str(error)}), 401

    @app.get("/api/health")
    def health() -> Any:
        return jsonify({"status": "ok", "service": "adyant-associates-api"})

    @app.get("/api/programs")
    def programs() -> Any:
        data, _ = persistence.read()
        catalog_programs, cohorts = catalog_records(data)
        public_programs = [program for program in catalog_programs if program.get("status", "available") != "hidden"]
        program_titles = {program.get("id"): program.get("title", "") for program in public_programs}
        public_cohorts = [
            {
                **cohort,
                "program_title": program_titles.get(cohort.get("program_id"), ""),
                "seats_available": max(0, int(cohort.get("seats_total", 0)) - int(cohort.get("seats_taken", 0))),
                "status": "closed" if cohort.get("status") == "open" and int(cohort.get("seats_total", 0)) <= int(cohort.get("seats_taken", 0)) else cohort.get("status", "closed"),
            }
            for cohort in cohorts
            if cohort.get("program_id") in program_titles
        ]
        return jsonify({"programs": public_programs, "cohorts": public_cohorts})

    @app.route("/api/admin/programs", methods=["GET", "POST"])
    def manage_programs() -> Any:
        require_admin()
        if request.method == "GET":
            data, _ = persistence.read()
            catalog_programs, _ = catalog_records(data)
            return jsonify({"programs": catalog_programs})
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "Request body must be a JSON object."}), 400
        title = str(payload.get("title", "")).strip()
        if not title:
            return jsonify({"error": "Program title is required."}), 400
        record_id = str(payload.get("id", "")).strip().lower() or re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
        if not record_id or len(record_id) > 100:
            return jsonify({"error": "Program ID must be a short slug."}), 400
        try:
            normalized = normalize_program({**payload, "id": record_id, "title": title})
        except ValueError as error:
            return jsonify({"error": str(error)}), 400
        with persistence_lock:
            data, sha = persistence.read()
            catalog_programs, _ = initialize_catalog(data)
            if any(program.get("id") == record_id for program in catalog_programs):
                return jsonify({"error": "A program with this ID already exists."}), 409
            catalog_programs.append(normalized)
            data["programs"] = catalog_programs
            persistence.write(data, sha)
        return jsonify({"program": normalized}), 201

    @app.route("/api/admin/programs/<program_id>", methods=["PUT", "DELETE"])
    def update_program(program_id: str) -> Any:
        require_admin()
        with persistence_lock:
            data, sha = persistence.read()
            catalog_programs, cohorts = initialize_catalog(data)
            program = next((item for item in catalog_programs if item.get("id") == program_id), None)
            if not program:
                return jsonify({"error": "Program not found."}), 404
            if request.method == "DELETE":
                data["programs"] = [item for item in catalog_programs if item.get("id") != program_id]
                data["cohorts"] = [item for item in cohorts if item.get("program_id") != program_id]
                persistence.write(data, sha)
                return jsonify({"deleted": True})
            payload = request.get_json(silent=True)
            if not isinstance(payload, dict):
                return jsonify({"error": "Request body must be a JSON object."}), 400
            changes = {**program, **payload, "id": program_id}
            try:
                normalized = normalize_program(changes)
            except ValueError as error:
                return jsonify({"error": str(error)}), 400
            data["programs"] = [normalized if item.get("id") == program_id else item for item in catalog_programs]
            persistence.write(data, sha)
        return jsonify({"program": normalized})

    @app.route("/api/admin/cohorts", methods=["GET", "POST"])
    def manage_cohorts() -> Any:
        require_admin()
        if request.method == "GET":
            data, _ = persistence.read()
            _, catalog_cohorts = catalog_records(data)
            return jsonify({"cohorts": catalog_cohorts})
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "Request body must be a JSON object."}), 400
        with persistence_lock:
            data, sha = persistence.read()
            catalog_programs, catalog_cohorts = initialize_catalog(data)
            try:
                normalized = normalize_cohort(payload, catalog_programs)
            except ValueError as error:
                return jsonify({"error": str(error)}), 400
            if any(cohort.get("id") == normalized["id"] for cohort in catalog_cohorts):
                return jsonify({"error": "A cohort with this ID already exists."}), 409
            catalog_cohorts.append(normalized)
            data["cohorts"] = catalog_cohorts
            persistence.write(data, sha)
        return jsonify({"cohort": normalized}), 201

    @app.route("/api/admin/cohorts/<cohort_id>", methods=["PUT", "DELETE"])
    def update_cohort(cohort_id: str) -> Any:
        require_admin()
        with persistence_lock:
            data, sha = persistence.read()
            catalog_programs, catalog_cohorts = initialize_catalog(data)
            cohort = next((item for item in catalog_cohorts if item.get("id") == cohort_id), None)
            if not cohort:
                return jsonify({"error": "Cohort not found."}), 404
            if request.method == "DELETE":
                data["cohorts"] = [item for item in catalog_cohorts if item.get("id") != cohort_id]
                persistence.write(data, sha)
                return jsonify({"deleted": True})
            payload = request.get_json(silent=True)
            if not isinstance(payload, dict):
                return jsonify({"error": "Request body must be a JSON object."}), 400
            try:
                normalized = normalize_cohort({**cohort, **payload, "id": cohort_id}, catalog_programs)
            except ValueError as error:
                return jsonify({"error": str(error)}), 400
            data["cohorts"] = [normalized if item.get("id") == cohort_id else item for item in catalog_cohorts]
            persistence.write(data, sha)
        return jsonify({"cohort": normalized})

    @app.route("/api/admin/bookings", methods=["GET"])
    def admin_bookings() -> Any:
        require_admin()
        data, _ = persistence.read()
        return jsonify({"bookings": data["bookings"]})

    @app.route("/api/admin/bookings/<booking_id>", methods=["PUT", "DELETE"])
    def update_booking(booking_id: str) -> Any:
        require_admin()
        with persistence_lock:
            data, sha = persistence.read()
            booking = next((item for item in data["bookings"] if item.get("id") == booking_id), None)
            if not booking:
                return jsonify({"error": "Booking not found."}), 404
            if request.method == "DELETE":
                data["bookings"] = [item for item in data["bookings"] if item.get("id") != booking_id]
                persistence.write(data, sha)
                return jsonify({"deleted": True})
            payload = request.get_json(silent=True)
            if not isinstance(payload, dict):
                return jsonify({"error": "Request body must be a JSON object."}), 400
            status = str(payload.get("status", booking.get("status", ""))).strip().lower()
            allowed_statuses = {"pending_payment", "paid", "confirmed", "active", "cancelled", "completed", "rejected"}
            if status not in allowed_statuses:
                return jsonify({"error": "Booking status is not valid."}), 400
            for key in ("name", "email", "preferred_time"):
                if key in payload:
                    booking[key] = str(payload[key]).strip()
            booking["status"] = status
            persistence.write(data, sha)
        return jsonify({"booking": booking})

    @app.post("/api/assessments")
    def create_assessment() -> Any:
        payload = require_json({"role", "stack", "goal"})
        record = save_record("assessments", payload)
        return jsonify({"assessment": record}), 201

    @app.post("/api/auth/login")
    def login() -> Any:
        payload = require_json({"email"})
        if not isinstance(payload["email"], str):
            return jsonify({"error": "Enter a valid email address."}), 400
        email = payload["email"].strip().lower()
        developer_email = env.get("DEVELOPER_ACCESS_EMAIL", "").strip().lower()
        allowlisted_email = email in MEMBER_ACCESS_ALLOWLIST
        with persistence_lock:
            data, sha = persistence.read()
            member_record = next((user for user in data["users"] if is_active_member_record(user, email)), None)
            is_member = member_record is not None or any(
                booking.get("email", "").strip().lower() == email
                and booking.get("status", "").lower() in {"paid", "confirmed", "active"}
                for booking in data["bookings"]
            )
            now = datetime.now(DISPLAY_TIME_ZONE)
            now_date = now.strftime("%d %b %Y")
            now_time = now.strftime("%I:%M %p")
            prior_logins = sum(
                1 for entry in data["member_logins"]
                if entry.get("email", "").strip().lower() == email
            )

            def record_login(access_type: str, status: str, name: str = "") -> None:
                data["member_logins"].append({
                    "id": secrets.token_urlsafe(12),
                    "created_date": now_date,
                    "created_time": now_time,
                    "email": email,
                    "name": name,
                    "access_type": access_type,
                    "status": status,
                    "login_count": prior_logins + 1,
                })
                if status == "success" and member_record is not None:
                    member_record["last_login_date"] = now_date
                    member_record["last_login_time"] = now_time
                    member_record["login_count"] = int(member_record.get("login_count", 0)) + 1
                persistence.write(data, sha)

            if not is_member:
                if allowlisted_email or (developer_email and email == developer_email):
                    access_type = "allowlisted_member" if allowlisted_email else "developer"
                    record_login(access_type, "success")
                    return jsonify({
                        "member": True,
                        "allowlisted_access": allowlisted_email,
                        "developer_access": not allowlisted_email,
                        "token": issue_token(email),
                        "name": "",
                        "message": "Member access confirmed.",
                    }), 200
                record_login("non_member", "not_member")
                return jsonify({"member": False, "message": "We couldn't find an active membership for this email. Browse as a student or contact support if you believe this is a mistake."}), 403
            if member_record and member_record.get("password_hash"):
                password = payload.get("password", "")
                if not isinstance(password, str) or not password_matches(
                    password, member_record.get("password_salt", ""), member_record["password_hash"]
                ):
                    record_login("member", "invalid_password", member_record.get("name", ""))
                    return jsonify({"error": "The email or password is incorrect."}), 401
            member_name = member_record.get("name", "") if member_record else ""
            record_login("member", "success", member_name)
        return jsonify({
            "member": True,
            "token": issue_token(email),
            "name": member_name,
            "message": "An active membership was found for this email.",
        }), 200

    @app.route("/api/auth/profile", methods=["GET", "POST"])
    def student_profile() -> Any:
        email = require_student()
        if request.method == "GET":
            data, _ = persistence.read()
            member = next(
                (user for user in data["users"] if is_active_member_record(user, email)),
                None,
            )
            if not member:
                if email in MEMBER_ACCESS_ALLOWLIST:
                    return jsonify({"email": email, "name": "", "has_password": False})
                return jsonify({"error": "An active member profile was not found."}), 404
            return jsonify({"email": email, "name": member.get("name", ""), "has_password": bool(member.get("password_hash"))})

        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "Request body must be a JSON object."}), 400
        name = str(payload.get("name", "")).strip()
        new_password = payload.get("new_password", "")
        current_password = payload.get("current_password", "")
        if len(name) > 120:
            return jsonify({"error": "Name must be 120 characters or fewer."}), 400
        if new_password and (not isinstance(new_password, str) or len(new_password) < 8):
            return jsonify({"error": "New password must be at least 8 characters."}), 400
        with persistence_lock:
            data, sha = persistence.read()
            member = next(
                (user for user in data["users"] if is_active_member_record(user, email)),
                None,
            )
            if not member:
                if email not in MEMBER_ACCESS_ALLOWLIST:
                    return jsonify({"error": "An active member profile was not found."}), 404
                member = {"id": secrets.token_urlsafe(12), "email": email, "is_member": True}
                data["users"].append(member)
            if new_password:
                if member.get("password_hash") and not password_matches(
                    current_password if isinstance(current_password, str) else "",
                    member.get("password_salt", ""),
                    member["password_hash"],
                ):
                    return jsonify({"error": "Current password is incorrect."}), 401
                salt = secrets.token_hex(16)
                member["password_salt"] = salt
                member["password_hash"] = hash_password(new_password, salt)
            member["name"] = name
            persistence.write(data, sha)
        return jsonify({"email": email, "name": name, "has_password": bool(member.get("password_hash")), "message": "Profile updated."})

    @app.get("/api/student/dashboard")
    def student_dashboard() -> Any:
        email = require_student()
        data, _ = persistence.read()
        programs, _ = catalog_records(data)
        programs_by_id = {program["id"]: program for program in programs}
        user_record = next(
            (user for user in data["users"] if user.get("email", "").strip().lower() == email),
            None,
        )
        student_bookings = [
            item for item in reversed(data["bookings"])
            if item.get("email", "").strip().lower() == email
        ]
        student_payments = [
            item for item in reversed(data["payments"])
            if item.get("email", "").strip().lower() == email
        ]
        enrolled_programs: list[dict[str, Any]] = []
        seen_program_ids: set[str] = set()
        for item in student_bookings:
            if str(item.get("status", "")).lower() not in {"paid", "confirmed", "active"}:
                continue
            plan_id = str(item.get("plan_id") or "ready-mock-preparation").strip()
            if plan_id in seen_program_ids:
                continue
            seen_program_ids.add(plan_id)
            catalog_program = programs_by_id.get(plan_id, {
                "id": plan_id,
                "title": plan_id.replace("-", " ").title(),
                "type": "Enrolled Program",
                "format": "Active access",
                "description": "Your enrolled Adyant Associates program.",
                "status": "available",
            })
            enrolled_programs.append({
                **catalog_program,
                "enrollment_status": item.get("status", "paid"),
                "booking_id": item.get("id", ""),
                "paid_date": item.get("paid_date") or item.get("created_date", ""),
                "paid_time": item.get("paid_time") or item.get("created_time", ""),
                "preferred_time": item.get("preferred_time", ""),
                "amount_inr": item.get("amount_inr", 0),
                "razorpay_payment_id": item.get("razorpay_payment_id", ""),
            })
        return jsonify({
            "email": email,
            "name": user_record.get("name", "") if user_record else "",
            "enrolled_programs": enrolled_programs,
            "bookings": student_bookings,
            "payments": student_payments,
        })

    @app.post("/api/student-leads")
    def student_lead() -> Any:
        payload = require_json({"email"})
        email = payload["email"].strip().lower()
        if "@" not in email:
            return jsonify({"error": "Enter a valid email address."}), 400
        interest = str(payload.get("interest", "")).strip()
        current_status = str(payload.get("current_status", "")).strip()
        current_status_details = str(payload.get("current_status_details", "")).strip()
        with persistence_lock:
            data, sha = persistence.read()
            now = datetime.now(DISPLAY_TIME_ZONE)
            now_date = now.strftime("%d %b %Y")
            now_time = now.strftime("%I:%M %p")
            existing = next(
                (item for item in data["student_leads"] if item.get("email", "").strip().lower() == email),
                None,
            )
            if existing is not None:
                existing["visit_count"] = int(existing.get("visit_count", 1)) + 1
                existing["last_visited_date"] = now_date
                existing["last_visited_time"] = now_time
                if interest:
                    existing["interest"] = interest
                if current_status:
                    existing["current_status"] = current_status
                if current_status_details:
                    existing["current_status_details"] = current_status_details
                record = existing
            else:
                record = {
                    "id": secrets.token_urlsafe(12),
                    "created_date": now_date,
                    "created_time": now_time,
                    "last_visited_date": now_date,
                    "last_visited_time": now_time,
                    "visit_count": 1,
                    "email": email,
                    "interest": interest,
                    "current_status": current_status,
                    "current_status_details": current_status_details,
                }
                data["student_leads"].append(record)
            persistence.write(data, sha)
            total_visitors = len(data["student_leads"])
            total_visits = sum(int(item.get("visit_count", 1)) for item in data["student_leads"])
        return jsonify({
            "lead": record,
            "total_visitors": total_visitors,
            "total_visits": total_visits,
        }), 201

    @app.get("/api/admin/visitors")
    def admin_visitors() -> Any:
        require_admin()
        data, _ = persistence.read()
        leads = [
            {
                **lead,
                "visit_count": int(lead.get("visit_count", 1)),
                "last_visited_date": lead.get("last_visited_date") or lead.get("created_date", ""),
                "last_visited_time": lead.get("last_visited_time") or lead.get("created_time", ""),
            }
            for lead in reversed(data["student_leads"])
        ]
        logins = list(reversed(data["member_logins"]))
        return jsonify({
            "student_leads": leads,
            "member_logins": logins,
            "summary": {
                "unique_student_visitors": len(leads),
                "total_student_visits": sum(item["visit_count"] for item in leads),
                "total_logins": len(logins),
                "successful_logins": sum(1 for item in logins if item.get("status") == "success"),
            },
        })

    @app.post("/api/auth/admin-login")
    def admin_login() -> Any:
        payload = require_json({"email", "password"})
        if not isinstance(payload["email"], str) or not isinstance(payload["password"], str):
            return jsonify({"error": "Email and password must be text values."}), 400
        admin_password = env.get("ADMIN_PASSWORD", "")
        if not admin_password:
            raise ConfigurationError("Set ADMIN_PASSWORD to enable admin login.")
        password_matches = hmac.compare_digest(payload["password"], admin_password)
        if not password_matches:
            return jsonify({"error": "Invalid admin password."}), 401
        token = issue_token("admin")
        save_record("admins", {
            "email": payload["email"].strip().lower(),
            "event": "login_success",
        })
        return jsonify({"token": token}), 200

    @app.get("/api/videos")
    def videos() -> Any:
        data, _ = persistence.read()
        return jsonify({"videos": [{key: value for key, value in video.items() if key != "description"} for video in data["videos"]]})

    @app.route("/api/admin/videos", methods=["GET", "POST"])
    def manage_videos() -> Any:
        require_admin()
        if request.method == "GET":
            data, _ = persistence.read()
            return jsonify({"videos": [{key: value for key, value in video.items() if key != "description"} for video in data["videos"]]})

        payload = require_json({"title", "url"})
        url = payload["url"].strip()
        parsed_url = urlparse(url)
        if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
            return jsonify({"error": "Video URL must start with http:// or https://."}), 400
        record = save_record("videos", {
            "title": payload["title"].strip(),
            "url": url,
        })
        return jsonify({"video": record}), 201

    @app.route("/api/admin/videos/<video_id>", methods=["PUT", "DELETE"])
    def update_video(video_id: str) -> Any:
        require_admin()
        with persistence_lock:
            data, sha = persistence.read()
            video = next((item for item in data["videos"] if item.get("id") == video_id), None)
            if not video:
                return jsonify({"error": "Video not found."}), 404
            if request.method == "DELETE":
                data["videos"] = [item for item in data["videos"] if item.get("id") != video_id]
                persistence.write(data, sha)
                return jsonify({"deleted": True})
            payload = request.get_json(silent=True)
            if not isinstance(payload, dict):
                return jsonify({"error": "Request body must be a JSON object."}), 400
            title = str(payload.get("title", video.get("title", ""))).strip()
            url = str(payload.get("url", video.get("url", ""))).strip()
            parsed_url = urlparse(url)
            if not title:
                return jsonify({"error": "Video title is required."}), 400
            if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
                return jsonify({"error": "Video URL must start with http:// or https://."}), 400
            video.update({
                "title": title[:120],
                "url": url,
            })
            video.pop("description", None)
            persistence.write(data, sha)
        return jsonify({"video": video})

    @app.post("/api/auth/reset")
    def reset() -> Any:
        payload = require_json({"email"})
        record = save_record("reset_requests", {"email": payload["email"].lower()})
        return jsonify({"request": record, "message": "If the email matches a purchase, instructions will be sent shortly."}), 202

    @app.post("/api/mock-interview-requests")
    def mock_interview_request() -> Any:
        payload = require_json({"name", "email"})
        email = payload["email"].strip()
        record = save_record("mock_interview_requests", {
            "name": payload["name"].strip(),
            "email": email,
            "message": str(payload.get("message", "Please send me a Google Meet link for the mock interview.")).strip(),
        })
        body = (
            "A new mock interview request was submitted.\n\n"
            f"Name: {record['name']}\nEmail: {email}\n"
            f"Message: {record['message']}\n\nPlease reply with available times and the Google Meet link."
        )
        try:
            send_support_email("Mock interview / Google Meet link request", body, email)
        except (ConfigurationError, RuntimeError, ValueError) as error:
            return email_failure(error)
        return jsonify({"request": record, "email_sent": True}), 201

    @app.post("/api/support")
    def support() -> Any:
        payload = require_json({"question"})
        reply_to = str(payload.get("email", "")).strip()
        if reply_to and any(char in reply_to for char in "\r\n"):
            return jsonify({"error": "Reply email address is invalid."}), 400
        record = save_record("support_requests", {
            "question": payload["question"].strip(),
            "email": reply_to,
        })
        try:
            send_support_email("New website support request", payload["question"].strip(), reply_to or None)
        except (ConfigurationError, RuntimeError, ValueError) as error:
            return email_failure(error)
        return jsonify({"request": record, "email_sent": True}), 201

    @app.post("/api/bookings/validate-promo")
    def validate_booking_promo() -> Any:
        payload = require_json({"code"})
        code = payload["code"].strip().upper()
        discount_percent = BOOKING_PROMO_CODES.get(code)
        if discount_percent is None:
            return jsonify({"valid": False, "error": "That booking code is not valid."}), 400
        return jsonify({"valid": True, "code": code, "discount_percent": discount_percent})

    @app.post("/api/bookings")
    def booking() -> Any:
        payload = require_json({"email", "payment_method"})
        if payload["payment_method"] not in {"upi", "card", "bank", "po"}:
            return jsonify({"error": "payment_method must be one of upi, card, bank, or po"}), 400
        email = payload["email"].strip().lower()
        name = str(payload.get("name", "")).strip()
        preferred_time = str(payload.get("preferred_time", "")).strip()
        promo_code = str(payload.get("promo_code", "")).strip().upper()
        if len(name) > 120:
            return jsonify({"error": "Name must be 120 characters or fewer."}), 400
        discount_percent = BOOKING_PROMO_CODES.get(promo_code, 0) if promo_code else 0
        if promo_code and not discount_percent:
            return jsonify({"error": "That booking code is not valid."}), 400
        record = save_record("bookings", {
            "name": name,
            "email": email,
            "preferred_time": preferred_time,
            "payment_method": payload["payment_method"],
            "promo_code": promo_code,
            "discount_percent": discount_percent,
            "status": "pending_payment",
        })
        body = (
            "A mock interview booking was created and is awaiting payment.\n\n"
            f"Booking ID: {record['id']}\nName: {name or 'Not provided'}\nEmail: {email}\n"
            f"Preferred date/time: {preferred_time or 'Not provided'}\n"
            f"Payment method: {record['payment_method']}\n"
            f"Booking code: {promo_code or 'None'} ({discount_percent}% discount)\n"
            "Status: Pending payment"
        )
        email_sent = True
        notification_error = ""
        try:
            send_support_email("Mock interview booking created", body, email)
        except (ConfigurationError, RuntimeError, ValueError) as error:
            email_sent = False
            notification_error = str(error)
        response = {"booking": record, "email_sent": email_sent}
        if notification_error:
            response["notification_message"] = "Booking saved, but the team email could not be sent."
            response["notification_error"] = notification_error
        return jsonify(response), 201

    @app.get("/api/payments/config")
    def payments_config() -> Any:
        key_id, _ = razorpay_credentials(env)
        plans = payment_plans(env)
        return jsonify({
            "configured": bool(key_id),
            "key_id": key_id,
            "currency": env.get("RAZORPAY_CURRENCY", "INR").strip().upper() or "INR",
            "plans": plans,
        })

    @app.post("/api/payments/razorpay/create-order")
    def razorpay_create_order() -> Any:
        key_id, key_secret = razorpay_credentials(env)
        if not key_id or not key_secret:
            raise ConfigurationError(
                "Razorpay API keys are not configured yet. Add RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET to backend/.env."
            )
        payload = require_json({"email", "name"})
        email = payload["email"].strip().lower()
        name = payload["name"].strip()
        if "@" not in email:
            return jsonify({"error": "Enter a valid email address."}), 400
        if len(name) > 120:
            return jsonify({"error": "Name must be 120 characters or fewer."}), 400
        plan_id = str(payload.get("plan_id", "ready-mock-preparation")).strip()
        plans = payment_plans(env)
        plan = next((item for item in plans if item["id"] == plan_id), None)
        if plan is None:
            return jsonify({"error": "Selected program plan is not valid."}), 400
        preferred_time = str(payload.get("preferred_time", "")).strip()
        if plan.get("requires_preferred_time") and not preferred_time:
            return jsonify({"error": "Choose your preferred date and time for the mock interview."}), 400
        payment_method = str(payload.get("payment_method", "upi")).strip().lower()
        if payment_method not in {"upi", "card", "bank", "po"}:
            return jsonify({"error": "payment_method must be one of upi, card, bank, or po"}), 400
        promo_code = str(payload.get("promo_code", "")).strip().upper()
        discount_percent = BOOKING_PROMO_CODES.get(promo_code, 0) if promo_code else 0
        if promo_code and not discount_percent:
            return jsonify({"error": "That booking code is not valid."}), 400

        base_amount_inr = int(plan["amount_inr"])
        final_amount_inr = round(base_amount_inr * (100 - discount_percent) / 100)
        amount_paise = max(100, final_amount_inr * 100)
        currency = plan["currency"]
        receipt = f"adyant_{secrets.token_hex(8)}"

        order = order_creator(
            key_id,
            key_secret,
            amount_paise,
            currency,
            receipt,
            {
                "plan_id": plan["id"],
                "plan_title": plan["title"],
                "email": email,
                "name": name,
                "promo_code": promo_code,
            },
        )
        order_id = str(order.get("id", "")).strip()
        if not order_id:
            raise RuntimeError("Razorpay did not return an order ID.")

        record = save_record("bookings", {
            "name": name,
            "email": email,
            "plan_id": plan["id"],
            "amount_inr": final_amount_inr,
            "currency": currency,
            "preferred_time": preferred_time,
            "payment_method": payment_method,
            "promo_code": promo_code,
            "discount_percent": discount_percent,
            "razorpay_order_id": order_id,
            "razorpay_payment_id": "",
            "status": "pending_payment",
        })
        return jsonify({
            "key_id": key_id,
            "order": {
                "id": order_id,
                "amount": amount_paise,
                "amount_inr": final_amount_inr,
                "currency": currency,
                "receipt": receipt,
            },
            "plan": plan,
            "booking": record,
        }), 201

    def mark_booking_paid(
        booking_id: str,
        order_id: str,
        payment_id: str,
        source: str,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        with persistence_lock:
            data, sha = persistence.read()
            booking_record = next(
                (
                    item for item in data["bookings"]
                    if (booking_id and item.get("id") == booking_id)
                    or (order_id and item.get("razorpay_order_id") == order_id)
                ),
                None,
            )
            if booking_record is None:
                return None, None
            now = datetime.now(DISPLAY_TIME_ZONE)
            now_date = now.strftime("%d %b %Y")
            now_time = now.strftime("%I:%M %p")
            booking_record["status"] = "paid"
            booking_record["razorpay_order_id"] = order_id or booking_record.get("razorpay_order_id", "")
            booking_record["razorpay_payment_id"] = payment_id
            booking_record["paid_date"] = now_date
            booking_record["paid_time"] = now_time

            existing_payment = next(
                (item for item in data["payments"] if item.get("razorpay_payment_id") == payment_id),
                None,
            )
            if existing_payment is None:
                payment_record = {
                    "id": secrets.token_urlsafe(12),
                    "created_date": now_date,
                    "created_time": now_time,
                    "booking_id": booking_record.get("id", ""),
                    "email": booking_record.get("email", ""),
                    "name": booking_record.get("name", ""),
                    "plan_id": booking_record.get("plan_id", "ready-mock-preparation"),
                    "amount_inr": booking_record.get("amount_inr", 0),
                    "currency": booking_record.get("currency", "INR"),
                    "razorpay_order_id": booking_record.get("razorpay_order_id", ""),
                    "razorpay_payment_id": payment_id,
                    "status": "paid",
                    "source": source,
                }
                data["payments"].append(payment_record)
            else:
                payment_record = existing_payment

            learner_email = booking_record.get("email", "").strip().lower()
            if learner_email:
                existing_user = next(
                    (user for user in data["users"] if user.get("email", "").strip().lower() == learner_email),
                    None,
                )
                if existing_user is not None:
                    existing_user["is_member"] = True
                    if booking_record.get("name") and not existing_user.get("name"):
                        existing_user["name"] = booking_record["name"]
                else:
                    data["users"].append({
                        "id": secrets.token_urlsafe(12),
                        "created_date": now_date,
                        "created_time": now_time,
                        "name": booking_record.get("name", ""),
                        "username": learner_email.split("@")[0],
                        "email": learner_email,
                        "is_member": True,
                    })
            persistence.write(data, sha)
        return booking_record, payment_record

    @app.post("/api/payments/razorpay/verify")
    def razorpay_verify_payment() -> Any:
        _, key_secret = razorpay_credentials(env)
        if not key_secret:
            raise ConfigurationError(
                "Razorpay API keys are not configured yet. Add RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET to backend/.env."
            )
        payload = require_json({"razorpay_order_id", "razorpay_payment_id", "razorpay_signature"})
        order_id = str(payload["razorpay_order_id"]).strip()
        payment_id = str(payload["razorpay_payment_id"]).strip()
        signature = str(payload["razorpay_signature"]).strip()
        booking_id = str(payload.get("booking_id", "")).strip()

        if not verify_razorpay_payment_signature(order_id, payment_id, signature, key_secret):
            return jsonify({"verified": False, "error": "Payment signature verification failed."}), 400

        booking_record, payment_record = mark_booking_paid(booking_id, order_id, payment_id, "checkout_verify")
        if booking_record is None:
            return jsonify({"verified": False, "error": "Matching booking order was not found."}), 404

        body = (
            "A Razorpay payment has been verified and confirmed.\n\n"
            f"Booking ID: {booking_record['id']}\n"
            f"Plan: {booking_record.get('plan_id', 'ready-mock-preparation')}\n"
            f"Name: {booking_record.get('name', 'Not provided')}\n"
            f"Email: {booking_record.get('email', '')}\n"
            f"Amount: {booking_record.get('currency', 'INR')} {booking_record.get('amount_inr', 0)}\n"
            f"Razorpay Order ID: {order_id}\n"
            f"Razorpay Payment ID: {payment_id}\n"
            "Status: Paid (Member access activated)"
        )
        try:
            send_support_email("Razorpay payment confirmed", body, booking_record.get("email") or None)
        except (ConfigurationError, RuntimeError, ValueError):
            pass

        return jsonify({
            "verified": True,
            "booking": booking_record,
            "payment": payment_record,
            "message": "Payment verified and member access activated.",
        }), 200

    @app.post("/api/payments/razorpay/webhook")
    def razorpay_webhook() -> Any:
        webhook_secret = env.get("RAZORPAY_WEBHOOK_SECRET", "").strip()
        if is_placeholder_secret(webhook_secret):
            raise ConfigurationError("Set RAZORPAY_WEBHOOK_SECRET before enabling Razorpay webhooks.")
        raw_body = request.get_data()
        signature = request.headers.get("X-Razorpay-Signature", "").strip()
        if not verify_razorpay_webhook_signature(raw_body, signature, webhook_secret):
            return jsonify({"error": "Invalid Razorpay webhook signature."}), 400
        event_payload = json.loads(raw_body.decode("utf-8") or "{}")
        event_name = str(event_payload.get("event", "")).strip()
        if event_name in {"payment.captured", "order.paid"}:
            payment_entity = (
                event_payload.get("payload", {})
                .get("payment", {})
                .get("entity", {})
            )
            order_id = str(payment_entity.get("order_id", "")).strip()
            payment_id = str(payment_entity.get("id", "")).strip()
            if order_id and payment_id:
                mark_booking_paid("", order_id, payment_id, f"webhook:{event_name}")
        return jsonify({"received": True, "event": event_name}), 200

    def save_record(collection: str, payload: dict[str, Any]) -> dict[str, Any]:
        with persistence_lock:
            data, sha = persistence.read()
            now = datetime.now(DISPLAY_TIME_ZONE)
            record = {
                "id": secrets.token_urlsafe(12),
                "created_date": now.strftime("%d %b %Y"),
                "created_time": now.strftime("%I:%M %p"),
                **payload,
            }
            data[collection].append(record)
            persistence.write(data, sha)
            if collection == "admins" and type(persistence).write is GitHubStore.write:
                persistence.write_admin_exports(data["admins"])
        return record

    def require_json(required_fields: set[str]) -> dict[str, Any]:
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return_error = {"error": "Request body must be a JSON object"}
            raise ValueError(return_error["error"])
        missing = sorted(field for field in required_fields if not str(payload.get(field, "")).strip())
        if missing:
            raise ValueError(f"Missing required fields: {', '.join(missing)}")
        return payload

    @app.errorhandler(ValueError)
    def validation_error(error: ValueError) -> tuple[Any, int]:
        return jsonify({"error": str(error)}), 400

    def issue_token(user_id: str) -> str:
        if not app.config["SECRET_KEY"]:
            raise ConfigurationError("Set SECRET_KEY before using authentication endpoints.")
        timestamp = str(int(datetime.now(UTC).timestamp()))
        message = f"{user_id}.{timestamp}".encode()
        signature = hmac.new(app.config["SECRET_KEY"].encode(), message, hashlib.sha256).hexdigest()
        return base64.urlsafe_b64encode(f"{user_id}.{timestamp}.{signature}".encode()).decode()

    def require_admin() -> None:
        authorization = request.headers.get("Authorization", "")
        token = authorization.removeprefix("Bearer ").strip()
        try:
            decoded = base64.urlsafe_b64decode(token.encode()).decode()
            user_id, timestamp, supplied_signature = decoded.rsplit(".", 2)
            message = f"{user_id}.{timestamp}".encode()
            expected_signature = hmac.new(
                app.config["SECRET_KEY"].encode(), message, hashlib.sha256
            ).hexdigest()
            token_age = datetime.now(UTC).timestamp() - int(timestamp)
            valid = (
                user_id == "admin"
                and token_age >= 0
                and token_age <= 12 * 60 * 60
                and hmac.compare_digest(supplied_signature, expected_signature)
            )
        except (ValueError, UnicodeDecodeError, binascii.Error):
            valid = False
        if not valid:
            return_error = {"error": "Admin session is missing or expired. Please sign in again."}
            raise PermissionError(return_error["error"])

    def require_student() -> str:
        authorization = request.headers.get("Authorization", "")
        token = authorization.removeprefix("Bearer ").strip()
        try:
            decoded = base64.urlsafe_b64decode(token.encode()).decode()
            email, timestamp, supplied_signature = decoded.rsplit(".", 2)
            message = f"{email}.{timestamp}".encode()
            expected_signature = hmac.new(
                app.config["SECRET_KEY"].encode(), message, hashlib.sha256
            ).hexdigest()
            token_age = datetime.now(UTC).timestamp() - int(timestamp)
            valid = (
                "@" in email
                and token_age >= 0
                and token_age <= 12 * 60 * 60
                and hmac.compare_digest(supplied_signature, expected_signature)
            )
        except (ValueError, UnicodeDecodeError, binascii.Error):
            valid = False
            email = ""
        if not valid:
            raise PermissionError("Member session is missing or expired. Please sign in again.")
        return email

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", "5000")), debug=False)
