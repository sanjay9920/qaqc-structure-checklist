import re


CABLE_TEMPLATE_IDS = {
    "cable-laying",
    "string-cable",
    "lt-cable-termination",
    "dc-cable-termination",
    "ht-cable-termination",
    "cable-glanding",
    "6-sqmm-dc-cable",
}

TEST_KEYWORDS = (
    "test",
    "testing",
    "commissioning",
    "pre-commissioning",
    "insulation-resistance",
    "insulation resistance",
    "earth-resistance",
    "voc",
)

PROFILE_FIELDS = {
    "mechanical": [
        {
            "key": "location_reference",
            "label": "Location",
            "placeholder": "Enter site location",
        },
        {"key": "area", "label": "Area", "placeholder": "Enter area"},
        {"key": "pitch", "label": "Pitch", "placeholder": "Enter tracker pitch"},
        {
            "key": "row_ids",
            "label": "Tracker Row IDs",
            "placeholder": "Enter tracker row IDs",
        },
        {
            "key": "civil_mechanical_name",
            "label": "Civil & Mechanical Name",
            "placeholder": "Enter name",
        },
        {
            "key": "civil_mechanical_date",
            "label": "Civil & Mechanical Date",
            "placeholder": "Select date",
            "input_type": "date",
        },
        {
            "key": "civil_mechanical_signature",
            "label": "Civil & Mechanical Signature / Reference",
            "placeholder": "Enter signature or reference",
        },
        {"key": "electrical_name", "label": "Electrical Name", "placeholder": "Enter name"},
        {
            "key": "electrical_date",
            "label": "Electrical Date",
            "placeholder": "Select date",
            "input_type": "date",
        },
        {
            "key": "electrical_signature",
            "label": "Electrical Signature / Reference",
            "placeholder": "Enter signature or reference",
        },
        {"key": "quality_name", "label": "Quality Name", "placeholder": "Enter name"},
        {
            "key": "quality_date",
            "label": "Quality Date",
            "placeholder": "Select date",
            "input_type": "date",
        },
        {
            "key": "quality_signature",
            "label": "Quality Signature / Reference",
            "placeholder": "Enter signature or reference",
        },
        {"key": "site_in_charge_name", "label": "Site In-charge Name", "placeholder": "Enter name"},
        {
            "key": "site_in_charge_date",
            "label": "Site In-charge Date",
            "placeholder": "Select date",
            "input_type": "date",
        },
        {
            "key": "site_in_charge_signature",
            "label": "Site In-charge Signature / Reference",
            "placeholder": "Enter signature or reference",
        },
    ],
    "precommissioning": [
        {
            "key": "site_address",
            "label": "Site Address",
            "placeholder": "Enter site address",
        },
        {
            "key": "comm_box_number",
            "label": "Communication Box No.",
            "placeholder": "Enter communication box number",
        },
        {
            "key": "tracker_count",
            "label": "Trackers - Nos.",
            "placeholder": "Enter tracker quantity",
        },
        {"key": "longitude", "label": "Longitude", "placeholder": "Enter longitude"},
        {"key": "latitude", "label": "Latitude", "placeholder": "Enter latitude"},
        {
            "key": "customer_representative",
            "label": "Customer Representative",
            "placeholder": "Enter customer representative name",
        },
        {
            "key": "customer_signature_reference",
            "label": "Customer Representative Signature / Reference",
            "placeholder": "Enter signature or reference",
        },
        {
            "key": "customer_signature_date",
            "label": "Customer Signature Date",
            "placeholder": "Select date",
            "input_type": "date",
        },
    ],
    "tracker": [
        {
            "key": "mcu_number",
            "label": "MCU No.",
            "placeholder": "e.g. MCU-1",
            "required": True,
        },
        {
            "key": "table_number",
            "label": "Table No.",
            "placeholder": "e.g. TABLE-001",
            "required": True,
        },
        {
            "key": "engineer_name",
            "label": "Execution Engineer",
            "placeholder": "Enter execution engineer name",
        },
        {
            "key": "signature_reference",
            "label": "Verified QA/QC Engineer",
            "placeholder": "Enter verifying QA/QC engineer name",
        },
    ],
    "cable": [
        {
            "key": "from_location",
            "label": "From Equipment / Location",
            "placeholder": "e.g. IDT-1",
            "required": True,
        },
        {
            "key": "to_location",
            "label": "To Equipment / Location",
            "placeholder": "e.g. HT PANEL-1",
            "required": True,
        },
        {
            "key": "run_number",
            "label": "Run / Feeder No.",
            "placeholder": "e.g. RUN-01 or FEEDER-02",
        },
        {
            "key": "route_reference",
            "label": "Route / Drawing Reference",
            "placeholder": "Enter route or drawing reference",
        },
    ],
    "test": [
        {
            "key": "test_reference",
            "label": "Test Reference",
            "placeholder": "e.g. IR-B01-0001",
        },
        {
            "key": "test_date",
            "label": "Test Date",
            "placeholder": "YYYY-MM-DD",
            "input_type": "date",
        },
        {
            "key": "location_reference",
            "label": "Location / Drawing Reference",
            "placeholder": "Enter location or drawing reference",
        },
    ],
    "equipment": [
        {
            "key": "make_model",
            "label": "Make / Model",
            "placeholder": "Enter make or model",
        },
        {
            "key": "rating_capacity",
            "label": "Rating / Capacity",
            "placeholder": "e.g. 5 MVA or 33 kV",
        },
        {
            "key": "location_reference",
            "label": "Location / Drawing Reference",
            "placeholder": "Enter location or drawing reference",
        },
    ],
}

