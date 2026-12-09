"""Web version of the Self-Represented Answer page, for office staff, run on their own computer.

Start it with "Start Self-Rep Answer Web.bat" in the project folder. It only listens on this computer: signing in
opens a browser window on the machine running it, and filers' details should not travel over the network.

The filing itself is ``self_rep_filing`` / ``onelegal_client``, the same code the desktop page uses. Streamlit reruns
this whole script on every click, so where the filing has got to is kept in ``st.session_state.stage``:

    start -> finding -> [filer pop-up] -> filing -> [e-service pop-up] -> serving -> [review pop-up] -> submitting
"""
import os
import shutil
import tempfile

import streamlit as st

from onelegal_client import (
    ADD_EFM_URL, EServiceStep, FilingContext, FilingWorkflow, OneLegalAuthError, OneLegalClient, OneLegalError,
    OrderInfoStep, REVIEW_URL, SELF_REP_CONTACT_FIELDS, SELF_REPRESENTED, SkipEServiceStep, SubmitOrderStep,
    login_with_browser, review_problem, review_summary,
)
from self_rep_filing import CANCELLED, FILE_FIELDS, file_documents, filing_summary, load_parties

FILE_TYPES = ["pdf", "doc", "docx"]


def end_filing(kind, text):
    """Leave the current filing: delete its uploaded files and show ``text`` on the main page."""
    job = st.session_state.job
    if job:
        shutil.rmtree(job["folder"], ignore_errors=True)
    st.session_state.job = None
    st.session_state.stage = "start"
    st.session_state.message = (kind, text)


def run_stage(label, work):
    """Run one slow part of the filing, showing its progress. A failure ends the filing."""
    # Set before starting, so a run that is cut off part way is reported, never silently repeated
    st.session_state.stage = "interrupted"
    try:
        with st.status(label, expanded=True) as box:
            return work(box.write)
    except Exception as e:
        if isinstance(e, OneLegalAuthError):
            st.session_state.client = None
        end_filing("error", str(e) if isinstance(e, OneLegalError) else f"Something went wrong: {e}")
    st.rerun()


def go_to(stage):
    st.session_state.stage = stage
    st.rerun()


def cancel_button():
    if st.button("Cancel"):
        end_filing("info", CANCELLED)
        st.rerun()


def sign_in(email, password):
    if not email.strip() or not password:
        st.session_state.message = ("error", "Enter your OneLegal email and password first.")
        return
    try:
        with st.status("Logging in...", expanded=True) as box:
            session = login_with_browser(email.strip(), password, status=box.write)
            client = OneLegalClient.from_browser_session(session)  # no snapshot_dir: OneLegal's pages are not saved
    except Exception as e:
        st.session_state.message = ("error", str(e))
        return
    st.session_state.client = client
    try:
        efile = client.check_efile_ca()
    except Exception as e:  # the login worked, so keep it and report the eFile CA problem separately
        st.session_state.message = ("warning", f"Logged in to OneLegal, but eFile CA could not be checked. {e}")
        return
    if efile.connected:
        st.session_state.message = ("success", "Logged in to OneLegal and eFile CA.")
    else:
        st.session_state.message = ("warning", f"{efile.detail} Go to {ADD_EFM_URL}, connect your account to eFile CA, "
                                               "then log in here again.")


def start_filing(case_number, uploads):
    """Check the form, save the uploaded files where the upload code can read them, and begin."""
    if st.session_state.client is None:
        st.session_state.message = ("error", "Log in to OneLegal first.")
    elif not case_number.strip():
        st.session_state.message = ("error", "Enter the case number first.")
    elif uploads["answer"] is None:
        st.session_state.message = ("error", "Upload the Answer first.")
    else:
        folder = tempfile.mkdtemp(prefix="selfrep_")
        files = {}
        for key, upload in uploads.items():
            files[key] = ""
            if upload is not None:
                os.makedirs(os.path.join(folder, key))  # one folder each: two uploads may share a file name
                files[key] = os.path.join(folder, key, os.path.basename(upload.name))
                with open(files[key], "wb") as f:
                    f.write(upload.getvalue())
        context = FilingContext(st.session_state.client, case_number.strip())
        context.data["attorney"] = SELF_REPRESENTED
        st.session_state.filing_count += 1
        st.session_state.job = {"id": st.session_state.filing_count, "context": context, "files": files,
                                "folder": folder}
        st.session_state.message = None
        st.session_state.stage = "finding"


# -- the three pop-ups --------------------------------------------------------------------------------

@st.dialog("Your information", width="large", dismissible=False)
def filer_dialog(job):
    parties = job["parties"]
    st.write("Contact information for the self-represented person")
    contact = {}
    for key, _, label, required in SELF_REP_CONTACT_FIELDS:
        contact[key] = st.text_input(label.capitalize() + ("" if required else " (optional)"),
                                     key=f"{key}_{job['id']}").strip()

    def name(index):
        return parties[index].label()

    chosen = st.multiselect("Who are you filing for?", range(len(parties)), format_func=name,
                            key=f"parties_{job['id']}")
    owner = None
    if job["files"]["waiver"]:
        owner = st.selectbox("Whose fee waiver is Fee Waiver 1?", chosen, index=0 if len(chosen) == 1 else None,
                             format_func=name, key=f"owner_{job['id']}")
    if st.button("Continue", type="primary"):
        blank = [label for key, _, label, required in SELF_REP_CONTACT_FIELDS if required and not contact[key]]
        if blank:
            st.error("Enter the " + ", ".join(blank) + ".")
        elif not chosen:
            st.error("Choose who you are filing for.")
        elif job["files"]["waiver"] and owner is None:
            st.error("Choose whose fee waiver Fee Waiver 1 is.")
        else:
            filing_for = [parties[i] for i in chosen]
            job["context"].data.update({
                "filer_attorney": SELF_REPRESENTED, "self_rep_contact": contact,
                "filing_parties": filing_for, "filing_party": filing_for[0],
                "as_to_parties": job["plaintiffs"], "as_to": job["plaintiffs"][0],
                "fee_waiver_party": parties[owner] if owner is not None else None,
            })
            go_to("filing")
    cancel_button()


