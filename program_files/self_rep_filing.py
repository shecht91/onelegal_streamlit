"""The steps of a self-represented Answer filing, with no screen code, so the desktop page
(``self_rep_answer_page``) and the web page (``self_rep_streamlit``) file exactly the same way.

There are two OneLegal orders, each submitted only when the user says so:
  1. the court filing (e-service skipped);
  2. an e-service order that serves the Answer, the Demand for Jury Trial and the Proof of Service.
The second can also be run on its own, for a case whose court filing has already been sent.
"""
import os
import re

from onelegal_client import (
    AddDocumentStep, AddLeadDocumentStep, ContinueFromDocumentsStep, ContinueFromFilerInfoStep, DocumentType,
    ESERVICE_URL, EServiceOrderInfoStep, EServiceStep, FeeWaiverStep, FILED_BY_FILTER, FilingContext, FilingWorkflow,
    OneLegalError, PLAINTIFF_FILTER, REVIEW_URL, SELF_REPRESENTED, SkipEServiceStep, WorkflowError, eservice_info,
    filer_info_parties, find_identification_ids, find_party_requests, review_problem,
)

ANSWER = DocumentType("RES010", "Answer")
JURY_DEMAND = DocumentType("TRL020", "Demand for Jury Trial")
ADDITIONAL_FEES_WAIVER = DocumentType("FW002", "Request to Waive Additional Court Fees (Superior Court)")
POS_NOT_SUMMONS = DocumentType("POS140", "Proof of Service (not Summons and Complaint)")
POS_BY_MAIL = DocumentType("POS150", "Proof of Service by Mail")
POS_TYPES = (POS_NOT_SUMMONS, POS_BY_MAIL)

# An e-service order has its own numbered list of document types: the court's codes above leave the served documents
# without names there. Court code -> (e-service type, description). The list has no jury demand, so that one is a
# "Request" described as what it is.
ESERVICE_TYPES = {
    ANSWER.value: (DocumentType("5", "Answer"), ""),
    JURY_DEMAND.value: (DocumentType("44", "Request"), "Demand for Jury Trial"),
    POS_NOT_SUMMONS.value: (DocumentType("41", "Proof of Service"), ""),
    POS_BY_MAIL.value: (DocumentType("41", "Proof of Service"), "by Mail"),
}

# (key, label on the page)
FILE_FIELDS = (
    ("answer", "Answer"),
    ("jury", "Demand for Jury Trial"),
    ("waiver", "Fee Waiver 1"),
    ("waiver2", "Fee Waiver 2 / Request to Waive Additional Court Fees"),
    ("pos", "Proof of Service"),
)
# The documents after the Answer in each order. "pos" takes the type worked out for its file.
COURT_EXTRAS = ("jury", "waiver2", "pos")
ESERVICE_EXTRAS = ("jury", "pos")

CANCELLED = ("Cancelled. Nothing was filed with the court (an unfinished draft may remain in OneLegal). "
             "Press Find Case to start over.")
ESERVICE_CANCELLED = "The e-service was cancelled."

# What the user is told before each of the two submits
COURT_WARNING = ("Submitting files these documents with the court and may charge fees. It cannot be undone. "
                 "E-service is set up next, as a separate order.")
ESERVICE_WARNING = "Submitting serves these documents on the people listed and may charge fees. It cannot be undone."


def proof_of_service_type(path):
    """The document type a Proof of Service file's name calls for (POS050 or POS030, with or without a dash), or None
    when the name has neither (or both) and the user has to say."""
    name = "".join(ch for ch in os.path.basename(str(path)).upper() if ch.isalnum())
    found = [kind for form, kind in (("POS050", POS_NOT_SUMMONS), ("POS030", POS_BY_MAIL)) if form in name]
    return found[0] if len(found) == 1 else None


def extra_documents(context, files, keys):
    """``[(document type, path)]`` for the documents after the Answer that were uploaded."""
    types = {"jury": JURY_DEMAND, "waiver2": ADDITIONAL_FEES_WAIVER, "pos": context.data.get("pos_type")}
    return [(types[key], files[key]) for key in keys if files.get(key)]


def load_parties(context):
    """The parties who can be filed for, and the plaintiffs the Answer is "as to", from the Documents page."""
    page = context.page
    if page is None or not any(f.id == "formDocument" for f in page.forms()):
        raise WorkflowError("OneLegal did not show its Documents page after Order Info.")
    complaint_id = page.form("formDocument").fields.get("ComplaintId", "")
    html = context.client.get_document_details(ANSWER.value, complaint_id).view.html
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