IDENTITY_DETAIL_LIMITS = {
    field["key"]: 160
    for fields in PROFILE_FIELDS.values()
    for field in fields
}

TEMPLATE_CODE_OVERRIDES = {
    "tracker-checklist": "TRK",
    "smb-installation": "SMBI",
    "scada-installation": "SCI",
}


def _profile_type(template):
    template_id = str(template.get("template_id") or "").lower()
    name = str(template.get("name") or "").lower()
    if template_id == "tracker-checklist":
        return "tracker"
    if template_id == "mechanical-checklist":
        return "mechanical"
    if template_id == "pre-commissioning-checklist":
        return "precommissioning"
    if template_id in CABLE_TEMPLATE_IDS:
        return "cable"
    if any(keyword in template_id or keyword in name for keyword in TEST_KEYWORDS):
        return "test"
    return "equipment"


def _template_code(name):
    words = re.findall(r"[A-Z0-9]+", str(name or "").upper())
    code = "".join(word[0] for word in words if word not in {"OF", "AND"})
    if len(code) < 2 and words:
        code = words[0][:4]
    return (code or "WORK")[:6]


def get_identity_profile(template):
    profile_type = _profile_type(template)
    template_id = str(template.get("template_id") or "").lower()
    if profile_type == "tracker":
        primary_label = "Node Controller ID / Tracker No."
        primary_placeholder = "e.g. TRACKER-001 or NC-001"
        specification_label = "Tracker Model / Specification"
        specification_placeholder = "Enter tracker model or specification"
    elif profile_type == "mechanical":
        primary_label = "Tracker ID"
        primary_placeholder = "e.g. TRK-001"
        specification_label = "Tracker Model / Specification"
        specification_placeholder = "Enter tracker model or specification"
    elif profile_type == "precommissioning":
        primary_label = "Tracker ID / Comm. Box No."
        primary_placeholder = "Enter tracker ID or communication box number"
        specification_label = "Tracker Model / Specification"
        specification_placeholder = "Enter tracker model or specification"
    elif profile_type == "cable":
        primary_label = "Cable / Circuit ID"
        primary_placeholder = "e.g. AC-B01-0001"
        specification_label = "Cable Size / Type"
        specification_placeholder = "e.g. 3C x 240 SQMM"
    elif profile_type == "test":
        primary_label = "Equipment / Circuit ID"
        primary_placeholder = "e.g. IDT-1 or FEEDER-01"
        specification_label = "Test Standard / Rating"
        specification_placeholder = "Enter standard, voltage or rating"
    else:
        primary_label = "Equipment / Asset ID"
        primary_placeholder = "e.g. SCB-1 or IDT-1"
        specification_label = "Size / Rating / Specification"
        specification_placeholder = "Enter size, rating or specification"
    return {
        "type": profile_type,
        "code": TEMPLATE_CODE_OVERRIDES.get(
            template_id, _template_code(template.get("name"))
        ),
        "primary_label": primary_label,
        "primary_placeholder": primary_placeholder,
        "specification_label": specification_label,
        "specification_placeholder": specification_placeholder,
        "fields": [dict(field) for field in PROFILE_FIELDS[profile_type]],
    }


def format_work_id(template, project, block_display, record_number):
    profile = get_identity_profile(template)
    project_key = re.sub(r"[^A-Z0-9]+", "-", str(project or "").upper()).strip("-")
    block_key = re.sub(r"[^A-Z0-9]+", "", str(block_display or "").upper()) or "0"
    record_key = re.sub(r"[^A-Z0-9]+", "", str(record_number or "1").upper()) or "1"
    if record_key.isdigit():
        record_key = record_key.zfill(4)
    return f"{project_key or 'PROJECT'}-{profile['code']}-B{block_key}-{record_key}"


def identity_details_text(details, profile):
    details = details or {}
    values = []
    for field in profile.get("fields", []):
        value = str(details.get(field["key"]) or "").strip()
        if value:
            values.append(f"{field['label']}: {value}")
    return " | ".join(values)
