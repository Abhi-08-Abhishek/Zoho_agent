# routes/email_routes.py
"""
Email action routes - Send, Edit, Dismiss
Handles file uploads for attachments
"""

import os
import uuid
from flask import Blueprint, request, jsonify, redirect, url_for
from werkzeug.utils import secure_filename
from agents.email_agent import get_agent, get_email_from_queue, update_draft, remove_from_queue
import logging

logger = logging.getLogger(__name__)
email_bp = Blueprint("email", __name__)

UPLOAD_FOLDER = "uploads"
ALLOWED_EXTENSIONS = {"txt", "pdf", "png", "jpg", "jpeg", "gif", "doc", "docx"}


def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


@email_bp.route("/api/send/<email_id>", methods=["POST"])
def send_email(email_id):
    """
    Send approved draft reply.
    Handles optional file attachments.
    
    POST body (multipart/form-data):
        draft_text: str
        files[]: optional file attachments
    """
    try:
        draft_text = request.form.get("draft_text", "").strip()

        if not draft_text:
            return jsonify({"success": False, "error": "Draft text is required"}), 400

        # Handle file uploads
        uploaded_files = []
        if "files[]" in request.files:
            files = request.files.getlist("files[]")
            os.makedirs(UPLOAD_FOLDER, exist_ok=True)

            for file in files:
                if file and file.filename and allowed_file(file.filename):
                    filename = secure_filename(file.filename)
                    unique_name = f"{uuid.uuid4()}_{filename}"
                    filepath = os.path.join(UPLOAD_FOLDER, unique_name)
                    file.save(filepath)
                    uploaded_files.append(filepath)

        # Send via agent
        agent = get_agent()
        result = agent.send_reply(
            email_id=email_id,
            draft_text=draft_text,
            attachments=uploaded_files
        )

        # Clean up uploaded files
        for f in uploaded_files:
            if os.path.exists(f):
                os.remove(f)

        if result["success"]:
            return jsonify({
                "success": True,
                "message": "Email sent successfully",
                "redirect": url_for("dashboard.index")
            })
        else:
            return jsonify({"success": False, "error": result["error"]}), 500

    except Exception as e:
        logger.error(f"Send error: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@email_bp.route("/api/update-draft/<email_id>", methods=["POST"])
def update_draft_route(email_id):
    """
    Update draft text (auto-save from editor).
    
    POST JSON: { "draft_text": "..." }
    """
    try:
        data = request.get_json()
        draft_text = data.get("draft_text", "").strip()

        if not draft_text:
            return jsonify({"success": False, "error": "Draft text required"}), 400

        update_draft(email_id, draft_text)
        return jsonify({"success": True, "message": "Draft saved"})

    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@email_bp.route("/api/dismiss/<email_id>", methods=["POST"])
def dismiss_email(email_id):
    """Dismiss/skip an email from the queue"""
    try:
        email = get_email_from_queue(email_id)
        if email:
            email["status"] = "dismissed"
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@email_bp.route("/api/refresh", methods=["POST"])
def api_refresh():
    """API endpoint to trigger email fetch"""
    try:
        agent = get_agent()
        new_emails = agent.run()
        return jsonify({
            "success": True,
            "new_count": len(new_emails),
            "emails": [{"id": e["id"], "subject": e["subject"]} for e in new_emails]
        })
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500