def _court_type(document_type):
    return document_type, ""


def _eservice_type(document_type):
    return ESERVICE_TYPES[document_type.value]


def _add_documents(context, files, extras, report, lead_step, type_for=_court_type):
    """The Answer as the lead document (added with ``lead_step``), then the others. ``type_for`` turns each into the
    ``(type, description)`` this kind of order wants."""
    documents = [(ANSWER, files["answer"], lead_step)]
    documents += [(t, path, AddDocumentStep()) for t, path in extra_documents(context, files, extras)]
    for document_type, path, step in documents:
        report(f"Uploading the {document_type.text}...")
        sent_type, description = type_for(document_type)
        context.data.update({"document_type": sent_type, "file_path": path, "description": description})
        _run(context, step)
    report("Continuing...")
    _run(context, ContinueFromDocumentsStep())


def file_documents(context, files, report):
    """The court filing: add the documents, request the fee waiver, skip e-service. Leaves the Review page in
    ``context.page``."""
    _add_documents(context, files, COURT_EXTRAS, report, AddLeadDocumentStep())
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


def already_filed(client, case_number, pos_type):
    """What ``prepare_eservice`` needs for "E-serve only": a case whose court filing was sent earlier. No filing
    parties or contact details: an e-service order's document form does not ask for them."""
    context = FilingContext(client, case_number)
    context.data.update({"attorney": SELF_REPRESENTED, "filer_attorney": SELF_REPRESENTED, "pos_type": pos_type})
    return context


def prepare_eservice(court, client, files, report):
    """Start the e-service order for a filed case and add the documents to be served. ``court`` is the court
    filing's context (or ``already_filed``). Returns ``(the new context, what its eService page offers)``."""
    context = FilingContext(client, court.case_number)
    for key in ("attorney", "filer_attorney", "self_rep_contact", "filing_parties", "as_to_parties", "as_to",
                "pos_type"):
        context.data[key] = court.data.get(key)
    context.data["filing_party"] = (context.data["filing_parties"] or [None])[0]
    report("Starting the e-service order...")
    context.match = court.match or client.find_case(court.case_number)
    context.page = client.start_eservice_order(context.match.matter_id, context.match.matter_case_id)
    _run(context, EServiceOrderInfoStep())
    # An e-service order's document form need not ask who is filing, so the Answer is added like any other document
    _add_documents(context, files, ESERVICE_EXTRAS, report, AddDocumentStep(), _eservice_type)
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


def _document_lines(context, files, extras, type_for=_court_type):
    def title(document_type):
        sent_type, description = type_for(document_type)
        return f"{sent_type.text} ({description})" if description else sent_type.text

    lines = [f"  {title(ANSWER)} (lead document): {os.path.basename(files['answer'])}"]
    return lines + [f"  {title(t)}: {os.path.basename(path)}" for t, path in extra_documents(context, files, extras)]


def filing_summary(context, files):
    """What is about to be filed with the court, in words."""
    data = context.data
    contact = data["self_rep_contact"]
    lines = [f"Case: {context.case_number}",
             "Filing for (self-represented): " + ", ".join(p.name for p in data["filing_parties"]),
             "As to: " + ", ".join(p.name for p in data["as_to_parties"]),
             f"Contact: {contact['street']}, {contact['city']}, {contact['state'].upper()} {contact['zip']}",
             f"Email: {contact['email']}" + (f"   Phone: {contact['phone']}" if contact.get("phone") else ""),
             "", "Documents:", *_document_lines(context, files, COURT_EXTRAS), ""]
    if not files.get("waiver"):
        lines.append("Fee waiver: none chosen.")
    elif data.get("fee_waiver_applied"):
        lines.append(f"Fee waiver for {', '.join(data['fee_waiver_applied'])}: {os.path.basename(files['waiver'])}")
    else:
        lines.append(f"Fee waiver NOT attached: {data['fee_waiver_party'].name} already has a fee exemption on record.")
    return "\n".join(lines)


def eservice_summary(context, files):
    """What is about to be e-served, in words."""
    return "\n".join([f"Case: {context.case_number}", "E-service only (nothing more is filed with the court).",
                      "", "Documents:", *_document_lines(context, files, ESERVICE_EXTRAS, _eservice_type), "",
                      "E-serve: " + ", ".join(context.data["eservice_names"])])
