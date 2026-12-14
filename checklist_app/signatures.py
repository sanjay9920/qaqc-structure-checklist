import base64
import binascii
import re
from datetime import datetime, timezone


SIGNATURE_ROLES = (
    ("execution", "Execution Engineer"),
    ("quality", "Quality / QA-QC Engineer"),
    ("client", "Client Representative"),
)
SIGNATURE_ROLE_KEYS = {key for key, _label in SIGNATURE_ROLES}
MAX_SIGNATURE_BYTES = 350_000


def save_checklist_signature(db, collection_name, record_id, role, payload, user):
    role = str(role or "").strip().lower()
    if role not in SIGNATURE_ROLE_KEYS:
        raise ValueError("Select a valid signature role.")

    signer_name = re.sub(r"\s+", " ", str(payload.get("signer_name") or "").strip())
    if not signer_name:
        raise ValueError("Enter the signer's name.")
    if len(signer_name) > 120:
        raise ValueError("Name must be 120 characters or less.")

    data_url = str(payload.get("signature") or "")
    prefix = "data:image/png;base64,"
    if not data_url.startswith(prefix):
        raise ValueError("Draw the signature before saving.")
    encoded = data_url[len(prefix):]
    max_encoded_length = ((MAX_SIGNATURE_BYTES + 2) // 3) * 4
    if len(encoded) > max_encoded_length:
        raise ValueError("Signature image is too large. Please clear and sign again.")
    try:
        image_bytes = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("Signature image is invalid.") from None
    if not image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("Signature must be a PNG image.")
    if len(image_bytes) > MAX_SIGNATURE_BYTES:
        raise ValueError("Signature image is too large. Please clear and sign again.")

    ref = db.collection(collection_name).document(record_id)
    snapshot = ref.get()
    if not snapshot.exists:
        return None
    data = snapshot.to_dict() or {}
    user_email = user.get("email", "") if isinstance(user, dict) else getattr(user, "email", "")
    signature = {
        "signer_name": signer_name,
        "image": base64.b64encode(image_bytes).decode("ascii"),
        "signed_by": str(user_email or "")[:254],
        "signed_at": datetime.now(timezone.utc).isoformat(),
    }
    ref.update({f"signatures.{role}": signature})
    return signature