@st.dialog("E-service", width="large", dismissible=False)
def eservice_dialog(job):
    info = job["eservice"]
    st.write("Who do you want to e-serve?")
    chosen = [r for i, r in enumerate(info.recipients)
              if st.checkbox(r.label(), value=r.selected, key=f"serve_{job['id']}_{i}")]
    submitter = False
    if info.has_submitter:
        who = " ".join(w for w in (info.submitter_name, info.submitter_email) if w)
        submitter = st.checkbox(f"Also send to the person filing: {who}", value=info.submitter_selected,
                                key=f"submitter_{job['id']}")

    def send(recipients, include_submitter):
        data = job["context"].data
        data["eservice_recipients"] = {r.recipient_id for r in recipients}
        data["eservice_include_submitter"] = include_submitter
        data["eservice_names"] = [r.name for r in recipients] + (
            [info.submitter_name or "the person filing"] if include_submitter else [])
        go_to("serving")

    if st.button("Continue", type="primary"):
        if chosen or submitter:
            send(chosen, submitter)
        st.error("Choose at least one, or press 'Skip e-service'.")
    if st.button("Skip e-service"):
        send([], False)
    cancel_button()


@st.dialog("Review before filing", width="large", dismissible=False)
def review_dialog(job):
    st.write("This is what is about to be filed with the court:")
    st.text(job["summary"])
    with st.expander("What OneLegal's review page says"):
        st.text(job["onelegal_text"])
    st.warning("Submitting files these documents, serves anyone chosen for e-service and may charge fees. "
               "It cannot be undone.")
    if st.button("Submit filing to court", type="primary"):
        go_to("submitting")
    cancel_button()


# -- the page -----------------------------------------------------------------------------------------

st.set_page_config(page_title="Self-Represented Answer")
for name, default in (("client", None), ("stage", "start"), ("job", None), ("message", None),
                      ("filing_count", 0), ("upload_round", 0)):
    st.session_state.setdefault(name, default)

if st.session_state.stage == "interrupted":
    end_filing("error", "The last step was interrupted. Check Drafts and Orders in OneLegal before starting again.")
busy = st.session_state.stage != "start"

st.title("Self-Represented Answer")

with st.form("login"):
    email = st.text_input("OneLegal Email")
    password = st.text_input("Password", type="password")
    log_in = st.form_submit_button("Log in to OneLegal", disabled=busy)
if log_in:
    sign_in(email, password)
st.caption("Logged in to OneLegal" if st.session_state.client else "Not logged in")

case_number = st.text_input("Case Number", disabled=busy)
uploads = {key: st.file_uploader(label, type=FILE_TYPES, key=f"{key}_{st.session_state.upload_round}", disabled=busy)
           for key, label in FILE_FIELDS}
if st.button("Find Case", type="primary", disabled=busy):
    start_filing(case_number, uploads)
    if st.session_state.stage == "finding":
        st.rerun()  # redraw with everything above locked while the filing runs

if st.session_state.message:
    kind, text = st.session_state.message
    getattr(st, kind)(text)

stage, job = st.session_state.stage, st.session_state.job

if stage == "finding":
    def find(report):
        context = job["context"]
        FilingWorkflow().run(context, on_step=report)
        FilingWorkflow([OrderInfoStep()]).run(context, on_step=report)
        report("Loading parties...")
        return load_parties(context)

    job["parties"], job["plaintiffs"] = run_stage("Finding the case...", find)
    go_to("filer")

elif stage == "filer":
    filer_dialog(job)

elif stage == "filing":
    job["eservice"] = run_stage("Uploading documents...",
                                lambda report: file_documents(job["context"], job["files"], report))
    go_to("eservice")

elif stage == "eservice":
    eservice_dialog(job)

elif stage == "serving":
    def serve(report):
        context = job["context"]
        chosen = context.data["eservice_recipients"] or context.data["eservice_include_submitter"]
        FilingWorkflow([EServiceStep() if chosen else SkipEServiceStep()]).run(context, on_step=report)
        report("Loading the Review page...")
        context.page = context.client.get_page(REVIEW_URL, "JtiOrderReview")
        problem = review_problem(context.page)
        if problem:
            raise OneLegalError(problem)
        return context.page

    page = run_stage("Setting up e-service...", serve)
    job["summary"] = filing_summary(job["context"], job["files"])
    job["onelegal_text"] = review_summary(page)
    go_to("review")

elif stage == "review":
    review_dialog(job)

elif stage == "submitting":
    context = run_stage("Submitting the filing...",
                        lambda report: FilingWorkflow([SubmitOrderStep()]).run(job["context"], on_step=report))
    if context.data.get("submit_accepted"):
        end_filing("success", f"The filing for {context.case_number} was sent. Check Orders in OneLegal to confirm "
                              "it was received.")
        st.session_state.upload_round += 1  # empties the file boxes
    else:
        end_filing("error", "OneLegal showed the Review page again, so the order was NOT filed. Open the draft on the "
                            "OneLegal website to see why.")
    st.rerun()
