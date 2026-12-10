"""The steps of a self-represented Answer filing, with no screen code, so the desktop page
(``self_rep_answer_page``) and the web page (``self_rep_streamlit``) file exactly the same way.
"""
import os

from onelegal_client import (
    AddDocumentStep, AddLeadDocumentStep, ContinueFromDocumentsStep, ContinueFromFilerInfoStep, DocumentType,
    ESERVICE_URL, FeeWaiverStep, FILED_BY_FILTER, FilingWorkflow, OneLegalError, PLAINTIFF_FILTER, WorkflowError,
    eservice_info, filer_info_parties, find_identification_ids, find_party_requests,
)

ANSWER = DocumentType("RES010", "Answer")
JURY_DEMAND = DocumentType("TRL020", "Demand for Jury Trial")
ADDITIONAL_FEES_WAIVER = DocumentType("FW002", "Request to Waive Additional Court Fees (Superior Court)")

# (key, label on the page)
FILE_FIELDS = (
    ("answer", "Answer"),
    ("jury", "Demand for Jury Trial"),
    ("waiver", "Fee Waiver 1"),
    ("waiver2", "Fee Waiver 2 / Request to Waive Additional Court Fees"),
)
ADDITIONAL_DOCUMENTS = (("jury", JURY_DEMAND), ("waiver2", ADDITIONAL_FEES_WAIVER))

CANCELLED = ("Cancelled. Nothing was filed with the court (an unfinished draft may remain in OneLegal). "
             "Press Find Case to start over.")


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


def file_documents(context, files, report):
    """Add the documents, request the fee waiver, and go on to the eService page. Returns what that page offers."""

    def run(step):
        FilingWorkflow([step]).run(context)

    data = context.data
    report("Uploading the Answer...")
    data.update({"document_type": ANSWER, "file_path": files["answer"], "description": ""})
    run(AddLeadDocumentStep())
    for key, document_type in ADDITIONAL_DOCUMENTS:
        if files.get(key):
            report(f"Uploading the {document_type.text}...")
            data.update({"document_type": document_type, "file_path": files[key]})
            run(AddDocumentStep())
    report("Continuing to the filer information page...")
    run(ContinueFromDocumentsStep())
    if files.get("waiver"):
        report("Filing the fee waiver...")
        data.update({"filing_party": data["fee_waiver_party"], "fee_waiver_file": files["waiver"]})
        run(FeeWaiverStep())
    if filer_info_parties(context.page):
        report("Continuing to e-service...")
        run(ContinueFromFilerInfoStep())
    info = eservice_info(context.page)
    if not info.recipients and not info.has_submitter:
        context.page = context.client.get_page(ESERVICE_URL, "OrderEService")
        info = eservice_info(context.page)
    if not info.recipients and not info.has_submitter:
        raise WorkflowError("OneLegal did not show its eService page.")
    return info


def filing_summary(context, files):
    """What is about to be filed, in words, for the last pop-up."""
    data = context.data
    contact = data["self_rep_contact"]
    lines = [f"Case: {context.case_number}",
             "Filing for (self-represented): " + ", ".join(p.name for p in data["filing_parties"]),
             "As to: " + ", ".join(p.name for p in data["as_to_parties"]),
             f"Contact: {contact['street']}, {contact['city']}, {contact['state'].upper()} {contact['zip']}",
             f"Email: {contact['email']}" + (f"   Phone: {contact['phone']}" if contact.get("phone") else ""),
             "", "Documents:",
             f"  {ANSWER.text} (lead document): {os.path.basename(files['answer'])}"]
    lines += [f"  {t.text}: {os.path.basename(files[key])}" for key, t in ADDITIONAL_DOCUMENTS if files.get(key)]
    lines.append("")
    if not files.get("waiver"):
        lines.append("Fee waiver: none chosen.")
    elif data.get("fee_waiver_applied"):
        lines.append(f"Fee waiver for {', '.join(data['fee_waiver_applied'])}: {os.path.basename(files['waiver'])}")
    else:
        lines.append(f"Fee waiver NOT attached: {data['fee_waiver_party'].name} already has a fee exemption on record.")
    served = data.get("eservice_names") or []
    lines.append("E-service: " + (", ".join(served) if served else "none (skipped)"))
    return "\n".join(lines)
