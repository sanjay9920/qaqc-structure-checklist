from datetime import datetime
import base64
from io import BytesIO
import re
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (
    KeepTogether,
    Image,
    LongTable,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)


PAGE_SIZE = landscape(A4)
INK = colors.HexColor("#17243b")
MUTED = colors.HexColor("#64748b")
PALE_BLUE = colors.HexColor("#edf3ff")
GRID = colors.HexColor("#d9e1ee")
STATUS_COLORS = {
    "completed": colors.HexColor("#e8f6ee"),
    "pending": colors.HexColor("#fff5df"),
    "na": colors.HexColor("#edf0f4"),
}


def _text(value):
    value = str(value or "").strip()
    return escape(value).replace("\r\n", "\n").replace("\n", "<br/>") or "-"


def _status(value):
    labels = {
        "completed": "Complete",
        "pending": "Pending",
        "na": "N/A",
    }
    return labels.get(str(value or "pending").lower(), str(value or "Pending").title())


def _measurement(item):
    measurements = item.get("measurements") or {}
    fields = item.get("measurement_fields") or []
    values = []
    for field in fields:
        value = str(measurements.get(field.get("key"), "") or "").strip()
        if value:
            unit = str(field.get("unit") or "").strip()
            values.append(f"{field.get('label') or field.get('key')}: {value} {unit}".strip())
    if not values and item.get("value"):
        values.append(str(item["value"]))
    return "\n".join(values) or "-"


def _record_rows(structures, equipment_records, project_name=""):
    rows = []
    for structure in structures or []:
        rows.append(
            {
                "project": project_name or structure.get("project", ""),
                "block": structure.get("block_display") or structure.get("block", ""),
                "checklist_name": "Structure Checklist",
                "record_id": structure.get("structure_id", ""),
                "identity": f"Structure No.: {structure.get('structure_number', '')}",
                "specification": "",
                "vendor": "",
                "identity_details": [],
                "counts": structure.get("counts") or {},
                "final_remark": structure.get("final_remark", ""),
                "signatures": structure.get("signatures") or {},
                "checklist": structure.get("checklist") or [],
            }
        )
    for record in equipment_records or []:
        profile = record.get("identity_profile") or {}
        details = record.get("identity_details") or {}
        identity_details = [
            f"{field.get('label')}: {details.get(field.get('key'))}"
            for field in profile.get("fields", [])
            if details.get(field.get("key"))
        ]
        rows.append(
            {
                "project": project_name or record.get("project", ""),
                "block": record.get("block_display") or record.get("block", ""),
                "checklist_name": record.get("template_name", "Checklist"),
                "record_id": record.get("work_id") or record.get("equipment_id", ""),
                "identity": record.get("equipment_identification", ""),
                "specification": record.get("specification", ""),
                "vendor": record.get("vendor_name", ""),
                "identity_details": identity_details,
                "counts": record.get("counts") or {},
                "final_remark": record.get("final_remark", ""),
                "signatures": record.get("signatures") or {},
                "checklist": record.get("checklist") or [],
            }
        )
    def block_order(value):
        match = re.search(r"\d+", str(value or ""))
        return (0, int(match.group())) if match else (1, str(value or "").lower())

    rows.sort(
        key=lambda row: (
            str(row["project"]).lower(),
            block_order(row["block"]),
            str(row["checklist_name"]).lower(),
            str(row["record_id"]).lower(),
        )
    )
    return rows


def _styles():
    base = getSampleStyleSheet()
    return {
        "title": ParagraphStyle(
            "ChecklistExportTitle",
            parent=base["Title"],
            fontName="Helvetica-Bold",
            fontSize=16,
            leading=19,
            alignment=TA_LEFT,
            textColor=INK,
            spaceAfter=3,
        ),
        "subtitle": ParagraphStyle(
            "ChecklistExportSubtitle",
            parent=base["Normal"],
            fontName="Helvetica",
            fontSize=8,
            leading=10,
            textColor=MUTED,
            spaceAfter=8,
        ),
        "record": ParagraphStyle(
            "ChecklistRecordTitle",
            parent=base["Heading2"],
            fontName="Helvetica-Bold",
            fontSize=10,
            leading=12,
            textColor=INK,
            spaceBefore=9,
            spaceAfter=4,
            keepWithNext=True,
        ),
        "meta": ParagraphStyle(
            "ChecklistRecordMeta",
            parent=base["Normal"],
            fontName="Helvetica",
            fontSize=7,
            leading=9,
            textColor=INK,
        ),
        "cell": ParagraphStyle(
            "ChecklistCell",
            parent=base["Normal"],
            fontName="Helvetica",
            fontSize=7,
            leading=9,
            textColor=INK,
            wordWrap="CJK",
        ),
        "cell_bold": ParagraphStyle(
            "ChecklistCellBold",
            parent=base["Normal"],
            fontName="Helvetica-Bold",
            fontSize=7,
            leading=9,
            textColor=INK,
            wordWrap="CJK",
        ),
        "header": ParagraphStyle(
            "ChecklistTableHeader",
            parent=base["Normal"],
            fontName="Helvetica-Bold",
            fontSize=7,
            leading=8,
            textColor=colors.white,
            alignment=TA_LEFT,
        ),
        "empty": ParagraphStyle(
            "ChecklistEmpty",
            parent=base["Normal"],
            fontName="Helvetica",
            fontSize=10,
            leading=14,
            alignment=TA_CENTER,
            textColor=MUTED,
        ),
        "signature_label": ParagraphStyle(
            "ChecklistSignatureLabel",
            parent=base["Normal"],
            fontName="Helvetica-Bold",
            fontSize=8,
            leading=10,
            textColor=INK,
        ),
        "signature_meta": ParagraphStyle(
            "ChecklistSignatureMeta",
            parent=base["Normal"],
            fontName="Helvetica",
            fontSize=6,
            leading=8,
            textColor=MUTED,
        ),
    }


