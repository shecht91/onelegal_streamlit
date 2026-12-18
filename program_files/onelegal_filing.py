"""The steps of a OneLegal filing, with no screen code. Used by ``self_rep_answer_page`` and ``self_rep_streamlit``.

``files`` says what was uploaded: ``documents`` (``[(document type, path, description)]``, lead document first), plus
the optional fee waivers ``waiver`` and ``waiver2``. ``waiver2`` is filed with the court but never e-served; it goes
after the other documents unless ``waiver2_position`` says where in the list.

There are two OneLegal orders, each submitted only when the user says so:
  1. the court filing (e-service skipped);
  2. an e-service order that serves the documents.
The second can also be run on its own, for a case whose court filing has already been sent.
"""
import os
import re

import pymupdf

from onelegal_client import (
    AddDocumentStep, AddLeadDocumentStep, ContinueFromDocumentsStep, ContinueFromFilerInfoStep, DocumentType,
    ErroneouslySuedStep, ESERVICE_URL, EServiceOrderInfoStep, EServiceStep, FeeWaiverStep, FILED_BY_FILTER, FilingContext, FilingWorkflow,
    OneLegalError, PLAINTIFF_FILTER, REVIEW_URL, SkipEServiceStep, WorkflowError, eservice_info,
    filer_info_parties, filing_party_row, find_identification_ids, find_party_requests, review_problem, review_total,
)

ANSWER = DocumentType("RES010", "Answer")
JURY_DEMAND = DocumentType("TRL020", "Demand for Jury Trial")
ADDITIONAL_FEES_WAIVER = DocumentType("FW002", "Request to Waive Additional Court Fees (Superior Court)")
POS_NOT_SUMMONS = DocumentType("POS140", "Proof of Service (not Summons and Complaint)")
POS_BY_MAIL = DocumentType("POS150", "Proof of Service by Mail")
ESERVICE_OTHER = DocumentType("59", "Other")

# An e-service order has its own numbered list of document types: the court's codes above leave the served documents
# without names there. Court code -> (e-service type, description). The list has no jury demand, so that one is
# sent as "Other".
ESERVICE_TYPES = {
    ANSWER.value: (DocumentType("5", "Answer"), ""),
    JURY_DEMAND.value: (ESERVICE_OTHER, ""),
    POS_NOT_SUMMONS.value: (DocumentType("41", "Proof of Service"), ""),
    POS_BY_MAIL.value: (DocumentType("41", "Proof of Service"), "by Mail"),
}

# (key, label on the page)
WAIVER_FIELDS = (
    ("waiver", "Fee Waiver 1"),
    ("waiver2", "Fee Waiver 2 / Request to Waive Additional Court Fees"),
)

CANCELLED = ("Cancelled. Nothing was filed with the court (an unfinished draft may remain in OneLegal). "
             "Press File docs to start over.")
ESERVICE_CANCELLED = "The e-service was cancelled."

# What the user is told before each of the two submits
COURT_WARNING = ("Submitting files these documents with the court and may charge fees. It cannot be undone. "
                 "E-service is set up next, as a separate order.")
ESERVICE_WARNING = "Submitting serves these documents on the people listed and may charge fees. It cannot be undone."


def pages_without_text(path, data=None):
    """The page numbers of a PDF that are only a picture (scanned and never OCR'd), so their text cannot be searched.
    Empty for a searchable PDF, a file that is not a PDF, or one that cannot be read. ``data`` (the file's bytes) is
    read instead of ``path`` when the file is not on disk; ``path`` is then just its name."""
    if not str(path).lower().endswith(".pdf"):
        return []
    try:
        with pymupdf.open(path) if data is None else pymupdf.open(stream=data, filetype="pdf") as pdf:
            return [number for number, page in enumerate(pdf, 1) if not page.get_text().strip() and page.get_images()]
    except Exception:  # this is only a warning; OneLegal says what is wrong with a file it cannot take
        return []


def ocr_warning(path, data=None):
    """What to tell the user about a PDF that is not OCR'd ("" when there is nothing to say)."""
    pages = pages_without_text(path, data)
    if not pages:
        return ""
    which = ", ".join(str(n) for n in pages[:10]) + ("..." if len(pages) > 10 else "")
    return (f"{os.path.basename(path)} is not OCR'd: {'page' if len(pages) == 1 else 'pages'} {which} "
            "cannot be searched. The court may reject it. Run OCR on it and upload it again.")


def order_documents(files, eservice=False):
    """``[(document type, path, description)]`` for an order, lead document first."""
    documents = list(files["documents"])
    if files.get("waiver2") and not eservice:
        position = files.get("waiver2_position", len(documents))
        documents.insert(position, (ADDITIONAL_FEES_WAIVER, files["waiver2"], ""))
    return documents


