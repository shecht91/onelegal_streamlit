"""What is particular to a self-represented Answer, with no screen code, so the desktop page
(``self_rep_answer_page``) and the web page (``self_rep_streamlit``) file exactly the same way. The filing itself is in
``onelegal_filing``.
"""
import os

from onelegal_client import FilingContext, SELF_REPRESENTED
from onelegal_filing import ANSWER, JURY_DEMAND, POS_BY_MAIL, POS_NOT_SUMMONS, WAIVER_FIELDS

POS_TYPES = (POS_NOT_SUMMONS, POS_BY_MAIL)

# (key, label on the page)
FILE_FIELDS = (
    ("answer", "Answer"),
    ("jury", "Demand for Jury Trial"),
    *WAIVER_FIELDS,
    ("pos", "Proof of Service"),
)


def proof_of_service_type(path):
    """The document type a Proof of Service file's name calls for (POS050 or POS030, with or without a dash), or None
    when the name has neither (or both) and the user has to say."""
    name = "".join(ch for ch in os.path.basename(str(path)).upper() if ch.isalnum())
    found = [kind for form, kind in (("POS050", POS_NOT_SUMMONS), ("POS030", POS_BY_MAIL)) if form in name]
    return found[0] if len(found) == 1 else None


def order_files(uploads, pos_type):
    """The page's fixed upload fields (``FILE_FIELDS`` key -> path) as the ``files`` that ``onelegal_filing`` takes."""
    documents = [(ANSWER, uploads["answer"], "")]
    if uploads.get("jury"):
        documents.append((JURY_DEMAND, uploads["jury"], ""))
    waiver2_position = len(documents)  # before the Proof of Service
    if uploads.get("pos"):
        documents.append((pos_type, uploads["pos"], ""))
    return {"documents": documents, "waiver": uploads.get("waiver", ""), "waiver2": uploads.get("waiver2", ""),
            "waiver2_position": waiver2_position}


def already_filed(client, case_number):
    """What ``prepare_eservice`` needs for "E-serve only": a case whose court filing was sent earlier. No filing
    parties or contact details: an e-service order's document form does not ask for them."""
    context = FilingContext(client, case_number)
    context.data.update({"attorney": SELF_REPRESENTED, "filer_attorney": SELF_REPRESENTED})
    return context
