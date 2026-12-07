# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# License: MIT. See LICENSE

"""Signed server-side calls from the ERP to the TVS AWS API (tvs-cloud-services).

The AWS routes the desk used to call straight from the browser accept only requests signed like
a Frappe webhook: X-Frappe-Webhook-Signature = base64(HMAC-SHA256(secret, body)). The secret is
the one already stored on the signed Webhooks that point at the same AWS API, so no second copy
is kept. Callers run with the user's session and check permissions before anything is sent.
"""

import base64
import hashlib
import hmac
import json
from urllib.parse import urlsplit

import frappe
import requests
from frappe import _

SIGNATURE_HEADER = "X-Frappe-Webhook-Signature"
REQUEST_TIMEOUT_SECONDS = 60
TRANSLATE_ROUTE = "/project/translate-field"


def sign_body(secret: str, body: bytes) -> str:
	"""Same signature Frappe sends on webhooks: base64(HMAC-SHA256(secret, body))."""
	return base64.b64encode(hmac.new(secret.encode("utf8"), body, hashlib.sha256).digest()).decode()


def get_aws_url() -> str:
	aws_url = (frappe.db.get_single_value("Queue Settings", "aws_url") or "").rstrip("/")
	if not aws_url:
		frappe.throw(_("Queue Settings has no AWS URL."))
	return aws_url


def get_signing_secret(aws_url: str) -> str:
	"""Secret of a signed Webhook that targets the same host as aws_url. Fails closed."""
	host = urlsplit(aws_url).netloc.lower()
	webhooks = frappe.get_all(
		"Webhook", filters={"enable_security": 1}, fields=["name", "request_url"], order_by="name asc"
	)
	for webhook in webhooks:
		if urlsplit(webhook.request_url or "").netloc.lower() != host:
			continue
		secret = frappe.get_doc("Webhook", webhook.name).get_password("webhook_secret", raise_exception=False)
		if secret:
			return secret
	frappe.throw(_("No signed webhook for {0} was found, so the request cannot be signed.").format(host))


def post_signed(route: str, payload: dict) -> requests.Response:
	"""POSTs payload as JSON to the AWS API route, signed. Network errors propagate to the caller."""
	aws_url = get_aws_url()
	body = json.dumps(payload).encode("utf8")
	return requests.post(
		f"{aws_url}{route}",
		data=body,
		headers={"Content-Type": "application/json", SIGNATURE_HEADER: sign_body(get_signing_secret(aws_url), body)},
		timeout=REQUEST_TIMEOUT_SECONDS,
	)


@frappe.whitelist(methods=["POST"])
def translate_field(project_name: str, language: str, content: str, field_name: str):
	"""Translates a text field of a Project. Called by the field translator in the desk."""
	if not frappe.get_meta("Project").has_field(field_name):
		frappe.throw(_("Project has no field {0}.").format(field_name))
	frappe.has_permission("Project", "read", project_name, throw=True)

	response = post_signed(
		TRANSLATE_ROUTE,
		{"project_name": project_name, "language": language, "content": content, "field_name": field_name},
	)
	try:
		data = response.json()
	except ValueError:
		data = {}
	if not response.ok:
		frappe.log_error(
			title="Field translation failed",
			message=f"{project_name}.{field_name}: HTTP {response.status_code} {response.text[:500]}",
		)
		return {"message": data.get("message") or _("Translation failed (HTTP {0}).").format(response.status_code)}
	return data


@frappe.whitelist(methods=["POST"])
def reorder_queue():
	"""Re-packs the workshop queue now. Called by the Kanban when the queue freeze is lifted (CHATBOT-1471)."""
	frappe.has_permission("Queue Settings", "write", throw=True)
	response = post_signed("/queue/reorder", {})
	if not response.ok:
		frappe.log_error(title="Queue reorder failed", message=f"HTTP {response.status_code} {response.text[:500]}")
		frappe.throw(_("The queue could not be reordered (HTTP {0}).").format(response.status_code))