def load_parties(context, lead_type=ANSWER):
    """The parties who can be filed for, and the plaintiffs the filing is "as to", from the Documents page."""
    page = context.page
    if page is None or not any(f.id == "formDocument" for f in page.forms()):
        raise WorkflowError("OneLegal did not show its Documents page after Order Info.")
    complaint_id = page.form("formDocument").fields.get("ComplaintId", "")
    html = context.client.get_document_details(lead_type.value, complaint_id).view.html
    found = find_party_requests(html)
    ids = [found[FILED_BY_FILTER]] if found.get(FILED_BY_FILTER) else find_identification_ids(html)
    parties = context.client.find_participants(complaint_id, ids)[0]
    if not parties:
        raise OneLegalError("OneLegal listed no parties for this case.")
    plaintiff_id = found.get(PLAINTIFF_FILTER)
    plaintiffs = (context.client.find_participants(complaint_id, [plaintiff_id], metadata_filter=PLAINTIFF_FILTER)[0]
                  if plaintiff_id else [p for p in parties if p.is_plaintiff])
    if not plaintiffs:
        raise OneLegalError("OneLegal listed no plaintiff for this case.")
    return parties, plaintiffs


def _run(context, step):
    FilingWorkflow([step]).run(context)


def _court_type(document_type, description):
    return document_type, description


def _eservice_type(document_type, description):
    if document_type.value in ESERVICE_TYPES:
        sent_type, usual = ESERVICE_TYPES[document_type.value]
        return sent_type, description or usual
    # The e-service list has no entry for this one: send it as "Other", described by its court name
    name = document_type.text.replace("(name extension)", "").strip()
    return ESERVICE_OTHER, f"{name} {description}".strip()


def _add_documents(context, files, report, lead_step, eservice=False):
    """The lead document (added with ``lead_step``), then the others."""
    type_for = _eservice_type if eservice else _court_type
    for index, (document_type, path, description) in enumerate(order_documents(files, eservice)):
        report(f"Uploading the {document_type.text}...")
        sent_type, sent_description = type_for(document_type, description)
        context.data.update({"document_type": sent_type, "file_path": path, "description": sent_description})
        _run(context, AddDocumentStep() if index else lead_step)
    report("Continuing...")
    _run(context, ContinueFromDocumentsStep())


def upload_documents(context, files, report):
    """The first half of the court filing: add the documents, up to the fee waiver step."""
    _add_documents(context, files, report, AddLeadDocumentStep())


def parties_without_waiver(context, files):
    """The filing parties OneLegal shows no fee waiver for, when no Fee Waiver 1 was uploaded either. Empty when
    there is nothing to warn about, including when OneLegal shows no filer information page (no fees apply)."""
    if files.get("waiver"):
        return []
    rows = filer_info_parties(context.page)
    missing = []
    for party in context.data.get("filing_parties") or []:
        row = filing_party_row(rows, party)
        if row is not None and not row.has_fee_exemption:
            missing.append(party)
    return missing


def finish_filing(context, files, report):
    """The rest of the court filing, after ``upload_documents``: request the fee waiver, skip e-service. Leaves the
    Review page in ``context.page``."""
    if context.data.get("erroneously_sued"):  # first: this save can clear a fee exemption
        report("Marking erroneously sued...")
        _run(context, ErroneouslySuedStep())
    if files.get("waiver"):
        report("Filing the fee waiver...")
        context.data.update({"filing_party": context.data["fee_waiver_party"], "fee_waiver_file": files["waiver"]})
        _run(context, FeeWaiverStep())
    if filer_info_parties(context.page):
        _run(context, ContinueFromFilerInfoStep())
    report("Skipping e-service...")
    _run(context, SkipEServiceStep())
    problem = review_problem(context.page)
    if problem:
        raise WorkflowError(problem)
    context.data["order_total"] = review_total(context.page.html)


def prepare_eservice(court, client, files, report):
    """Start the e-service order for a filed case and add the documents to be served. ``court`` is the court
    filing's context, or one made for a case filed earlier. Returns ``(the new context, what its eService page offers)``."""
    context = FilingContext(client, court.case_number)
    for key in ("attorney", "filer_attorney", "self_rep_contact", "filing_parties", "as_to_parties", "as_to",
                "manual_attorney_details", "default_location_id", "notify_email"):
        context.data[key] = court.data.get(key)
    context.data["filing_party"] = (context.data["filing_parties"] or [None])[0]
    report("Starting the e-service order...")
    context.match = court.match or client.find_case(court.case_number)
    # The page may already be open (the attorney list was read from it)
    context.page = (court.data.pop("eservice_page", None)
                    or client.start_eservice_order(context.match.matter_id, context.match.matter_case_id))
    _run(context, EServiceOrderInfoStep())
    # An e-service order's document form need not ask who is filing, so the lead one is added like any other document
    _add_documents(context, files, report, AddDocumentStep(), eservice=True)
    if filer_info_parties(context.page):
        _run(context, ContinueFromFilerInfoStep())
    info = eservice_info(context.page)
    if not info.recipients and not info.has_submitter:
        context.page = client.get_page(ESERVICE_URL, "OrderEService")
        info = eservice_info(context.page)
    if not info.recipients and not info.has_submitter:
        raise WorkflowError("OneLegal did not show its eService page.")
    return context, info