def build_checklists_pdf(
    structures,
    equipment_records,
    *,
    scope_label="All projects",
    project_name="",
):
    output = BytesIO()
    styles = _styles()
    document = SimpleDocTemplate(
        output,
        pagesize=PAGE_SIZE,
        rightMargin=13 * mm,
        leftMargin=13 * mm,
        topMargin=17 * mm,
        bottomMargin=14 * mm,
        title=f"QA QC Checklist Export - {scope_label}",
        author="Quality Department",
    )
    records = _record_rows(structures, equipment_records, project_name)
    story = [
        Paragraph("QA/QC Checklist Export", styles["title"]),
        Paragraph(
            f"Scope: {_text(scope_label)}  |  Records: {len(records)}  |  "
            f"Generated: {datetime.now().astimezone().strftime('%d %b %Y %I:%M %p %Z')}",
            styles["subtitle"],
        ),
    ]
    if not records:
        story.append(Spacer(1, 20 * mm))
        story.append(Paragraph("No checklist records found in this scope.", styles["empty"]))
    page_width = PAGE_SIZE[0] - 26 * mm
    col_widths = [7 * mm, 55 * mm, 39 * mm, 44 * mm, 20 * mm, 31 * mm]
    scale = page_width / sum(col_widths)
    col_widths = [width * scale for width in col_widths]
    header = [
        Paragraph("#", styles["header"]),
        Paragraph("Checklist point", styles["header"]),
        Paragraph("Acceptance criteria", styles["header"]),
        Paragraph("Measurement / observation", styles["header"]),
        Paragraph("Status", styles["header"]),
        Paragraph("Remark", styles["header"]),
    ]
    for record in records:
        counts = record["counts"]
        details = [
            f"Project: {record['project'] or '-'}",
            f"Block: {record['block'] or '-'}",
            f"ID: {record['record_id'] or '-'}",
        ]
        if record["identity"]:
            details.append(f"Equipment / structure: {record['identity']}")
        if record["specification"]:
            details.append(f"Specification: {record['specification']}")
        if record["vendor"]:
            details.append(f"Vendor: {record['vendor']}")
        details.extend(record["identity_details"])
        details.append(
            "Progress: "
            f"{counts.get('progress', 0)}%  |  "
            f"{counts.get('completed', 0)} complete  |  "
            f"{counts.get('pending', 0)} pending  |  "
            f"{counts.get('na', 0)} N/A"
        )
        meta = Table(
            [[Paragraph("<br/>".join(_text(line) for line in details), styles["meta"])]],
            colWidths=[page_width],
        )
        meta.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, -1), PALE_BLUE),
                    ("BOX", (0, 0), (-1, -1), 0.45, GRID),
                    ("LEFTPADDING", (0, 0), (-1, -1), 7),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 7),
                    ("TOPPADDING", (0, 0), (-1, -1), 5),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ]
            )
        )
        story.append(
            KeepTogether(
                [
                    Paragraph(_text(record["checklist_name"]), styles["record"]),
                    meta,
                ]
            )
        )
        table_data = [header]
        for index, item in enumerate(record["checklist"], start=1):
            section = item.get("section")
            label = item.get("label", "")
            if section:
                label = f"{section}: {label}"
            table_data.append(
                [
                    Paragraph(str(index), styles["cell"]),
                    Paragraph(_text(label), styles["cell_bold"]),
                    Paragraph(_text(item.get("acceptance_criteria")), styles["cell"]),
                    Paragraph(_text(_measurement(item)), styles["cell"]),
                    Paragraph(_text(_status(item.get("status"))), styles["cell_bold"]),
                    Paragraph(_text(item.get("remark")), styles["cell"]),
                ]
            )
        if not table_data[1:]:
            table_data.append(
                [Paragraph("No active checklist points.", styles["cell"]), "", "", "", "", ""]
            )
        checklist_table = LongTable(
            table_data,
            colWidths=col_widths,
            repeatRows=1,
            splitByRow=1,
            hAlign="LEFT",
        )
        table_style = [
            ("BACKGROUND", (0, 0), (-1, 0), INK),
            ("GRID", (0, 0), (-1, -1), 0.35, GRID),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 4),
            ("RIGHTPADDING", (0, 0), (-1, -1), 4),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]
        for row_index, item in enumerate(record["checklist"], start=1):
            table_style.append(
                ("BACKGROUND", (4, row_index), (4, row_index), STATUS_COLORS.get(item.get("status"), colors.white))
            )
            if row_index % 2 == 0:
                table_style.append(
                    ("BACKGROUND", (0, row_index), (3, row_index), colors.HexColor("#f8fafd"))
                )
                table_style.append(
                    ("BACKGROUND", (5, row_index), (5, row_index), colors.HexColor("#f8fafd"))
                )
        checklist_table.setStyle(TableStyle(table_style))
        story.extend([checklist_table])
        if record["final_remark"]:
            story.extend(
                [
                    Spacer(1, 3),
                    Paragraph(
                        f"<b>Final remark:</b> {_text(record['final_remark'])}",
                        styles["meta"],
                    ),
                ]
            )
        signatures = record["signatures"]
        role_labels = (
            ("execution", "Execution Engineer"),
            ("quality", "Quality / QA-QC Engineer"),
            ("client", "Client Representative"),
        )
        signature_cells = []
        for role, label in role_labels:
            signed = signatures.get(role) or {}
            cell_content = [Paragraph(_text(label), styles["signature_label"])]
            if signed.get("image"):
                try:
                    image_bytes = base64.b64decode(signed["image"], validate=True)
                    signature_image = Image(
                        BytesIO(image_bytes),
                        width=page_width / 3 - 12 * mm,
                        height=14 * mm,
                        kind="proportional",
                    )
                    cell_content.append(signature_image)
                    cell_content.append(
                        Paragraph(
                            f"{_text(signed.get('signer_name'))}<br/>{_text(signed.get('signed_at'))}",
                            styles["signature_meta"],
                        )
                    )
                except (ValueError, TypeError):
                    cell_content.append(Paragraph("Signature image unavailable", styles["signature_meta"]))
            else:
                cell_content.extend(
                    [
                        Spacer(1, 14 * mm),
                        Paragraph("Not signed", styles["signature_meta"]),
                    ]
                )
            signature_cells.append(cell_content)
        signature_table = Table(
            [signature_cells],
            colWidths=[page_width / 3] * 3,
            hAlign="LEFT",
        )
        signature_table.setStyle(
            TableStyle(
                [
                    ("GRID", (0, 0), (-1, -1), 0.4, GRID),
                    ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#fbfcfe")),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 6),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                    ("TOPPADDING", (0, 0), (-1, -1), 6),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ]
            )
        )
        story.extend(
            [
                Spacer(1, 3),
                Paragraph("E-signatures", styles["record"]),
                signature_table,
            ]
        )
        story.append(Spacer(1, 7 * mm))

    def draw_page(canvas, doc):
        canvas.saveState()
        width, height = PAGE_SIZE
        canvas.setStrokeColor(GRID)
        canvas.setLineWidth(0.5)
        canvas.line(13 * mm, height - 11 * mm, width - 13 * mm, height - 11 * mm)
        canvas.setFont("Helvetica-Bold", 7)
        canvas.setFillColor(MUTED)
        canvas.drawString(13 * mm, height - 8 * mm, "QUALITY DEPARTMENT  /  QA/QC")
        canvas.line(13 * mm, 10 * mm, width - 13 * mm, 10 * mm)
        canvas.setFont("Helvetica", 7)
        canvas.drawString(13 * mm, 6 * mm, _safe_ascii(scope_label))
        canvas.drawRightString(width - 13 * mm, 6 * mm, f"Page {doc.page}")
        canvas.restoreState()

    document.build(story, onFirstPage=draw_page, onLaterPages=draw_page)
    output.seek(0)
    return output


def safe_pdf_filename(value, fallback="checklists"):
    slug = re.sub(r"[^A-Za-z0-9]+", "-", str(value or "")).strip("-").lower()
    return slug or fallback


def _safe_ascii(value):
    value = str(value or "").encode("ascii", "replace").decode("ascii")
    return value[:180]