def add_recipient(context, name, email):
    """Add a new person to e-serve (or find them, if that email is already listed). Returns ``(the eService page's
    updated offer, the recipient)``, with the recipient ticked."""
    name, email = name.strip(), email.strip()
    if not name or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise WorkflowError("Enter a name and a valid email address.")
    info = eservice_info(context.page)
    found = next((r for r in info.recipients if r.email.lower() == email.lower()), None)
    if found is None:
        recipient_id = context.client.add_eservice_recipient(name, email)
        context.page = context.client.get_page(ESERVICE_URL, "OrderEService")
        info = eservice_info(context.page)
        found = next((r for r in info.recipients if r.recipient_id == recipient_id), None)
        if found is None:
            raise WorkflowError(f"OneLegal added {email} but its e-service page does not list it.")
    found.selected = True
    return info, found


def send_eservice_choices(context, info, recipients, include_submitter, report):
    """Choose who is e-served and go to the e-service order's Review page."""
    context.data["eservice_recipients"] = {r.recipient_id for r in recipients}
    context.data["eservice_include_submitter"] = include_submitter
    context.data["eservice_names"] = [r.name for r in recipients] + (
        [info.submitter_name or "the person filing"] if include_submitter else [])
    report("Setting up e-service...")
    _run(context, EServiceStep())
    context.page = context.client.get_page(REVIEW_URL, "JtiOrderReview")
    problem = review_problem(context.page)
    if problem:
        raise WorkflowError(problem)
    context.data["order_total"] = review_total(context.page.html)


def _document_lines(files, eservice=False):
    type_for = _eservice_type if eservice else _court_type
    lines = []
    for index, (document_type, path, description) in enumerate(order_documents(files, eservice)):
        sent_type, sent_description = type_for(document_type, description)
        title = f"{sent_type.text} ({sent_description})" if sent_description else sent_type.text
        lines.append(f"  {title}{'' if index else ' (lead document)'}: {os.path.basename(path)}")
    return lines


def balance_warning(context):
    """The last warning before a submit that will cost money ("" when the total is $0 or unknown)."""
    total = context.data.get("order_total")
    if not total or total <= 0:
        return ""
    return f"OneLegal says the balance for this order is ${total:,.2f}, not $0. Submitting may charge you."


def _total_lines(context):
    if "order_total" not in context.data:
        return []
    total = context.data["order_total"]
    shown = "OneLegal did not show one. Check it on the OneLegal website." if total is None else f"${total:,.2f}"
    return ["", f"Estimated order total: {shown}"]


def filing_summary(context, files):
    """What is about to be filed with the court, in words."""
    data = context.data
    contact = data.get("self_rep_contact")
    names = ", ".join(p.name for p in data["filing_parties"])
    as_to = "As to: " + ", ".join(p.name for p in data["as_to_parties"])
    if contact:
        lines = [f"Case: {context.case_number}", "Filing for (self-represented): " + names, as_to,
                 f"Contact: {contact['street']}, {contact['city']}, {contact['state'].upper()} {contact['zip']}",
                 f"Email: {contact['email']}" + (f"   Phone: {contact['phone']}" if contact.get("phone") else "")]
    else:
        lines = [f"Case: {context.case_number}", f"Attorney of record: {data['filer_attorney'].label()}",
                 "Filing for: " + names, as_to]
    for party, true_name in data.get("erroneously_sued") or []:
        lines.append(f"Erroneously sued as {party.name}. True name: {true_name}")
    lost = data.get("fee_exemption_lost")
    if lost:
        lines.append(f"WARNING: OneLegal showed a fee exemption for {', '.join(lost)} before the erroneously sued change "
                     "and shows none after it. Check the fee waiver before submitting.")
    lines += ["", "Documents:", *_document_lines(files), ""]
    if not files.get("waiver"):
        lines.append("Fee waiver: none chosen.")
    elif data.get("fee_waiver_applied"):
        lines.append(f"Fee waiver for {', '.join(data['fee_waiver_applied'])}: {os.path.basename(files['waiver'])}")
    else:
        lines.append(f"Fee waiver NOT attached: {data['fee_waiver_party'].name} already has a fee exemption on record.")
    return "\n".join(lines + _total_lines(context))


def eservice_summary(context, files):
    """What is about to be e-served, in words."""
    return "\n".join([f"Case: {context.case_number}", "E-service only (nothing more is filed with the court).",
                      "", "Documents:", *_document_lines(files, eservice=True), "",
                      "E-serve: " + ", ".join(context.data["eservice_names"]), *_total_lines(context)])
